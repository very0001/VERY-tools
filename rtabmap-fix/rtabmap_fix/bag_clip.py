"""Extract a time-bounded ROS 2 SQLite bag while retaining original CDR and times."""

import argparse
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory

from .common import sha256


def _nanoseconds(value):
    try:
        ns = Decimal(str(value)) * 1_000_000_000
    except (InvalidOperation, ValueError) as exc:
        raise ValueError('Use numeric seconds from the source bag start') from exc
    if not ns.is_finite() or ns < 0 or ns != ns.to_integral_value() or ns > 2**63 - 1:
        raise ValueError('Use nonnegative offsets representable as whole nanoseconds')
    return int(ns)


def _metadata(path, yaml):
    data = yaml.safe_load((path / 'metadata.yaml').read_text(encoding='utf-8'))['rosbag2_bagfile_information']
    if data['storage_identifier'] != 'sqlite3' or data.get('compression_format') or data.get('compression_mode'):
        raise ValueError('Use an uncompressed rosbag2 SQLite recording')
    for name in data['relative_file_paths']:
        file = path / name
        if Path(name).name != name or not file.resolve(strict=True).is_relative_to(path.resolve()):
            raise ValueError('Recording metadata must list local shard basenames')
    return data


def _file_state(path, metadata):
    return {name: (info.st_ino, info.st_size, info.st_mtime_ns)
            for name in ('metadata.yaml', *metadata['relative_file_paths'])
            for info in [(path / name).stat()]}


def _reader(module, path, topics):
    reader = module.SequentialReader()
    reader.open(module.StorageOptions(uri=str(path), storage_id='sqlite3'), module.ConverterOptions('', ''))
    reader.set_filter(module.StorageFilter(topics=list(topics)))
    return reader


def _messages(reader, before=None):
    while reader.has_next():
        topic, payload, timestamp = reader.read_next()
        if before is not None and timestamp >= before:
            break
        yield topic, bytes(payload), timestamp


class _Streams:
    def __init__(self):
        self.topics = {}

    def add(self, topic, payload, timestamp):
        if topic not in self.topics:
            self.topics[topic] = {'count': 0, 'first_ns': timestamp, 'last_ns': timestamp,
                                  'max_receive_gap_ns': 0, 'hash': hashlib.sha256()}
        state = self.topics[topic]
        if timestamp < state['last_ns']:
            raise ValueError(f'Nonchronological receive timestamps for {topic}')
        state['max_receive_gap_ns'] = max(state['max_receive_gap_ns'], timestamp - state['last_ns'])
        state['last_ns'] = timestamp
        state['count'] += 1
        state['hash'].update(struct.pack('<qQ', timestamp, len(payload)))
        state['hash'].update(payload)

    def summary(self):
        return {topic: {**{k: v for k, v in state.items() if k != 'hash'},
                        'received_stream_sha256': state['hash'].hexdigest()}
                for topic, state in self.topics.items()}


def extract_clip(source, output, start_s, end_s, topics, prepend, recording_id, source_metadata_sha256=None):
    import rosbag2_py as bag
    import yaml

    source, output = Path(source).resolve(strict=True), Path(output).absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    topics, prepend = tuple(dict.fromkeys(topics)), tuple(dict.fromkeys(prepend))
    if not recording_id or not topics or not set(prepend).issubset(topics):
        raise ValueError('Provide a recording ID and explicit topics, including any prelude topics')
    source_metadata_file = source / 'metadata.yaml'
    metadata_hash = sha256(source_metadata_file)
    if source_metadata_sha256 is not None and source_metadata_sha256 != metadata_hash:
        raise ValueError('Source bag does not match the expected source metadata SHA-256')
    metadata = _metadata(source, yaml)
    original = _file_state(source, metadata)
    source_start = metadata['starting_time']['nanoseconds_since_epoch']
    start, end = source_start + _nanoseconds(start_s), source_start + _nanoseconds(end_s)
    if not source_start <= start < end <= source_start + metadata['duration']['nanoseconds'] + 1:
        raise ValueError('Clip interval must fit the original recording')

    reader = _reader(bag, source, topics)
    available = {topic.name: topic for topic in reader.get_all_topics_and_types()}
    if set(topics) - available.keys() or any(available[name].serialization_format != 'cdr' for name in topics):
        raise ValueError('Every selected topic must exist and use CDR serialization')
    reader.seek(start)
    expected, window = _Streams(), _Streams()
    prelude = []
    with TemporaryDirectory(prefix='.bag-clip-', dir=output.parent) as parent:
        staging = Path(parent) / output.name
        writer = bag.SequentialWriter()
        writer.open(bag.StorageOptions(uri=str(staging), storage_id='sqlite3'), bag.ConverterOptions('', ''))
        try:
            for name in topics:
                writer.create_topic(available[name])
            if prepend:
                for topic, data, timestamp in _messages(_reader(bag, source, prepend), before=start):
                    writer.write(topic, data, start)
                    expected.add(topic, data, start)
                    prelude.append({'topic': topic, 'source_receive_ns': timestamp, 'output_receive_ns': start,
                                    'cdr_sha256': hashlib.sha256(data).hexdigest()})
            for topic, data, timestamp in _messages(reader, before=end):
                if timestamp < start:
                    raise ValueError('Native reader returned a record before the clip start')
                writer.write(topic, data, timestamp)
                window.add(topic, data, timestamp)
                expected.add(topic, data, timestamp)
        finally:
            writer.close()
        if not window.topics or set(topics) != expected.topics.keys():
            raise ValueError('No in-window data or a selected topic has no records in the clip')
        result = _metadata(staging, yaml)
        readback = _reader(bag, staging, topics)
        output_topics = {topic.name: topic for topic in readback.get_all_topics_and_types()}
        for name in topics:
            for field in ('type', 'serialization_format', 'offered_qos_profiles'):
                if getattr(output_topics[name], field) != getattr(available[name], field):
                    raise ValueError(f'Selected topic metadata changed for {name}')
        verified = _Streams()
        for row in _messages(readback):
            verified.add(*row)
        if verified.summary() != expected.summary():
            raise ValueError('Native readback differs from the selected CDR streams and receive timestamps')
        del readback
        if sha256(source_metadata_file) != metadata_hash or _file_state(source, metadata) != original:
            raise ValueError('Source recording changed during extraction')

        receipt = {'schema': 1, 'recording_id': recording_id, 'source_metadata_sha256': metadata_hash,
                   'source_start_ns': source_start, 'clip_start_ns': start, 'clip_end_ns': end,
                   'output_start_ns': result['starting_time']['nanoseconds_since_epoch'],
                   'output_metadata_sha256': sha256(staging / 'metadata.yaml'),
                   'output_files_sha256': {name: sha256(staging / name) for name in result['relative_file_paths']},
                   'source_window_streams': window.summary(), 'output_streams': verified.summary(), 'prelude': prelude}
        (staging / 'clip_receipt.json').write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
        output.mkdir()
        try:
            staging.replace(output)
        except OSError:
            output.rmdir()
            raise
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--recording-id', required=True)
    parser.add_argument('--start', required=True, help='Seconds since the original bag start, inclusive')
    parser.add_argument('--end', required=True, help='Seconds since the original bag start, exclusive')
    parser.add_argument('--topic', action='append', required=True)
    parser.add_argument('--prepend', action='append', default=[], help='Prepend earlier CDR for this selected topic')
    parser.add_argument('--source-metadata-sha256')
    args = parser.parse_args()
    try:
        extract_clip(args.source, args.output, args.start, args.end, args.topic, args.prepend,
                     args.recording_id, args.source_metadata_sha256)
    except (ValueError, OSError, ImportError, KeyError, RuntimeError) as exc:
        parser.exit(1, f'Bag clip failed: {exc}\n')
    print(args.output / 'clip_receipt.json')


if __name__ == '__main__':
    main()
