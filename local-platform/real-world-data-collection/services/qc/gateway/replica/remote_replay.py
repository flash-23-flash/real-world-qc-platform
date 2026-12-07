"""On-demand, read-only MCAP block access; originals remain on CPFS."""
import io,os,json,hashlib,sqlite3,threading,time,struct,uuid
from collections import OrderedDict
from pathlib import Path
import urllib.request
import timeline_index as ti
from contextlib import closing
from replay_io import HOT_BLOCKS, prefetch_records, SessionCache, CHUNKS, IMAGES
from replica_config import CACHE_ROOT as BASE, TOKEN_FILE, EXPORT_PORT
TOKEN = TOKEN_FILE.read_text(encoding='utf-8').strip()
if not TOKEN:
    raise ValueError('Replica export token must be non-empty')
BLOCK=2*1024*1024
def fetch(path,headers=None):
    return urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{EXPORT_PORT}'+path,headers={'Authorization':'Bearer '+TOKEN,**(headers or {})}),timeout=90)
class Inventory:
    def __init__(self):self.lock=threading.Lock();self.when=0;self.sessions={};self.rows={}
    def get(self,sid):
        with self.lock:
            if time.monotonic()-self.when>60 or sid not in self.sessions:
                with fetch('/inventory') as r:v=json.load(r)
                self.sessions={s['id']:s for s in v['sessions']};rows={}
                for row in v['files']:
                    if row['session']:rows.setdefault(row['session'],[]).append(row)
                self.rows=rows;self.when=time.monotonic()
            return self.sessions[sid],self.rows[sid]
INVENTORY=Inventory()
class RemoteFile:
    def __init__(self,row):self.row=row;self.pos=0;self.key=hashlib.sha256(f"{row['source']}:{row['size']}:{row['mtime_ns']}".encode()).hexdigest();self.memory={}
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def seek(self,offset,whence=0):
        self.pos=offset if whence==0 else self.pos+offset if whence==1 else self.row['size']+offset
        if self.pos<0:raise ValueError('negative offset')
        return self.pos
    def block(self,n):
        if n in self.memory:return self.memory[n]
        data=HOT_BLOCKS.load((self.key,n),lambda:self._load_block(n))
        self.memory[n]=data
        return data
    def _load_block(self,n):
        if n in self.memory:return self.memory[n]
        start=n*BLOCK;end=min(self.row['size'],start+BLOCK)-1;size=end-start+1
        p=BASE/'blocks'/self.key/f'{n}.bin';p.parent.mkdir(parents=True,exist_ok=True)
        if p.exists() and p.stat().st_size==size:data=p.read_bytes()
        else:
            with fetch('/file/'+self.row['id'],{'Range':f'bytes={start}-{end}'}) as r:
                if r.status!=206 or r.headers.get('Content-Range')!=f"bytes {start}-{end}/{self.row['size']}":raise ValueError('invalid range response')
                if int(r.headers['X-Source-Mtime-Ns'])!=self.row['mtime_ns']:raise ValueError('source changed')
                data=r.read(size+1)
            if len(data)!=size:raise ValueError('truncated source block')
            tmp=p.with_name(p.name+'.'+uuid.uuid4().hex+'.tmp');tmp.write_bytes(data);tmp.replace(p)
        self.memory[n]=data
        return data
    def read(self,n=-1):
        if n<0:n=self.row['size']-self.pos
        n=min(n,self.row['size']-self.pos)
        if n>ti.MAX_RECORD+9:raise ValueError('unbounded raw read forbidden')
        parts=[]
        while n>0:
            block=self.block(self.pos//BLOCK);off=self.pos%BLOCK;piece=block[off:off+n]
            if not piece:break
            parts.append(piece);self.pos+=len(piece);n-=len(piece)
        return b''.join(parts)
class RemoteTimeline(ti.Timeline):
    def __init__(self,session,rows):
        self.session=Path(session['source']);self.lock=threading.RLock();self.chunks=ti.ByteLRU(64*1024*1024);self.images=ti.ByteLRU(16*1024*1024)
        self.factories={};self.info_cache=None;self.trajectory_cache=OrderedDict();self.sample_metadata=OrderedDict()
        self.remote = {r['source']: r for r in rows}
        self.remote.update({r['logical_source']: r for r in rows if r.get('logical_source')})
        row=next(r for r in rows if r['group']=='index')
        self.index=BASE/'remote-index'/f"{row['id']}-{row['size']}-{row['mtime_ns']}.sqlite3";self.index.parent.mkdir(parents=True,exist_ok=True)
        if not self.index.exists():
            tmp=self.index.with_name(self.index.name+'.'+uuid.uuid4().hex+'.tmp')
            try:
                with fetch('/file/'+row['id']) as response,tmp.open('wb') as out:
                    if int(response.headers['X-Source-Mtime-Ns'])!=row['mtime_ns']:raise ValueError('index source changed')
                    while b:=response.read(4*1024*1024):out.write(b)
                if tmp.stat().st_size!=row['size']:raise ValueError('truncated index')
                tmp.replace(self.index)
            finally:
                if tmp.exists():tmp.unlink()
        with self.db() as db:
            self.meta={r[0]:json.loads(r[1]) for r in db.execute('SELECT key,value FROM meta')}
            if self.meta.get('version')!=ti.VERSION or not self.meta.get('complete'):raise ValueError('incomplete index')
            self.files={r['id']:dict(r) for r in db.execute('SELECT * FROM files')}
        expected=[]
        for file in self.files.values():
            p=Path(file['path']);rel=p.relative_to(self.session);remote=self.remote[str(p)]
            if (file['size'],file['mtime_ns'])!=(remote['size'],remote['mtime_ns']):raise ValueError('index/source identity mismatch')
            expected.append(dict(path=rel.as_posix(),size=remote['size'],mtime_ns=remote['mtime_ns']))
        if sorted(expected,key=lambda x:x['path'])!=sorted(self.meta['identity'],key=lambda x:x['path']):raise ValueError('index identity mismatch')
        self.zero=self.meta['time_zero_ns'];self.duration=max(0.,(self.meta['end_ns']-self.zero)/ti.NS)
        self.chunks=SessionCache(self.index.name,CHUNKS);self.images=SessionCache(self.index.name,IMAGES)
    def cached_sample(self, topic, row, t):
        if row is None or topic['kind'] not in {'image','depth'}:return None
        value=self.sample_metadata.get(row['id'])
        if value is None or self.images.get(row['id']) is None:return None
        self.sample_metadata.move_to_end(row['id'])
        return dict(value,age_s=max(0,t-value['t']))

    def _sample(self, db, topic, row, t):
        cached=self.cached_sample(topic,row,t)
        if cached is not None:return cached
        value=super()._sample(db,topic,row,t)
        if value.get('status')=='ok' and value.get('image_url'):
            self.sample_metadata[row['id']]=dict(value)
            while len(self.sample_metadata)>256:self.sample_metadata.popitem(last=False)
        return value

    def snapshot(self, t, tids):
        t=self.seconds(t);tids=list(dict.fromkeys(tids))
        if not 1<=len(tids)<=24:raise ValueError('select 1..24 topics per snapshot')
        ns=self.zero+round(t*ti.NS)
        with self.lock,closing(self.db()) as db:
            selected=[];records={};files={}
            for tid in tids:
                topic=self._topic(db,tid)
                row=db.execute('SELECT * FROM messages WHERE topic_id=? AND t_ns<=? ORDER BY t_ns DESC,id DESC LIMIT 1',(tid,ns)).fetchone()
                selected.append((topic,row))
                if row is not None and self.cached_sample(topic,row,t) is None:
                    fid=row['file_id'];offset=row['chunk_offset'] if row['chunk_offset']>=0 else row['record_offset']
                    if row['chunk_offset']<0 or self.chunks.get((fid,offset)) is None:
                        if fid not in files:files[fid]=RemoteFile(self.remote[self.files[fid]['path']])
                        records[(fid,offset)]=(files[fid],offset)
            prefetch_records(list(records.values()),BLOCK,ti.MAX_RECORD)
            samples=[self._sample(db,topic,row,t) for topic,row in selected]
        return {'t':t,'duration_s':self.duration,'clock':'bag_log_time','samples':samples}

    def trajectory(self, tid, limit=2000):
        # Pose messages are interleaved with large images in MCAP chunks.
        # Extract beside CPFS, transfer only compact points, compute tags here.
        from compact_poses import trajectory
        return trajectory(self.session.name, self.index.name, tid, limit)
    def _message(self,db,row):
        fid,coff,off=row['file_id'],row['chunk_offset'],row['record_offset'];file=self.files[fid];source=self.remote[file['path']]
        if coff<0:
            with RemoteFile(source) as f:op,data=ti.record_at(f,off)
        else:
            key=(fid,coff);raw=self.chunks.get(key)
            if raw is None:
                with RemoteFile(source) as f:op,data=ti.record_at(f,coff)
                if op!=6:raise ValueError('invalid chunk pointer')
                raw=ti.unpack_chunk(data);self.chunks.put(key,raw)
            op,size=struct.unpack_from('<BQ',raw,off)
            if size>ti.MAX_RECORD or off+9+size>len(raw):raise ValueError('invalid message pointer')
            data=raw[off+9:off+9+size]
        if op!=5:raise ValueError('not a message')
        message=ti.Message.read(ti.ReadDataStream(io.BytesIO(data)),len(data))
        channel=db.execute('SELECT * FROM channels WHERE file_id=? AND id=?',(fid,message.channel_id)).fetchone()
        if not channel or channel['topic_id']!=row['topic_id'] or message.log_time!=row['t_ns']:raise ValueError('message index mismatch')
        sr=db.execute('SELECT * FROM schemas WHERE file_id=? AND id=?',(fid,channel['schema_id'])).fetchone()
        schema=ti.Schema(id=sr['id'],name=sr['name'],encoding=sr['encoding'],data=sr['data']) if sr else None
        factory=self.factories.setdefault(fid,ti.DecoderFactory());decoder=factory.decoder_for(channel['encoding'],schema)
        if decoder is None:raise NotImplementedError('unsupported serialization')
        return decoder(message.data),message
engines=OrderedDict();locks={};guard=threading.Lock()
pending=set();retry_after={}
def ready_engine(sid):
    with guard:
        if sid in engines:engines.move_to_end(sid);return engines[sid]
        if sid not in pending and time.monotonic()>retry_after.get(sid,0):
            pending.add(sid)
            def warm():
                try:engine(sid);print('REMOTE_READY',sid,flush=True)
                except Exception as e:
                    with guard:retry_after[sid]=time.monotonic()+30
                    print('REMOTE_WARM_RETRY',sid,type(e).__name__,flush=True)
                finally:
                    with guard:pending.discard(sid)
            threading.Thread(target=warm,daemon=True).start()
    raise LookupError('on-demand index warming; use authoritative reader temporarily')
def trim_cache():
    while True:
        time.sleep(120)
        for folder,budget in [('blocks',32*1024**3),('remote-index',16*1024**3),('poses',256*1024**2)]:
            try:
                root=(BASE/folder).resolve();files=[]
                with guard:active={e.index for e in engines.values()}
                for p in root.rglob('*'):
                    if p.is_file() and not p.is_symlink() and not p.name.endswith('.tmp'):
                        st=p.stat();files.append((st.st_mtime,st.st_size,p))
                total=sum(x[1] for x in files)
                for _,size,p in sorted(files):
                    if total<=budget:break
                    if p in active:continue
                    if p.resolve().is_relative_to(root):p.unlink(missing_ok=True);total-=size
            except OSError:pass
def engine(sid):
    with guard:
        if sid in engines:engines.move_to_end(sid);return engines[sid]
        lock=locks.setdefault(sid,threading.Lock())
    with lock:
        with guard:
            if sid in engines:return engines[sid]
        session,rows=INVENTORY.get(sid);value=RemoteTimeline(session,rows)
        with guard:
            while len(engines)>=32:engines.popitem(last=False)
            engines[sid]=value
        return value
threading.Thread(target=trim_cache,daemon=True).start()
