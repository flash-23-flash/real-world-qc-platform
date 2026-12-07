"""Prebuild missing timeline indexes from the same sources and cache as QC."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from itertools import islice
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import threading
import time

QC_DIR = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(QC_DIR / part) for part in ("backend", "converter", "publication")]
CHINA_TIME = timezone(timedelta(hours=8))
TERMINAL_STATUSES = {None, "completed", "done", "stopped", "failed", "error"}


def log(**event):
    print(json.dumps(event, ensure_ascii=False), flush=True)


def warm_one(task):
    from timeline_index import VERSION, build_index, cache_path, identity, source_files

    sid, recording, cache = task
    start = time.monotonic()
    try:
        target = cache_path(cache, recording)
        if target.exists():
            return {"sid": sid, "status": "existing"}
        build_index(recording, cache, lambda _: None)
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
            meta = {key: json.loads(value) for key, value in conn.execute("SELECT key,value FROM meta")}
        if not (meta["complete"] and meta["version"] == VERSION
                and meta["identity"] == identity(source_files(recording), recording)):
            raise ValueError("completed index failed verification")
        return {"sid": sid, "status": "ready", "messages": meta["message_count"],
                "seconds": round(time.monotonic() - start, 2)}
    except FileExistsError:
        return {"sid": sid, "status": "other_builder_active"}
    except Exception as exc:
        return {"sid": sid, "status": "error", "error": str(exc)}


def discover(sources, fallback_cache, since):
    from timeline_index import cache_path, read_json

    for sid, recording in sorted(sources.sessions().items()):
        cache = sources.cache_for(recording, fallback_cache)
        if cache_path(cache, recording).exists():
            continue
        episode = read_json(recording / "episode.json")
        if not episode or episode.get("recording_status") not in TERMINAL_STATUSES:
            continue
        if since:
            try:
                stamp = episode.get("started_at") or episode["start_time"]
                capture = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                if capture.tzinfo is None:
                    capture = capture.replace(tzinfo=CHINA_TIME)
            except (KeyError, AttributeError, ValueError):
                continue
            if capture.astimezone(CHINA_TIME).date() < since:
                continue
        yield sid, recording, cache


def pass_once(args, stopping):
    from recording_sources import RecordingSources

    sources = RecordingSources(args.root)
    tasks = iter(discover(sources, args.cache, args.since))
    failed = False
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        # Schedule only one small batch at a time. SIGTERM finishes the active
        # writers and leaves undispatched recordings for the next discovery.
        while not stopping.is_set():
            batch = list(islice(tasks, args.workers))
            if not batch:
                break
            for outcome in pool.map(warm_one, batch):
                log(**outcome)
                failed |= outcome["status"] == "error"
    return failed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=os.environ.get("VLN_RECORDINGS_ROOT"))
    parser.add_argument("--cache", type=Path, default=os.environ.get("VLN_TIMELINE_CACHE"))
    parser.add_argument("--since", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="earliest capture day to index (Asia/Shanghai)")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--watch", action="store_true", help="repeat discovery every 60 seconds")
    args = parser.parse_args()
    if not args.root or not args.cache or args.workers < 1:
        parser.error("set root and cache paths and a positive number of workers")
    args.root, args.cache = args.root.resolve(), args.cache.resolve()
    if not args.root.is_dir() or args.cache.is_relative_to(args.root):
        parser.error("recordings root must exist and the cache must be outside it")
    stopping = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopping.set())
    if not args.watch:
        return int(pass_once(args, stopping))
    from qc_process_lock import lock_exclusive
    from recording_sources import RecordingSources
    if any(args.cache.is_relative_to(source) for source in RecordingSources(args.root).source_roots):
        parser.error("the polling lock directory must be outside every recording source")
    args.cache.mkdir(parents=True, exist_ok=True)
    with (args.cache / ".discovery.lock").open("a+b") as lock:
        try:
            lock_exclusive(lock, blocking=False)
        except BlockingIOError:
            parser.exit(1, "another warmer is already using this cache\n")
        while not stopping.is_set():
            try:
                pass_once(args, stopping)
            except Exception as exc:
                log(event="discovery_error", error=str(exc))
            stopping.wait(60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
