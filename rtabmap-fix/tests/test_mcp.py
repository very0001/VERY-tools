import asyncio
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys

from mcp import ClientSession,StdioServerParameters
from mcp.client.stdio import stdio_client

from examples.make_demo import generate
from rtabmap_fix.common import json_read
from test_composition import make_composition
from test_constraint_review import _database, _edge
from test_localization_audit import replay as localization_replay
from test_visual_holdout import make_visual_database


def test_stdio_tool_round_trip(tmp_path, localization_replay):
    workspace=tmp_path/'workspace'
    generate(workspace)
    (workspace/'outside.ply').symlink_to(tmp_path/'outside.ply')
    (tmp_path/'outside.ply').write_bytes((workspace/'base.ply').read_bytes())
    before_db = workspace / 'before.db'
    after_db = workspace / 'after.db'
    with sqlite3.connect(before_db) as con:
        con.executescript("""
            CREATE TABLE Node(id INTEGER PRIMARY KEY, map_id INTEGER);
            CREATE TABLE Link(from_id INTEGER, to_id INTEGER, type INTEGER);
            CREATE TABLE Admin(version TEXT, opt_ids BLOB, opt_poses BLOB);
            INSERT INTO Node VALUES (1,0),(2,0);
            INSERT INTO Admin VALUES ('0.22.0',x'61',x'62');
        """)
    shutil.copyfile(before_db, after_db)
    with sqlite3.connect(after_db) as con:
        con.executescript("UPDATE Admin SET opt_poses=x'63'; INSERT INTO Link VALUES (1,2,0);")
    (workspace / 'outside.db').symlink_to(tmp_path / 'outside.db')
    shutil.copyfile(before_db, tmp_path / 'outside.db')
    input_bytes = (before_db.read_bytes(), after_db.read_bytes())
    measured_db = workspace / 'measured.db'
    _database(measured_db)
    (workspace / 'review.json').write_text(json.dumps({
        'schema': 1, 'database_sha256': hashlib.sha256(measured_db.read_bytes()).hexdigest(),
        'max_translation_m': .25, 'max_rotation_deg': 8., 'min_holdout_separation_m': .4,
        'regions': [{'id': 'landing', 'fit': [_edge(1, 2)], 'heldout': [_edge(3, 4)]}],
    }), encoding='utf-8')
    composition_db, composition = make_composition(workspace)
    (workspace / 'composition.json').write_text(json.dumps(composition), encoding='utf-8')
    outside_source = tmp_path / 'outside-composition.db'
    shutil.copyfile(workspace / 'east.db', outside_source)
    composition['sections'][1]['database'] = str(outside_source)
    (workspace / 'outside-composition.json').write_text(json.dumps(composition), encoding='utf-8')
    visual_db = workspace / 'visual.db'
    make_visual_database(visual_db)
    visual_sha = hashlib.sha256(visual_db.read_bytes()).hexdigest()
    for evidence_file in localization_replay:
        shutil.copyfile(evidence_file, workspace / evidence_file.name)
    replay_args = dict(zip(('database', 'run_identity', 'transcript', 'trajectory', 'references'),
                           (evidence_file.name for evidence_file in localization_replay)))
    replay_args.update(max_position_error_m=.7, max_vertical_error_m=.32, max_frame_gap_s=.5)
    project=Path(__file__).resolve().parents[1]

    async def run():
        config=StdioServerParameters(command=sys.executable,
            args=['-m','rtabmap_fix.server','--root',str(workspace)],cwd=str(project))
        async with stdio_client(config) as (reader,writer), ClientSession(reader,writer) as session:
            await session.initialize()
            entries = {t.name:t for t in (await session.list_tools()).tools}
            assert len(entries)==15
            assert entries['octomap_inspect'].annotations.readOnlyHint
            assert entries['rtabmap_inspect_database'].annotations.readOnlyHint
            assert entries['rtabmap_inspect_database'].inputSchema['properties']['pose_prior_coverage']['default'] is False
            assert entries['rtabmap_compare_databases'].annotations.readOnlyHint
            assert entries['rtabmap_audit_constraints'].annotations.readOnlyHint
            assert entries['rtabmap_audit_composition'].annotations.readOnlyHint
            assert entries['rtabmap_audit_localization'].annotations.readOnlyHint
            assert not entries['rtabmap_mask_visual_recording'].annotations.readOnlyHint
            async def call(name,params,error=False):
                result=await session.call_tool(name,params)
                assert result.isError==error, result.content
                return result.structuredContent

            database = await call('rtabmap_inspect_database', {'database': 'before.db'})
            assert database['optimized_pose_cache']['status'] == 'present'
            assert 'pose_prior_coverage' not in database
            coverage = await call('rtabmap_inspect_database', {'database': 'before.db', 'pose_prior_coverage': True})
            assert coverage['pose_prior_coverage']['status'] == 'cache_corrupt'
            diff = await call('rtabmap_compare_databases', {'before': 'before.db', 'after': 'after.db'})
            assert diff['before'] == database
            assert diff['delta']['links'] == 1
            assert diff['delta']['observations']['nodes_with_rgbd_calibration'] is None
            assert not diff['same_database_bytes']
            assert diff['optimized_pose_payloads_changed']
            same = await call('rtabmap_compare_databases', {'before': 'before.db', 'after': 'before.db'})
            assert same['same_database_bytes']
            assert not same['optimized_pose_payloads_changed']
            await call('rtabmap_compare_databases', {'before': 'before.db', 'after': 'outside.db'}, error=True)
            heldout = await call('rtabmap_mask_visual_recording', {
                'database': 'visual.db', 'expected_sha256': visual_sha, 'map_ids': [0, 2], 'output': 'masked.db',
            })
            assert heldout['masked_source_nodes'] == 4
            assert heldout['retained_calibrated_rgbd_by_map'] == {'3': 1}
            assert hashlib.sha256(visual_db.read_bytes()).hexdigest() == visual_sha
            review = await call('rtabmap_audit_constraints', {'database': 'measured.db', 'review_json': 'review.json'})
            assert review['all_passed'] and review['regions'][0]['heldout'][0]['independent']
            composition_receipt = await call('rtabmap_audit_composition', {
                'database': composition_db.name, 'composition_json': 'composition.json',
            })
            assert composition_receipt['passed']
            assert composition_receipt['cached_component_sizes'] == [17]
            assert composition_receipt['seams'][1]['matched_fitted_pairs'] == [[4, 4], [5, 5]]
            await call('rtabmap_audit_composition', {
                'database': composition_db.name, 'composition_json': 'outside-composition.json',
            }, error=True)
            replay_receipt = await call('rtabmap_audit_localization', replay_args)
            assert replay_receipt['summary']['counts']['fresh_verified'] == 3
            await call('rtabmap_audit_localization', {**replay_args, 'database': 'outside.db'}, error=True)

            cloud_args=json_read(workspace/'cloud-input.json')
            preview=await call('cloud_supplement',cloud_args)
            assert preview['added_points']==90
            await call('cloud_supplement',{**cloud_args,'output':'combined.ply'})
            await call('cloud_supplement',{**cloud_args,'output':'combined.ply'},error=True)
            await call('cloud_inspect',{'ply':'outside.ply'},error=True)
            cut=await call('cloud_remove_regions',{'ply':'combined.ply','output':'cut.ply',
                'regions_m':[[[2.75,-.01,-.01],[3.1,1.,.1]]],
                'protected_regions_m':[[[2.79,-.01,-.01],[2.81,1.,.01]]]})
            assert cut['removed_points']==9
            patched=await call('octomap_apply_patch',{'bt':'flat.bt','spec_json':'edit.json','output':'edited.bt'})
            assert patched['readback_matches']
            readback=await call('octomap_inspect',{'bt':'edited.bt','keys':[[15,7,1],[14,7,1]]})
            assert [cell['state'] for cell in readback['cells']]==['unknown','free']
            for mode,success in [('direct',True),('detour',False)]:
                audit=await call('navigation_audit',{'map_file':'flat.bt','config_file':'jie_3d.yaml',
                    'route_plan_json':'routes.json','planner_receipt_json':f'receipt-{mode}.json'})
                assert audit['all_passed']==success

    asyncio.run(asyncio.wait_for(run(), 20))
    assert (before_db.read_bytes(), after_db.read_bytes()) == input_bytes
