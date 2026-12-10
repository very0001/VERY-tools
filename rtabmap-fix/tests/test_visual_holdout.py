from contextlib import closing
import sqlite3
import struct
import zlib

import numpy as np
import pytest

from rtabmap_fix.common import sha256
from rtabmap_fix.visual_holdout import mask_visual_recording


def make_visual_database(path):
    ids = np.array([1, 2, 4, 5, 7], dtype="<i4")
    poses = np.repeat(np.eye(4, dtype="<f4")[None, :3], len(ids), axis=0)
    poses[:, 0, 3] = np.arange(len(ids))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript("""
            CREATE TABLE Node (
                id INTEGER PRIMARY KEY, map_id INTEGER NOT NULL, stamp REAL, pose BLOB
            );
            CREATE TABLE Data (
                id INTEGER PRIMARY KEY, image BLOB, depth BLOB, calibration BLOB,
                depth_confidence BLOB, scan BLOB
            );
            CREATE TABLE Admin (version TEXT, opt_ids BLOB, opt_poses BLOB, dictionary_index BLOB);
            CREATE TABLE Link (
                from_id INTEGER NOT NULL, to_id INTEGER NOT NULL, type INTEGER NOT NULL,
                information_matrix BLOB NOT NULL, transform BLOB
            );
            CREATE TABLE Word (id INTEGER PRIMARY KEY, descriptor_size INTEGER, descriptor BLOB);
            CREATE TABLE Feature (node_id INTEGER NOT NULL, word_id INTEGER NOT NULL, descriptor BLOB);
            CREATE TABLE GlobalDescriptor (node_id INTEGER NOT NULL, type INTEGER NOT NULL, data BLOB);
        """)
        connection.executemany(
            "INSERT INTO Node VALUES (?, ?, ?, ?)",
            [(int(node), slot, 20.0 + index, poses[index].tobytes())
             for index, (node, slot) in enumerate(zip(ids, (0, 0, 2, 2, 3)))],
        )
        connection.executemany(
            "INSERT INTO Data VALUES (?, ?, ?, ?, ?, ?)",
            [(node, f"image{node}".encode(), f"depth{node}".encode(), f"calibration{node}".encode(),
              f"confidence{node}".encode(), f"scan{node}".encode()) for node in (1, 2, 4, 5, 7)],
        )
        connection.execute(
            "INSERT INTO Admin VALUES (?, ?, ?, ?)",
            ("0.23.6", zlib.compress(ids.tobytes()) + struct.pack("<iii", 1, len(ids), 4),
             zlib.compress(poses.tobytes()) + struct.pack("<iii", len(ids) * 3, 4, 5), b"word-index"),
        )
        connection.executemany(
            "INSERT INTO Link VALUES (?, ?, ?, ?, ?)",
            [(1, 2, 0, b"information", b"neighbor"), (2, 4, 4, b"information", b"cross-recording"),
             (4, 5, 0, b"information", b"neighbor"), (5, 7, 4, b"information", b"cross-recording")],
        )
        connection.executemany(
            "INSERT INTO Word VALUES (?, ?, ?)",
            [(node, 2, f"word{node}".encode()) for node in (11, 12, 13, 21, 22)],
        )
        connection.executemany(
            "INSERT INTO Feature VALUES (?, ?, ?)",
            [(1, 11, b"both"), (2, 13, b"retained"), (4, 11, b"both"), (4, 12, b"only-masked"),
             (5, 21, b"only-masked"), (7, 22, b"retained-in-third-recording")],
        )
        connection.executemany(
            "INSERT INTO GlobalDescriptor VALUES (?, ?, ?)",
            [(node, 0, f"global{node}".encode()) for node in (1, 2, 4, 5, 7)],
        )


def test_visual_mask_preserves_original_graph_other_recordings_and_shared_words(tmp_path):
    source, target = tmp_path / "atlas.db", tmp_path / "masked.db"
    make_visual_database(source)
    source_sha = sha256(source)
    report = mask_visual_recording(source, source_sha, 2, target)

    assert sha256(source) == source_sha
    assert report["database_sha256"] == sha256(target)
    assert report["masked_source_nodes"] == 2
    retained = {str(key): count for key, count in report["retained_calibrated_rgbd_by_map"].items()}
    assert retained.get("2", 0) == 0
    assert {key: count for key, count in retained.items() if key != "2"} == {"0": 2, "3": 1}
    with closing(sqlite3.connect(source)) as original, closing(sqlite3.connect(target)) as masked:
        assert masked.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        for sql in (
            "SELECT * FROM Node ORDER BY id",
            "SELECT * FROM Link ORDER BY from_id, to_id, type",
            "SELECT opt_ids, opt_poses FROM Admin",
            "SELECT * FROM Data WHERE id IN (1, 2, 7) ORDER BY id",
            "SELECT calibration, scan FROM Data WHERE id IN (4, 5) ORDER BY id",
            "SELECT * FROM Feature WHERE node_id IN (1, 2, 7) ORDER BY node_id, word_id",
            "SELECT * FROM GlobalDescriptor WHERE node_id IN (1, 2, 7) ORDER BY node_id",
        ):
            assert masked.execute(sql).fetchall() == original.execute(sql).fetchall()

        visual_rows = masked.execute(
            "SELECT image, depth, depth_confidence FROM Data WHERE id IN (4, 5) ORDER BY id"
        ).fetchall()
        assert len(visual_rows) == 2 and not any(blob for row in visual_rows for blob in row)
        assert masked.execute("SELECT * FROM Feature WHERE node_id IN (4, 5)").fetchall() == []
        assert masked.execute("SELECT * FROM GlobalDescriptor WHERE node_id IN (4, 5)").fetchall() == []
        assert masked.execute("SELECT * FROM Word ORDER BY id").fetchall() == original.execute(
            "SELECT * FROM Word WHERE id IN (11, 13, 22) ORDER BY id"
        ).fetchall()
        assert not masked.execute("SELECT dictionary_index FROM Admin").fetchone()[0]


def test_visual_mask_rejects_wrong_sha_or_absent_recording_without_output(tmp_path):
    source, target = tmp_path / "atlas.db", tmp_path / "masked.db"
    make_visual_database(source)
    source_sha = sha256(source)
    with pytest.raises(ValueError):
        mask_visual_recording(source, "0" * 64, 2, target)
    assert not target.exists()
    with pytest.raises(ValueError):
        mask_visual_recording(source, source_sha, 99, target)
    assert not target.exists()
    assert sha256(source) == source_sha


def test_visual_mask_refuses_to_overwrite_any_existing_database(tmp_path):
    source, target = tmp_path / "atlas.db", tmp_path / "already-exists.db"
    make_visual_database(source)
    make_visual_database(target)
    original = sha256(source), sha256(target)
    with pytest.raises((FileExistsError, ValueError)):
        mask_visual_recording(source, original[0], 2, target)
    with pytest.raises((FileExistsError, ValueError)):
        mask_visual_recording(source, original[0], 2, source)
    assert (sha256(source), sha256(target)) == original


@pytest.mark.parametrize("source_kind", ("damaged", "sqlite-without-native-tables"))
def test_visual_mask_rejects_invalid_native_input_without_output(tmp_path, source_kind):
    source, target = tmp_path / "wrong.db", tmp_path / "masked.db"
    if source_kind == "damaged":
        source.write_bytes(b"database")
    else:
        with closing(sqlite3.connect(source)) as connection, connection:
            connection.execute("CREATE TABLE Note(id INTEGER PRIMARY KEY)")
    original = sha256(source)
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        mask_visual_recording(source, original, 2, target)
    assert not target.exists()
    assert sha256(source) == original
