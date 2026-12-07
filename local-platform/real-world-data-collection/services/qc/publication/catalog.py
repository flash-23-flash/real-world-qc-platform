import sys,time,json,hashlib,os,fcntl
from pathlib import Path
from datetime import datetime,timezone
from routes import *
from upload import bucket,key
from publish_ready_snapshot import snapshot
from internnav_contract import common_training_capabilities

def run():
    WORK.mkdir(parents=True,exist_ok=True)
    lock=(WORK/'catalog.lock').open('a');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    last=None
    while True:
        try:
            rows,basis=snapshot(DB,OUTPUT)
            if basis!=last:
                grouped={cat:[] for cat in CATEGORIES}
                for row in rows:
                    if row.get('storage_backend')=='oss':
                        cat=Path(row['path']).relative_to(BASE).parts[0]
                        grouped[cat].append(row)
                def manifest(items):
                    return {'schema':'qc-approved-episodes/1','updated_at':datetime.now(timezone.utc).isoformat(),'export_schema':'internnav-v2.1','raw_read_only':True,'recordings':items,'publication_basis':'committed_workflow_snapshot','training_ready':bool(items),'training_capabilities':common_training_capabilities(items),'training_readiness_scope':'declared_capabilities_only','committed_snapshot_sha256':hashlib.sha256(json.dumps(items,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()}
                if snapshot(DB,OUTPUT)[1]!=basis:continue
                for cat,items in grouped.items():
                    bucket().put_object(key(BASE/cat/'ready_after_cutover.json'),json.dumps(manifest(items),ensure_ascii=False).encode())
                tmp=WORK/'combined.tmp';tmp.write_text(json.dumps(manifest(rows),ensure_ascii=False));os.replace(tmp,WORK/'combined.json');last=basis
            status={'updated':time.time(),'records':len(rows),'state':'ok','basis':basis}
        except Exception as exc:status={'updated':time.time(),'state':'retry','error':repr(exc)}
        (WORK/'catalog_status.json').write_text(json.dumps(status))
        time.sleep(15)
if __name__=='__main__':run()
