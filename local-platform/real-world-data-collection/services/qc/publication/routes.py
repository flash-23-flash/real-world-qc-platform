from pathlib import Path
import re

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from qc_runtime import OSS_ROOT as BASE, OUTPUT, WORK, STORE

DB = STORE / "workflow.sqlite3"
CATEGORIES = ('vln-episodes-ex001', 'vln-episodes-ex002', 'dagger-vln-episodes-ex001', 'dagger-vln-episodes-ex002')

def category(robot, sid, episode=None, source=None):
    episode = episode or {}
    plan = episode.get("collection_task")
    plan = plan if isinstance(plan, dict) else {}
    parts=set(Path(source).parts) if source else set()
    dagger = (sid.lower().startswith('dagger') or any(str(v or '').strip().lower() == 'dagger' for v in (episode.get('task_type'), episode.get('task_category'), plan.get('category')))
              or bool(parts & {'dagger-ex001','dagger-ex002','dagger431'}))
    if re.fullmatch(r'ex002_[A-Za-z0-9]+', robot) or parts & {'vln-recordings-ex002','dagger-ex002'}:
        return CATEGORIES[3 if dagger else 1]
    if robot in {'0088','381','431','613','92','ex001_robot7','XREX21ZD2605060320'} or re.fullmatch(r'ex001_[A-Za-z0-9]+',robot) or parts & {'vln-recordings-ex001','dagger-ex001'}:
        return CATEGORIES[2 if dagger else 0]
    raise ValueError(f'No Episode destination configured for robot {robot}, session {sid}')
