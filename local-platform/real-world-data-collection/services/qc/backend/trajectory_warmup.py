"""Prepare fingerprint-bound pose samples off the scan and HTTP request threads."""
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore

_slots = BoundedSemaphore(9)
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='qc-trajectory-warmup')

def _prepare(session, cache):
    from timeline_index import Timeline, cache_path
    from trajectory_precheck import check_engine
    try:
        engine = Timeline(session, cache_path(cache, session))
        result = check_engine(engine)
        logging.getLogger(__name__).info('Trajectory prepared for %s: %s', session.name, result['status'])
    except Exception:
        logging.getLogger(__name__).exception('Could not precompute trajectory for %s', session.name)
    finally:
        _slots.release()

def schedule(session, cache):
    if _slots.acquire(blocking=False):
        try:
            return _pool.submit(_prepare, session, cache)
        except RuntimeError:
            _slots.release()
    return None
