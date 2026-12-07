"""Live DAgger return admission; never edits signed recording payloads."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path

SCHEMA = 'vln-return-policy-1'


def is_dagger(episode):
    plan = episode.get('collection_task') or {}
    if not isinstance(plan, dict):
        plan = {}
    return any(str(value or '').lower() == 'dagger' for value in
               (episode.get('task_category'), episode.get('task_type'), plan.get('category')))


def epoch(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except ValueError:
        return None


def hold_reason(session, output, pipeline_root, episode, previous):
    """Return None to keep the established automatic-return pipeline."""
    if not is_dagger(episode):
        return None
    policy_path = Path(pipeline_root) / 'return_policy.json'
    if not policy_path.exists():
        # Persist an already established hold even if configuration is lost.
        return previous.get('note', 'DAgger local-only policy retained') if previous.get('state') == 'local_only' else None
    try:
        if policy_path.is_symlink():
            raise ValueError('symlinked return policy')
        policy = json.loads(policy_path.read_text(encoding='utf-8'))
        if (policy.get('schema_version') != SCHEMA or
                policy.get('dagger_mode') != 'local_only' or
                os.path.abspath(policy.get('output_root', '')) != os.path.abspath(str(output))):
            raise ValueError('invalid return policy identity')
        relative = Path(session).relative_to(Path(output)).as_posix()
        for key in ('existing_dagger_sessions', 'manual_release_sessions'):
            values = policy.get(key, [])
            if not isinstance(values, list):
                raise ValueError('session allowlist must be an array')
            if any(not isinstance(value, str) or not value or '\\' in value
                   or value.startswith('/') or any(part in ('', '.', '..') for part in value.split('/'))
                   for value in values):
                raise ValueError('invalid relative session path')
        if relative in policy.get('existing_dagger_sessions', []):
            return None
        # An explicitly released session may be returned later by an operator.
        if relative in policy.get('manual_release_sessions', []):
            return None
        if previous.get('state') == 'local_only':
            return previous.get('note') or 'DAgger local-only policy retained'
        cutoff = epoch(policy.get('effective_at'))
        if cutoff is None:
            raise ValueError('invalid policy activation time')
        started = epoch(episode.get('started_at'))
        if started is not None and started <= cutoff:
            return None
        return 'DAgger 仅保存在本地，已暂停自动回传；后续需手动放行。'
    except (ValueError, TypeError, AttributeError, OSError):
        # A malformed policy must not accidentally upload new DAgger data.
        return 'DAgger 回传策略配置异常，安全保留在本地，等待检查。'


def hold_local_dagger(session, output, pipeline_root, *, read_json, atomic_json, lease_factory):
    """Both upload and receipt/cleanup lanes call this before network access."""
    episode = read_json(session / 'episode.json', {})
    previous = read_json(session / 'return_status.json', {})
    reason = hold_reason(session, output, pipeline_root, episode, previous)
    if reason is None:
        return False
    lease = lease_factory(session)
    try:
        lease.acquire()
    except BlockingIOError:
        return True
    try:
        # Re-read under the same lease used by upload and verified cleanup.
        previous = read_json(session / 'return_status.json', {})
        episode = read_json(session / 'episode.json', {})
        reason = hold_reason(session, output, pipeline_root, episode, previous)
        if reason is None:
            return False
        if previous.get('state') == 'cleaned':
            return True
        if previous.get('state') != 'local_only' or previous.get('note') != reason:
            held = dict(previous)
            held.update(state='local_only', session_id=session.name,
                        updated_at=datetime.now(timezone.utc).isoformat(),
                        automatic_return=False, local_retention=True, note=reason)
            atomic_json(session / 'return_status.json', held)
        return True
    finally:
        lease.release()
