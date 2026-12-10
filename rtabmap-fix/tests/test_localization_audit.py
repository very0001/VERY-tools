import json
import sqlite3
import subprocess
import sys

import pytest

from rtabmap_fix.common import sha256


@pytest.fixture
def replay(tmp_path):
    database = tmp_path / "released.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE Node(id INTEGER PRIMARY KEY)")
        connection.executemany("INSERT INTO Node VALUES (?)", [(50,), (51,)])
    identity = tmp_path / "identity.json"
    identity.write_text(json.dumps({"inputs_sha256": {"/recorded/reference.db": sha256(database)}}))
    transcript = tmp_path / "rtabmap.log"
    trajectory = tmp_path / "replay_session_0_loc.g2o"
    references = tmp_path / "references.json"
    rows = [
        ("1.000000", 1, "", 0),
        ("1.100000", 53, " Loop on 50 [1]", 2),
        ("1.400000", 53, "", 2.2),
        ("1.500000", 53, "", 2.2),
        ("1.600000", 53, "", 2.2),
        ("1.700000", 53, " Loop on 50 [1]", 4),
        ("1.800000", 53, " Loop on 51 [1]", 2),
        ("3.000000", 53, "", 2),
        ("3.100000", 53, " Prox on 51 [1]", 2),
        ("3.200000", 53, " Loop on 50 [1]", 2),
    ]
    transcript.write_text(
        "In localization mode, when restarting a new session, the current localization pose is set to null (-loc_null option).\n"
        'Parameter "Mem/IncrementalMemory" is set to false, initializing RTAB-Map with "/recorded/reference.db" for localization...\n'
        'Reprocessing data of "/recorded/holdout.db"...\n'
        "High variance detected, triggering a new map...\n"
        + "\n".join(f"[{stamp}] Processed {index}/10 nodes [id={90+index} map=4 graph={graph} hyp=7]... 15ms{loop}"
                    for index, (stamp, graph, loop, _) in enumerate(rows, 1))
        + "\nTotal localizations on previous session = 5/10 (Loop=4, Prox=1, In Motion=4/8)\n"
        "Exported /recorded/replay_session_0_odom.g2o and /recorded/replay_session_0_loc.g2o\n"
        '\x1b[33mDatabase is read-only, latest optimized poses, latest localization pose and latest state of the memory are not saved.\x1b[m\n'
    )
    trajectory.write_text("".join(f"VERTEX_SE3:QUAT {90+index} {x} 0 0 0 0 0 1\n"
                                 for index, (_, _, _, x) in enumerate(rows, 1)))
    positions = {stamp: [2, 0, 0] for stamp, _, _, _ in rows}
    positions.pop("1.100000")
    positions["1.1000002"] = [2, 0, 0]
    positions["1.500000"] = None
    references.write_text(json.dumps({"schema": 1, "frames": positions}))
    return database, identity, transcript, trajectory, references


def audit(files):
    from rtabmap_fix.localization import audit_localization

    return audit_localization(*files, max_position_error_m=.7, max_vertical_error_m=.32, max_frame_gap_s=.5)


def test_reports_fresh_propagated_gap_and_missing_geometry_for_exact_inputs(replay):
    original = list(map(sha256, replay))
    receipt = audit(replay)
    assert list(receipt["sha256"].values()) == original
    assert list(map(sha256, replay)) == original
    assert [row["state"] for row in receipt["frames"]] == [
        "unacquired", "fresh_verified", "odom_propagated", "missing_reference", "unacquired",
        "geometry_failed", "fresh_verified", "unacquired", "unacquired", "fresh_verified",
    ]
    assert receipt["frames"][2]["last_fresh_age_s"] == pytest.approx(.3)
    assert receipt["frames"][7]["gap_before_s"] == pytest.approx(1.2)
    assert receipt["frames"][7]["last_fresh_age_s"] is None
    assert receipt["frames"][8]["match_kind"] == "Prox"
    assert receipt["summary"]["first_fresh_s"] == pytest.approx(.1)
    assert receipt["summary"]["longest_contiguous_s"] == pytest.approx(.3)
    assert receipt["summary"]["longest_contiguous_frames"] == 2
    assert receipt["summary"]["max_odometry_propagation_age_s"] == pytest.approx(.3)
    assert receipt["summary"]["unscored_geometry_frames"] == 5
    assert receipt["geometry_reference"] == "supplied_map_frame_xyz"
    assert "passed" not in receipt


def test_refuses_identity_that_names_different_database_bytes(replay):
    replay[1].write_text(json.dumps({"inputs_sha256": {"/recorded/reference.db": "0" * 64,
                                                      "/recorded/query.db": sha256(replay[0])}}))
    with pytest.raises(ValueError, match="database SHA-256"):
        audit(replay)


def test_signed_native_processing_time_keeps_sensor_frame_continuity(replay):
    baseline = audit(replay)
    transcript = replay[2]
    transcript.write_text(transcript.read_text().replace('15ms Loop on 50', '-917ms Loop on 50', 1))
    result = audit(replay)
    assert result["frames"][1]["processing_ms"] == -917
    assert result["summary"]["negative_native_processing_time_frames"] == 1
    assert result["summary"]["counts"] == baseline["summary"]["counts"]
    assert result["contiguous_segments"] == baseline["contiguous_segments"]


def test_refuses_g2o_with_unmatched_query_node(replay):
    replay[3].write_text(replay[3].read_text().replace("QUAT 91 ", "QUAT 999 "))
    with pytest.raises(ValueError, match="node IDs"):
        audit(replay)


def test_replay_loop_outside_the_reference_database_cannot_extend_tracking(replay):
    replay[2].write_text(replay[2].read_text().replace("graph=53 hyp=7]... 15ms\n", "graph=53 hyp=7]... 15ms Loop on 999 [4]\n", 1))
    receipt = audit(replay)
    assert receipt["frames"][2]["state"] == "unacquired"
    assert receipt["summary"]["max_odometry_propagation_age_s"] is None


def test_wrong_height_stays_scored_after_a_missing_reference(replay):
    references = json.loads(replay[4].read_text())
    references["frames"]["1.600000"] = [2.2, 0, .5]
    replay[4].write_text(json.dumps(references))
    receipt = audit(replay)
    first, _, _, unscored, wrong_height, *_ = receipt["frames"]
    assert first["state"] == "unacquired" and first["position_error_m"] is None
    assert unscored["state"] == "missing_reference" and unscored["position_error_m"] is None
    assert wrong_height["state"] == "geometry_failed"
    assert wrong_height["position_error_m"] == pytest.approx(.5)
    assert wrong_height["vertical_error_m"] == pytest.approx(.5)
    assert receipt["summary"]["unscored_geometry_frames"] == 4


def test_cli_outputs_json_and_rejects_an_incomplete_transcript(replay):
    command = [sys.executable, "-m", "rtabmap_fix.localization", *map(str, replay),
               "--max-position-error-m", ".7", "--max-vertical-error-m", ".32", "--max-frame-gap-s", ".5"]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    assert result.stderr == ""
    assert json.loads(result.stdout)["summary"]["counts"]["fresh_verified"] == 3
    replay[2].write_text(replay[2].read_text().split("Total localizations")[0])
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode != 0 and result.stdout == ""
    assert "completed" in result.stderr and "Traceback" not in result.stderr
