"""Strict timestamp-preserving H.264 / HEVC Annex-B adapters for EX002 MCAP.

The ROS schema is decoded by the MCAP reader, not invented by this module.
Each message must contain one complete picture access unit (one or more slice
NALs), optionally with SPS/PPS (HEVC: VPS/SPS/PPS); parameter-only messages are accepted.
RTP, length-prefixed packets, fragments, and multiple pictures in one message
need a producer-specific adapter and are deliberately rejected.

Feed messages in recorded decode order, including the prefix BEFORE a requested
segment. Decoded frame PTS, never enumeration order, identifies the source
message. Header presentation stamps support B-frame reordering; log-only stamps
are accepted only for streams without B frames. No filesystem writes occur.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from numbers import Integral
import re

import av
import numpy as np


_START_CODE = re.compile(b"\x00\x00(?:\x00)?\x01")
_TIME_BASE = Fraction(1, 1_000_000_000)
_MAX_PACKET = 64 * 1024 * 1024
_MAX_PIXELS = 64_000_000


@dataclass(frozen=True)
class DecodedH26xFrame:
    timestamp_ns: int
    log_timestamp_ns: int
    frame_id: str
    rgb: np.ndarray
    timestamp_source: str = "header"


# Keep the original public frame type name usable by callers of the EX002 HEVC package.
DecodedH265Frame = DecodedH26xFrame
DecodedH264Frame = DecodedH26xFrame


def _timestamp(value, label):
    if isinstance(value, bool) or not isinstance(value, Integral) or not 0 <= value < 2**63:
        raise ValueError(f"invalid {label}: expected int64 nanoseconds")
    return int(value)


def annexb_nals(payload):
    """Return HEVC NALs only when the payload has explicit Annex-B framing."""
    if isinstance(payload, (Integral, str)):
        raise ValueError("HEVC payload is not a byte sequence")
    if hasattr(payload, "__len__") and len(payload) > _MAX_PACKET:
        raise ValueError("HEVC payload exceeds 64 MiB")
    try:
        blob = bytes(payload)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("HEVC payload is not a byte sequence") from exc
    if not blob or len(blob) > _MAX_PACKET:
        raise ValueError("HEVC payload is empty or exceeds 64 MiB")
    starts = list(_START_CODE.finditer(blob))
    if not starts or any(blob[:starts[0].start()]):
        raise ValueError("HEVC requires Annex-B start codes; RTP/length-prefix packets are unsupported")
    result = []
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(blob)
        nal = blob[start.end():end].rstrip(b"\x00")
        if len(nal) < 2 or nal[0] & 0x80 or not (nal[1] & 7):
            raise ValueError("invalid or truncated HEVC NAL header")
        # EX002 topics are independent single-layer camera streams.
        layer_id = ((nal[0] & 1) << 5) | (nal[1] >> 3)
        if layer_id:
            raise ValueError("multilayer HEVC requires a producer-specific adapter")
        kind = (nal[0] >> 1) & 63
        if kind < 32 and len(nal) < 3:
            raise ValueError("truncated HEVC slice NAL")
        result.append((kind, nal))
    return result


class H265Decoder:
    """One independent decoder per topic; consume feed()/flush() results promptly.

    The caller must explicitly choose valid acquisition/header timestamps when
    available and keep MCAP log time separately. No clock offsets or nominal
    30 Hz timestamps are inferred. Unmatched/missing output PTS is an error.
    """
    def __init__(self, topic):
        self.topic = str(topic)
        self._decoder = av.CodecContext.create("hevc", "r")
        self._decoder.thread_count = 1
        self._decoder.options = {"err_detect": "explode"}
        self._parameter_sets = set()
        self._pending_parameter_data = b""
        self._pending = {}
        self._last_output_ns = None
        self._started = False
        self._closed = False
        self._statistics = {
            "topic": self.topic, "codec": "hevc", "packet_format": "annex_b_single_access_unit",
            "packets": 0, "parameter_packets": 0, "picture_packets": 0,
            "decoded_frames": 0, "skipped_before_first_idr": 0, "b_frames": 0,
            "timestamp_policy": "decoded_pts_maps_to_source_message",
        }

    @property
    def statistics(self):
        return dict(self._statistics)

    def _buffer_parameter_sets(self, nals):
        # Retain only parameter sets. Repeated SEI messages must not cause
        # unbounded buffering before the first independently decodable frame.
        parameter_data = b"".join(b"\x00\x00\x00\x01" + nal for kind, nal in nals
                                  if kind in {32, 33, 34})
        if len(self._pending_parameter_data) + len(parameter_data) > 1024 * 1024:
            raise ValueError("HEVC parameter-set prefix exceeds 1 MiB")
        self._pending_parameter_data += parameter_data

    def feed(self, payload, timestamp_ns, *, log_timestamp_ns=None, frame_id="", timestamp_source="header"):
        if self._closed:
            raise ValueError("HEVC decoder is already flushed")
        timestamp_ns = _timestamp(timestamp_ns, "HEVC presentation timestamp")
        log_timestamp_ns = _timestamp(timestamp_ns if log_timestamp_ns is None else log_timestamp_ns,
                                      "HEVC log timestamp")
        if timestamp_source not in {"header", "log"}:
            raise ValueError("HEVC timestamp_source must be header or log")
        nals = annexb_nals(payload)
        vcl = [(kind, nal) for kind, nal in nals if kind < 32]
        first_slices = sum(bool(nal[2] & 0x80) for _, nal in vcl)
        if vcl and first_slices != 1:
            raise ValueError(f"{self.topic}: HEVC requires one complete picture per ROS message; "
                             f"found {first_slices} first slices (fragment/multiple access units)")
        self._statistics["packets"] += 1
        self._parameter_sets.update(kind for kind, _ in nals if kind in {32, 33, 34})
        if not vcl:
            if any(kind not in {32, 33, 34, 35, 36, 37, 38, 39, 40} for kind, _ in nals):
                raise ValueError("unsupported HEVC non-picture NAL")
            self._buffer_parameter_sets(nals)
            self._statistics["parameter_packets"] += 1
            return []
        self._statistics.setdefault('first_picture_timestamp_ns', timestamp_ns)
        self._statistics.setdefault('first_picture_timestamp_source', timestamp_source)
        is_idr = any(kind in {19, 20} for kind, _ in vcl)
        if not self._started:
            if not is_idr:
                self._buffer_parameter_sets(nals)
                self._statistics["skipped_before_first_idr"] += 1
                return []
            if self._parameter_sets != {32, 33, 34}:
                raise ValueError(f"{self.topic}: first IDR lacks VPS/SPS/PPS; cannot reconstruct HEVC")
            self._started = True
        if timestamp_ns in self._pending or (self._last_output_ns is not None and timestamp_ns <= self._last_output_ns):
            raise ValueError(f"{self.topic}: duplicate or stale HEVC presentation timestamp")
        if len(self._pending) >= 1024:
            raise ValueError(f"{self.topic}: too many undecoded pictures; unsupported framing or corrupt HEVC")
        self._pending[timestamp_ns] = (log_timestamp_ns, str(frame_id), timestamp_source)
        self._statistics["picture_packets"] += 1
        packet = av.Packet(self._pending_parameter_data + bytes(payload))
        self._pending_parameter_data = b""
        packet.pts = timestamp_ns
        packet.time_base = _TIME_BASE
        # DTS cannot be inferred from arrival time when header stamps reorder.
        # libavcodec accepts unset DTS; the original MCAP log time is retained.
        packet.dts = None
        try:
            return self._frames(self._decoder.decode(packet))
        except av.error.FFmpegError as exc:
            raise ValueError(f"{self.topic}: HEVC decode failed: {exc}") from exc

    def _frames(self, decoded):
        codec_label = getattr(self, '_codec_label', 'HEVC')
        output = []
        for frame in decoded:
            if frame.pts is None:
                raise ValueError(f"{self.topic}: decoded {codec_label} frame lacks PTS; refusing positional pairing")
            # Flush frames can omit time_base in PyAV; packets always use ns.
            exact = Fraction(frame.pts) * (frame.time_base or _TIME_BASE) / _TIME_BASE
            if exact.denominator != 1:
                raise ValueError(f"{self.topic}: {codec_label} decoder changed timestamp precision")
            timestamp_ns = int(exact)
            source = self._pending.pop(timestamp_ns, None)
            if source is None:
                raise ValueError(f"{self.topic}: decoded {codec_label} PTS has no unique source message")
            log_timestamp_ns, frame_id, timestamp_source = source
            is_b_frame = int(frame.pict_type) == 3
            if is_b_frame and timestamp_source != "header":
                raise ValueError(f"{self.topic}: B-frame stream requires source presentation/header timestamps, "
                                 "not MCAP log/arrival timestamps")
            if self._last_output_ns is not None and timestamp_ns <= self._last_output_ns:
                raise ValueError(f"{self.topic}: non-increasing {codec_label} presentation timestamps; "
                                 "check B-frame/arrival-clock ambiguity")
            if frame.is_corrupt:
                raise ValueError(f"{self.topic}: {codec_label} decoder marked a frame corrupt")
            if frame.width <= 0 or frame.height <= 0 or frame.width * frame.height > _MAX_PIXELS:
                raise ValueError(f"{self.topic}: invalid/excessive decoded {codec_label} dimensions")
            self._statistics.setdefault('first_decoded_timestamp_ns', timestamp_ns)
            self._statistics.setdefault('first_decoded_timestamp_source', timestamp_source)
            self._last_output_ns = timestamp_ns
            self._statistics["decoded_frames"] += 1
            self._statistics["b_frames"] += int(is_b_frame)
            output.append(DecodedH265Frame(timestamp_ns, log_timestamp_ns, frame_id,
                                           frame.to_ndarray(format="rgb24"), timestamp_source))
        return output

    def flush(self):
        if self._closed:
            return []
        self._closed = True
        if not self._started:
            raise ValueError(f"{self.topic}: no decodable IDR with VPS/SPS/PPS in recording")
        try:
            output = self._frames(self._decoder.decode(None))
        except av.error.FFmpegError as exc:
            raise ValueError(f"{self.topic}: HEVC flush failed: {exc}") from exc
        if self._pending:
            raise ValueError(f"{self.topic}: {len(self._pending)} HEVC picture messages produced no frame; "
                             "incomplete/corrupt access units")
        return output


def h264_annexb_nals(payload):
    """Split explicit Annex-B AVC; reject packetization needing transport metadata.

    This adapter deliberately supports ordinary single-layer progressive AVC,
    not MVC/SVC extension slices, data partitioning, RTP aggregation or FU-A.
    """
    if isinstance(payload, (Integral, str)):
        raise ValueError('H264 payload is not a byte sequence')
    if hasattr(payload, '__len__') and len(payload) > _MAX_PACKET:
        raise ValueError('H264 payload exceeds 64 MiB')
    try:
        blob = bytes(payload)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError('H264 payload is not a byte sequence') from exc
    if not blob or len(blob) > _MAX_PACKET:
        raise ValueError('H264 payload is empty or exceeds 64 MiB')
    starts = list(_START_CODE.finditer(blob))
    if not starts or any(blob[:starts[0].start()]):
        raise ValueError('H264 requires Annex-B start codes; RTP/length-prefix packets are unsupported')
    result = []
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(blob)
        nal = blob[start.end():end].rstrip(b'\x00')
        if not nal or nal[0] & 0x80:
            raise ValueError('invalid or truncated H264 NAL header')
        kind = nal[0] & 31
        if kind not in {1, 5, 6, 7, 8, 9, 10, 11, 12}:
            raise ValueError('unsupported H264 NAL type; partitioned/multiview/RTP data needs a producer adapter')
        if kind in {1, 5, 7, 8} and len(nal) < 2:
            raise ValueError('truncated H264 slice/parameter NAL')
        if kind in {5, 7, 8} and not (nal[0] & 0x60):
            raise ValueError('invalid H264 reference NAL header')
        result.append((kind, nal))
    return result


def _first_h264_macroblock(nal):
    """Read first_mb_in_slice (ue(v)); no guessed frame ordering or timestamps."""
    # The first unsigned Exp-Golomb value suffices for the supported ordinary
    # slice format. Remove emulation-prevention bytes before reading its bits.
    rbsp = bytearray()
    zeros = 0
    for value in nal[1:]:
        if zeros >= 2 and value == 3:
            zeros = 0
            continue
        rbsp.append(value)
        zeros = zeros + 1 if value == 0 else 0
        # first_mb_in_slice is at most a bounded 31-bit value. Read only its
        # prefix; avoid copying a complete multi-megabyte slice for this check.
        if len(rbsp) >= 8:
            break
    bit_count = len(rbsp) * 8
    position = 0
    while position < bit_count and not (rbsp[position // 8] >> (7 - position % 8)) & 1:
        position += 1
    if position >= bit_count or position > 31 or 2 * position + 1 > bit_count:
        raise ValueError('truncated/invalid H264 first_mb_in_slice')
    leading_zeros = position
    value = 0
    for offset in range(leading_zeros):
        bit = leading_zeros + 1 + offset
        value = (value << 1) | ((rbsp[bit // 8] >> (7 - bit % 8)) & 1)
    return (1 << leading_zeros) - 1 + value


class H264Decoder(H265Decoder):
    """Stateful AVC decoder, matching H265Decoder's timestamp/provenance API.

    Each ROS message must contain one complete picture AU, optionally several
    slices, in decode order. SPS/PPS-only messages are accepted. Decode all
    dependency packets before resampling. An incomplete leading GOP is skipped
    until a complete IDR; SPS/PPS and original timestamps are never invented.
    """
    def __init__(self, topic):
        self.topic = str(topic)
        self._codec_label = 'H264'
        self._decoder = av.CodecContext.create('h264', 'r')
        self._decoder.thread_count = 1
        self._decoder.options = {'err_detect': 'explode'}
        self._parameter_sets = set()
        self._pending_parameter_data = b''
        self._pending = {}
        self._last_output_ns = None
        self._started = False
        self._closed = False
        self._statistics = {
            'topic': self.topic, 'codec': 'h264', 'packet_format': 'annex_b_single_access_unit',
            'packets': 0, 'parameter_packets': 0, 'picture_packets': 0,
            'decoded_frames': 0, 'skipped_before_first_idr': 0, 'b_frames': 0,
            'timestamp_policy': 'decoded_pts_maps_to_source_message',
        }

    def _buffer_parameter_sets(self, nals):
        parameter_data = b''.join(b'\x00\x00\x00\x01' + nal for kind, nal in nals if kind in {7, 8})
        if len(self._pending_parameter_data) + len(parameter_data) > 1024 * 1024:
            raise ValueError('H264 parameter-set prefix exceeds 1 MiB')
        self._pending_parameter_data += parameter_data

    def feed(self, payload, timestamp_ns, *, log_timestamp_ns=None, frame_id='', timestamp_source='header'):
        if self._closed:
            raise ValueError('H264 decoder is already flushed')
        timestamp_ns = _timestamp(timestamp_ns, 'H264 presentation timestamp')
        log_timestamp_ns = _timestamp(timestamp_ns if log_timestamp_ns is None else log_timestamp_ns,
                                      'H264 log timestamp')
        if timestamp_source not in {'header', 'log'}:
            raise ValueError('H264 timestamp_source must be header or log')
        nals = h264_annexb_nals(payload)
        vcl = [(kind, nal) for kind, nal in nals if kind in {1, 5}]
        first_slices = sum(_first_h264_macroblock(nal) == 0 for _, nal in vcl)
        if vcl and (first_slices != 1 or len({kind for kind, _ in vcl}) != 1):
            raise ValueError(f'{self.topic}: H264 requires one complete picture per ROS message; '
                             f'found {first_slices} first slices (fragment/multiple access units)')
        self._statistics['packets'] += 1
        self._parameter_sets.update(kind for kind, _ in nals if kind in {7, 8})
        if not vcl:
            self._buffer_parameter_sets(nals)
            self._statistics['parameter_packets'] += 1
            return []
        self._statistics.setdefault('first_picture_timestamp_ns', timestamp_ns)
        self._statistics.setdefault('first_picture_timestamp_source', timestamp_source)
        is_idr = vcl[0][0] == 5
        if not self._started:
            if not is_idr:
                self._buffer_parameter_sets(nals)
                self._statistics['skipped_before_first_idr'] += 1
                return []
            if self._parameter_sets != {7, 8}:
                raise ValueError(f'{self.topic}: first IDR lacks SPS/PPS; cannot reconstruct H264')
            self._started = True
        if timestamp_ns in self._pending or (self._last_output_ns is not None and timestamp_ns <= self._last_output_ns):
            raise ValueError(f'{self.topic}: duplicate or stale H264 presentation timestamp')
        if len(self._pending) >= 1024:
            raise ValueError(f'{self.topic}: too many undecoded pictures; unsupported framing or corrupt H264')
        self._pending[timestamp_ns] = (log_timestamp_ns, str(frame_id), timestamp_source)
        self._statistics['picture_packets'] += 1
        packet = av.Packet(self._pending_parameter_data + bytes(payload))
        self._pending_parameter_data = b''
        packet.pts = timestamp_ns
        packet.time_base = _TIME_BASE
        packet.dts = None
        try:
            return self._frames(self._decoder.decode(packet))
        except av.error.FFmpegError as exc:
            raise ValueError(f'{self.topic}: H264 decode failed: {exc}') from exc

    def flush(self):
        if self._closed:
            return []
        self._closed = True
        if not self._started:
            raise ValueError(f'{self.topic}: no decodable IDR with SPS/PPS in recording')
        try:
            output = self._frames(self._decoder.decode(None))
        except av.error.FFmpegError as exc:
            raise ValueError(f'{self.topic}: H264 flush failed: {exc}') from exc
        if self._pending:
            raise ValueError(f'{self.topic}: {len(self._pending)} H264 picture messages produced no frame; '
                             'incomplete/corrupt access units')
        return output

