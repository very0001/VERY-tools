"""Generate small, synthetic tool and native offline planner examples."""
import argparse
from pathlib import Path
import textwrap

import numpy as np

from rtabmap_fix.cloud import write_ply
from rtabmap_fix.common import new_file,sha256,write_json
from rtabmap_fix.octree import Octree


def generate(out):
    out.mkdir(parents=True,exist_ok=True)
    for name,offset in [('base.ply',0),('extra.ply',1)]:
        vertices=np.array([(i*.1+offset,j*.1,0.,52,125,182)
                           for i in range(20) for j in range(9)],
                         dtype=[('x','f4'),('y','f4'),('z','f4'),
                                ('red','u1'),('green','u1'),('blue','u1')])
        write_ply(out/name,vertices)
    write_json(out/'cloud-input.json',{'base':'base.ply','patch':'extra.ply',
        'source_to_base':np.eye(4).tolist(),'add_region_m':[[1.7,-.2,-.1],[3.,1.,.1]],
        'overlap_region_m':[[1.,-.1,-.1],[1.9,1.,.1]],'min_distance_m':.055})
    tree=Octree(.1)
    tree.apply({(x,y,-1):'occupied' for x in range(31) for y in range(-8,9)})
    tree.apply({(15,7,1):'occupied',(14,7,1):'free'})
    with new_file(out/'flat.bt') as f:
        f.write_bytes(tree.to_bytes())
    write_json(out/'edit.json',{'frame':'map','resolution_m':.1,'source_sha256':sha256(out/'flat.bt'),
        'edits':[{'key':[15,7,1],'before':'occupied','after':'unknown',
                  'evidence':'Synthetic example of an unsupported return.'}]})
    with new_file(out/'jie_3d.yaml') as f:
        f.write_text(textwrap.dedent("""\
            /jie_path_node:
              ros__parameters:
                frame_id: map
                map_id: rtabmap_fix_demo
                robot_radius: 0.15
                human_height: 1.8
                human_step_clearance: 0.35
                human_max_step_height: 0.20
                human_max_support_gap: 0.0
                require_ground_support: true
                strict_direct_ground_support: true
                enable_preblocked_costmap: false
            """),encoding='utf-8')
    start,goal=[.35,.05,.05],[2.65,.05,.05]
    write_json(out/'routes.json',{'frame':'map','cases':[
        {'id':'direct','start':start,'goal':goal,'endpoint_tolerance_m':.2,
         'ordered_gates':[[[1.35,-.3,-.05],[1.65,.3,.15]]],'max_segment_m':.4,'max_step_dz_m':.21}]})
    direct=np.linspace(start,goal,24).tolist()
    detour=np.concatenate([np.linspace(start,[1.15,.7,.05],8,endpoint=False),
         np.linspace([1.15,.7,.05],[1.95,.7,.05],8,endpoint=False),
         np.linspace([1.95,.7,.05],goal,8)]).tolist()
    for label,path in [('direct',direct),('detour',detour)]:
        write_json(out/f'receipt-{label}.json',{'frame':'map','planner':'synthetic',
            'map_sha256':sha256(out/'flat.bt'),'config_sha256':sha256(out/'jie_3d.yaml'),
            'routes':{'direct':path}})


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    generate(parser.parse_args().directory)
