"""Cheap display-only integration. Never touches CPFS or changes QC eligibility."""
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path

from qc_runtime import POINTNAV

STATUS = POINTNAV / 'status.json'
PUBLIC_FIELDS=('source','job_id','session_id','segment_id','state','output','frames','usable_visible',
               'usable_fallback','coverage','error','finished_at','started_at')

def snapshot(path=None):
    try:
        data=json.loads(Path(path or STATUS).read_text(encoding='utf-8'))
        if data.get('schema')!='qc-pointnav-status/1':raise ValueError('Unknown label status schema')
        age=(datetime.now(timezone.utc)-datetime.fromisoformat(data['heartbeat'])).total_seconds()
        return data,0<=age<120 and data.get('state')=='running'
    except (OSError,ValueError,KeyError,TypeError):return {},False

def decorate(board,analytics=None,status_path=None):
    state,live=snapshot(status_path);items=state.get('items',{});assignments=[];by_session={}
    for row in board.get('assignments',[]):
        labels=[];conversion=row.get('conversion') or {}
        if conversion.get('status')=='succeeded' and row.get('annotation_status')!='rejected':
            output=conversion.get('output') or {}
            if isinstance(output,dict):
                for dataset in output.get('datasets',[]):
                    if dataset.get('task_type')!='PointNav':continue
                    item=items.get(dataset.get('path'))
                    if not item or item.get('job_id')!=conversion.get('job_id'):
                        item={'state':'queued','source':dataset.get('path'),'segment_id':dataset.get('segment_id'),
                              'session_id':row.get('session_id'),'job_id':conversion.get('job_id')}
                    labels.append({k:item[k] for k in PUBLIC_FIELDS if k in item})
        by_session[row.get('session_id',row.get('id',''))]=labels
        assignments.append({**row,'pointnav_auto_labels':labels})
    result=dict(analytics if analytics is not None else board)
    if analytics is None:
        result['assignments']=assignments;selected=list(by_session)
    else:
        result['records']=[{**r,'pointnav_auto_labels':by_session.get(r['id'],[])} for r in analytics.get('records',[])]
        selected=[r['id'] for r in result['records']]
    selected_items=[item for sid in selected for item in by_session.get(sid,[])]
    counts=Counter(item['state'] for item in selected_items)
    done=[item for item in selected_items if item['state']=='completed']
    result['pointnav_auto_labeling']={'enabled':True,'worker_live':live,'heartbeat':state.get('heartbeat'),
        'worker_state':state.get('state','unavailable'),'error':state.get('error'),'recipe':state.get('recipe'),
        'total':len(selected_items),'counts':dict(counts),'scope':'current_recording_filter',
        'frames':sum(item.get('frames',0) for item in done),
        'usable_visible':sum(item.get('usable_visible',0) for item in done),
        'usable_fallback':sum(item.get('usable_fallback',0) for item in done)}
    return result
