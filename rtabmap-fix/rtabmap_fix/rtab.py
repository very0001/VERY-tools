from collections import Counter
from contextlib import closing
from hashlib import sha256 as payload_sha256
from pathlib import Path
import sqlite3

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
        return report
    rows = con.execute('SELECT opt_ids,opt_poses FROM Admin LIMIT 2').fetchall()
    if len(rows) > 1:
        report['status'] = 'ambiguous'
        return report
    ids, poses = rows[0] if rows else (None, None)
    for field, value in (('id_payload_sha256', ids), ('pose_payload_sha256', poses)):
        if isinstance(value, bytes) and value:
            report[field] = payload_sha256(value).hexdigest()
    populated = sum(report[field] is not None for field in ('id_payload_sha256', 'pose_payload_sha256'))
    report['status'] = ('missing', 'partial', 'present')[populated]
    return report


def _snapshot_signature(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def inspect_graph(path,pair=None):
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
        report['optimized_pose_cache'] = _optimized_pose_cache(con, admin_columns)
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
