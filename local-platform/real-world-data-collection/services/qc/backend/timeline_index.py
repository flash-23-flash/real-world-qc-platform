#!/usr/bin/env python3
"""Read-only MCAP seek engine. SQLite indexes/caches live OUTSIDE recordings.

Indexes MCAP MessageIndex records, never decodes every image to build a video.
MCAPs without message indexes are indexed once, one bounded chunk at a time.
No ROS installation, publishers, recorder control, or remote writes are used.
"""
from __future__ import annotations

import argparse
import os
import weakref
from collections import OrderedDict
from contextlib import closing, ExitStack, contextmanager
from concurrent.futures import TimeoutError as FutureTimeout
import hashlib
import io
import json
import math
from qc_runtime import OSS_ROOT
from pathlib import Path
import sqlite3
import struct
import threading
import time
import zlib

from mcap.data_stream import ReadDataStream
from mcap.records import Channel, Chunk, Message, MessageIndex, Schema
from mcap.reader import make_reader
from mcap_ros2.decoder import DecoderFactory
from verified_relocations import file_identity, historical_session, index_source_path, reject_reserved_source

VERSION = 1
MAGIC = b"\x89MCAP0\r\n"
MAX_RECORD = 64 * 1024 * 1024
MAX_CHUNK = 64 * 1024 * 1024
MAX_PIXELS = 16_000_000
NS = 1_000_000_000


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def confined(path: Path, root: Path) -> Path:
    reject_reserved_source(path)
    result, base = path.resolve(), root.resolve()
    reject_reserved_source(result)
    if result == base or not result.is_relative_to(base):
        raise ValueError("path must be strictly inside the configured root")
    return result


def session_paths(root: Path) -> dict[str, Path]:
    from recording_sources import RecordingSources
    return RecordingSources(root).sessions()


def source_files(session: Path) -> list[Path]:
    bag = confined(session / "raw" / "bag", session)
    files = [confined(p, session) for p in sorted(bag.glob("*.mcap"))]
    if not files:
        raise ValueError("no complete .mcap files; transfer may still be in progress")
    for p in files:
        with p.open("rb") as f:
            if f.read(8) != MAGIC:
                raise ValueError(f"invalid MCAP header: {p.name}")
            f.seek(-8, 2)
            if f.read(8) != MAGIC:
                raise ValueError(f"MCAP is not closed/complete: {p.name}")
    return files


def identity(files: list[Path], session: Path) -> list[dict]:
    return [file_identity(p, session) for p in files]


def cache_path(cache: Path, session: Path) -> Path:
    # Hash includes source location so identical run IDs on another disk do not
    # accidentally reuse stale message offsets.
    key = hashlib.sha256(str(historical_session(session)).encode()).hexdigest()[:24]
    return cache.resolve() / (key + ".sqlite3")


def record_at(f, offset: int):
    f.seek(offset)
    header = f.read(9)
    if len(header) != 9:
        raise ValueError("truncated record header")
    op, size = struct.unpack("<BQ", header)
    if size > MAX_RECORD:
        raise ValueError("MCAP record exceeds bounded 64 MiB preview limit")
    data = f.read(size)
    if len(data) != size:
        raise ValueError("truncated MCAP record")
    return op, data


def unpack_chunk(data: bytes) -> bytes:
    chunk = Chunk.read(ReadDataStream(io.BytesIO(data)))
    if chunk.uncompressed_size > MAX_CHUNK:
        raise ValueError("uncompressed MCAP chunk exceeds 64 MiB preview limit")
    if chunk.compression == "zstd":
        import zstandard
        raw = zstandard.ZstdDecompressor().decompress(
            chunk.data, max_output_size=MAX_CHUNK)
    elif chunk.compression == "lz4":
        import lz4.frame
        raw = lz4.frame.LZ4FrameDecompressor().decompress(
            chunk.data, max_length=MAX_CHUNK + 1)
    elif chunk.compression == "":
        raw = chunk.data
    else:
        raise ValueError("unsupported chunk compression: " + chunk.compression)
    if len(raw) != chunk.uncompressed_size or len(raw) > MAX_CHUNK:
        raise ValueError("chunk size mismatch")
    if chunk.uncompressed_crc and zlib.crc32(raw) != chunk.uncompressed_crc:
        raise ValueError("chunk CRC mismatch")
    return raw


def topic_kind(topic: str, typ: str) -> str:
    if typ in {"sensor_msgs/msg/Image", "sensor_msgs/msg/CompressedImage"}:
        return "depth" if "depth" in topic.lower() else "image"
    if typ in {"nav_msgs/msg/Odometry", "geometry_msgs/msg/PoseStamped",
               "geometry_msgs/msg/PoseWithCovarianceStamped"}:
        return "pose"
    if typ == "nav_msgs/msg/Path":
        return "path"
    if typ == "sensor_msgs/msg/JointState" or "gripper" in topic:
        return "joints"
    if typ == "tf2_msgs/msg/TFMessage":
        return "tf"
    return "generic"


def build_index(session: Path, cache: Path, progress=print) -> Path:
    session = session.resolve()
    if cache.resolve().is_relative_to(session):
        raise ValueError("cache must not be inside a source recording")
    episode = read_json(session / "episode.json")
    # Recovery archives can preserve a failed/errored recording after the
    # recorder has exited.  Those states are terminal metadata, unlike an
    # active ``recording`` state, so they are safe to index read-only.
    if episode.get("recording_status") not in {None, "completed", "done", "stopped", "failed", "error"}:
        raise ValueError("refusing to index an active recording")
    files = source_files(session)
    before = identity(files, session)
    cache.mkdir(parents=True, exist_ok=True)
    target = cache_path(cache, session)
    lock = target.with_suffix(".lock")
    # Exclusive lock prevents concurrent index builders replacing each other's
    # temporary database. This lock is in the preview cache, never the robot.
    with lock.open("x", encoding="utf-8") as f:
        f.write(str(time.time()))
    temp = target.with_suffix(".building.sqlite3")
    try:
        if temp.exists():
            raise ValueError("previous incomplete index exists; inspect cache before retry")
        db = sqlite3.connect(temp)
        try:
            db.executescript("""
                PRAGMA journal_mode=OFF;
                PRAGMA synchronous=OFF;
                PRAGMA temp_store=FILE;
                PRAGMA cache_size=-16384;
                CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE files(id INTEGER PRIMARY KEY,path TEXT NOT NULL,size INTEGER,mtime_ns INTEGER);
                CREATE TABLE schemas(file_id INTEGER,id INTEGER,name TEXT,encoding TEXT,data BLOB,PRIMARY KEY(file_id,id));
                CREATE TABLE channels(file_id INTEGER,id INTEGER,schema_id INTEGER,topic_id TEXT,encoding TEXT,PRIMARY KEY(file_id,id));
                CREATE TABLE topics(id TEXT PRIMARY KEY,topic TEXT,type TEXT,kind TEXT);
                CREATE TABLE messages(id INTEGER PRIMARY KEY,topic_id TEXT,t_ns INTEGER,file_id INTEGER,chunk_offset INTEGER,record_offset INTEGER);
            """)
            for fid, (file, ident) in enumerate(zip(files, before)):
                db.execute("INSERT INTO files VALUES(?,?,?,?)", (fid, str(file), ident["size"], ident["mtime_ns"]))
                with file.open("rb") as f:
                    summary = make_reader(f).get_summary()
                    if not summary or not summary.channels:
                        raise ValueError("closed MCAP summary with schemas/channels required")
                    channels = {}
                    for schema in summary.schemas.values():
                        db.execute("INSERT INTO schemas VALUES(?,?,?,?,?)",
                                   (fid, schema.id, schema.name, schema.encoding, schema.data))
                    for channel in summary.channels.values():
                        schema = summary.schemas.get(channel.schema_id)
                        typ = schema.name if schema else "unknown"
                        tid = hashlib.sha256((channel.topic + "\0" + typ).encode()).hexdigest()[:16]
                        channels[channel.id] = tid
                        db.execute("INSERT OR IGNORE INTO topics VALUES(?,?,?,?)",
                                   (tid, channel.topic, typ, topic_kind(channel.topic, typ)))
                        db.execute("INSERT INTO channels VALUES(?,?,?,?,?)",
                                   (fid, channel.id, channel.schema_id, tid, channel.message_encoding))
                    chunk_indexes = summary.chunk_indexes
                    n = 0
                    if chunk_indexes:
                        for ci in chunk_indexes:
                            if ci.uncompressed_size > MAX_CHUNK:
                                raise ValueError("chunk too large for bounded preview")
                            if ci.message_index_offsets:
                                for cid, offset in ci.message_index_offsets.items():
                                    op, data = record_at(f, offset)
                                    if op != 7:
                                        raise ValueError("invalid MessageIndex offset")
                                    index = MessageIndex.read(ReadDataStream(io.BytesIO(data)))
                                    if cid != index.channel_id or cid not in channels:
                                        raise ValueError("unknown/mismatched message-index channel")
                                    db.executemany("INSERT INTO messages(topic_id,t_ns,file_id,chunk_offset,record_offset) VALUES(?,?,?,?,?)",
                                                   ((channels[cid], ts, fid, ci.chunk_start_offset, off)
                                                    for ts, off in index.records))
                                    n += len(index.records)
                            else:
                                op, data = record_at(f, ci.chunk_start_offset)
                                if op != 6:
                                    raise ValueError("invalid chunk offset")
                                raw = unpack_chunk(data)
                                off = 0
                                while off < len(raw):
                                    op, size = struct.unpack_from("<BQ", raw, off)
                                    if size > MAX_RECORD or off + 9 + size > len(raw):
                                        raise ValueError("invalid inner record")
                                    if op == 5:
                                        cid, seq, ts, pub = struct.unpack_from("<HIQQ", raw, off + 9)
                                        db.execute("INSERT INTO messages(topic_id,t_ns,file_id,chunk_offset,record_offset) VALUES(?,?,?,?,?)",
                                                   (channels[cid], ts, fid, ci.chunk_start_offset, off))
                                        n += 1
                                    off += 9 + size
                            if n and n % 100000 < 2000:
                                db.commit()
                                progress(json.dumps({"phase": "indexing", "file": file.name, "messages": n}))
                    else:
                        # Unchunked files: read only each message's 22-byte
                        # header and seek over the payload. No whole-bag buffer.
                        off = 8
                        while off < ident["size"] - 8:
                            f.seek(off)
                            op, size = struct.unpack("<BQ", f.read(9))
                            if off + 9 + size > ident["size"] - 8:
                                raise ValueError("invalid top-level record")
                            if op == 5:
                                cid, seq, ts, pub = struct.unpack("<HIQQ", f.read(22))
                                db.execute("INSERT INTO messages(topic_id,t_ns,file_id,chunk_offset,record_offset) VALUES(?,?,?,?,?)",
                                           (channels[cid], ts, fid, -1, off))
                                n += 1
                            if op == 15:
                                break
                            off += 9 + size
                    if summary.statistics and n != summary.statistics.message_count:
                        raise ValueError(f"index count {n} != MCAP summary count {summary.statistics.message_count}")
            progress(json.dumps({"phase": "building_time_index"}))
            db.execute("CREATE INDEX messages_topic_time ON messages(topic_id,t_ns,id)")
            zero, end, count = db.execute("SELECT min(t_ns),max(t_ns),count(*) FROM messages").fetchone()
            meta = {"version": VERSION, "session": str(session), "identity": before,
                    "time_zero_ns": zero or 0, "end_ns": end or 0,
                    "message_count": count, "complete": True}
            for key, value in meta.items():
                db.execute("INSERT INTO meta VALUES(?,?)", (key, json.dumps(value)))
            db.commit()
        finally:
            db.close()
        if before != identity(files, session):
            raise ValueError("source changed during indexing; index not published")
        from pose_review_index import embed
        embed(Timeline(session,temp))
        if before != identity(files,session):
            raise ValueError('source changed while indexing poses; index not published')
        temp.replace(target)
        progress(json.dumps({"phase": "ready", "index": str(target), "messages": count}))
        return target
    finally:
        lock.unlink(missing_ok=True)


class ByteLRU:
    def __init__(self, max_bytes=128 * 1024 * 1024):
        self.max_bytes, self.size, self.items = max_bytes, 0, OrderedDict()

    def get(self, key):
        value = self.items.get(key)
        if value is not None:
            self.items.move_to_end(key)
        return value

    def put(self, key, value: bytes):
        if len(value) > self.max_bytes:
            return
        old = self.items.pop(key, None)
        self.size -= len(old) if old is not None else 0
        while self.items and self.size + len(value) > self.max_bytes:
            _, removed = self.items.popitem(last=False)
            self.size -= len(removed)
        self.items[key] = value
        self.size += len(value)


def json_payload(value, *, max_array=256, depth=0, budget=None):
    """Bound large arrays/binary fields visibly; never claim truncated data full."""
    if budget is None:
        budget = [12000]
    budget[0] -= 1
    if budget[0] < 0 or depth > 12:
        return {"_truncated": True, "reason": "preview budget"}
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return value if len(value) <= 12000 else {"_truncated": True, "length": len(value), "text": value[:12000]}
    if isinstance(value, (bytes, bytearray)):
        return {"_binary": True, "bytes": len(value), "preview_hex": value[:48].hex()}
    if hasattr(value, "__slots__"):
        value = {name: getattr(value, name) for name in value.__slots__
                 if not name.startswith("_") and hasattr(value, name)}
    elif hasattr(value, "__dict__"):
        value = vars(value)
    if isinstance(value, dict):
        return {str(k): json_payload(v, max_array=max_array, depth=depth+1, budget=budget)
                for k, v in list(value.items())[:256] if not str(k).startswith("_")}
    if hasattr(value, "__len__") and hasattr(value, "__iter__"):
        import itertools
        result = [json_payload(v, max_array=max_array, depth=depth+1, budget=budget)
                  for v in itertools.islice(value, max_array)]
        return result if len(value) <= max_array else {"_truncated": True, "total_length": len(value), "values": result}
    return str(value)[:200]


def image_preview(msg, kind: str) -> tuple[bytes, dict]:
    import numpy as np
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    meta = {"preview_only": True}
    if hasattr(msg, "format"):
        data = bytes(msg.data)
        fmt = str(msg.format)
        if "compressedDepth" in fmt:
            if not fmt.startswith("16UC1"):
                raise ValueError("32FC1 compressedDepth inverse-depth decoding not implemented; original retained")
            pos = data.find(b"\x89PNG\r\n\x1a\n")
            if pos < 0 or pos > 32:
                raise ValueError("compressedDepth PNG header missing")
            data = data[pos:]
            kind = "depth"
        image = Image.open(io.BytesIO(data))
        if image.width * image.height > MAX_PIXELS:
            raise ValueError("image dimensions exceed preview limit")
        image.load()
        arr = np.asarray(image)
        meta["encoding"] = fmt
    else:
        h, w, step = int(msg.height), int(msg.width), int(msg.step)
        enc = str(msg.encoding)
        if h <= 0 or w <= 0 or h * w > MAX_PIXELS:
            raise ValueError("invalid image dimensions")
        formats = {"rgb8": ("u1", 3), "bgr8": ("u1", 3), "rgba8": ("u1", 4),
                   "bgra8": ("u1", 4), "mono8": ("u1", 1), "8UC1": ("u1", 1),
                   "16UC1": ("u2", 1), "mono16": ("u2", 1), "32FC1": ("f4", 1)}
        if enc not in formats:
            raise ValueError("unsupported image encoding: " + enc)
        dtype_name, channels = formats[enc]
        dtype = np.dtype((">" if msg.is_bigendian else "<") + dtype_name)
        row_bytes = w * channels * dtype.itemsize
        data = bytes(msg.data)
        if step < row_bytes or len(data) < h * step:
            raise ValueError("image step/data size mismatch")
        packed = np.frombuffer(data, dtype=np.uint8, count=h * step).reshape(h, step)[:, :row_bytes].copy()
        arr = packed.view(dtype).reshape((h, w, channels) if channels > 1 else (h, w))
        if enc in {"bgr8", "bgra8"}:
            arr = arr[:, :, [2, 1, 0] + ([3] if channels == 4 else [])]
        if enc in {"16UC1", "32FC1"}:
            kind = "depth"
        meta["encoding"] = enc
    meta.update(width=int(arr.shape[1]), height=int(arr.shape[0]), kind=kind)
    if kind == "depth" or (arr.ndim == 2 and arr.dtype.itemsize > 1):
        valid = np.isfinite(arr) & (arr > 0)
        vals = arr[valid]
        high = float(np.percentile(vals, 98)) if len(vals) else 1.0
        high = high if high > 0 else 1.0
        gray = np.zeros(arr.shape, dtype=np.uint8)
        gray[valid] = (np.clip(arr[valid] / high, 0, 1) * 255).astype(np.uint8)
        image = Image.fromarray(gray).convert("RGB")
        meta.update(kind="depth", unit="native encoding units; scale not inferred",
                    valid_fraction=float(valid.mean()), min_native=float(vals.min()) if len(vals) else None,
                    max_native=float(vals.max()) if len(vals) else None,
                    display_range_native=[0, high], display="per-frame 98th-percentile grayscale; not depth truth")
    else:
        image = Image.fromarray(arr.astype(np.uint8)).convert("RGB")
    image.thumbnail((960, 720))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=82)
    return out.getvalue(), meta


def close_readers(readers):
    while readers:
        _, reader = readers.popitem()
        reader.close()


class Timeline:
    def __init__(self, session: Path, index: Path):
        self.session, self.index = session.resolve(), index.resolve()
        self.index_revision = self._index_revision()
        self.lock = threading.RLock()
        self.readers = OrderedDict()
        self._reader_cleanup = weakref.finalize(self, close_readers, self.readers)
        self.chunks = ByteLRU()
        self.images = ByteLRU(32 * 1024 * 1024)
        self.factories = {}
        self.info_cache = None
        self.trajectory_cache = OrderedDict()
        self.trajectory_engine_lock = threading.Lock()
        self.trajectory_engine = None
        with closing(self.db()) as db:
            self.meta = {r[0]: json.loads(r[1]) for r in db.execute("SELECT key,value FROM meta")}
            if self.meta.get("version") != VERSION or not self.meta.get("complete"):
                raise ValueError("index incomplete or incompatible")
            if self.meta["identity"] != identity(source_files(self.session), self.session):
                raise ValueError("source identity changed; rebuild index")
            self.files = {r["id"]: dict(r) for r in db.execute("SELECT * FROM files")}
        self.zero = self.meta["time_zero_ns"]
        self.duration = max(0.0, (self.meta["end_ns"] - self.zero) / NS)
        from ex002_replay_cache import prepare
        self.defer_pose_copy = self.session.is_relative_to((OSS_ROOT / 'dagger-ex001'))
        self.local_recordings = None if self.defer_pose_copy else prepare(self.session)

    def _prepare_local_reader(self):
        if self.defer_pose_copy and self.local_recordings is None:
            from ex002_replay_cache import prepare
            self.local_recordings = prepare(self.session)

    def _index_revision(self):
        st=self.index.stat()
        return (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns)

    def verify_pose_source(self):
        bag=confined(self.session/'raw'/'bag',self.session)
        files=[confined(path,self.session) for path in sorted(bag.glob('*.mcap'))]
        if self._index_revision()!=self.index_revision or identity(files,self.session)!=self.meta['identity']:
            raise ValueError('recording or timeline index changed; reopen after indexing')

    def db(self):
        db = sqlite3.connect(self.index.as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA cache_size=-8192")
        return db

    def seconds(self, value):
        t = float(value)
        if not math.isfinite(t) or t < 0 or t > self.duration + 0.000001:
            raise ValueError("t must be finite and inside the recording")
        return min(t, self.duration)

    def info(self):
        if self.info_cache is not None:
            return self.info_cache
        with closing(self.db()) as db:
            topics = []
            for row in db.execute("SELECT topics.*,count(messages.id) message_count,min(t_ns) first_ns,max(t_ns) last_ns FROM topics LEFT JOIN messages ON topics.id=messages.topic_id GROUP BY topics.id ORDER BY topics.topic"):
                r = dict(row)
                r["first_t"] = (r.pop("first_ns") - self.zero) / NS if r["message_count"] else None
                r["last_t"] = (r.pop("last_ns") - self.zero) / NS if r["message_count"] else None
                topics.append(r)
        self.info_cache = {"id": self.session.name, "duration_s": self.duration,
                "time_zero_ns": str(self.zero), "clock": "bag_log_time", "topics": topics,
                "message_count": self.meta["message_count"], "read_only": True}
        return self.info_cache

    def _topic(self, db, tid):
        row = db.execute("SELECT * FROM topics WHERE id=?", (tid,)).fetchone()
        if row is None:
            raise KeyError("unknown topic ID")
        return row

    def _read_record(self, path, offset):
        # Caller holds the engine lock. Keep bounded open handles so OSS does
        # not repeat an object-open request for every sampled pose/frame.
        # Check BOTH pathname and open descriptor on every read: replacement
        # or mutation must not let a cached descriptor serve obsolete bytes.
        def signature(stat):
            return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        self._prepare_local_reader()
        before = signature(path.stat())
        if self.local_recordings is not None:
            from ex002_replay_cache import open_cached
            local = open_cached(self.local_recordings, path)
            if local is not None:
                with local:
                    result = record_at(local, offset)
                if signature(path.stat()) != before:
                    raise ValueError('source changed during replay read')
                return result
        reader = self.readers.get(path)
        if reader is not None and signature(os.fstat(reader.fileno())) != before:
            self.readers.pop(path).close()
            reader = None
        if reader is None:
            reader = path.open('rb')
            if signature(os.fstat(reader.fileno())) != before:
                reader.close()
                raise ValueError('source changed while opening replay file')
            self.readers[path] = reader
            while len(self.readers) > 4:
                self.readers.popitem(last=False)[1].close()
        self.readers.move_to_end(path)
        try:
            result = record_at(reader, offset)
            if signature(os.fstat(reader.fileno())) != before or signature(path.stat()) != before:
                raise ValueError('source changed during replay read')
            return result
        except Exception:
            self.readers.pop(path).close()
            raise

    def _message(self, db, row):
        fid, coff, off = row["file_id"], row["chunk_offset"], row["record_offset"]
        file = self.files[fid]
        path = confined(index_source_path(file["path"], self.session), self.session)
        stat = file_identity(path, self.session)
        if stat["size"] != file["size"] or stat["mtime_ns"] != file["mtime_ns"]:
            raise ValueError("source changed after indexing")
        return self._decode_indexed(db, row, self.chunks, lambda offset: self._read_record(path, offset))

    def _decode_indexed(self, db, row, chunks, read_record, channel_cache=None):
        fid, coff, off = row["file_id"], row["chunk_offset"], row["record_offset"]
        if coff < 0:
            op, data = read_record(off)
        else:
            key = (fid, coff)
            raw = chunks.get(key)
            if raw is None:
                op, data = read_record(coff)
                if op != 6:
                    raise ValueError("invalid chunk pointer")
                raw = unpack_chunk(data)
                chunks.put(key, raw)
            op, size = struct.unpack_from("<BQ", raw, off)
            if size > MAX_RECORD or off + 9 + size > len(raw):
                raise ValueError("invalid message pointer")
            data = raw[off+9:off+9+size]
        if op != 5:
            raise ValueError("index does not point to a message")
        message = Message.read(ReadDataStream(io.BytesIO(data)), len(data))
        channel_key = fid,message.channel_id
        entry = channel_cache.get(channel_key) if channel_cache is not None else None
        if entry is None:
            channel = db.execute("SELECT * FROM channels WHERE file_id=? AND id=?",channel_key).fetchone()
            if not channel: raise ValueError("message index mismatch")
            schema_row=db.execute("SELECT * FROM schemas WHERE file_id=? AND id=?",(fid,channel['schema_id'])).fetchone()
            schema=Schema(id=schema_row['id'],name=schema_row['name'],encoding=schema_row['encoding'],data=schema_row['data']) if schema_row else None
            decoder=self.factories.setdefault(fid,DecoderFactory()).decoder_for(channel['encoding'],schema)
            if decoder is None: raise NotImplementedError("unsupported serialization/schema; raw message remains in MCAP")
            entry=channel['topic_id'],decoder
            if channel_cache is not None:channel_cache[channel_key]=entry
        topic,decoder=entry
        if topic!=row['topic_id'] or message.log_time!=row['t_ns']:raise ValueError("message index mismatch")
        return decoder(message.data), message

    def _sample(self, db, topic, row, t):
        base = {"topic_id": topic["id"], "topic": topic["topic"], "type": topic["type"], "kind": topic["kind"]}
        if row is None:
            return {**base, "status": "empty", "reason": "no message at or before cursor", "payload": None, "t": None, "age_s": None}
        sample_t = (row["t_ns"] - self.zero) / NS
        base.update(t=sample_t, age_s=max(0, t-sample_t), bag_timestamp_ns=str(row["t_ns"]),
                    header_timestamp_ns=None, frame_id="", sample_id=row["id"])
        try:
            msg, record = self._message(db, row)
            header = getattr(msg, "header", None)
            stamp = getattr(header, "stamp", None)
            if stamp is not None:
                base["header_timestamp_ns"] = str(int(stamp.sec) * NS + int(stamp.nanosec))
            base["frame_id"] = str(getattr(header, "frame_id", ""))
            base.update(status="ok", serialized_bytes=len(record.data))
            if topic["kind"] in {"image", "depth"}:
                # Image decoding is done exactly once and held in byte-bounded
                # preview cache; HTTP image GET never decodes the whole bag.
                from replay_h26x import codec_name, preview
                image, metadata = preview(self, db, topic, row, msg) if codec_name(msg) else image_preview(msg, topic["kind"])
                self.images.put(row["id"], image)
                base["payload"] = metadata
                base["kind"] = metadata["kind"]
                base["image_url"] = f"/api/timeline/{self.session.name}/image?sample={row['id']}"
            else:
                base["payload"] = json_payload(msg)
        except NotImplementedError as exc:
            base.update(status="unsupported", reason=str(exc), payload=None)
        except Exception as exc:
            base.update(status="decode_error", reason=str(exc)[:400], payload=None)
        return base

    def snapshot(self, t, tids):
        t = self.seconds(t)
        tids = list(dict.fromkeys(tids))
        if not 1 <= len(tids) <= 24:
            raise ValueError("select 1..24 topics per snapshot")
        ns = self.zero + round(t * NS)
        with self.lock, closing(self.db()) as db:
            samples = []
            for tid in tids:
                topic = self._topic(db, tid)
                row = db.execute("SELECT * FROM messages WHERE topic_id=? AND t_ns<=? ORDER BY t_ns DESC,id DESC LIMIT 1", (tid, ns)).fetchone()
                samples.append(self._sample(db, topic, row, t))
        return {"t": t, "duration_s": self.duration, "clock": "bag_log_time", "samples": samples}

    def image(self, sample_id: int):
        with self.lock, closing(self.db()) as db:
            cached = self.images.get(sample_id)
            if cached is not None:
                return cached
            row = db.execute("SELECT * FROM messages WHERE id=?", (sample_id,)).fetchone()
            if row is None:
                raise KeyError("unknown sample")
            topic = self._topic(db, row["topic_id"])
            if topic["kind"] not in {"image", "depth"}:
                raise ValueError("sample is not an image")
            msg, _ = self._message(db, row)
            from replay_h26x import codec_name, preview
            data, _ = preview(self, db, topic, row, msg) if codec_name(msg) else image_preview(msg, topic["kind"])
            self.images.put(sample_id, data)
            return data

    def step(self, tid, t, direction):
        t = self.seconds(t)
        if direction not in {"next", "prev"}:
            raise ValueError("direction must be next or prev")
        op, order = (">", "ASC") if direction == "next" else ("<", "DESC")
        with closing(self.db()) as db:
            self._topic(db, tid)
            row = db.execute(f"SELECT t_ns FROM messages WHERE topic_id=? AND t_ns{op}? ORDER BY t_ns {order} LIMIT 1", (tid, self.zero+round(t*NS))).fetchone()
        return {"t": (row[0]-self.zero)/NS if row else None}

    def trajectory(self, tid, limit=2000):
        if not 2 <= limit <= 4000:
            raise ValueError('trajectory limit must be 2..4000')
        from pose_review_index import read,save
        from pose_result_cache import cached
        self.verify_pose_source()
        result=read(self,tid,limit)
        if result is not None:return result
        # Cold trajectory I/O must not hold the image seek/cache lock.
        with self.trajectory_engine_lock:
            if self.trajectory_engine is None:
                self.trajectory_engine = Timeline(self.session, self.index)
            engine = self.trajectory_engine
        value=cached(engine, tid, limit, engine._extract_trajectory)
        self.verify_pose_source()
        try: save(engine,tid,limit,value)
        except OSError:pass
        return value

    @contextmanager
    def _local_pose_reader(self, db, rows):
        from ex002_replay_cache import open_cached, stamp
        self._prepare_local_reader()
        if self.local_recordings is None:
            if not self.session.is_relative_to(Path('/mnt/cpfs')):
                yield None
                return
            # One immutable read window per extraction. Check the bound file
            # and its path at both ends before allowing any result to escape.
            signature = lambda s: (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
            with ExitStack() as stack:
                streams = {}
                for fid in {r['file_id'] for r in rows if r is not None}:
                    file = self.files[fid]
                    path = confined(index_source_path(file['path'],self.session),self.session)
                    sig = signature(path.stat())
                    ident = file_identity(path,self.session)
                    if (ident['size'],ident['mtime_ns']) != (file['size'],file['mtime_ns']):
                        raise ValueError('source changed after indexing')
                    f = stack.enter_context(path.open('rb'))
                    if signature(os.fstat(f.fileno())) != sig:
                        raise ValueError('source changed during open')
                    streams[fid]=(f,path,sig)
                chunks=ByteLRU(); channel_cache={}
                def read(row):
                    f=streams[row['file_id']][0]
                    return self._decode_indexed(db,row,chunks,lambda off:record_at(f,off),channel_cache)
                yield read
                for fid,(f,path,sig) in streams.items():
                    if (confined(index_source_path(self.files[fid]['path'],self.session),self.session)!=path
                            or signature(path.stat())!=sig or signature(os.fstat(f.fileno()))!=sig):
                        raise ValueError('source changed during trajectory extraction')
            return
        try:
            self.local_recordings.result(timeout=90)
        except FutureTimeout:
            yield None
            return
        with ExitStack() as stack:
            files, sources = {}, {}
            for fid in {r['file_id'] for r in rows if r is not None}:
                file = self.files[fid]
                path = confined(index_source_path(file['path'], self.session), self.session)
                signature = stamp(path)
                meta = file_identity(path, self.session)
                if (meta['size'], meta['mtime_ns']) != (file['size'], file['mtime_ns']):
                    raise ValueError('source changed after indexing')
                reader = open_cached(self.local_recordings, path)
                if reader is None:
                    yield None
                    return
                files[fid] = stack.enter_context(reader)
                sources[path] = signature
            chunks = ByteLRU(); channel_cache={}
            def read(row):
                with self.lock:
                    return self._decode_indexed(db, row, chunks, lambda off: record_at(files[row['file_id']], off),channel_cache)
            yield read
            if any(stamp(path) != signature for path, signature in sources.items()):
                raise ValueError('source changed during trajectory extraction')

    def _extract_trajectory(self, tid, limit=2000):
        if not 2 <= limit <= 4000:
            raise ValueError("trajectory limit must be 2..4000")
        cache_key = (tid, limit)
        with self.lock:
            if cache_key in self.trajectory_cache:
                self.trajectory_cache.move_to_end(cache_key)
                return self.trajectory_cache[cache_key]
        with closing(self.db()) as db:
            topic = self._topic(db, tid)
            if topic["kind"] != "pose":
                raise ValueError("trajectory requires an Odometry/Pose topic; Path can be inspected in snapshot")
            count, start, end = db.execute("SELECT count(*),min(t_ns),max(t_ns) FROM messages WHERE topic_id=?", (tid,)).fetchone()
            groups, errors, seen = {}, 0, set()
            if count <= limit:
                rows = db.execute("SELECT * FROM messages WHERE topic_id=? ORDER BY t_ns,id", (tid,)).fetchall()
            elif count<=80000:
                # Same floor lookup and (t_ns,id) tie break as the indexed SQL.
                from bisect import bisect_right
                all_rows=db.execute("SELECT * FROM messages WHERE topic_id=? ORDER BY t_ns,id",(tid,)).fetchall()
                stamps=[r['t_ns'] for r in all_rows]
                rows=[all_rows[bisect_right(stamps,start+(end-start)*i//(limit-1))-1] for i in range(limit)]
            else:
                rows = []
                for i in range(limit):
                    ts = start + ((end-start) * i // (limit-1))
                    rows.append(db.execute("SELECT * FROM messages WHERE topic_id=? AND t_ns<=? ORDER BY t_ns DESC,id DESC LIMIT 1", (tid, ts)).fetchone())
            from trajectory_prefetch import TrajectoryPrefetch, READ_SLOTS
            with ExitStack() as stack:
                local_read = stack.enter_context(self._local_pose_reader(db, rows))
                if not local_read:
                    prefetch = stack.enter_context(TrajectoryPrefetch(self, rows))
                for row in rows:
                    if row is None or row["id"] in seen:
                        continue
                    seen.add(row["id"])
                    try:
                        # Yield the chunk-cache lock between samples: a cold
                        # route may read many chunks, but must not monopolize
                        # image seeks for the entire trajectory construction.
                        if local_read:
                            msg, _ = local_read(row)
                        else:
                            prefetch.consume(row)
                            with READ_SLOTS, self.lock:
                                msg, _ = self._message(db, row)
                        frame = str(getattr(getattr(msg, "header", None), "frame_id", ""))
                        pose = msg.pose.pose if hasattr(msg.pose, "pose") else msg.pose
                        p, q = pose.position, pose.orientation
                        vals = [float(v) for v in [p.x, p.y, p.z, q.x, q.y, q.z, q.w]]
                        if not all(math.isfinite(v) for v in vals):
                            raise ValueError("non-finite pose")
                        yaw = math.atan2(2*(q.w*q.z+q.x*q.y), 1-2*(q.y*q.y+q.z*q.z))
                        groups.setdefault(frame, []).append({"t": (row["t_ns"]-self.zero)/NS,
                                                             "x": vals[0], "y": vals[1], "z": vals[2], "yaw": yaw})
                    except Exception:
                        errors += 1
        result = {"topic_id": tid, "groups": [{"frame_id": k, "points": v} for k, v in groups.items()],
                "sampled": len(seen) < count, "total_messages": count, "decode_errors": errors,
                "coordinate_note": "recorded frame coordinates; no map/odom fusion or interpolation"}
        if not errors:
            with self.lock:
                while len(self.trajectory_cache) >= 8:
                    self.trajectory_cache.popitem(last=False)
                self.trajectory_cache[cache_key] = result
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--session", required=True)
    args = parser.parse_args()
    from recording_sources import RecordingSources
    sources = RecordingSources(args.root)
    sessions = sources.sessions()
    if args.session not in sessions:
        parser.error("session ID not found under root/raw/<robot>/<date>/<run>")
    session = sessions[args.session]
    index = build_index(session, sources.cache_for(session, args.cache), lambda x: print(x, flush=True))
    if session.is_relative_to((OSS_ROOT / 'dagger-ex001')):
        try:
            engine = Timeline(session, index)
            for topic in engine.info()['topics']:
                if topic['kind'] == 'pose' and topic['topic'].split('/')[-1] in ('odom', 'tracked_pose'):
                    engine.trajectory(topic['id'], 2000)
        except Exception as exc:
            print('Pose cache preparation deferred:', repr(exc), flush=True)


if __name__ == "__main__":
    main()
