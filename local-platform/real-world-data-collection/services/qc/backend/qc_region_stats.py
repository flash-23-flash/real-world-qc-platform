"""Regional display statistics derived from the current, date-filtered QC view."""
import json
import re,threading
from datetime import datetime,timezone
from pathlib import Path

from qc_runtime import STATE as STATE_ROOT, configured

STATE = configured('VLN_QC_REGIONAL_STATE', STATE_ROOT / 'shijiazhuang')
PREFIX='shijiazhuang_'
from qc_registered_robot_source import imported_rows as registered_rows, reference as registered_reference

def regional_reference(sid):
 match=re.fullmatch(r'shijiazhuang_(20\d{6})_\d{6}_[a-f0-9]{10}',sid)
 return 'raw/XREX21ZD2605060320/'+match[1]+'/'+sid if match else None

def imported_rows():
 rows=[]
 try:
  value=json.loads((STATE/'import_catalog.json').read_text())
  candidates=value.get('sessions',[])
  if value.get('schema')=='shijiazhuang-display/1' and isinstance(candidates,list) and len(candidates)<=20000:
   rows=[r for r in candidates if isinstance(r,dict) and regional_reference(r.get('id','')) and r.get('robot_id')=='XREX21ZD2605060320']
 except (OSError,ValueError,KeyError,TypeError):pass
 return rows+registered_rows()

def merge_imported(rows):
 # Display metadata only; opening/scan/submission still resolves live sources.
 merged={r['id']:r for r in rows}
 for row in imported_rows():merged[row['id']]=row
 return list(merged.values())

def start_regional_scans(catalog,scans):
 stop=threading.Event()
 def run():
  while not stop.is_set():
   for row in imported_rows():
    if stop.is_set():break
    try:
     sid=row['id'];session=catalog.sources.resolve(regional_reference(sid) or registered_reference(row),sid)
     scans.submit(sid,'full',automatic=True,_session=session)
    except Exception as exc:print('Regional scan pending: '+row['id']+' '+type(exc).__name__,flush=True)
   stop.wait(60)
 threading.Thread(target=run,name='shijiazhuang-scan-discovery',daemon=True).start()
 return stop

def summarize(analytics, board, state_root=STATE):
 rows=[r for r in analytics.get('records',[]) if str(r.get('id','')).startswith(PREFIX)]
 all_rows=[r for r in board.get('assignments',[]) if str(r.get('id','')).startswith(PREFIX)]
 daily={}
 def empty():return dict(records=0,duration_s=0,bytes=0,approved=0,rejected=0,pending=0,converted=0)
 totals=empty()
 board_rows={r['id']:r for r in all_rows}
 for row in rows:
  date=row.get('recorded_date') or '日期未知';day=daily.setdefault(date,empty())
  review=row.get('annotation_status');status='approved' if review=='approved' else 'rejected' if review=='rejected' else 'pending'
  for target in (totals,day):
   target['records']+=1;target['duration_s']+=float(row.get('duration_s') or 0)
   target['bytes']+=int(board_rows.get(row['id'],{}).get('size_bytes') or 0)
   target[status]+=1;target['converted']+=int(row.get('conversion_status')=='succeeded')
 sync={};source_count=None;batches=[]
 try:
  inventory=json.loads((state_root/'inventory.json').read_text())
  grouped={}
  for obj in inventory['objects']:
   name=obj['key'].split('/')[-3];grouped[name]=grouped.get(name,0)+1
  source_count=len(inventory['objects']);batches=[{'name':k,'records':v} for k,v in sorted(grouped.items())]
  sync=json.loads((state_root/'sync_status.json').read_text())
 except (OSError,ValueError,KeyError):pass
 updated=sync.get('updated_at');age=None
 try:age=(datetime.now(timezone.utc)-datetime.fromisoformat(updated)).total_seconds()
 except (TypeError,ValueError):pass
 return {'id':'shijiazhuang','label':'石家庄','robot_id':'XREX21ZD2605060320',
         'timezone':'Asia/Shanghai','date_basis':'recorded_at','summary':totals,
         'daily':[{'date':date,**values} for date,values in sorted(daily.items(),reverse=True)],
         'available_all_dates':len(all_rows),'source_total_all_dates':source_count,'batches':batches,
         'sync':{'updated_at':updated,'stale':age is None or age>900,'interval_seconds':300,
                 'failed':sum(x.get('status')=='failed' for x in sync.get('results',[]))},
         'filters':analytics.get('filters',{})}
