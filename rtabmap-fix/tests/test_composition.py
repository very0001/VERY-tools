from contextlib import closing
import sqlite3
import struct
import zlib

import numpy as np
import pytest

from rtabmap_fix.common import sha256
from rtabmap_fix.composition import audit_composition


def _native(path, observations, links):
    nodes = sorted(observations)
    poses = np.repeat(np.eye(4, dtype='<f4')[None, :3], len(nodes), axis=0)
    poses[:, 0, 3] = np.arange(len(nodes))
    node_ids = np.array(nodes, dtype='<i4')
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript('''
            CREATE TABLE Node(id INTEGER PRIMARY KEY, stamp REAL);
            CREATE TABLE Data(id INTEGER PRIMARY KEY, image BLOB, depth BLOB, calibration BLOB);
            CREATE TABLE Link(from_id INTEGER, to_id INTEGER, type INTEGER);
            CREATE TABLE Admin(opt_ids BLOB, opt_poses BLOB);
        ''')
        db.executemany('INSERT INTO Node VALUES (?, ?)', [(node, observations[node][0]) for node in nodes])
        db.executemany('INSERT INTO Data VALUES (?, ?, ?, ?)',
                       [(node, *observations[node][1:]) for node in nodes])
        db.executemany('INSERT INTO Link VALUES (?, ?, ?)', links)
        db.execute('INSERT INTO Admin VALUES (?, ?)', (
            zlib.compress(node_ids.tobytes()) + struct.pack('<iii', 1, len(nodes), 4),
            zlib.compress(poses.tobytes()) + struct.pack('<iii', len(nodes) * 3, 4, 5),
        ))


def make_composition(folder, *, descent_gap=False):
    database = folder / 'composed.db'
    sections, retained_rows, links = [], {}, []
    ids = range(1, 7)
    source_links = [(node, node + 1, 0) for node in range(1, 6)]
    for index, name in enumerate(('middle', 'east', 'west')):
        source = folder / f'{name}.db'
        observations = {node: (float(node), f'{name}/{node}/rgb'.encode(),
                               f'{name}/{node}/depth'.encode(), b'calibration') for node in ids}
        _native(source, observations, source_links)
        retained = [node for node in ids if name != 'west' or node != (3 if descent_gap else 6)]
        mapping = {str(node): 10 * index + node for node in retained}
        retained_rows.update({mapping[str(node)]: observations[node] for node in retained})
        native_ids = list(mapping.values())
        links.extend((left, right, 0) for left, right in zip(native_ids, native_ids[1:]))
        windows = []
        if name == 'west':
            windows.append({'id': 'west-descent', 'source_ids': [1, 2, 3, 4, 5],
                            'min_retained': 4, 'max_gap_s': 1.25})
        sections.append({'id': name, 'database': source.name, 'sha256': sha256(source),
                         'source_to_native': mapping, 'windows': windows})
    links.extend([(1, 11, 4), (2, 12, 4), (4, 24, 4), (5, 25, 4)])
    _native(database, retained_rows, links)
    spec = {
        'schema': 1,
        'database_sha256': sha256(database),
        'sections': sections,
        'seams': [
            {'id': 'east-stair', 'from_section': 'middle', 'to_section': 'east',
             'fitted_pairs': [[1, 1], [2, 2]], 'min_links': 2, 'link_types': [4]},
            {'id': 'west-stair', 'from_section': 'middle', 'to_section': 'west',
             'fitted_pairs': [[4, 4], [5, 5]], 'min_links': 2, 'link_types': [4]},
        ],
    }
    return database, spec


def _audit(database, spec):
    return audit_composition(database, spec, database.parent.joinpath)


def test_three_sections_with_identical_source_ids_are_proven_separately(tmp_path):
    database, spec = make_composition(tmp_path)
    before = {path: sha256(path) for path in tmp_path.glob('*.db')}
    result = _audit(database, spec)
    assert result['passed']
    assert result['cached_component_sizes'] == [17]
    assert result['seam_component_sizes'] == [3]
    assert result['unmapped_native_ids'] == []
    assert [r['retained_rgbd_cached'] for r in result['sections']] == [6, 6, 5]
    assert result['sections'][2]['windows'][0]['longest_gap_s'] == 1.0
    assert {path: sha256(path) for path in tmp_path.glob('*.db')} == before


def test_directional_gap_fails_even_with_sufficient_frames_and_connected_graph(tmp_path):
    database, spec = make_composition(tmp_path, descent_gap=True)
    result = _audit(database, spec)
    assert result['cached_component_sizes'] == [17]
    assert result['seam_component_sizes'] == [3]
    assert result['sections'][2]['retained_rgbd_cached'] == 5
    window = result['sections'][2]['windows'][0]
    assert window['retained_rgbd_cached'] == 4
    assert window['missing_source_ids'] == [3]
    assert window['longest_gap_s'] == 2.0
    assert not window['passed']
    assert not result['passed']


def test_checks_native_rgbd_payload_and_exact_source_database(tmp_path):
    database, spec = make_composition(tmp_path)
    section = spec['sections'][1]
    correct_sha = section['sha256']
    section['sha256'] = spec['sections'][0]['sha256']
    with pytest.raises(ValueError, match='fingerprint mismatch.*east.db'):
        _audit(database, spec)
    section['sha256'] = correct_sha
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('UPDATE Data SET depth=(SELECT depth FROM Data WHERE id=3) WHERE id=13')
    spec['database_sha256'] = sha256(database)
    result = _audit(database, spec)
    assert result['sections'][1]['observation_mismatches'] == [3]
    assert not result['passed']


def test_connected_graph_cannot_substitute_for_reviewed_second_seam(tmp_path):
    database, spec = make_composition(tmp_path)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('UPDATE Link SET type=3 WHERE from_id=4 AND to_id=24')
    spec['database_sha256'] = sha256(database)
    result = _audit(database, spec)
    assert result['cached_component_sizes'] == [17]
    assert result['seam_component_sizes'] == [2, 1]
    assert result['seams'][1]['matched_fitted_pairs'] == [[5, 5]]
    assert not result['seams'][1]['passed']
    assert not result['passed']


def test_duplicate_directed_node_pair_fails_before_native_readback(tmp_path):
    database, spec = make_composition(tmp_path)
    with closing(sqlite3.connect(database)) as db, db:
        db.executemany('INSERT INTO Link VALUES (?, ?, ?)', [(1, 2, 4), (2, 1, 0), (1, 1, 7), (1, 1, 9)])
    spec['database_sha256'] = sha256(database)
    result = _audit(database, spec)
    assert not result['passed']
    assert result['parallel_native_links'] == [{'from_id': 1, 'to_id': 2, 'types': [0, 4]}]
    assert result['cached_component_sizes'] == [17]
