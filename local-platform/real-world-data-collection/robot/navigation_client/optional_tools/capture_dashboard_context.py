#!/usr/bin/env python3
"""Poll the 8092 dashboard while a ROS bag records target-filter inputs.

This helper is deliberately ROS-independent.  It records the dashboard state on
every poll and stores every distinct planning result, including the full Nav2
raw path when it is available.  It never calls a mutating HTTP endpoint.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import signal
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


STOP_REQUESTED = False


def request_stop(_signum: int, _frame: Any) -> None:
    global STOP_REQUESTED
    STOP_REQUESTED = True


def fetch_json(base_url: str, endpoint: str, timeout_s: float) -> Any:
    url = base_url.rstrip("/") + endpoint
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        return json.load(response)


def canonical_hash(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def atomic_json(path: Path, value: Any) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only polling of 8092 state and plan endpoints."
    )
    parser.add_argument("--dashboard-url", default="http://127.0.0.1:8092")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--interval-s", type=float, default=0.5)
    parser.add_argument("--timeout-s", type=float, default=1.0)
    parser.add_argument(
        "--once", action="store_true", help="poll once and exit"
    )
    parser.add_argument(
        "--require-raw-plan",
        action="store_true",
        help="fail unless the latest plan contains at least two raw path points",
    )
    args = parser.parse_args()

    if args.interval_s <= 0:
        raise SystemExit("--interval-s must be positive")
    if args.timeout_s <= 0:
        raise SystemExit("--timeout-s must be positive")

    output_dir = Path(args.output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    context_path = output_dir / "dashboard_context.jsonl"
    plan_history_path = output_dir / "plan_history.jsonl"
    latest_plan_path = output_dir / "plan_latest.json"

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    last_plan_hash: str | None = None
    if latest_plan_path.exists():
        try:
            previous = json.loads(latest_plan_path.read_text(encoding="utf-8"))
            last_plan_hash = str(previous.get("sha256") or "") or None
        except (OSError, ValueError):
            pass
    sequence = 0
    exit_status = 0
    with context_path.open("a", encoding="utf-8", buffering=1) as context_file, \
            plan_history_path.open("a", encoding="utf-8", buffering=1) as plan_file:
        while not STOP_REQUESTED:
            started = time.time()
            row: dict[str, Any] = {
                "sequence": sequence,
                "captured_at": started,
                "dashboard_url": args.dashboard_url,
            }
            errors: dict[str, str] = {}
            state_ok = False
            raw_plan_ok = False
            try:
                row["state"] = fetch_json(
                    args.dashboard_url, "/api/state", args.timeout_s
                )
                state_ok = isinstance(row["state"], dict)
            except (OSError, ValueError, urllib.error.URLError) as exc:
                errors["state"] = repr(exc)
            try:
                plan = fetch_json(
                    args.dashboard_url, "/api/plan/latest", args.timeout_s
                )
                row["plan_summary"] = {
                    "ok": plan.get("ok") if isinstance(plan, dict) else None,
                    "backend": plan.get("backend") if isinstance(plan, dict) else None,
                    "map_id": plan.get("map_id") if isinstance(plan, dict) else None,
                    "planned_at": plan.get("planned_at") if isinstance(plan, dict) else None,
                    "raw_count": (
                        (plan.get("raw_path") or {}).get("count")
                        if isinstance(plan, dict) else None
                    ),
                }
                raw_path = plan.get("raw_path") if isinstance(plan, dict) else None
                raw_plan_ok = bool(
                    isinstance(raw_path, dict)
                    and int(raw_path.get("count") or 0) >= 2
                    and len(raw_path.get("points") or []) >= 2
                    and not plan.get("fallback")
                )
                plan_hash = canonical_hash(plan)
                if plan_hash != last_plan_hash:
                    plan_record = {
                        "captured_at": time.time(),
                        "sha256": plan_hash,
                        "plan": plan,
                    }
                    plan_file.write(
                        json.dumps(plan_record, ensure_ascii=False, separators=(",", ":"))
                        + "\n"
                    )
                    atomic_json(latest_plan_path, plan_record)
                    last_plan_hash = plan_hash
            except (OSError, ValueError, urllib.error.URLError) as exc:
                errors["plan"] = repr(exc)
            if errors:
                row["errors"] = errors
            context_file.write(
                json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
            sequence += 1
            if args.once:
                if not state_ok:
                    exit_status = 2
                elif args.require_raw_plan and not raw_plan_ok:
                    exit_status = 3
                break
            remaining = args.interval_s - (time.time() - started)
            if remaining > 0:
                time.sleep(remaining)

    return exit_status


if __name__ == "__main__":
    raise SystemExit(main())
