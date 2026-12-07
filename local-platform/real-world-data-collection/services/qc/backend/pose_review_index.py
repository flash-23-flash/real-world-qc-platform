"""Durable, validated review samples; the raw recording remains authoritative."""
import hashlib,json,os,sqlite3,uuid,zlib
from contextlib import closing
from pathlib import Path

VERSION=1
LIMIT=8*1024*1024

def binding(e):
    # An identical rebuild of the index is safe to reuse; a changed recording,
    # clock origin, index version or sampling algorithm gets a different key.
    m=e.meta
    return hashlib.sha256(json.dumps([VERSION,str(e.session),m['identity'],m['version'],
        m['time_zero_ns'],m['end_ns'],m['message_count']],sort_keys=True).encode()).hexdigest()

def location(e,tid,n):
    return e.index.parent/'pose-review-v1'/e.index.stem/(binding(e)+'-'+tid+'-'+str(n)+'.z')

def pack(value):
    if value.get('decode_errors')!=0:return None
    raw=json.dumps(value,allow_nan=False,separators=(',',':')).encode()
    return zlib.compress(raw,1) if len(raw)<=LIMIT else None

def unpack(blob,tid):
    if not blob or len(blob)>LIMIT:raise ValueError('oversized pose index')
    d=zlib.decompressobj();raw=d.decompress(blob,LIMIT+1)
    if len(raw)>LIMIT or not d.eof or d.unused_data:raise ValueError('invalid pose index')
    value=json.loads(raw)
    if value['topic_id']!=tid or value.get('decode_errors')!=0 or not isinstance(value['groups'],list):
        raise ValueError('invalid pose result')
    return value

def standard(tid,n):
    import re
    return n in (2000,4000) and isinstance(tid,str) and re.fullmatch('[a-f0-9]{16}',tid)

def read(e,tid,n):
    if not standard(tid,n):return None
    try:
        if e.meta.get('pose_review_version')==VERSION:
            with closing(e.db()) as db:
                row=db.execute('select result from pose_review where topic=? and sample_limit=?',(tid,n)).fetchone()
            if row:return unpack(row[0],tid)
        f=location(e,tid,n)
        if f.stat().st_size<=LIMIT:return unpack(f.read_bytes(),tid)
    except (KeyError,OSError,ValueError,zlib.error,sqlite3.DatabaseError):pass
    return None

def save(e,tid,n,value):
    if not standard(tid,n):return
    packed=pack(value)
    if packed is None:return
    f=location(e,tid,n);f.parent.mkdir(parents=True,exist_ok=True)
    tmp=f.with_suffix('.'+uuid.uuid4().hex+'.tmp')
    try:
        tmp.write_bytes(packed);os.replace(tmp,f)
    finally:tmp.unlink(missing_ok=True)

def wanted(e):
    with closing(e.db()) as db:
        ts=list(db.execute("select id from topics where kind='pose'"))
    return [(t[0],n) for t in ts for n in ((2000,4000) if e.duration>=3000 else (2000,))]

def embed(e):
    # The index is still private. Publish pose data in the same atomic rename.
    results=[]
    for tid,n in wanted(e):
        value=e._extract_trajectory(tid,n)
        packed=pack(value)
        if packed is not None:results.append((tid,n,packed))
    with closing(sqlite3.connect(e.index)) as db,db:
        db.execute('create table pose_review(topic text, sample_limit integer,result blob not null,primary key(topic,sample_limit))')
        db.executemany('insert into pose_review values(?,?,?)',results)
        db.execute('insert into meta values(?,?)',('pose_review_version',json.dumps(VERSION)))
def prepared(e,topic,n,auto):
    if e.meta.get('pose_review_version')==VERSION:return True
    if auto:
        if location(e,'complete',2000).is_file():return True
        # Whole checks/segment TAGs consume only odom and tracked_pose, never
        # arm controller poses. Missing arm previews must not block this lane.
        tids=getattr(e,'_review_nav_ids',None)
        if tids is None:
            with closing(e.db()) as db:
                tids=[tid for tid,name in db.execute("select id,topic from topics where kind='pose'") if name.rstrip('/').split('/')[-1] in ('odom','tracked_pose')]
            e._review_nav_ids=tids
        return bool(tids) and all(location(e,t,2000).is_file() and (e.duration<3000 or location(e,t,4000).is_file()) for t in tids)
    return standard(topic,int(n)) and location(e,topic,int(n)).is_file()
