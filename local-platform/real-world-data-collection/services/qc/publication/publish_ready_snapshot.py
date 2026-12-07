"""Build the publisher's manifest from the committed, approved QC jobs."""
from contextlib import closing
import hashlib
import json
import sqlite3


def snapshot(db,output_root):
    with closing(sqlite3.connect('file:'+str(db)+'?mode=ro',uri=True)) as con:
        con.row_factory=sqlite3.Row
        configured=con.execute("SELECT value FROM settings WHERE key='output_root'").fetchone()[0]
        if configured!=str(output_root):raise ValueError('Ready destination differs from committed workflow setting')
        records=[]
        for row in con.execute("SELECT j.id,j.session_id,j.output_json,j.payload_json FROM jobs j JOIN current_jobs c ON c.job_id=j.id WHERE c.status='succeeded' AND j.status='succeeded' ORDER BY j.id"):
            output=json.loads(row['output_json'] or '{}');payload=json.loads(row['payload_json'])
            datasets=output.get('datasets',output.get('segments',[]))
            if (payload.get('config',{}).get('export_schema')!='internnav-v2.1'
                    or output.get('export_schema')!='internnav-v2.1'
                    or output.get('training_ready') is not True or not datasets
                    or any(d.get('export_schema')!='internnav-v2.1' or d.get('training_ready') is not True for d in datasets)):
                continue
            records.append({'session_id':row['session_id'],'job_id':row['id'],**output})
    packed=json.dumps(records,sort_keys=True,separators=(',',':'),ensure_ascii=False)
    return records,hashlib.sha256(packed.encode()).hexdigest()
