"""Explicit fresh attempt for the already-backed-up first run, never a retry loop.

Uses the frozen, previously reviewed rescue helpers: full CPFS reread, guarded
pidfd close of the stopped old deriver, another full reread, exact-file reclaim.
Any failed guard ends the run. No ROS or recorder writes; no other session cleanup.
"""
import importlib.util
import json
import os
from pathlib import Path
import time


HERE = Path(__file__).resolve().parent
FROZEN = HERE / 'rescue_864de2b9' / 'code' / 'finish_rescue_migration.py'
AUDITS = HERE / 'rescue_followup_20260922'
RUN = 'realworld_run_20260922_105214_8aa9e716'


def main():
    AUDITS.mkdir(exist_ok=True)
    with (AUDITS / 'first_cleanup.started.json').open('x', encoding='utf-8') as stream:
        json.dump({'pid': os.getpid(), 'started_epoch': time.time(), 'run_id': RUN}, stream)
    spec = importlib.util.spec_from_file_location('frozen_rescue_controller', FROZEN)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    try:
        proof = helper.driver(RUN, AUDITS / 'first_fresh_preclose.json', '--verify-only')
        helper.close_first_export(proof, AUDITS / 'first_old_exporter_close.json')
        helper.driver(RUN, AUDITS / 'first_reclaim.json', '--apply')
        helper.emit('first_completed', run_id=RUN, ros_control_commands_issued=False)
        return 0
    except Exception as exc:
        helper.emit('manual_review_required', run_id=RUN, error_type=type(exc).__name__,
                    error=str(exc), automatic_reclaim_retry=False)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
