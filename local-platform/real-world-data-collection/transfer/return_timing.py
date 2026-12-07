"""Observed, restart-safe return timings; informational, never deletion authority.

Processing time is monotonic elapsed time while a worker handles this session,
not CPU time or network-only time. Idle polling gaps and process downtime are
excluded. A hard crash can lose the interval since the last persisted update.
Old records are explicitly partial: missing historical times are never guessed.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import math
import time

SCHEMA = 'vln-return-timing-1'


def _timestamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _epoch(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _duration(start, end):
    first, last = _epoch(start), _epoch(end)
    return round(last - first, 6) if first is not None and last is not None and last >= first else None


def _finite_number(value, default=0.0):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) and result >= 0 else default


class ReturnTiming:
    def __init__(self, previous=None, *, historical=False, wall_clock=None, monotonic_clock=None):
        self.wall = wall_clock or time.time
        self.mono = monotonic_clock or time.monotonic
        self.last_mono = self.mono()
        previous = previous if isinstance(previous, dict) else {}
        saved = previous.get('timing')
        if isinstance(saved, dict) and saved.get('schema_version') == SCHEMA:
            self.data = copy.deepcopy(saved)
        else:
            self.data = {
                'schema_version': SCHEMA,
                'observed_from_at': _timestamp(self.wall()),
                'history_incomplete': bool(historical),
                'processing_elapsed_s': 0.0,
                'processing_time_definition': 'observed worker handling time; excludes idle polling and downtime; not CPU/network-only time',
                'stages': {}, 'milestones': {},
            }
        # A process restart creates an unobserved wall-clock gap even when a
        # prior timing object exists. Keep that fact sticky for consumers.
        self.data['history_incomplete'] = bool(self.data.get('history_incomplete') or historical)
        if not isinstance(self.data.get('stages'), dict):
            self.data['stages'] = {}
        if not isinstance(self.data.get('milestones'), dict):
            self.data['milestones'] = {}
        self.data['processing_elapsed_s'] = _finite_number(self.data.get('processing_elapsed_s'))
        self.stage = self.data.get('stage') if isinstance(self.data.get('stage'), str) else None

    def _tick(self):
        current = self.mono()
        elapsed = max(0.0, current - self.last_mono)
        self.last_mono = current
        if not math.isfinite(elapsed):
            elapsed = 0.0
        self.data['processing_elapsed_s'] = _finite_number(self.data.get('processing_elapsed_s')) + elapsed
        if self.stage in self.data['stages']:
            row = self.data['stages'][self.stage]
            if not isinstance(row, dict):
                row = self.data['stages'][self.stage] = {'first_observed_at': _timestamp(self.wall()), 'entries': 0}
            row['processing_elapsed_s'] = _finite_number(row.get('processing_elapsed_s')) + elapsed

    def transition(self, stage):
        self._tick()
        changed = stage != self.stage
        timestamp = _timestamp(self.wall())
        if changed:
            if self.stage in self.data['stages']:
                self.data['stages'][self.stage]['last_left_at'] = timestamp
            self.stage = stage
            self.data.update(stage=stage, stage_started_at=timestamp)
            row = self.data['stages'].setdefault(stage, {
                'first_observed_at': timestamp, 'processing_elapsed_s': 0.0, 'entries': 0,
            })
            if not isinstance(row, dict):
                row = self.data['stages'][stage] = {
                    'first_observed_at': timestamp, 'processing_elapsed_s': 0.0, 'entries': 0,
                }
            row['entries'] += 1
            row['last_entered_at'] = timestamp
        self.data['stages'][stage]['last_observed_at'] = timestamp
        return changed

    def mark(self, name, value=None):
        """First observation only; callers name observed vs source-clock facts."""
        self.data['milestones'].setdefault(name, value if value is not None else _timestamp(self.wall()))

    def recording_ended(self, value):
        if _epoch(value) is not None:
            self.data.setdefault('recording_ended_at', value)

    def cpfs_receipt_verified(self, verified_at):
        self.mark('cpfs_receipt_verified_observed_at')
        # This time is supplied by the independently verified signed receipt.
        # It is NOT the robot's time when the receipt was noticed.
        if _epoch(verified_at) is not None:
            self.data.setdefault('cpfs_verified_at', verified_at)
            self.data['cpfs_verified_time_source'] = 'signed_cpfs_receipt; remote clock'
        self.data['cross_host_duration_note'] = 'stop_to_cpfs_verified_s requires synchronized robot and CPFS clocks'

    def snapshot(self):
        self._tick()
        result = copy.deepcopy(self.data)
        timestamp = _timestamp(self.wall())
        marks = result['milestones']
        finished = marks.get('cleaned_observed_at')
        result['pipeline_observed_elapsed_s'] = _duration(result['observed_from_at'], finished or timestamp)
        result['stage_elapsed_s'] = _duration(result.get('stage_started_at'), finished or timestamp)
        if finished:
            result['pipeline_finished_observed_at'] = finished
        if result.get('recording_ended_at'):
            for field, end in (
                ('stop_to_minio_commit_s', marks.get('minio_commit_completed_observed_at') or marks.get('minio_commit_completed_at')),
                ('stop_to_minio_observed_s', marks.get('minio_complete_observed_at')),
                ('stop_to_cpfs_verified_s', result.get('cpfs_verified_at')),
                ('stop_to_cpfs_observed_s', marks.get('cpfs_receipt_verified_observed_at')),
                ('stop_to_cleaned_observed_s', finished),
            ):
                if end is not None:
                    result[field] = _duration(result['recording_ended_at'], end)
            if result.get('cpfs_verified_at') and result.get('stop_to_cpfs_verified_s') is None:
                result['cross_host_clock_order_invalid'] = True
        return result
