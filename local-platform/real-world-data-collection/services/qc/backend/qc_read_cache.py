"""Bounded display snapshots only; never use for approval or publication."""
from collections import OrderedDict
import gzip
import io
import threading
import time


class SnapshotCache:
    def __init__(self, ttl=5.0, max_age=30.0, limit=32):
        self.ttl, self.max_age, self.limit = ttl, max_age, limit
        self.condition = threading.Condition()
        self.entries = OrderedDict()
        self.running = set()
        self.generation = 0

    def invalidate(self):
        with self.condition:
            self.generation += 1
            self.entries.clear()
            self.condition.notify_all()

    def _load(self, key, generation, loader, background=False):
        try:
            value = loader()
            with self.condition:
                if self.generation == generation:
                    self.entries[key] = (time.monotonic(), value)
                    self.entries.move_to_end(key)
                    while len(self.entries) > self.limit:
                        self.entries.popitem(last=False)
            return value
        except Exception:
            if not background:
                raise
        finally:
            with self.condition:
                self.running.discard((key, generation))
                self.condition.notify_all()

    def get(self, key, loader):
        deadline = time.monotonic() + 30
        while True:
            with self.condition:
                generation = self.generation
                token = key, generation
                entry = self.entries.get(key)
                age = time.monotonic() - entry[0] if entry else float('inf')
                if entry and age < self.max_age:
                    self.entries.move_to_end(key)
                    if age >= self.ttl and token not in self.running:
                        self.running.add(token)
                        threading.Thread(target=self._load, args=(key, generation, loader, True), daemon=True).start()
                    return entry[1]
                if token in self.running:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('display snapshot refresh still running')
                    self.condition.wait(remaining)
                    continue
                self.running.add(token)
            value = self._load(key, generation, loader)
            with self.condition:
                if self.generation == generation:
                    return value


def accepts_gzip(header):
    for item in str(header or '').lower().split(','):
        parts = [p.strip() for p in item.split(';')]
        if parts[0] != 'gzip':
            continue
        try:
            return all(float(p.split('=', 1)[1]) > 0 for p in parts[1:] if p.startswith('q='))
        except ValueError:
            return False
    return False


def decode_body(data, headers, limit=32 * 1024 * 1024):
    headers = dict(headers)
    encoding = next((v for k, v in headers.items() if k.lower() == 'content-encoding'), '')
    if encoding.lower() == 'gzip':
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            data = stream.read(limit + 1)
        headers = {k: v for k, v in headers.items() if k.lower() not in {'content-encoding', 'content-length'}}
    if len(data) > limit:
        raise ValueError('oversized decoded response')
    headers['Content-Length'] = str(len(data))
    return data, headers
