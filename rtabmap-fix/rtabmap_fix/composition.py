"""Verify that a native merge retained the observations and connections it needs."""

from collections import Counter
from contextlib import closing, contextmanager
import math
import sqlite3

from .common import sha256
from .rtab import _columns, _has_sqlite_sidecar, _read_frozen_poses, _snapshot_signature


@contextmanager
def _snapshot(path, expected_sha256):
    start = _snapshot_signature(path)
    if _has_sqlite_sidecar(path):
        raise ValueError('Use finalized database snapshots without SQLite sidecar files')
    if sha256(path) != expected_sha256:
        raise ValueError(f'Database fingerprint mismatch: {path.name}')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as con:
        for table, fields in {
            'Node': {'id', 'stamp'}, 'Data': {'id', 'image', 'depth', 'calibration'},
            'Link': {'from_id', 'to_id', 'type'},
        }.items():
            if not fields <= _columns(con, table):
                raise ValueError(f'{path.name} lacks required native RGB-D fields in {table}')
        yield con
    if start != _snapshot_signature(path) or _has_sqlite_sidecar(path):
        raise ValueError('A database changed during the composition audit')


def _links(con):
    return {(min(left, right), max(left, right), code)
            for left, right, code in con.execute(
                'SELECT from_id,to_id,type FROM Link WHERE from_id>0 AND to_id>0 AND from_id!=to_id')}


def _parallel_native_links(con):
    # A native Signature accepts only one Link per target node. Self references
    # and landmarks use different rules and are not part of this check.
    rows = con.execute('''
        SELECT from_id, to_id, group_concat(type) FROM Link
        WHERE from_id>0 AND to_id>0 AND from_id!=to_id AND type!=8
        GROUP BY from_id,to_id HAVING count(*)>1 ORDER BY from_id,to_id
    ''')
    return [{'from_id': left, 'to_id': right, 'types': sorted(map(int, types.split(',')))}
            for left, right, types in rows]


def _node_ids(con):
    return {node for node, in con.execute('SELECT id FROM Node WHERE id>0')}


def _observation(con, node):
    return con.execute('SELECT image,depth,calibration FROM Data WHERE id=?', (node,)).fetchone()


def _usable_rgbd(row):
    return row is not None and all(isinstance(blob, bytes) and blob for blob in row)


def _count(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError('Minimum count must be a positive integer no larger than the declared group')
    return value


def _id(value):
    if type(value) is not int or value < 1:
        raise ValueError('Use positive native node IDs')
    return value


def _window(source, window, retained):
    label = window['id']
    nodes = [_id(node) for node in window['source_ids']]
    if len(nodes) < 2 or len(set(nodes)) != len(nodes):
        raise ValueError(f'{label}: use at least two distinct time-ordered source IDs')
    stamps = []
    for node in nodes:
        row = source.execute('SELECT stamp FROM Node WHERE id=?', (node,)).fetchone()
        if row is None or row[0] is None or not math.isfinite(row[0]):
            raise ValueError(f'{label}: source node {node} lacks a finite timestamp')
        stamps.append(row[0])
    if any(a >= b for a, b in zip(stamps, stamps[1:])):
        raise ValueError(f'{label}: window stamps must increase')
    limit = window['max_gap_s']
    if not isinstance(limit, (int, float)) or isinstance(limit, bool) or not math.isfinite(limit) or limit <= 0:
        raise ValueError(f'{label}: max_gap_s must be positive and finite')
    required = _count(window['min_retained'], len(nodes))
    qualifying = [stamp for node, stamp in zip(nodes, stamps) if node in retained]
    times = [stamps[0], *qualifying, stamps[-1]]
    gap = max(b - a for a, b in zip(times, times[1:]))
    return {'id': label, 'source_nodes': len(nodes), 'retained_rgbd_cached': len(qualifying),
            'longest_gap_s': gap, 'max_gap_s': limit,
            'missing_source_ids': [node for node in nodes if node not in retained],
            'passed': len(qualifying) >= required and gap <= limit}


def _section(output, output_nodes, poses, output_links, source, section, claimed):
    table = section['source_to_native']
    mapping = {int(key): _id(value) for key, value in table.items()}
    if not mapping or len(mapping) != len(table) or any(str(int(key)) != key for key in table):
        raise ValueError('source_to_native requires a nonempty mapping with canonical node ID keys')
    targets = set(mapping.values())
    if (len(targets) != len(mapping) or targets & claimed or not targets <= output_nodes
            or not set(mapping) <= _node_ids(source)):
        raise ValueError(f"{section['id']}: mapping has unknown or duplicate nodes")
    claimed.update(targets)
    retained, mismatch = set(), []
    for node, target in mapping.items():
        source_row = _observation(source, node)
        if source_row != _observation(output, target):
            mismatch.append(node)
        elif target in poses and _usable_rgbd(source_row):
            retained.add(node)
    lost_neighbors = []
    for left, right, code in sorted(_links(source)):
        if code in (0, 6) and left in retained and right in retained:
            endpoints = sorted((mapping[left], mapping[right]))
            if not any((*endpoints, native_code) in output_links for native_code in (0, 6)):
                lost_neighbors.append([left, right, code])
    windows = [_window(source, window, retained) for window in section.get('windows', [])]
    passed = bool(retained) and not mismatch and not lost_neighbors and all(w['passed'] for w in windows)
    return mapping, {'id': section['id'], 'sha256': section['sha256'], 'mapped_nodes': len(mapping),
                     'retained_rgbd_cached': len(retained), 'observation_mismatches': mismatch,
                     'missing_native_neighbors': lost_neighbors, 'windows': windows, 'passed': passed}


def _seam(spec, mappings, poses, output_links):
    left, right = (mappings[spec[key]] for key in ('from_section', 'to_section'))
    if left is right:
        raise ValueError('A seam needs two distinct sections')
    pairs = [(_id(a), _id(b)) for a, b in spec['fitted_pairs']]
    if len(set(pairs)) != len(pairs):
        raise ValueError('Duplicate fitted pair')
    minimum = _count(spec['min_links'], len(pairs))
    types = set(spec['link_types'])
    if not types or any(type(code) is not int or code <= 0 or code == 6 for code in types):
        raise ValueError('Provide types for measured non-neighbor native links')
    matched = []
    for a, b in pairs:
        endpoints = sorted((left.get(a, 0), right.get(b, 0)))
        if all(node in poses for node in endpoints) and any((*endpoints, code) in output_links for code in types):
            matched.append([a, b])
    return {'id': spec['id'], 'from_section': spec['from_section'], 'to_section': spec['to_section'],
            'required_links': minimum, 'matched_fitted_pairs': matched, 'passed': len(matched) >= minimum}


def _components(nodes, edges):
    parent = {node: node for node in nodes}

    def find(node):
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for left, right in edges:
        if left in parent and right in parent:
            parent[find(left)] = find(right)
    return sorted(Counter(find(node) for node in parent).values(), reverse=True)


def audit_composition(database, spec, resolve_source):
    """Audit a hash-bound result and source mappings without modifying any native DB."""
    if spec.get('schema') != 1 or len(spec['sections']) < 2:
        raise ValueError('Use schema 1 with at least two source sections')
    cache = _read_frozen_poses(database, spec['database_sha256'])
    with _snapshot(database, spec['database_sha256']) as output:
        output_nodes, output_links = _node_ids(output), _links(output)
        parallel_links = _parallel_native_links(output)
        claims, mappings, sections = set(), {}, []
        for row in spec['sections']:
            name = row['id']
            if not isinstance(name, str) or not name.strip() or name in mappings:
                raise ValueError('Each section requires a unique nonempty name')
            source_path = resolve_source(row['database'])
            if source_path.samefile(database) or row['sha256'] == spec['database_sha256']:
                raise ValueError('A source section cannot be the composed result')
            with _snapshot(source_path, row['sha256']) as source:
                mappings[name], report = _section(output, output_nodes, cache, output_links, source, row, claims)
            sections.append(report)
        seams = [_seam(row, mappings, cache, output_links) for row in spec['seams']]
    unmapped = sorted(output_nodes - claims)
    cached_components = _components(cache, ((a, b) for a, b, _ in output_links))
    seam_components = _components(mappings, ((s['from_section'], s['to_section']) for s in seams if s['passed']))
    return {
        'database_sha256': spec['database_sha256'], 'sections': sections, 'seams': seams,
        'unmapped_native_ids': unmapped, 'cached_component_sizes': cached_components,
        'parallel_native_links': parallel_links,
        'seam_component_sizes': seam_components,
        'passed': (not unmapped and not parallel_links and len(cached_components) == len(seam_components) == 1
                   and all(item['passed'] for item in sections + seams)),
        'scope': 'native observation lineage, specified capture windows, and graph structure',
    }
