"""Discard obsolete read-only seeks from the same browser, never another viewer."""
from collections import OrderedDict
import threading


class SupersededSeek(Exception):
    pass


class LatestSeeks:
    def __init__(self, limit=2048):
        self.limit = limit
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    def begin(self, viewer, sequence):
        if not viewer or len(viewer) > 64 or not viewer.isalnum():
            return None
        try:
            seq = int(sequence)
            if not 0 <= seq <= 2**53:
                return None
        except (ValueError, TypeError):
            return None
        with self.lock:
            latest = self.entries.get(viewer, -1)
            if seq < latest:
                raise SupersededSeek()
            self.entries[viewer] = seq
            self.entries.move_to_end(viewer)
            while len(self.entries) > self.limit:
                self.entries.popitem(last=False)
        return viewer, seq

    def check(self, token):
        if token is None:
            return
        viewer, seq = token
        with self.lock:
            if self.entries.get(viewer, seq) > seq:
                raise SupersededSeek()


LATEST_SEEKS = LatestSeeks()
