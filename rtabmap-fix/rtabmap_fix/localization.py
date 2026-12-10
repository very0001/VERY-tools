"""Audit one completed, fresh-process RTAB-Map localization replay without running ROS."""

import argparse
from collections import Counter
from contextlib import closing
from decimal import Decimal
import json
import math
from pathlib import Path
import re
import sqlite3
import sys

from .common import json_read, sha256


_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_INITIALIZED = re.compile(
    r'^Parameter "Mem/IncrementalMemory" is set to false, initializing RTAB-Map with '
    r'"([^"\r\n]+)" for localization\.\.\.$',
    re.MULTILINE,
)
_PROCESSED = re.compile(
    r"^\[(\d+\.\d+)\] Processed (\d+)/(\d+) nodes "
    r"\[id=(\d+) map=(-?\d+) graph=(\d+) hyp=\d+\]\.\.\. (-?\d+)ms(?: (Loop|Prox) on (\d+) \[\d+\])?$",
    re.MULTILINE,
)
_STATES = ("fresh_verified", "odom_propagated", "unacquired", "geometry_failed", "missing_reference")
_MICROSECONDS = 1_000_000


def _finite_number(value):
    return type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max


def _stamp(value):
    if not re.fullmatch(r"\d{1,16}(?:\.\d{1,12})?", value):
        raise ValueError("Frame timestamps must be decimal seconds")
    return round(Decimal(value) * _MICROSECONDS)


def _references(path):
    document = json_read(path)
    if not isinstance(document, dict) or document.get("schema") != 1 or not isinstance(document.get("frames"), dict):
        raise ValueError("References must use schema 1 with a frames object mapping timestamps to XYZ or null")
    references = {}
    for value, xyz in document["frames"].items():
        stamp = _stamp(value)
        if stamp in references:
            raise ValueError("Reference timestamps must be unique at the transcript's microsecond precision")
        if xyz is not None and (not isinstance(xyz, list) or len(xyz) != 3 or not all(map(_finite_number, xyz))):
            raise ValueError("Reference XYZ must be a finite triple in metres or null")
        references[stamp] = xyz
    return references


def _trajectory(path):
    poses = {}
    with path.open(encoding="utf-8") as file:
        for line in file:
            columns = line.split()
            if not columns or columns[0] != "VERTEX_SE3:QUAT":
                continue
            if len(columns) != 9:
                raise ValueError("Invalid G2O SE3 vertex")
            node = int(columns[1])
            values = [float(value) for value in columns[2:]]
            if node <= 0 or node in poses or not all(math.isfinite(value) for value in values):
                raise ValueError("Invalid or duplicate G2O query node or pose")
            poses[node] = values[:3]
    return poses


def _transcript(path, trajectory):
    log = _ANSI.sub("", path.read_text(encoding="utf-8"))
    initialized = _INITIALIZED.findall(log)
    inputs = re.findall(r'^Reprocessing data of "([^"\r\n]+)"\.\.\.$', log, re.MULTILINE)
    exports = re.findall(r"^Exported .+_odom\.g2o and (.+_loc\.g2o)$", log, re.MULTILINE)
    if (len(initialized) != 1 or len(inputs) != 1 or len(exports) != 1 or
            "the current localization pose is set to null (-loc_null option)" not in log or
            "Database is read-only, latest optimized poses" not in log or
            "Total localizations on previous session = " not in log):
        raise ValueError("Expected a completed read-only single-segment localization replay with -loc_null and -p")
    if trajectory.name != Path(exports[0]).name:
        raise ValueError("Localization G2O filename differs from the native transcript export")
    frames = []
    for stamp, index, total, node, map_id, graph, processing_ms, kind, matched in _PROCESSED.findall(log):
        frames.append(dict(stamp=_stamp(stamp), index=int(index), total=int(total), node=int(node),
                           map_id=int(map_id), graph=int(graph), processing_ms=int(processing_ms),
                           kind=kind or None, matched=int(matched) if matched else None))
    if not frames or any(row["index"] != index or row["total"] != len(frames)
                         for index, row in enumerate(frames, 1)):
        raise ValueError("Expected a completed transcript with all query frames in native processing order")
    if any(a["stamp"] >= b["stamp"] for a, b in zip(frames, frames[1:])):
        raise ValueError("Query timestamps must increase strictly")
    return initialized[0], frames


def _file_signature(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _closed_database(database):
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = database.with_name(database.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError("Expected a closed localization database without SQLite sidecar files")


def _native_nodes(database):
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
            return {node for (node,) in connection.execute("SELECT id FROM Node WHERE id>0")}
    except sqlite3.Error as exc:
        raise ValueError("Cannot read native Node IDs in the localization database") from exc


def _score(frames, poses, references, database_nodes, limits):
    evidence, segments = [], []
    counts = Counter(dict.fromkeys(_STATES, 0))
    first_stamp = frames[0]["stamp"]
    previous = last_fresh = first_fresh = segment = None
    for frame in frames:
        stamp, pose = frame["stamp"], poses[frame["node"]]
        gap = (stamp - previous["stamp"]) / _MICROSECONDS if previous else None
        if previous and (gap > limits["max_frame_gap_s"] or previous["map_id"] != frame["map_id"]):
            last_fresh = segment = None
        reference = references.get(stamp)
        errors = None if reference is None else (math.dist(pose, reference), abs(pose[2] - reference[2]))
        global_match = frame["kind"] == "Loop" and frame["matched"] in database_nodes
        unmatched_loop = frame["kind"] == "Loop" and not global_match
        if errors is None:
            state = "missing_reference"
        elif frame["graph"] <= 1:
            state = "unacquired"
        # A populated graph can expose a wrong pose before any verified correction.
        elif errors[0] > limits["max_position_error_m"] or errors[1] > limits["max_vertical_error_m"]:
            state = "geometry_failed"
        elif unmatched_loop or (not global_match and last_fresh is None):
            state = "unacquired"
        elif global_match:
            state = "fresh_verified"
            last_fresh = stamp
            if first_fresh is None:
                first_fresh = stamp
        else:
            state = "odom_propagated"

        if state in ("fresh_verified", "odom_propagated"):
            if segment is None:
                segment = {"first_s": (stamp - first_stamp) / _MICROSECONDS, "frames": 0}
                segments.append(segment)
            segment["frames"] += 1
            segment["last_s"] = (stamp - first_stamp) / _MICROSECONDS
            segment["duration_s"] = round(segment["last_s"] - segment["first_s"], 6)
        else:
            last_fresh = segment = None
        counts[state] += 1
        age = None if last_fresh is None else (stamp - last_fresh) / _MICROSECONDS
        evidence.append(dict(timestamp_s=stamp / _MICROSECONDS, query_node=frame["node"],
                             query_map=frame["map_id"], graph_nodes=frame["graph"], processing_ms=frame["processing_ms"],
                             match_kind=frame["kind"], matched_map_node=frame["matched"], state=state,
                             gap_before_s=gap, last_fresh_age_s=age,
                             estimated_xyz_m=pose, reference_xyz_m=reference,
                             position_error_m=errors[0] if errors and state != "unacquired" else None,
                             vertical_error_m=errors[1] if errors and state != "unacquired" else None))
        previous = frame
    propagated_ages = [row["last_fresh_age_s"] for row in evidence if row["state"] == "odom_propagated"]
    first_fresh_elapsed = None if first_fresh is None else (first_fresh - first_stamp) / _MICROSECONDS
    summary = dict(counts=dict(counts), first_fresh_s=first_fresh_elapsed,
                   longest_contiguous_s=max((row["duration_s"] for row in segments), default=0),
                   longest_contiguous_frames=max((row["frames"] for row in segments), default=0),
                   max_odometry_propagation_age_s=max(propagated_ages, default=None),
                   negative_native_processing_time_frames=sum(row["processing_ms"] < 0 for row in evidence),
                   unscored_geometry_frames=sum(row["position_error_m"] is None for row in evidence))
    return evidence, segments, summary


def audit_localization(database, run_identity, transcript, trajectory, references, *,
                       max_position_error_m, max_vertical_error_m, max_frame_gap_s):
    """Return hash-bound, per-frame evidence for one replay and the explicitly supplied tolerances."""
    limits = dict(max_position_error_m=max_position_error_m, max_vertical_error_m=max_vertical_error_m,
                  max_frame_gap_s=max_frame_gap_s)
    if not all(_finite_number(value) and value > 0 for value in limits.values()):
        raise ValueError("Position, vertical and input-gap limits must be finite and positive")
    paths = {key: Path(value).resolve(strict=True) for key, value in
             dict(database=database, run_identity=run_identity, transcript=transcript,
                  trajectory=trajectory, references=references).items()}
    if not all(path.is_file() for path in paths.values()):
        raise ValueError("All replay evidence inputs must be files")
    _closed_database(paths["database"])
    signatures = {key: _file_signature(path) for key, path in paths.items()}
    database_name, frames = _transcript(paths["transcript"], paths["trajectory"])
    identity = json_read(paths["run_identity"])
    inputs = identity.get("inputs_sha256") if isinstance(identity, dict) else None
    expected = inputs.get(database_name) if isinstance(inputs, dict) else None
    hashes = {key: sha256(path) for key, path in paths.items()}
    if hashes["database"] != expected:
        raise ValueError("Localization database SHA-256 differs from the run identity for the logged database")
    poses = _trajectory(paths["trajectory"])
    nodes = {frame["node"] for frame in frames}
    if len(nodes) != len(frames) or poses.keys() != nodes:
        raise ValueError("Transcript and G2O query node IDs differ")
    reference_poses = _references(paths["references"])
    if not reference_poses.keys() <= {frame["stamp"] for frame in frames}:
        raise ValueError("References contain timestamps that do not belong to this replay")
    evidence, segments, summary = _score(frames, poses, reference_poses, _native_nodes(paths["database"]), limits)
    _closed_database(paths["database"])
    if signatures != {key: _file_signature(path) for key, path in paths.items()}:
        raise ValueError("Replay evidence changed during the audit")
    return dict(schema=1, scope="native_single_segment_offline_replay", sha256=hashes, limits=limits,
                geometry_reference="supplied_map_frame_xyz",
                propagation_interpretation="carried_estimates_between_verified_global_matches",
                frames=evidence, contiguous_segments=segments, summary=summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("database", "run_identity", "transcript", "trajectory", "references"):
        parser.add_argument(name)
    parser.add_argument("--max-position-error-m", type=float, required=True)
    parser.add_argument("--max-vertical-error-m", type=float, required=True)
    parser.add_argument("--max-frame-gap-s", type=float, required=True)
    try:
        receipt = audit_localization(**vars(parser.parse_args()))
        print(json.dumps(receipt, ensure_ascii=False, allow_nan=False, indent=2))
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
