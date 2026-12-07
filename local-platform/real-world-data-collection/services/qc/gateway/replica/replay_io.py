"""Bounded, process-local hot blocks and parallel reads for exact MCAP records."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import threading
import struct


class HotBlocks:
    def __init__(self, budget=512 * 1024**2):
        self.budget = budget
        self.size = 0
        self.entries = OrderedDict()
        self.lock = threading.Lock()
        self.stripes = [threading.Lock() for _ in range(64)]

    def get(self, key):
        with self.lock:
            value = self.entries.get(key)
            if value is not None:
                self.entries.move_to_end(key)
            return value

    def put(self, key, value):
        if len(value) > self.budget:
            return
        with self.lock:
            if key in self.entries:
                self.size -= len(self.entries.pop(key))
            self.entries[key] = value
            self.size += len(value)
            while self.size > self.budget:
                _, old = self.entries.popitem(last=False)
                self.size -= len(old)

    def load(self, key, loader):
        value = self.get(key)
        if value is not None:
            return value
        with self.stripes[hash(key) % len(self.stripes)]:
            value = self.get(key)
            if value is None:
                value = loader()
                self.put(key, value)
            return value


HOT_BLOCKS = HotBlocks()
CHUNKS = HotBlocks(2 * 1024**3)
IMAGES = HotBlocks(512 * 1024**2)
READ_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix='replay-block')


class SessionCache:
    def __init__(self, namespace, store):
        self.namespace, self.store = namespace, store

    def get(self, key):
        return self.store.get((self.namespace, key))

    def put(self, key, value):
        self.store.put((self.namespace, key), value)


def prefetch_records(records, block_size, max_record):
    """Read only requested record headers and up to 64 MiB of payload blocks.

    records contains (RemoteFile, record_offset) pairs. Failures retain the
    existing per-sample decode-error path; no nearby frame is substituted.
    """
    def preload(items):
        unique = {(f.key, n): (f, n) for f, n in items}
        futures = [READ_POOL.submit(f.block, n) for f, n in unique.values()]
        for future in futures:
            try:
                future.result()
            except Exception:
                pass

    headers = []
    for file, offset in records:
        if offset >= 0 and offset + 9 <= file.row['size']:
            headers.extend((file, n) for n in range(offset // block_size, (offset + 8) // block_size + 1))
    preload(headers)
    payloads = []
    seen = set()
    for file, offset in records:
        try:
            file.seek(offset)
            header = file.read(9)
            op, size = struct.unpack('<BQ', header)
            if op not in (5, 6) or size > max_record or offset + 9 + size > file.row['size']:
                continue
            for n in range(offset // block_size, (offset + 8 + size) // block_size + 1):
                key = (file.key, n)
                if key not in seen and len(seen) < 64 * 1024**2 // block_size:
                    seen.add(key)
                    payloads.append((file, n))
        except Exception:
            continue
    preload(payloads)
