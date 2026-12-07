"""Display-only, bounded snapshots of the official analytics endpoint."""
import gzip
import json
import threading
import time
from collections import OrderedDict
from datetime import date, datetime, timezone, timedelta
from urllib.parse import parse_qsl, urlencode

KEYS = ('start','end','efficiency_start','efficiency_end')

def target(query):
    pairs = parse_qsl(query, max_num_fields=12, keep_blank_values=True)
    fields = {}
    for k,v in pairs:
        if k not in KEYS: continue
        if k in fields: raise ValueError('duplicate date parameter')
        if v and date.fromisoformat(v).isoformat() != v: raise ValueError('invalid date')
        fields[k] = v
    for first,last in (KEYS[:2], KEYS[2:]):
        if fields.get(first) and fields.get(last) and fields[first] > fields[last]: raise ValueError('invalid date range')
    return '/api/qc/analytics' + (('?' + q) if (q := urlencode([(k,fields[k]) for k in KEYS if fields.get(k)])) else '')

class Snapshots:
    def __init__(self, server, limit):
        self.server, self.limit = server, limit
        self.lock = threading.Lock()
        self.cache, self.attempts, self.running = OrderedDict(), OrderedDict(), set()
    def get(self, url):
        now = time.monotonic(); today = datetime.now(timezone(timedelta(hours=8))).date()
        key = (today, url)
        with self.lock:
            entry = self.cache.get(key)
            age = now-entry[0] if entry else float('inf')
            if entry: self.cache.move_to_end(key)
            last, error = self.attempts.get(key, (-1e9, None))
            if age >= 30 and key not in self.running and now-last >= 5 and len(self.running)<2:
                self.running.add(key)
                threading.Thread(target=self.refresh,args=(key,),daemon=True).start()
            if age <= 300: return 200, entry[1], int(age)
            if error and now-last < 5: return error, None, 0
            return 202, None, 0
    def refresh(self, key):
        error = 503
        try:
            self.server.require_qc_backend()
            conn,r = self.server.upstream('GET',key[1]);
            try:
                if r.status != 200:
                    error = 400 if r.status == 400 else 503
                    return
                raw = r.read(self.limit+1)
            finally: conn.close()
            if len(raw)>self.limit: raise ValueError('oversized snapshot')
            data=json.loads(raw)
            if not isinstance(data.get('records'),list) or data['summary']['records']!=len(data['records']) or not data.get('updated_at'): raise ValueError('invalid snapshot')
            packed=gzip.compress(raw,compresslevel=3)
            with self.lock:
                self.cache[key]=(time.monotonic(),packed)
                while len(self.cache)>6: self.cache.popitem(last=False)
            error=None
        except Exception as exc:
            print('analytics refresh failed:',type(exc).__name__,flush=True)
        finally:
            with self.lock:
                self.attempts[key]=(time.monotonic(),error); self.attempts.move_to_end(key)
                while len(self.attempts)>32: self.attempts.popitem(last=False)
                self.running.discard(key)
