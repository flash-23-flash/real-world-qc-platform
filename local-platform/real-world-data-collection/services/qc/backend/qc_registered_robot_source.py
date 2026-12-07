"""Display discovery for explicitly registered robots after archive verification."""
import json
import os
import re
from pathlib import Path

def _registry():
    path = os.environ.get("VLN_QC_ROBOTS_FILE")
    if not path:
        return []
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    robots = data["robots"]
    if not isinstance(robots, list):
        raise ValueError("Expected robots array in VLN_QC_ROBOTS_FILE")
    known = set()
    for item in robots:
        robot = item["robot_id"]
        if (not isinstance(robot, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", robot)
                or robot in known or not all(isinstance(item.get(k), str) for k in ("host", "model"))
                or not Path(item["catalog"]).is_absolute()):
            raise ValueError("Invalid or duplicate QC robot registration")
        known.add(robot)
    return robots


def registered_robots():
    return [{k: item[k] for k in ("robot_id", "host", "model")} for item in _registry()]


def reference(row, known=None):
    robot=row.get('robot_id')
    if known is None:
        known = {r['robot_id'] for r in registered_robots()}
    if robot not in known:return None
    sid=row.get('id','');date=row.get('source_date','')
    if not isinstance(sid,str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}',sid):return None
    if not isinstance(date,str) or sid in {'.','..'} or not re.fullmatch(r'20\d{2}-\d{2}-\d{2}',date):return None
    return 'raw/'+robot+'/'+date+'/'+sid

def imported_rows():
    rows=[]
    for entry in _registry():
        robot, path = entry["robot_id"], Path(entry["catalog"])
        try:
            data=json.loads(path.read_text())
            if data.get('schema')!='vln-registered-robot-catalog/1' or data.get('robot_id')!=robot:continue
            candidates=data.get('sessions')
            if not isinstance(candidates,list) or len(candidates)>20000:continue
            rows.extend(r for r in candidates if isinstance(r,dict) and r.get('robot_id')==robot and reference(r, {robot}) and r.get('status')=='ready')
        except (OSError,ValueError,TypeError):continue
    return rows
