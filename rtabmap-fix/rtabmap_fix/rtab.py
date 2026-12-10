from collections import Counter
from contextlib import closing
from hashlib import sha256 as payload_sha256
from pathlib import Path
import sqlite3
import struct
import zlib

import numpy as np

from .cloud import rigid
from .common import sha256


def _columns(con, table):
    return {row[1].lower() for row in con.execute(f'PRAGMA table_info({table})')}


def _observations(con, positive_nodes):
    data_fields = ('image', 'depth', 'calibration', 'scan')
    coverage = {
        'positive_nodes': positive_nodes,
        'nodes_with_data': None,
        **{f'nodes_with_{field}': None for field in data_fields},
        'nodes_with_rgbd_calibration': None,
        'nodes_with_features': None,
    }
    columns = _columns(con, 'Data')
    if 'id' in columns:
        present = {
            field: f"(typeof(Data.{field})='blob' AND length(Data.{field})>0)"
            for field in data_fields if field in columns
        }
        checks = {'nodes_with_data': '1'}
        checks.update({f'nodes_with_{field}': condition for field, condition in present.items()})
        required = ('image', 'depth', 'calibration')
        if all(field in present for field in required):
            checks['nodes_with_rgbd_calibration'] = ' AND '.join(present[field] for field in required)
        counts = ','.join(f'COUNT(DISTINCT CASE WHEN {condition} THEN Node.id END)'
                          for condition in checks.values())
        row = con.execute(f'SELECT {counts} FROM Node JOIN Data ON Node.id=Data.id WHERE Node.id>0').fetchone()
        coverage.update(zip(checks, row))
    if 'node_id' in _columns(con, 'Feature'):
        coverage['nodes_with_features'] = con.execute(
            'SELECT COUNT(*) FROM Node WHERE Node.id>0 AND EXISTS '
            '(SELECT 1 FROM Feature WHERE Feature.node_id=Node.id)'
        ).fetchone()[0]
    return coverage


def _optimized_pose_cache(con, admin_columns):
    report = {'status': 'unavailable', 'id_payload_sha256': None, 'pose_payload_sha256': None}
    if not {'opt_ids', 'opt_poses'} <= admin_columns:
        return report, None
    rows = con.execute('SELECT opt_ids,opt_poses FROM Admin LIMIT 2').fetchall()
    if len(rows) > 1:
        report['status'] = 'ambiguous'
        return report, None
    ids, poses = rows[0] if rows else (None, None)
    for field, value in (('id_payload_sha256', ids), ('pose_payload_sha256', poses)):
        if isinstance(value, bytes) and value:
            report[field] = payload_sha256(value).hexdigest()
    populated = sum(report[field] is not None for field in ('id_payload_sha256', 'pose_payload_sha256'))
    report['status'] = ('missing', 'partial', 'present')[populated]
    return report, (ids, poses)


def _snapshot_signature(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def inspect_graph(path, pair=None, *, pose_prior_coverage=False):
    db = Path(path).resolve(strict=True)
    wal = db.with_name(db.name + '-wal')
    for suffix in ('-wal', '-shm', '-journal'):
        if db.with_name(db.name + suffix).is_symlink():
            raise ValueError('Use a finalized database copy without symbolic SQLite sidecar files')
    db_signature, wal_signature = _snapshot_signature(db), _snapshot_signature(wal)
    with closing(sqlite3.connect(db.as_uri()+'?mode=ro', uri=True)) as con:
        con.execute('PRAGMA query_only=ON')
        con.execute('BEGIN')
        node_columns = _columns(con, 'Node')
        link_columns = _columns(con, 'Link')
        if not {'id','map_id'}<=node_columns or not {'from_id','to_id','type'}<=link_columns:
            raise ValueError('The RTAB-Map database must have Node(id,map_id) and Link(from_id,to_id,type)')
        sessions = dict(con.execute('SELECT map_id,COUNT(*) FROM Node GROUP BY map_id'))
        nodes = {r[0] for r in con.execute('SELECT id FROM Node')}
        positives = {n:n for n in nodes if n>0}
        def find(k):
            while positives[k]!=k:
                positives[k]=positives[positives[k]]
                k=positives[k]
            return k
        types,pair_links = Counter(),[]
        missing = 0
        for a,b,code in con.execute('SELECT from_id,to_id,type FROM Link'):
            types[str(code)] += 1
            # Non-positive IDs may encode landmarks. Ignore those and self-constraints in connectivity.
            if (a>0 and a not in nodes) or (b>0 and b not in nodes):
                missing += 1
            if a in positives and b in positives and a!=b:
                positives[find(a)] = find(b)
            if pair and ((a,b)==tuple(pair) or (b,a)==tuple(pair)):
                pair_links.append({'from':a,'to':b,'type':code})
        components = Counter(find(n) for n in positives)
        report = {'nodes':len(nodes),'sessions':{str(k):v for k,v in sessions.items()},
                  'links':sum(types.values()), 'link_type_counts':dict(types),
                  'links_to_missing_nodes':missing,
                  'positive_node_components':len(components),
                  'largest_component_sizes':sorted(components.values(),reverse=True)[:12]}
        report['observations'] = _observations(con, len(positives))
        admin_columns = _columns(con, 'Admin')
        if 'version' in admin_columns:
            version=con.execute('SELECT version FROM Admin LIMIT 1').fetchone()
            report['database_version']=version[0] if version else None
        cache_fingerprints, cache_payloads = _optimized_pose_cache(con, admin_columns)
        report['optimized_pose_cache'] = cache_fingerprints
        if pose_prior_coverage:
            report['pose_prior_coverage'] = _pose_prior_coverage(
                con, link_columns, cache_fingerprints['status'], cache_payloads)
        if pair:
            report['pair']={'ids':list(pair),'present':[node in nodes for node in pair],'links':pair_links}
        report['database_sha256'] = sha256(db)
        if wal_signature and wal_signature[2] > 0 and wal.is_file():
            report['wal_sha256'] = sha256(wal)
        if (db_signature, wal_signature) != (_snapshot_signature(db), _snapshot_signature(wal)):
            raise ValueError('SQLite database or WAL changed during inspection. Inspect a finalized copy.')
    return report


def compare_databases(before_path, after_path):
    before = inspect_graph(before_path)
    after = inspect_graph(after_path)
    counts = ('nodes', 'links', 'links_to_missing_nodes', 'positive_node_components')
    delta = {field: after[field] - before[field] for field in counts}
    delta['observations'] = {}
    for field, previous in before['observations'].items():
        current = after['observations'][field]
        delta['observations'][field] = current - previous if isinstance(previous, int) and isinstance(current, int) else None
    same_bytes = all(before.get(key) == after.get(key) for key in ('database_sha256', 'wal_sha256'))
    before_cache, after_cache = before['optimized_pose_cache'], after['optimized_pose_cache']
    readable_statuses = {'missing', 'partial', 'present'}
    payload_changed = None
    if {before_cache['status'], after_cache['status']} <= readable_statuses:
        payload_changed = before_cache != after_cache
    return {
        'before': before,
        'after': after,
        'delta': delta,
        'same_database_bytes': same_bytes,
        'optimized_pose_payloads_changed': payload_changed,
    }


def _pose_array(payload, dtype, code, max_items):
    if not isinstance(payload, bytes) or len(payload) <= 12:
        raise ValueError('RTAB-Map optimized pose cache is missing or incomplete')
    rows, columns, format_code = struct.unpack('<iii', payload[-12:])
    if min(rows, columns) <= 0 or rows * columns > max_items or format_code != code:
        raise ValueError('Unsupported RTAB-Map optimized pose cache dimensions or format')
    size = rows * columns * 4
    unpacker = zlib.decompressobj()
    try:
        result = unpacker.decompress(payload[:-12], size + 1)
    except zlib.error as exc:
        raise ValueError('Corrupt RTAB-Map optimized pose cache') from exc
    if len(result) != size or not unpacker.eof or unpacker.unused_data:
        raise ValueError('Incomplete RTAB-Map optimized pose cache payload')
    return np.frombuffer(result, dtype)


def _pose_prior_coverage(con, link_columns, cache_status, payloads):
    sample_limit = 20
    report = {
        'status': 'cache_unavailable', 'cache_issue': cache_status, 'sample_limit': sample_limit,
        'cached_positive_node_count': None, 'cached_nodes_with_prior_count': None,
        'cached_nodes_without_prior_count': None, 'cached_nodes_with_duplicate_prior_count': None,
        'matching_prior_row_count': None, 'different_prior_row_count': None,
        'unreadable_prior_row_count': None, 'missing_prior_node_sample': [],
        'duplicate_prior_node_sample': [], 'different_prior_node_sample': [],
        'unreadable_prior_node_sample': [],
    }
    if cache_status != 'present':
        if payloads and any(value is not None and not isinstance(value, bytes) for value in payloads):
            report.update(status='cache_corrupt', cache_issue='Optimized pose payload must be a SQLite BLOB')
        return report

    try:
        nodes = _pose_array(payloads[0], '<i4', 4, 250_000)
        flat_poses = _pose_array(payloads[1], '<f4', 5, 12 * len(nodes))
        if len(flat_poses) != 12 * len(nodes):
            raise ValueError('Cached node IDs and poses do not match')
        if len(set(nodes)) != len(nodes):
            raise ValueError('Optimized pose cache contains duplicate node IDs')
        if not np.isfinite(flat_poses).all():
            raise ValueError('Optimized pose cache contains non-finite transforms')
    except ValueError as error:
        report.update(status='cache_corrupt', cache_issue=str(error))
        return report

    cached = {node: pose for node, pose in zip(nodes.tolist(), flat_poses.reshape(-1, 12)) if node > 0}
    has_transform = 'transform' in link_columns
    transform = "CASE WHEN typeof(transform)='blob' AND length(transform)=48 THEN transform END" if has_transform else 'NULL'
    links = con.execute(f'SELECT from_id,{transform} FROM Link WHERE type=7 AND from_id=to_id AND from_id>0')
    prior_rows, comparison = Counter(), Counter()
    different, unreadable = set(), set()
    for node, prior in links:
        if node not in cached:
            continue
        prior_rows[node] += 1
        if not has_transform:
            continue
        if prior is None or not np.isfinite(np.frombuffer(prior, '<f4')).all():
            comparison['unreadable'] += 1
            unreadable.add(node)
        elif prior == cached[node].tobytes():
            comparison['matching'] += 1
        else:
            comparison['different'] += 1
            different.add(node)

    missing = cached.keys() - prior_rows.keys()
    duplicates = {node for node, count in prior_rows.items() if count > 1}
    report.update(status='available', cache_issue=None, cached_positive_node_count=len(cached),
                  cached_nodes_with_prior_count=len(prior_rows), cached_nodes_without_prior_count=len(missing),
                  cached_nodes_with_duplicate_prior_count=len(duplicates),
                  missing_prior_node_sample=sorted(missing)[:sample_limit],
                  duplicate_prior_node_sample=sorted(duplicates)[:sample_limit],
                  different_prior_node_sample=sorted(different)[:sample_limit],
                  unreadable_prior_node_sample=sorted(unreadable)[:sample_limit])
    if has_transform:
        report.update({f'{kind}_prior_row_count': comparison[kind] for kind in ('matching', 'different', 'unreadable')})
    return report


def _has_sqlite_sidecar(path):
    return any(sidecar.exists() or sidecar.is_symlink() for sidecar in
               (path.with_name(path.name + suffix) for suffix in ('-wal', '-shm', '-journal')))


def _read_frozen_poses(path, expected_sha256):

    start = _snapshot_signature(path)
    if _has_sqlite_sidecar(path):
        raise ValueError('Audit a finalized database snapshot without SQLite sidecar files')
    if sha256(path) != expected_sha256:
        raise ValueError('Candidate database fingerprint does not match the review')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as con:
        if not {'opt_ids', 'opt_poses'} <= _columns(con, 'Admin'):
            raise ValueError('Audit requires an RTAB-Map database with an optimized pose cache')
        entries = con.execute('SELECT opt_ids, opt_poses FROM Admin LIMIT 2').fetchall()
        if len(entries) != 1:
            raise ValueError('Audit requires exactly one RTAB-Map optimized pose cache')
        id_blob, pose_blob = entries[0]
        nodes = _pose_array(id_blob, '<i4', 4, 250_000)
        flat_poses = _pose_array(pose_blob, '<f4', 5, 12 * len(nodes))
        if len(flat_poses) != 12 * len(nodes) or len(set(nodes)) != len(nodes) or any(nodes <= 0):
            raise ValueError('Cached node IDs and poses do not match')
        present = {row[0] for row in con.execute('SELECT id FROM Node WHERE id > 0')}
        if not set(nodes) <= present:
            raise ValueError('Optimized pose cache refers to absent graph nodes')
    if start != _snapshot_signature(path) or _has_sqlite_sidecar(path):
        raise ValueError('Candidate database changed during inspection')
    poses = np.repeat(np.eye(4)[None], len(nodes), axis=0)
    poses[:, :3] = flat_poses.reshape(-1, 3, 4)
    rotations = poses[:, :3, :3]
    # Saved RTAB matrices accumulate float32 error. Correct rounding here without modifying the database.
    if (not np.isfinite(poses).all()
            or not np.allclose(rotations.transpose(0, 2, 1) @ rotations, np.eye(3), atol=1e-4)
            or not np.allclose(np.linalg.det(rotations), 1., atol=1e-4)):
        raise ValueError('Optimized pose cache contains a non-rigid transform')
    u, _, vh = np.linalg.svd(rotations)
    rotations[:] = u @ vh
    return dict(zip(nodes.tolist(), poses))


def _review_edges(rows):
    if not isinstance(rows, list) or len(rows) > 200:
        raise ValueError('Provide a list of up to 200 separate measured pairs per region and role')
    edges = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Each measured pair needs left, right and transform')
        left, right = row.get('left'), row.get('right')
        if type(left) is not int or type(right) is not int or min(left, right) <= 0 or left == right:
            raise ValueError('Measured pairs require two distinct positive candidate node IDs')
        edges.append((left, right, rigid(row.get('transform'))))
    return edges


def audit_constraints(path, spec):
    """Score measured relative transforms against one finalized cache, including independent holdouts."""
    if not isinstance(spec, dict) or spec.get('schema') != 1:
        raise ValueError('Expected a version 1 constraint review')
    fingerprint = spec.get('database_sha256')
    if (not isinstance(fingerprint, str) or len(fingerprint) != 64
            or set(fingerprint) - set('0123456789abcdef')):
        raise ValueError('Provide the candidate database SHA-256 fingerprint')
    distance, angle, separation = (spec.get(key) for key in (
        'max_translation_m', 'max_rotation_deg', 'min_holdout_separation_m'))
    if any(type(n) not in (int, float) or not np.isfinite(n) or n <= 0
           for n in (distance, angle, separation)) or angle > 180:
        raise ValueError('Provide positive finite translation, rotation and independence limits')
    regions = spec.get('regions')
    if not isinstance(regions, list) or not 1 <= len(regions) <= 100:
        raise ValueError('Provide 1 to 100 reviewed regions')
    by_region = {}
    seen_pairs = set()
    for row in regions:
        label = row.get('id') if isinstance(row, dict) else None
        if not isinstance(label, str) or not label.strip() or label in by_region:
            raise ValueError('Each reviewed region needs a distinct ID')
        fit, heldout = _review_edges(row.get('fit')), _review_edges(row.get('heldout'))
        for left, right, _ in fit + heldout:
            pair = tuple(sorted((left, right)))
            if pair in seen_pairs:
                raise ValueError('Count each measured node pair only once in a review')
            seen_pairs.add(pair)
        by_region[label] = (fit, heldout)
    fit_nodes = {node for fits, _ in by_region.values() for a, b, _ in fits for node in (a, b)}
    poses = _read_frozen_poses(Path(path).resolve(strict=True), fingerprint)

    def score(edge):
        left, right, measured = edge
        result = {'left': left, 'right': right, 'within_limits': False}
        if left not in poses or right not in poses:
            return {**result, 'reason': 'missing_optimized_pose'}
        predicted = np.linalg.solve(poses[left], poses[right])
        residual = np.linalg.solve(measured, predicted)
        translation = float(np.linalg.norm(residual[:3, 3]))
        rotation = float(np.degrees(np.arccos(np.clip((np.trace(residual[:3, :3]) - 1) / 2, -1, 1))))
        return {**result, 'translation_m': translation, 'rotation_deg': rotation,
                'within_limits': translation <= distance and rotation <= angle}

    reviewed = []
    for label, (fits, heldouts) in by_region.items():
        fit = [score(edge) for edge in fits]
        fit_positions = [poses[node][:3, 3] for a, b, _ in fits for node in (a, b) if node in poses]
        heldout = []
        for edge in heldouts:
            left, right, _ = edge
            review = score(edge)
            distances = [float(np.min(np.linalg.norm(np.asarray(fit_positions) - poses[n][:3, 3], axis=1)))
                         for n in (left, right) if n in poses and fit_positions]
            independent = (left not in fit_nodes and right not in fit_nodes
                           and len(distances) == 2 and min(distances) >= separation)
            heldout.append({**review, 'independent': independent, 'distances_to_fit_m': distances})
        reviewed.append({'id': label, 'fit': fit, 'heldout': heldout,
                         'passed': bool(fit and heldout) and all(r['within_limits'] for r in fit + heldout)
                         and all(r['independent'] for r in heldout)})
    return {'database_sha256': fingerprint, 'regions': reviewed,
            'all_passed': all(region['passed'] for region in reviewed)}
