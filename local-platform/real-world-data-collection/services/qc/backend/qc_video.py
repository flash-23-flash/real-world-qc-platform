"""Stateful H.264/H.265 QC; never treat video packets as standalone pictures."""
import io
import struct
import time
import zlib
from fractions import Fraction
from types import SimpleNamespace

from PIL import ImageStat


def unpack_transport_image(msg, max_bytes=64 * 1024 * 1024):
    """EX002 transport: height,width,endian,step,encoding length,encoding,payload.

    The deployed /zstd publisher also emits gzip payloads. Select by magic,
    validate the recorded layout, and bound output rather than guessing pixels.
    """
    data = bytes(msg.data)
    if len(data) < 17:
        raise ValueError('truncated transport image header')
    height, width, endian, step, length = struct.unpack_from('<IIBII', data)
    if not (0 < height <= 16384 and 0 < width <= 16384 and endian in (0, 1)
            and 0 < length <= 32 and 17 + length < len(data)):
        raise ValueError('invalid transport image header')
    encoding = data[17:17+length].decode('ascii')
    bpp = {'16UC1': 2, 'mono16': 2, '32FC1': 4, 'rgb8': 3, 'bgr8': 3,
           'mono8': 1, '8UC1': 1, 'rgba8': 4, 'bgra8': 4}.get(encoding)
    if bpp is None:
        raise NotImplementedError('unsupported transport encoding: '+encoding)
    size = height * step
    if step < width * bpp or size > max_bytes:
        raise ValueError('transport image dimensions/stride exceed bound')
    packed = data[17+length:]
    if packed.startswith(b'\x1f\x8b'):
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        pixels = decoder.decompress(packed, size + 1)
        if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError('truncated, excessive or trailing gzip data')
    elif packed.startswith(b'\x28\xb5\x2f\xfd'):
        import zstandard
        with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(packed)) as reader:
            pixels = reader.read(size + 1)
    else:
        raise NotImplementedError('unknown transport compression magic')
    if len(pixels) != size:
        raise ValueError('transport pixel byte count does not match header')
    return SimpleNamespace(height=height, width=width, is_bigendian=endian,
                           step=step, encoding=encoding, data=pixels, header=msg.header)


def codec_name(fmt):
    fmt = str(fmt).lower().replace('.', '')
    if '265' in fmt or 'hevc' in fmt:
        return 'hevc'
    if '264' in fmt or 'avc' in fmt:
        return 'h264'
    raise NotImplementedError('unsupported video format: '+fmt)


def check_video_streams(engine, topics, expected_resolution=None, timeout_s=300):
    """Decode in recorded order with one codec per topic, sample three images.

    Only the first/middle/last decoded images are checked for black/white content.
    Prefix packets without a reference frame are reported separately, never
    counted as broken JPEGs or silently called valid. No source writes/GPU use.
    """
    from mcap.reader import make_reader
    from mcap_ros2.decoder import DecoderFactory
    from timeline_index import source_files, identity, NS
    if not topics:
        return []
    try:
        import av
    except ImportError:
        return [{'name': 'video_decode', 'status': 'needs_review', 'topic': t['topic'],
                 'message': 'H.26x decoder dependency unavailable; image validity not determined'} for t in topics]
    states = {t['topic']: {'topic': t, 'codec': None, 'packets': 0, 'frames': 0,
                          'prefix_errors': 0, 'decode_errors': 0, 'empty_packets': 0,
                          'first': None, 'middle': None, 'last': None, 'error': None,
                          'last_stamp': None} for t in topics}
    started = time.monotonic()
    incomplete = None

    def image_stat(frame):
        image = frame.to_image()
        width, height = image.size
        image.thumbnail((160, 120))
        stat = ImageStat.Stat(image.convert('L'))
        return {'width': width, 'height': height,
                'black_white': stat.stddev[0] < 1 and (stat.mean[0] <= 3 or stat.mean[0] >= 252),
                'timestamp_ns': frame.pts}

    def receive(state, frames):
        for frame in frames:
            state['frames'] += 1
            if state['first'] is None:
                state['first'] = image_stat(frame)
            midpoint = engine.zero + int(engine.duration * NS / 2)
            if state['middle'] is None and frame.pts is not None and frame.pts >= midpoint:
                state['middle'] = image_stat(frame)
            state['last'] = frame

    for path in source_files(engine.session):
        if incomplete:
            break
        factory = DecoderFactory()
        with path.open('rb') as stream:
            for schema, channel, message in make_reader(stream).iter_messages(topics=list(states), log_time_order=True):
                if time.monotonic() - started > timeout_s:
                    incomplete = 'video scan time budget exceeded; not all packets checked'
                    break
                state = states[channel.topic]
                state['packets'] += 1
                if state['error']:
                    continue
                try:
                    decoder = factory.decoder_for(channel.message_encoding, schema)
                    if decoder is None:
                        raise NotImplementedError('unsupported ROS serialization')
                    msg = decoder(message.data)
                    codec = codec_name(msg.format)
                    if not len(msg.data):
                        state['empty_packets'] += 1
                        continue
                    if state['codec'] is None:
                        state['codec'] = av.CodecContext.create(codec, 'r')
                        state['codec'].thread_count = 1
                    elif state['codec'].name != codec:
                        raise ValueError('video codec changed within topic')
                    packet = av.Packet(bytes(msg.data))
                    packet.pts = message.log_time
                    packet.dts = message.log_time
                    packet.time_base = Fraction(1, NS)
                    receive(state, state['codec'].decode(packet))
                except av.error.InvalidDataError:
                    state['decode_errors' if state['frames'] else 'prefix_errors'] += 1
                except (NotImplementedError, ImportError) as exc:
                    state['error'] = ('needs_review', str(exc))
                except Exception as exc:
                    state['error'] = ('fail', type(exc).__name__+': '+str(exc)[:200])
    checks = []
    for name, state in states.items():
        if state['codec'] is not None and not state['error'] and not incomplete:
            try:
                receive(state, state['codec'].decode(None))
            except av.error.InvalidDataError:
                state['decode_errors'] += 1
        last = image_stat(state['last']) if state['last'] is not None else None
        samples = list({s['timestamp_ns']: s for s in (state['first'], state['middle'], last) if s}.values())
        invalid = sum(s['black_white'] for s in samples)
        expected = (expected_resolution or {}).get(name)
        resolution_bad = bool(expected and any([s['width'], s['height']] != list(expected) for s in samples))
        status, reason = 'pass', 'stateful video decoding succeeded; first/middle/last decoded images sampled'
        if incomplete:
            status, reason = 'needs_review', incomplete
        elif state['error']:
            status, reason = state['error']
        elif not state['frames'] or state['decode_errors'] or state['empty_packets'] or invalid or resolution_bad:
            status, reason = 'fail', 'video has undecodable/empty packets, invalid sampled images or resolution mismatch'
        elif state['prefix_errors']:
            status, reason = 'needs_review', 'initial packets lacked a decodable reference frame; later video decoded'
        checks.append({'name': 'video_decode', 'topic': name, 'status': status, 'message': reason,
                       'packet_count': state['packets'], 'decoded_frame_count': state['frames'],
                       'prefix_decode_errors': state['prefix_errors'], 'decode_errors': state['decode_errors'],
                       'empty_packets': state['empty_packets'], 'invalid_sampled_frames': invalid,
                       'samples': samples, 'complete': not bool(incomplete), 'decoder': 'PyAV CPU'})
    if identity(source_files(engine.session), engine.session) != engine.meta['identity']:
        raise ValueError('source changed during video scan')
    return checks
