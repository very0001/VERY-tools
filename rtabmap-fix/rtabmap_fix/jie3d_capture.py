"""Capture native Jie 3D global paths in an isolated ROS 2 process."""
import argparse
from array import array
import hashlib
import math
import os
import re
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
import uuid

from .common import json_read,points,sha256,write_json
from .octree import Octree


def capture(args):
    plan = json_read(args.plan)
    frame = plan['frame']
    cases = plan['cases']
    names = [case['id'] for case in cases]
    if not frame or not names or len(set(names))!=len(names):
        raise ValueError('Use a nonempty map frame and unique route case IDs')
    for case in cases:
        points([case['start'],case['goal']],'route endpoints',2)
    if args.output.exists() or args.output.is_symlink():
        raise FileExistsError(args.output)
    octomap_blob = args.map.read_bytes()
    resolution = Octree.from_bytes(octomap_blob).resolution
    config = args.config.read_bytes()
    # Apply this before importing or initializing rclpy.
    os.environ.update(ROS_LOCALHOST_ONLY='1',ROS_DOMAIN_ID=str(args.domain))
    from geometry_msgs.msg import PointStamped
    from jie_map_msgs.srv import GetNavigationMapMeta
    from nav_msgs.msg import Path as PathMessage
    from octomap_msgs.msg import Octomap
    import rclpy
    from rclpy.qos import DurabilityPolicy,QoSProfile
    from visualization_msgs.msg import Marker

    prefix = '/rtabmap_fix_' + uuid.uuid4().hex
    topic = {name:f'{prefix}/{name}' for name in ('octomap','start','goal','path','traversable','meta')}
    override = {'octomap_topic':topic['octomap'],'start_topic':topic['start'],'goal_topic':topic['goal'],
                'path_topic':topic['path'],'traversable_marker_topic':topic['traversable'],
                'goal_pose_topic':f'{prefix}/goal_pose',
                'external_preblocked_marker_topic':f'{prefix}/external_preblocked',
                'edited_occupied_marker_topic':f'{prefix}/edited_occupied',
                'require_matching_request_stamp':'true'}
    qos = QoSProfile(depth=4,durability=DurabilityPolicy.TRANSIENT_LOCAL)
    rclpy.init(args=[])
    node = rclpy.create_node('rtabmap_fix_capture')
    replies = {}
    expected_stamp = None
    ready = False

    def on_path(msg):
        key = (msg.header.stamp.sec,msg.header.stamp.nanosec)
        if key == expected_stamp and msg.header.frame_id == frame:
            replies[key] = [[p.pose.position.x,p.pose.position.y,p.pose.position.z] for p in msg.poses]

    def on_marker(msg):
        nonlocal ready
        ready = msg.header.frame_id == frame

    node.create_subscription(PathMessage,topic['path'],on_path,qos)
    node.create_subscription(Marker,topic['traversable'],on_marker,qos)
    octomap_pub = node.create_publisher(Octomap,topic['octomap'],qos)
    start_pub = node.create_publisher(PointStamped,topic['start'],qos)
    goal_pub = node.create_publisher(PointStamped,topic['goal'],qos)
    meta = node.create_client(GetNavigationMapMeta,topic['meta'])

    def spin_until(check,seconds,process):
        until = time.monotonic()+seconds
        while not check() and time.monotonic()<until:
            if process.poll() is not None:
                raise RuntimeError(f'Jie 3D ended with exit status {process.returncode}')
            rclpy.spin_once(node,timeout_sec=.1)
        return check()

    routes,status = {},{}
    planner_path = args.planner.resolve(strict=True)
    planner_hash = sha256(planner_path)
    try:
        with TemporaryDirectory(prefix='rtabmap-fix-capture-') as folder:
            frozen = Path(folder)/'jie3d.yaml'
            frozen.write_bytes(config)
            command = [str(planner_path),'--ros-args','--params-file',str(frozen),
                       '-r',f'/jie_path_node/get_meta:={topic["meta"]}']
            for k,v in override.items():
                command.extend(('-p',f'{k}:={v}'))
            process = subprocess.Popen(command)
            try:
                pairs = ((start_pub,'start'),(goal_pub,'goal'))
                pubs = (octomap_pub,start_pub,goal_pub)
                if not spin_until(lambda:all(p.get_subscription_count() for p in pubs),args.ready_timeout,process):
                    raise RuntimeError('Jie 3D did not subscribe to the isolated request topics')
                msg = Octomap()
                msg.header.frame_id = frame
                msg.header.stamp = node.get_clock().now().to_msg()
                msg.binary = True
                # Both validated .bt tree IDs have the same binary occupancy payload for the planner.
                msg.id = 'OcTree'
                msg.resolution = resolution
                # The binary payload may contain newline bytes. Split at the header delimiter once.
                marker = re.search(rb'^data\r?\n',octomap_blob[:8192],re.MULTILINE)
                msg.data = array('b',octomap_blob[marker.end():])
                octomap_pub.publish(msg)
                if not spin_until(lambda:ready,args.ready_timeout,process):
                    raise RuntimeError('No matching-frame traversable layer received from Jie 3D')
                # The Marker can arrive while the planner is still building
                # its cost layer. A service reply after the Marker proves the
                # single-threaded map callback has finished.
                if not spin_until(meta.service_is_ready,args.ready_timeout,process):
                    raise RuntimeError('Jie 3D map metadata service is unavailable')
                request = meta.call_async(GetNavigationMapMeta.Request())
                if not spin_until(request.done,args.ready_timeout,process):
                    raise RuntimeError('Jie 3D did not finish rebuilding the planning layers')
                if not request.result().success or request.result().frame_id!=frame:
                    raise RuntimeError('Jie 3D map metadata does not match the requested frame')
                for case in cases:
                    stamp = node.get_clock().now().to_msg()
                    expected_stamp = (stamp.sec,stamp.nanosec)
                    for pub,key in pairs:
                        request = PointStamped()
                        request.header.frame_id = frame
                        request.header.stamp = stamp
                        request.point.x,request.point.y,request.point.z = map(float,case[key])
                        pub.publish(request)
                    name = case['id']
                    arrived = spin_until(lambda:expected_stamp in replies,args.route_timeout,process)
                    routes[name] = replies.pop(expected_stamp) if arrived else None
                    status[name] = ('path' if routes[name] else 'no_path') if arrived else 'timeout'
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    finally:
        node.destroy_node()
        rclpy.shutdown()
    write_json(args.output,{'frame':frame,'planner':'jie_3d',
        'planner_sha256':planner_hash, 'request_binding':'ROS Path header stamp',
        'map_sha256':hashlib.sha256(octomap_blob).hexdigest(),
        'config_sha256':hashlib.sha256(config).hexdigest(),
        'routes':routes,'status':status})


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('planner','map','config','plan','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--domain',type=int,required=True,choices=range(0,233),metavar='0–232')
    parser.add_argument('--ready-timeout',type=float,default=300.)
    parser.add_argument('--route-timeout',type=float,default=90.)
    args=parser.parse_args()
    if not all(math.isfinite(n) and n>0 for n in (args.ready_timeout,args.route_timeout)):
        parser.error('Timeouts must be positive')
    capture(args)


if __name__=='__main__':
    main()
