import hashlib
import json

import pytest

rosbag = pytest.importorskip('rosbag2_py')
yaml = pytest.importorskip('yaml')
from rclpy.serialization import deserialize_message, serialize_message
from geometry_msgs.msg import TransformStamped
from std_msgs.msg import String
from tf2_msgs.msg import TFMessage

from rtabmap_fix.bag_clip import extract_clip


def test_split_clip_preserves_received_times_cdr_and_static_header(tmp_path):
    original = tmp_path / 'original'
    start = 1_700_000_000_000_000_000
    writer = rosbag.SequentialWriter()
    storage = rosbag.StorageOptions(uri=str(original), storage_id='sqlite3', max_bagfile_size=180000)
    writer.open(storage, rosbag.ConverterOptions('', ''))
    writer.create_topic(rosbag.TopicMetadata(name='/sample', type='std_msgs/msg/String', serialization_format='cdr'))
    writer.create_topic(rosbag.TopicMetadata(name='/tf_static', type='tf2_msgs/msg/TFMessage', serialization_format='cdr',
                                            offered_qos_profiles='- reliability: 1\n  durability: 1\n'))
    static = TransformStamped()
    static.header.stamp.sec = 1_700_000_000
    static.header.frame_id = 'base_link'
    static.child_frame_id = 'camera_link'
    static.transform.rotation.w = 1.0
    static_bytes = serialize_message(TFMessage(transforms=[static]))
    writer.write('/tf_static', static_bytes, start)
    values = []
    for second in range(1, 8):
        payload = serialize_message(String(data=f'{second}:' + 'x' * 104000))
        when = start + second * 1_000_000_000
        writer.write('/sample', payload, when)
        if 2 <= second < 6:
            values.append(('/sample', payload, when))
    writer.close()
    metadata_path = original / 'metadata.yaml'
    metadata = yaml.safe_load(metadata_path.read_text())['rosbag2_bagfile_information']
    assert len(metadata['relative_file_paths']) > 1
    source_hash = hashlib.sha256(metadata_path.read_bytes()).hexdigest()

    target = tmp_path / 'clip'
    receipt = extract_clip(original, target, '2', '6', ['/sample', '/tf_static'], ['/tf_static'],
                           'fixture', source_hash)
    saved = json.loads((target / 'clip_receipt.json').read_text())
    assert saved == receipt
    assert receipt['source_start_ns'] == start
    assert receipt['clip_start_ns'] == start + 2_000_000_000
    assert receipt['clip_end_ns'] == start + 6_000_000_000
    assert receipt['source_metadata_sha256'] == source_hash
    assert receipt['output_metadata_sha256'] == hashlib.sha256((target / 'metadata.yaml').read_bytes()).hexdigest()
    reader = rosbag.SequentialReader()
    reader.open(rosbag.StorageOptions(uri=str(target), storage_id='sqlite3'), rosbag.ConverterOptions('', ''))
    rows = []
    while reader.has_next():
        topic, data, timestamp = reader.read_next()
        rows.append((topic, bytes(data), timestamp))
    assert rows == [('/tf_static', static_bytes, receipt['clip_start_ns']), *values]
    assert deserialize_message(rows[0][1], TFMessage).transforms[0].header.stamp.sec == 1_700_000_000
    assert next(t for t in reader.get_all_topics_and_types() if t.name == '/tf_static').offered_qos_profiles.endswith('durability: 1\n')

    with pytest.raises(FileExistsError):
        extract_clip(original, target, '2', '6', ['/sample'], [], 'fixture', source_hash)
    untouched = tmp_path / 'failed_clip'
    with pytest.raises(ValueError, match='source metadata'):
        extract_clip(original, untouched, '2', '6', ['/sample'], [], 'fixture', '0' * 64)
    assert not untouched.exists()
