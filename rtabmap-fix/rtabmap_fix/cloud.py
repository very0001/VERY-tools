from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree

from .common import box, inside, new_file, points, sha256, stats

PLY_TYPES = {
    'char': 'i1', 'uchar': 'u1', 'short': 'i2', 'ushort': 'u2',
    'int': 'i4', 'uint': 'u4', 'float': 'f4', 'double': 'f8',
}
PLY_NAMES = {value: key for key, value in PLY_TYPES.items()}
COORDINATES = ('x', 'y', 'z')
NORMALS = ('nx', 'ny', 'nz')


def read_ply(path):
    with Path(path).open('rb') as file:
        if file.readline().strip() != b'ply':
            raise ValueError('Expected a PLY point cloud')
        props, fmt, n = [], None, None
        for _ in range(512):
            words = file.readline(4096).decode('ascii').split()
            if not words:
                raise ValueError('Invalid PLY header')
            if words[0] == 'end_header':
                break
            if words[0] == 'format' and len(words) == 3 and words[2] == '1.0':
                fmt = words[1]
            if words[0] == 'element':
                if len(words) != 3 or words[1] != 'vertex' or n is not None:
                    raise ValueError('Export a vertex-only PLY before editing')
                n = int(words[2])
            if words[0] == 'property':
                if n is None or len(words) != 3 or words[1] not in PLY_TYPES:
                    raise ValueError('PLY vertex properties must use scalar PLY types')
                props.append((words[2], PLY_TYPES[words[1]]))
        else:
            raise ValueError('PLY header exceeds supported length')
        dtype = np.dtype(props)
        if n is None or n < 1 or not all(k in dtype.names for k in COORDINATES):
            raise ValueError('PLY needs at least one vertex with x, y and z')
        if fmt == 'ascii':
            return _read_ascii(file, dtype, n)
        if fmt not in ('binary_little_endian', 'binary_big_endian'):
            raise ValueError('Expected ASCII or binary PLY v1.0')
        dtype = dtype.newbyteorder('<' if fmt == 'binary_little_endian' else '>')
        if Path(path).stat().st_size - file.tell() != n * dtype.itemsize:
            raise ValueError('PLY vertex count does not match the binary file size')
        return np.fromfile(file, dtype=dtype, count=n)


def _read_ascii(file, dtype, n):
    result = np.loadtxt(file, dtype=dtype, ndmin=1)
    if len(result) != n:
        raise ValueError('PLY vertex count does not match the ASCII data')
    return result


def write_ply(path, rows):
    dtype = rows.dtype.newbyteorder('<')
    header = ['ply', 'format binary_little_endian 1.0', f'element vertex {len(rows)}']
    for key in dtype.names:
        field = dtype[key]
        token = field.kind + str(field.itemsize)
        if token not in PLY_NAMES or any(c.isspace() for c in key):
            raise ValueError('Unsupported PLY scalar property')
        header.append(f'property {PLY_NAMES[token]} {key}')
    header.append('end_header')
    with new_file(path) as staging, staging.open('wb') as file:
        file.write(('\n'.join(header) + '\n').encode('ascii'))
        rows.astype(dtype, copy=False).tofile(file)


def xyz(rows):
    return points(np.column_stack([rows[k] for k in COORDINATES]), 'PLY coordinates')


def rigid(matrix):
    t = np.asarray(matrix, dtype=np.float64)
    if t.shape != (4, 4) or not np.isfinite(t).all() or not np.allclose(t[3], [0,0,0,1], atol=1e-8):
        raise ValueError('Expected a finite homogeneous 4x4 source-to-base transform')
    r = t[:3,:3]
    if not np.allclose(r.T @ r, np.eye(3), atol=1e-6) or not np.isclose(np.linalg.det(r), 1, atol=1e-6):
        raise ValueError('Use a rigid transform with a proper rotation and unit scale')
    return t


def transformed(p, t):
    return p @ t[:3,:3].T + t[:3,3]


def fit_landmarks(source, target, holdout_source=None, holdout_target=None):
    a, b = points(source, 'source landmarks', 3), points(target, 'target landmarks', 3)
    if a.shape != b.shape:
        raise ValueError('Pair each source landmark with exactly one target landmark')
    aa, bb = a - a.mean(axis=0), b - b.mean(axis=0)
    if min(np.linalg.matrix_rank(aa), np.linalg.matrix_rank(bb)) < 2:
        raise ValueError('Use non-collinear landmarks in both frames')
    u, singular, vt = np.linalg.svd(aa.T @ bb)
    if singular[1] <= singular[0]*1e-8:
        raise ValueError('Landmark correspondence does not constrain a stable 3D rotation')
    v = vt.T
    r = v @ np.diag([1,1,np.linalg.det(v @ u.T)]) @ u.T
    t = np.eye(4)
    t[:3,:3] = r
    t[:3,3] = b.mean(axis=0) - r @ a.mean(axis=0)
    result = {'source_to_base': t.tolist(), 'fit': stats(np.linalg.norm(transformed(a,t)-b,axis=1))}
    if (holdout_source is None) != (holdout_target is None):
        raise ValueError('Provide both sets of held-out landmarks')
    if holdout_source is not None:
        h1, h2 = points(holdout_source), points(holdout_target)
        if h1.shape != h2.shape:
            raise ValueError('Held-out landmarks must be paired')
        result['holdout'] = stats(np.linalg.norm(transformed(h1,t)-h2,axis=1))
    return result


def desc(rows, p):
    return {'points': len(rows), 'properties': list(rows.dtype.names),
            'bounds_m': [p.min(axis=0).tolist(),p.max(axis=0).tolist()]}


def inspect_cloud(path):
    rows = read_ply(path)
    return {**desc(rows,xyz(rows)), 'sha256': sha256(path)}


def update_geometry(rows, mapped, t):
    result = rows.copy()
    for k, column in zip(COORDINATES,mapped.T):
        if rows.dtype[k].kind != 'f':
            raise ValueError('Export editable XYZ coordinates as floating-point properties')
        result[k] = column
        if not np.isfinite(result[k]).all():
            raise ValueError('Transformed coordinates exceed PLY property range')
    present = [k for k in NORMALS if k in rows.dtype.names]
    if present:
        if len(present) != 3 or any(rows.dtype[k].kind != 'f' for k in NORMALS):
            raise ValueError('Export all three normal components as floating-point properties')
        n = np.column_stack([rows[k] for k in NORMALS]) @ t[:3,:3].T
        for k, column in zip(NORMALS,n.T):
            result[k] = column
    return result


def move_cloud(source, output, bounds, matrix):
    rows = read_ply(source)
    p, t = xyz(rows), rigid(matrix)
    mask = inside(p,box(bounds))
    if not mask.any():
        raise ValueError('The selected region contains no points')
    rows[mask] = update_geometry(rows[mask],transformed(p[mask],t),t)
    write_ply(output,rows)
    return {'moved_points':int(mask.sum()), 'output_sha256':sha256(output), 'source_sha256':sha256(source)}


def merge_cloud(base, patch, output, matrix, bounds, min_distance, protected=(), reference_bounds=None):
    a,b = read_ply(base),read_ply(patch)
    if a.dtype.newbyteorder('=') != b.dtype.newbyteorder('='):
        raise ValueError('Base and patch need matching PLY vertex properties and types')
    if not np.isfinite(min_distance) or min_distance <= 0:
        raise ValueError('min_distance_m must be positive')
    t = rigid(matrix)
    x,y = xyz(a),transformed(xyz(b),t)
    roi = box(bounds)
    include = inside(y,roi)
    for region in protected:
        include &= ~inside(y,box(region))
    candidate = np.flatnonzero(include)
    distances = cKDTree(x).query(y[candidate])[0] if len(candidate) else np.array([])
    keep = candidate[distances >= min_distance]
    info = {'base_points':len(a),'candidate_points':len(candidate),'added_points':len(keep),
            'patch_to_base_distance':stats(distances)}
    if reference_bounds is not None:
        ref = box(reference_bounds)
        yref,xref = y[inside(y,ref)],x[inside(x,ref)]
        if not len(yref) or not len(xref):
            raise ValueError('The reference region must contain points from both clouds')
        info['overlap_patch_to_base'] = stats(cKDTree(xref).query(yref)[0])
        info['overlap_base_to_patch'] = stats(cKDTree(yref).query(xref)[0])
    if output is not None:
        if not len(keep):
            raise ValueError('No supplementary points survived the selection and distance filter')
        additions = update_geometry(b[keep],y[keep],t)
        write_ply(output,np.concatenate((a,additions)))
        info['output_sha256'] = sha256(output)
    return {**info, 'base_sha256':sha256(base), 'patch_sha256':sha256(patch)}


def remove_cloud_regions(source,output,regions,protected=()):
    if not regions:
        raise ValueError('Specify at least one ghost region observed in the source frame')
    rows = read_ply(source)
    p = xyz(rows)
    remove = np.zeros(len(p),dtype=bool)
    for region in regions:
        remove |= inside(p,box(region))
    for region in protected:
        remove &= ~inside(p,box(region))
    if output is not None:
        if not remove.any() or remove.all():
            raise ValueError('Select a proper nonempty subset of the source cloud')
        write_ply(output,rows[~remove])
    info = {'source_sha256':sha256(source),'removed_points':int(remove.sum()),'kept_points':int((~remove).sum())}
    if output is not None:
        info['output_sha256']=sha256(output)
    return info
