import hashlib
import sqlite3
import struct
import zlib

import numpy as np
import pytest

from rtabmap_fix.rtab import audit_constraints


def _database(path):
    ids = np.arange(1, 9, dtype='<i4')
    poses = np.repeat(np.eye(4, dtype='<f4')[None, :3], len(ids), axis=0)
    poses[:, 0, 3] = [0, .01, 1, 1.01, 2, 2.01, 3, 3.7]
    poses[2, 0, 1] = 2e-6
    with sqlite3.connect(path) as db:
        db.executescript('CREATE TABLE Node (id INTEGER PRIMARY KEY);'
                         'CREATE TABLE Admin (opt_ids BLOB, opt_poses BLOB);')
        db.executemany('INSERT INTO Node VALUES (?)', [(int(node),) for node in ids])
        db.execute('INSERT INTO Admin VALUES (?, ?)', (
            zlib.compress(ids.tobytes()) + struct.pack('<iii', 1, len(ids), 4),
            zlib.compress(poses.tobytes()) + struct.pack('<iii', len(ids) * 3, 4, 5),
        ))


def _edge(left, right):
    return {'left': left, 'right': right, 'transform': np.eye(4).tolist()}


def test_reports_failed_holdout_even_when_fit_residuals_pass(tmp_path):
    path = tmp_path / 'map.db'
    _database(path)
    payload = path.read_bytes()
    spec = {'schema': 1, 'database_sha256': hashlib.sha256(payload).hexdigest(),
            'max_translation_m': .25, 'max_rotation_deg': 8., 'min_holdout_separation_m': .4,
            'regions': [{'id': 'landing', 'fit': [_edge(1, 2)], 'heldout': [_edge(3, 4)]},
                        {'id': 'far-wing', 'fit': [_edge(5, 6)], 'heldout': [_edge(7, 8)]}]}
    result = audit_constraints(path, spec)
    assert result['regions'][0]['passed']
    assert result['regions'][1]['fit'][0]['within_limits']
    assert result['regions'][1]['heldout'][0]['translation_m'] == pytest.approx(.7)
    assert not result['all_passed']
    assert path.read_bytes() == payload

    spec['regions'].append({'id': 'uncovered', 'fit': [], 'heldout': []})
    assert not audit_constraints(path, spec)['regions'][2]['passed']
    spec['regions'][1]['heldout'] = [_edge(2, 8)]
    reused = audit_constraints(path, spec)['regions'][1]['heldout'][0]
    assert not reused['independent']
    spec['database_sha256'] = '0' * 64
    with pytest.raises(ValueError, match='fingerprint'):
        audit_constraints(path, spec)
