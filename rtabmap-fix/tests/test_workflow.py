import hashlib
import json
import sqlite3

import numpy as np
import pytest

from rtabmap_fix.cloud import fit_landmarks, merge_cloud, read_ply, write_ply
from rtabmap_fix.octree import Octree
from rtabmap_fix.routes import audit_routes
from rtabmap_fix.rtab import inspect_graph


def test_cloud_seam_and_attributes(tmp_path):
    rows = np.array([(0,0,0,52),(1,0,0,100),(2,0,0,123)],
                    dtype=[('x','f4'),('y','f4'),('z','f4'),('red','u1')])
    a, b, out = [tmp_path / n for n in ('a.ply','b.ply','out.ply')]
    write_ply(a, rows)
    write_ply(b, rows)
    t = np.eye(4)
    t[0,3] = 1
    info = merge_cloud(a,b,out,t.tolist(),[[0,-1,-1],[5,1,1]],.08)
    result = read_ply(out)
    assert info['added_points'] == 1
    np.testing.assert_array_equal(result[:3], rows)
    assert tuple(result[3]) == (3,0,0,123)
    with pytest.raises(FileExistsError):
        merge_cloud(a,b,out,t.tolist(),[[0,-1,-1],[5,1,1]],.08)


def test_fit_and_holdout():
    q=[[0,0,0],[2,0,0],[0,2,0]]
    target=(np.asarray(q)+[1,2,3]).tolist()
    report=fit_landmarks(q,target,[[3,4,5]],[[4,6,8]])
    assert report['holdout']['max_m']<1e-9
    with pytest.raises(ValueError,match='non-collinear'):
        fit_landmarks([[0,0,0],[1,0,0],[2,0,0]],q)


def test_octree_states_and_unaligned_coarse_leaf():
    tree=Octree(.1)
    changes={}
    for i in range(2):
        for j in range(2):
            for k in range(2):
                changes[i,j,k]='occupied'
    changes[-1,0,0]='free'
    tree.apply(changes)
    base=Octree.from_bytes(tree.to_bytes())
    tree.apply({(0,0,0):'unknown',(1,0,0):'free'})
    got=Octree.from_bytes(tree.to_bytes())
    assert base.difference(got)=={(0,0,0):('occupied','unknown'),(1,0,0):('occupied','free')}
    assert got.get((-1,0,0))=='free'
    assert got.get((0,0,1))=='occupied'


def test_routes_detect_detour_and_bind_exact_artifacts(tmp_path):
    m,c=tmp_path/'x.bt',tmp_path/'config.yaml'
    m.write_bytes(b'map'); c.write_bytes(b'radius: 0.2')
    case=dict(id='east',start=[0,0,0],goal=[0,0,3],endpoint_tolerance_m=.1,
              ordered_gates=[[[.8,-.2,.8],[1.2,.2,1.2]]])
    data={'frame':'map','map_sha256':hashlib.sha256(m.read_bytes()).hexdigest(),
          'config_sha256':hashlib.sha256(c.read_bytes()).hexdigest(),
          'planner':'synthetic','routes':{'east':[[0,0,0],[-2,0,1],[0,0,3]]}}
    assert not audit_routes(m,c,{'frame':'map','cases':[case]},data)['all_passed']
    data['routes']['east']=[[0,0,0],[2,0,2],[0,0,3]]
    assert audit_routes(m,c,{'frame':'map','cases':[case]},data)['all_passed']
    c.write_bytes(b'radius: 0.4')
    with pytest.raises(ValueError,match='hash'):
        audit_routes(m,c,{'frame':'map','cases':[case]},data)


def test_rtab_graph_read_only_and_sessions(tmp_path):
    db=tmp_path/'graph.db'
    with sqlite3.connect(db) as con:
        con.executescript('CREATE TABLE Node(id INTEGER PRIMARY KEY,map_id INTEGER);'
                          'CREATE TABLE Link(from_id INTEGER,to_id INTEGER,type INTEGER);'
                          'INSERT INTO Node VALUES (1,0),(2,1),(3,1);'
                          'INSERT INTO Link VALUES (1,2,1),(2,2,8),(2,99,0);')
    before=db.read_bytes()
    got=inspect_graph(db,(1,2))
    assert got['sessions']=={'0':1,'1':2}
    assert got['pair']['links']==[{'from':1,'to':2,'type':1}]
    assert got['links_to_missing_nodes']==1
    assert got['observations']['nodes_with_rgbd_calibration'] is None
    assert got['optimized_pose_cache']['status'] == 'unavailable'
    assert db.read_bytes()==before


def test_rtab_graph_native_observations_and_pose_cache(tmp_path):
    db = tmp_path / 'native.db'
    with sqlite3.connect(db) as con:
        con.executescript("""
            CREATE TABLE Node(id INTEGER PRIMARY KEY, map_id INTEGER);
            CREATE TABLE Link(from_id INTEGER, to_id INTEGER, type INTEGER);
            CREATE TABLE Data(id INTEGER PRIMARY KEY, image BLOB, depth BLOB,
                              calibration BLOB, scan BLOB);
            CREATE TABLE Feature(node_id INTEGER);
            CREATE TABLE Admin(version TEXT, opt_ids BLOB, opt_poses BLOB);
            INSERT INTO Node VALUES (1,0),(2,0),(3,1),(-1,0);
            INSERT INTO Link VALUES (1,2,0),(2,-1,8);
            INSERT INTO Data VALUES (1,x'11',x'22',x'33',NULL),
                                   (2,x'11',x'',x'33',x'44'),
                                   (-1,x'11',x'22',x'33',x'44'),
                                   (99,x'11',x'22',x'33',x'44');
            INSERT INTO Feature VALUES (1),(1),(2),(-1),(99);
            INSERT INTO Admin VALUES ('0.22.0',x'61',x'62');
        """)
    original = db.read_bytes()
    result = inspect_graph(db)
    assert result['observations'] == {
        'positive_nodes': 3,
        'nodes_with_data': 2,
        'nodes_with_image': 2,
        'nodes_with_depth': 1,
        'nodes_with_calibration': 2,
        'nodes_with_rgbd_calibration': 1,
        'nodes_with_scan': 1,
        'nodes_with_features': 2,
    }
    assert result['optimized_pose_cache'] == {
        'status': 'present',
        'id_payload_sha256': hashlib.sha256(b'a').hexdigest(),
        'pose_payload_sha256': hashlib.sha256(b'b').hexdigest(),
    }
    assert result['database_sha256'] == hashlib.sha256(original).hexdigest()
    assert db.read_bytes() == original
