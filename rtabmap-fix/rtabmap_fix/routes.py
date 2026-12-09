
import numpy as np

from .common import box, points, sha256


def segment_intersection(a,b,bounds):
    low,high = 0.,1.
    for x,d,minimum,maximum in zip(a,b-a,*bounds):
        if abs(d)<1e-12:
            if x<minimum or x>maximum:
                return None
            continue
        t0,t1 = sorted(((minimum-x)/d,(maximum-x)/d))
        low,high = max(low,t0),min(high,t1)
        if low>high:
            return None
    return low,high


def hit_after(path,bounds,previous):
    for i in range(int(previous),len(path)-1):
        hit=segment_intersection(path[i],path[i+1],bounds)
        if hit and i+hit[1]>=previous:
            return max(previous,i+hit[0])
    return None


def positive(value,label):
    if not isinstance(value,(float,int)) or not np.isfinite(value) or value<=0:
        raise ValueError(f'{label} must be a positive finite number')
    return value


def evaluate_case(path,case):
    start,goal = points([case['start'],case['goal']],'route endpoints',2)
    tolerance = positive(case['endpoint_tolerance_m'],'endpoint_tolerance_m')
    required = [box(b) for b in case.get('ordered_gates',[])]
    forbidden = [box(b) for b in case.get('forbidden',[])]
    limit = case.get('max_segment_m')
    if limit is not None:
        positive(limit,'max_segment_m')
    if path is None or len(path)<2:
        return {'passed':False,'reasons':['missing_or_empty_path'],'poses':0 if path is None else len(path)}
    p = points(path,'planner path',2)
    delta = np.linalg.norm(np.diff(p,axis=0),axis=1)
    ends = [float(np.linalg.norm(p[0]-start)),float(np.linalg.norm(p[-1]-goal))]
    reasons = []
    if max(ends)>tolerance:
        reasons.append('endpoint_snap_exceeds_tolerance')
    if limit is not None and np.max(delta)>limit:
        reasons.append('segment_length_exceeds_limit')
    if any(hit_after(p,region,0.) is not None for region in forbidden):
        reasons.append('enters_forbidden_region')
    hit = 0.
    visited = 0
    for region in required:
        hit = hit_after(p,region,hit)
        if hit is None:
            reasons.append('misses_ordered_stair_or_door_gate')
            break
        visited += 1
    if 'max_step_dz_m' in case and np.max(np.abs(np.diff(p[:,2])))>positive(case['max_step_dz_m'],'max_step_dz_m'):
        reasons.append('vertical_step_exceeds_limit')
    return {'passed':not reasons,'reasons':reasons,'poses':len(p),
            'length_m':float(delta.sum()), 'vertical_span_m':float(np.ptp(p[:,2])),
            'endpoint_errors_m':ends,'ordered_gates_visited':visited}


def audit_routes(map_path,config_path,spec,receipt):
    if not spec.get('frame') or spec['frame']!=receipt.get('frame') or not receipt.get('planner'):
        raise ValueError('The route plan and receipt must agree on the frame and identify the planner')
    hashes = {'map_sha256':sha256(map_path),'config_sha256':sha256(config_path)}
    if not all(receipt.get(k)==v for k,v in hashes.items()):
        raise ValueError('Planner receipt map or configuration hash differs from the supplied files')
    cases = spec['cases']
    names = [case['id'] for case in cases]
    if not names or len(set(names))!=len(names) or not all(isinstance(n,str) and n.strip() for n in names):
        raise ValueError('Route plan must have unique, nonempty case ids')
    results = {case['id']:evaluate_case(receipt['routes'].get(case['id']),case) for case in cases}
    passed = sum(r['passed'] for r in results.values())
    return {**hashes,'frame':spec['frame'],'planner':receipt['planner'],
            'scope':'offline_route_geometry','passed':passed,'total':len(results),
            'all_passed':passed==len(results),'cases':results}
