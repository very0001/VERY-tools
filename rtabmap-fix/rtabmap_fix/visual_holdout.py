"""Create a diagnostic RGB-D gallery with one recording visually withheld."""

from contextlib import closing
from itertools import zip_longest
from pathlib import Path
import shutil
import sqlite3

from .common import new_file, sha256
from .rtab import _columns, _has_sqlite_sidecar, _optimized_pose_cache, _snapshot_signature


_REQUIRED = {
    'Node': {'id', 'map_id'}, 'Link': {'from_id', 'to_id', 'type'},
    'Data': {'id', 'image', 'depth', 'calibration'},
    'Feature': {'node_id', 'word_id'}, 'Word': {'id'},
    'Admin': {'opt_ids', 'opt_poses'},
}


def _coverage(connection):
    return dict(connection.execute('''
        SELECT Node.map_id, count(*) FROM Node JOIN Data USING(id)
        WHERE Node.id>0 AND length(image)>0 AND length(depth)>0
          AND length(calibration)>0 GROUP BY Node.map_id ORDER BY Node.map_id
    '''))


def _missing_retained_words(connection):
    return connection.execute('''
        SELECT count(*) FROM Feature
        WHERE word_id>0 AND node_id NOT IN (SELECT id FROM masked_nodes)
          AND word_id NOT IN (SELECT id FROM Word)
    ''').fetchone()[0]


def _same_query(source, target, sql):
    return all(left == right for left, right in
               zip_longest(source.execute(sql), target.execute(sql)))


def _mask_copy(source, target, map_ids):
    for table, fields in _REQUIRED.items():
        if not fields <= _columns(source, table):
            raise ValueError(f'Native RGB-D holdout requires the {table} fields {sorted(fields)}')
    cache, _ = _optimized_pose_cache(source, _columns(source, 'Admin'))
    if cache['status'] != 'present':
        raise ValueError('Native RGB-D holdout needs a stored optimized pose cache')
    coverage = _coverage(source)
    for map_id in map_ids:
        if not coverage.pop(map_id, 0):
            raise ValueError(f'Map ID {map_id} has no calibrated RGB-D observations')
    if not coverage:
        raise ValueError('The diagnostic gallery needs another recording with calibrated RGB-D')
    target.execute('PRAGMA journal_mode=DELETE')
    target.execute('PRAGMA temp_store=MEMORY')
    visual_fields = ['image', 'depth']
    if 'depth_confidence' in _columns(source, 'Data'):
        visual_fields.append('depth_confidence')
    assignments = ','.join(f'{field}=NULL' for field in visual_fields)
    descriptors_present = 'node_id' in _columns(source, 'GlobalDescriptor')
    if _columns(source, 'GlobalDescriptor') and not descriptors_present:
        raise ValueError('Native GlobalDescriptor table lacks node_id')
    has_dictionary_index = 'dictionary_index' in _columns(source, 'Admin')

    with target:
        target.execute('CREATE TEMP TABLE masked_nodes(id INTEGER PRIMARY KEY)')
        placeholders = ','.join('?' for _ in map_ids)
        target.execute(f'INSERT INTO masked_nodes SELECT id FROM Node WHERE id>0 AND map_id IN ({placeholders})', map_ids)
        masked = target.execute('SELECT count(*) FROM masked_nodes').fetchone()[0]
        unresolved_before = _missing_retained_words(target)
        data_rows = target.execute(f'UPDATE Data SET {assignments} WHERE id IN (SELECT id FROM masked_nodes)').rowcount
        features = target.execute('DELETE FROM Feature WHERE node_id IN (SELECT id FROM masked_nodes)').rowcount
        descriptors = (target.execute('DELETE FROM GlobalDescriptor WHERE node_id IN (SELECT id FROM masked_nodes)').rowcount
                       if descriptors_present else 0)
        words = _prune_words(target)
        if has_dictionary_index:
            target.execute('UPDATE Admin SET dictionary_index=NULL')
        residual = ' OR '.join(f'{field} IS NOT NULL' for field in visual_fields)
        if (target.execute(f'SELECT 1 FROM Data WHERE id IN (SELECT id FROM masked_nodes) AND ({residual}) LIMIT 1').fetchone()
                or target.execute('SELECT 1 FROM Feature WHERE node_id IN (SELECT id FROM masked_nodes) LIMIT 1').fetchone()
                or (descriptors_present and target.execute('SELECT 1 FROM GlobalDescriptor WHERE node_id IN '
                                                          '(SELECT id FROM masked_nodes) LIMIT 1').fetchone())
                or (has_dictionary_index and target.execute('SELECT 1 FROM Admin WHERE dictionary_index IS NOT NULL').fetchone())
                or _missing_retained_words(target) != unresolved_before or _coverage(target) != coverage):
            raise RuntimeError('The visual holdout does not preserve the intended recording coverage')
    if target.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
        raise ValueError('The diagnostic database failed SQLite quick_check')
    for query in ('SELECT * FROM Node ORDER BY rowid', 'SELECT * FROM Link ORDER BY rowid',
                  'SELECT opt_ids,opt_poses FROM Admin ORDER BY rowid'):
        if not _same_query(source, target, query):
            raise RuntimeError('The diagnostic copy changed the native graph or optimized poses')
    return {'source_map_ids': list(map_ids), 'masked_source_nodes': masked, 'data_rows_masked': data_rows,
            'feature_rows_removed': features, 'global_descriptors_removed': descriptors,
            'unreferenced_words_removed': words, 'dictionary_index_cleared': has_dictionary_index,
            'retained_calibrated_rgbd_by_map': {str(k): v for k, v in coverage.items()},
            'native_nodes_links_and_cached_poses_unchanged': True}


def _prune_words(connection):
    connection.execute('CREATE TEMP TABLE retained_word_ids(id INTEGER PRIMARY KEY)')
    connection.execute('INSERT INTO retained_word_ids SELECT DISTINCT word_id FROM Feature WHERE word_id IS NOT NULL')
    return connection.execute('DELETE FROM Word WHERE id NOT IN (SELECT id FROM retained_word_ids)').rowcount


def mask_visual_recording(input_path, expected_sha256, map_id, output_path):
    """Clear one or more native map IDs' visual catalog in a new SQLite copy."""
    source_path = Path(input_path).resolve(strict=True)
    output = Path(output_path)
    map_ids = tuple(map_id) if isinstance(map_id, (tuple, list)) else (map_id,)
    if (not 1 <= len(map_ids) <= 100 or any(type(value) is not int or value < 0 for value in map_ids)
            or len(set(map_ids)) != len(map_ids)):
        raise ValueError('Choose 1 to 100 distinct nonnegative native map IDs')
    if output.suffix.lower() != '.db':
        raise ValueError('Use a new .db filename for the diagnostic gallery')
    before = _snapshot_signature(source_path)
    if _has_sqlite_sidecar(source_path):
        raise ValueError('Use a finalized database snapshot without SQLite sidecar files')
    if sha256(source_path) != expected_sha256:
        raise ValueError('Input database SHA-256 does not match the declared source')
    with new_file(output) as staging:
        shutil.copyfile(source_path, staging)
        if sha256(staging) != expected_sha256:
            raise ValueError('Source changed before the diagnostic snapshot was created')
        with closing(sqlite3.connect(source_path.as_uri() + '?mode=ro&immutable=1', uri=True)) as source:
            with closing(sqlite3.connect(staging)) as target:
                report = _mask_copy(source, target, map_ids)
        if before != _snapshot_signature(source_path) or _has_sqlite_sidecar(source_path):
            raise ValueError('Source database changed during the visual holdout')
        if _has_sqlite_sidecar(staging):
            raise RuntimeError('The diagnostic database has an unclosed SQLite journal')
        result_sha = sha256(staging)
    return {**report, 'input_database_sha256': expected_sha256, 'database_sha256': result_sha,
            'output': str(output), 'scope': 'diagnostic RGB-D appearance holdout'}
