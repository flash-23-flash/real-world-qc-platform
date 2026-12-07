"""Bounded chunk read-ahead for exact, unchanged trajectory sampling."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import threading

# Multiple readers may run, but at most four remote reads run simultaneously.
READ_SLOTS = threading.BoundedSemaphore(4)


class TrajectoryPrefetch:
    def __init__(self, engine, rows, workers=4):
        import timeline_index as timeline
        self.timeline, self.engine = timeline, engine
        self.local = threading.local()
        self.readers = []
        self.guard = threading.Lock()
        self.workers = min(4, max(1, workers))
        keys = list(dict.fromkeys((row['file_id'], row['chunk_offset'])
                                 for row in rows if row is not None and row['chunk_offset'] >= 0))
        with engine.lock:
            keys = [key for key in keys if engine.chunks.get(key) is None]
        self.keys = iter(keys)
        self.pending = OrderedDict()
        self.pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix='pose-chunk')

    def _read(self, key):
        timeline, engine = self.timeline, self.engine
        reader = getattr(self.local, 'reader', None)
        if reader is None:
            # Only the independent file-reader cache is needed. Never share
            # mutable seek handles, SQLite connections or decoders across threads.
            reader = timeline.Timeline.__new__(timeline.Timeline)
            reader.readers = OrderedDict()
            # The verified local-copy future is read-only and can be shared.
            # File handles and seek positions remain private to this thread.
            # The owning engine schedules local copies; chunk readers only consume its future.
            reader.defer_pose_copy = False
            reader.local_recordings = getattr(engine, 'local_recordings', None)
            self.local.reader = reader
            with self.guard:self.readers.append(reader)
        fid, offset = key
        file = engine.files[fid]
        with READ_SLOTS:
            path = timeline.confined(timeline.index_source_path(file['path'], engine.session), engine.session)
            identity = timeline.file_identity(path, engine.session)
            if identity['size'] != file['size'] or identity['mtime_ns'] != file['mtime_ns']:
                raise ValueError('source changed after indexing')
            opcode, data = reader._read_record(path, offset)
            if opcode != 6:raise ValueError('invalid chunk pointer')
            return timeline.unpack_chunk(data)

    def _fill(self):
        while len(self.pending) < self.workers:
            key = next(self.keys, None)
            if key is None:break
            self.pending[key] = self.pool.submit(self._read, key)

    def __enter__(self):
        self._fill()
        return self

    def consume(self, row):
        key = (row['file_id'], row['chunk_offset'])
        future = self.pending.pop(key, None)
        if future is None:return
        try:
            raw = future.result()
            with self.engine.lock:self.engine.chunks.put(key, raw)
        finally:self._fill()

    def __exit__(self, *_):
        for future in self.pending.values():future.cancel()
        self.pool.shutdown(wait=True, cancel_futures=True)
        for reader in self.readers:self.timeline.close_readers(reader.readers)
        self.pending.clear()
