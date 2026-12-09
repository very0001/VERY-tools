import hashlib
import json
import os
from pathlib import Path
import tempfile
from contextlib import contextmanager

import numpy as np


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as file:
        for block in iter(lambda: file.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def json_read(path):
    with Path(path).open(encoding='utf-8') as file:
        return json.load(file)


def points(values, name='points', minimum=1):
    try:
        result = np.asarray(values, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{name} must contain finite XYZ triples') from exc
    if result.ndim != 2 or result.shape[1] != 3 or len(result) < minimum or not np.isfinite(result).all():
        raise ValueError(f'{name} must contain at least {minimum} finite XYZ triples')
    return result


def box(values):
    bounds = points(values, 'bounds', 2)
    if bounds.shape != (2, 3) or not (bounds[0] < bounds[1]).all():
        raise ValueError('bounds must be [minimum XYZ, maximum XYZ] with positive extent')
    return bounds


def inside(xyz, bounds):
    return ((xyz >= bounds[0]) & (xyz <= bounds[1])).all(axis=1)


@contextmanager
def new_file(path):
    target = Path(path)
    if target.exists() or target.is_symlink():
        raise FileExistsError(f'Choose a new output path: {target}')
    with tempfile.NamedTemporaryFile(prefix='.rtabmap-fix-', dir=target.parent, delete=False) as file:
        staging = Path(file.name)
    try:
        yield staging
        # Link instead of replace so a concurrent writer cannot be overwritten.
        os.link(staging, target)
    finally:
        staging.unlink(missing_ok=True)


def write_json(path, data):
    with new_file(path) as staging:
        staging.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')


def stats(numbers):
    values = np.asarray(numbers)
    if not len(values):
        return {'count': 0}
    return {'count': len(values), 'median_m': float(np.median(values)),
            'p90_m': float(np.quantile(values, .90)), 'max_m': float(values.max())}
