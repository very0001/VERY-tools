from collections import Counter
import hashlib
import math
from pathlib import Path
import re

import numpy as np

from .cloud import read_ply, xyz
from .common import box, inside, new_file

DEPTH = 16
HALF = 1 << (DEPTH - 1)
STATES = ('unknown','free','occupied')
MAGIC = b'# Octomap OcTree binary file'


def check_key(key):
    if len(key) != 3 or any(type(k) is not int or not -HALF <= k < HALF for k in key):
        raise ValueError('Use three signed integer finest-resolution keys in [-32768, 32767]')
    return tuple(key)


def children(node):
    return node if isinstance(node,tuple) else (node,)*8


def collapse(nodes):
    return nodes[0] if isinstance(nodes[0],int) and all(n==nodes[0] for n in nodes) else tuple(nodes)


def child_index(key, bit):
    return ((key[0] >> bit)&1) | (((key[1] >> bit)&1)<<1) | (((key[2] >> bit)&1)<<2)


def changed_child(node,key,bit,value):
    if bit < 0:
        return value
    nodes = list(children(node))
    i = child_index(key,bit)
    nodes[i] = changed_child(nodes[i],key,bit-1,value)
    return collapse(nodes)


class Octree:
    def __init__(self,resolution,root=0):
        if not math.isfinite(resolution) or resolution <= 0:
            raise ValueError('OctoMap resolution must be positive')
        self.resolution = resolution
        self.root = root

    @classmethod
    def from_bytes(cls,data):
        marker = re.search(rb'^data\r?\n',data[:8192],re.MULTILINE)
        if not marker or not data.startswith(MAGIC):
            raise ValueError('Expected a binary OctoMap OcTree .bt file')
        header = dict(line.split(maxsplit=1) for line in data[:marker.start()].splitlines()
                      if line and not line.startswith(b'#') and len(line.split(maxsplit=1))==2)
        # Binary ColorOcTree uses the same occupancy encoding. Color fields are stored in full .ot trees.
        if header.get(b'id') not in (b'OcTree', b'ColorOcTree') or b'res' not in header or b'size' not in header:
            raise ValueError('Unsupported .bt header. Export an OcTree or ColorOcTree in binary format')
        resolution = float(header[b'res'])
        total = int(header[b'size'])
        pos = marker.end()
        count = 0
        def decode(depth):
            nonlocal pos,count
            if depth>=DEPTH or pos+2>len(data):
                raise ValueError('Truncated or invalid .bt tree')
            word = data[pos] | (data[pos+1]<<8)
            pos += 2
            count += 1
            nodes = []
            for i in range(8):
                code = (word>>(2*i))&3
                if code == 3:
                    nodes.append(decode(depth+1))
                else:
                    count += int(code!=0)
                    nodes.append(code)
            return collapse(nodes)
        tree = cls(resolution,decode(0) if total!=0 else 0)
        if count!=total or pos!=len(data):
            raise ValueError('OctoMap node count or payload size disagrees with header')
        return tree

    def to_bytes(self):
        out = bytearray()
        def encode(nodes):
            out.extend(sum((3 if isinstance(n,tuple) else n)<<(2*i)
                           for i,n in enumerate(nodes)).to_bytes(2,'little'))
            return 1 + sum(encode(n) if isinstance(n,tuple) else int(n!=0) for n in nodes)
        count = encode(children(self.root)) if self.root else 0
        return MAGIC + f'\nid OcTree\nsize {count}\nres {self.resolution:.17g}\ndata\n'.encode() + out

    def get(self,key):
        index = tuple(k+HALF for k in check_key(key))
        node = self.root
        for bit in range(DEPTH-1,-1,-1):
            if isinstance(node,int):
                break
            node = node[child_index(index,bit)]
        return STATES[node]

    def apply(self, changes):
        for key,value in changes.items():
            index = tuple(k+HALF for k in check_key(key))
            self.root = changed_child(self.root,index,DEPTH-1,STATES.index(value))

    def totals(self):
        result = Counter()
        def collect(node,size):
            if isinstance(node,int):
                result[STATES[node]] += size**3
            else:
                for c in node:
                    collect(c,size//2)
        collect(self.root,HALF*2)
        return {state:result[state] for state in STATES if state!='unknown'}

    def difference(self,other,limit=100000):
        if self.resolution!=other.resolution:
            raise ValueError('Voxel comparison requires the same resolution')
        changes = {}
        def walk(a,b,base,size):
            if a==b:
                return
            if isinstance(a,int) and isinstance(b,int):
                if len(changes)+size**3>limit:
                    raise ValueError('Difference exceeds the explicit finest-resolution key limit')
                x,y,z = base
                for i in range(x,x+size):
                    for j in range(y,y+size):
                        for k in range(z,z+size):
                            changes[i,j,k]=(STATES[a],STATES[b])
                return
            half = size//2
            for i,(al,bl) in enumerate(zip(children(a),children(b))):
                walk(al,bl,tuple(start+half*((i>>axis)&1) for axis,start in enumerate(base)),half)
        walk(self.root,other.root,(-HALF,)*3,HALF*2)
        return changes


def inspect_bt(path, keys=()):
    content = Path(path).read_bytes()
    tree = Octree.from_bytes(content)
    return {'sha256':hashlib.sha256(content).hexdigest(),'resolution_m':tree.resolution,
            'finest_key_counts':tree.totals(), 'cells':[
                {'key':key,'state':tree.get(key),
                 'center_m':[(v+.5)*tree.resolution for v in key]} for key in keys]}


def patch_bt(source,out,spec,limit=100000):
    content = Path(source).read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if digest!=spec.get('source_sha256'):
        raise ValueError('Patch source hash does not match this OctoMap')
    tree = Octree.from_bytes(content)
    if spec['resolution_m']!=tree.resolution or not spec.get('frame'):
        raise ValueError('Record the map frame and matching resolution in the patch')
    cells = spec['edits']
    if not 1<=len(cells)<=limit:
        raise ValueError(f'Provide between 1 and {limit} explicit voxel edits')
    expected = {}
    for edit in cells:
        key = check_key(edit['key'])
        before,after = edit['before'],edit['after']
        if before not in STATES or after not in STATES or before==after or key in expected:
            raise ValueError('Each key needs one edit between two distinct OctoMap states')
        if tree.get(key)!=before:
            raise ValueError(f'Before state disagrees at {key}')
        if not isinstance(edit.get('evidence'),str) or not edit['evidence'].strip():
            raise ValueError(f'Record an evidence reference for {key}')
        expected[key]=(before,after)
    candidate = Octree(tree.resolution,tree.root)
    candidate.apply({key:edit[1] for key,edit in expected.items()})
    data = candidate.to_bytes()
    if tree.difference(Octree.from_bytes(data),limit)!=expected:
        raise RuntimeError('Binary readback does not match the exact requested edits')
    if out is not None:
        with new_file(out) as staging:
            staging.write_bytes(data)
    return {'frame':spec['frame'],'resolution_m':tree.resolution,'source_sha256':digest,
            'candidate_sha256':hashlib.sha256(data).hexdigest(), 'changed_keys':len(expected),
            'before':tree.totals(), 'after':candidate.totals(), 'readback_matches':True}


def voxelize_cloud(source,out,resolution,region=None):
    tree = Octree(resolution)
    p = xyz(read_ply(source))
    if region is not None:
        p = p[inside(p,box(region))]
    if not len(p):
        raise ValueError('No cloud points in the voxelization region')
    keys = np.floor(p/resolution)
    if np.any(keys < -HALF) or np.any(keys >= HALF):
        raise ValueError('Cloud exceeds the OctoMap coordinate range at this resolution')
    keys = np.unique(keys.astype(np.int32),axis=0).tolist()
    tree.apply({tuple(key):'occupied' for key in keys})
    data = tree.to_bytes()
    if tree.difference(Octree.from_bytes(data),limit=1):
        raise RuntimeError('Voxelized map failed binary readback')
    with new_file(out) as staging:
        staging.write_bytes(data)
    return {'resolution_m':resolution,'occupied_keys':len(keys),'known_free_keys':0,
            'sha256':hashlib.sha256(data).hexdigest()}
