"""Loopback-only, authenticated, read-only file export for the Node2 migration."""
import hashlib,json,os,sys,threading,time,sqlite3,secrets
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit
BASE=Path(os.environ['VLN_QC_REPLICA_EXPORT_DIR']).resolve()
CONFIG=json.loads((BASE/'config.json').read_text())
TOKEN=(BASE/'token').read_text().strip()
if not TOKEN:
    raise ValueError("Replica export token must be non-empty")
CODE = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(CODE))
REPLICA_ROOT = Path(CONFIG['replica_root'])
if not REPLICA_ROOT.is_absolute():
    raise ValueError("replica_root must be the absolute path on the replay host")
os.environ['VLN_RECORDING_SOURCES_CONFIG']=CONFIG['sources']
from recording_sources import RecordingSources
from timeline_index import cache_path
from verified_relocations import historical_session,file_identity
sources=RecordingSources(CONFIG['root'])
lock=threading.Lock();inventory={};document={};errors=[]
def target(path):return 'mirror/'+str(path).lstrip('/')
def row(path,dest,group,sid='',session=None,logical_path=None):
    path=Path(path);st=path.stat()
    logical=Path(logical_path) if logical_path is not None else path
    fid=hashlib.sha256(str(logical).encode()).hexdigest()
    mtime_ns=file_identity(path,session)['mtime_ns'] if session is not None and path.suffix=='.mcap' else st.st_mtime_ns
    return dict(id=fid,source=str(path),dest=dest,size=st.st_size,mtime_ns=mtime_ns,actual_mtime_ns=st.st_mtime_ns,group=group,session=sid)
def refresh():
    global inventory,document
    sources = RecordingSources(CONFIG["root"])
    rows=[];sessions=[];bad=[]
    for sid,session in sources.sessions().items():
        try:
            bagfiles=list((session/'raw/bag').glob('*.mcap'))
            if not bagfiles:continue
            for f in bagfiles:
                with f.open('rb') as stream:
                    assert stream.read(8)==b'\x89MCAP0\r\n';stream.seek(-8,2);assert stream.read(8)==b'\x89MCAP0\r\n'
            these=[]
            logical_session=historical_session(session)
            try:
                manifest=json.loads((session/'manifest.json').read_text())
                hashes={r['path']:r for r in manifest.get('files',[]) if isinstance(r,dict)}
            except (OSError,ValueError,KeyError):hashes={}
            for p in session.rglob('*'):
                if p.is_symlink() or not p.is_file() or p.name.startswith('.') or '.tmp' in p.name:continue
                if p.suffix not in {'.mcap','.json','.jsonl','.yaml','.yml','.txt','.log','.mp4','.npz','.jpg','.png'}:continue
                item=row(p,target(logical_session/p.relative_to(session)),'raw' if p.suffix in {'.mcap','.mp4'} else 'metadata',sid,session=session,logical_path=logical_session/p.relative_to(session))
                signed=hashes.get(p.relative_to(session).as_posix(),{})
                if signed.get('bytes')==item['size'] and len(signed.get('sha256',''))==64:item['sha256']=signed['sha256']
                these.append(item)
            ix=cache_path(sources.cache_for(session,Path(CONFIG['cache'])),session)
            new_session=REPLICA_ROOT/target(logical_session)
            new_ix=(REPLICA_ROOT/'cache')/(hashlib.sha256(str(new_session).encode()).hexdigest()[:24]+'.sqlite3')
            if ix.is_file():these.append(row(ix,str(new_ix.relative_to(REPLICA_ROOT)),'index',sid))
            rows.extend(these);sessions.append(dict(id=sid,source=str(logical_session),physical_source=str(session),bytes=sum(x['size'] for x in these),date=session.parent.name))
        except Exception as e:bad.append(dict(id=sid,error=type(e).__name__+': '+str(e)))
    # Consistent per-database snapshots. Never copy a live SQLite file bytewise.
    snap=BASE/'snapshots';snap.mkdir(exist_ok=True)
    for folder,name in [(CONFIG['qc'],'qc.sqlite3'),(CONFIG['qc'],'workflow.sqlite3'),(CONFIG['qc'],'scan_jobs.sqlite3'),(CONFIG['annotations'],'annotations.sqlite3')]:
        source=Path(folder)/name;out=snap/name;tmp=snap/(name+'.tmp')
        if tmp.exists():tmp.unlink()
        with sqlite3.connect(source.as_uri()+'?mode=ro',uri=True,timeout=30) as src,sqlite3.connect(tmp) as dst:src.backup(dst)
        tmp.replace(out);rows.append(row(out,'snapshot/'+name,'snapshot'))
    value=dict(created_at=time.time(),sessions=sessions,files=rows,errors=bad,total_bytes=sum(r['size'] for r in rows))
    with lock:inventory={r['id']:r for r in rows};document=value
    tmp=BASE/'inventory.tmp';tmp.write_text(json.dumps(value));tmp.replace(BASE/'inventory.json')
    print('INVENTORY',len(sessions),len(rows),value['total_bytes'],len(bad),flush=True)
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*a):pass
    def do_GET(self):
        if not secrets.compare_digest(self.headers.get('Authorization',''),'Bearer '+TOKEN):self.send_error(403);return
        route=urlsplit(self.path).path
        if route=='/inventory':
            with lock:data=json.dumps(document).encode()
            self.send_response(200);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
        fid=route.removeprefix('/file/')
        with lock:r=inventory.get(fid)
        if not r:self.send_error(404);return
        p=Path(r['source']);st=p.stat()
        if (st.st_size,st.st_mtime_ns)!=(r['size'],r.get('actual_mtime_ns',r['mtime_ns'])):self.send_error(409,'source changed; awaiting next inventory');return
        start=0;end=st.st_size-1
        rg=self.headers.get('Range')
        if rg:
            try:
                assert rg.startswith('bytes=');a,b=rg[6:].split('-');start=int(a);end=int(b) if b else end
                assert 0<=start<=end<st.st_size
            except Exception:self.send_error(416);return
        self.send_response(206 if rg else 200);self.send_header('Content-Length',str(max(0,end-start+1)))
        self.send_header('X-Source-Mtime-Ns',str(r['mtime_ns']));self.send_header('ETag',f'"{st.st_size}-{st.st_mtime_ns}"')
        if rg:self.send_header('Content-Range',f'bytes {start}-{end}/{st.st_size}')
        self.end_headers()
        try:
            with p.open('rb') as f:
                f.seek(start);remaining=end-start+1
                while remaining>0:
                    data=f.read(min(4*1024*1024,remaining))
                    if not data:break
                    self.wfile.write(data);remaining-=len(data)
        except (BrokenPipeError,ConnectionResetError):pass
def updates():
    while True:
        time.sleep(600)
        try:refresh()
        except Exception as e:print('REFRESH_ERROR',repr(e),flush=True)
if __name__=='__main__':
    refresh();threading.Thread(target=updates,daemon=True).start();ThreadingHTTPServer(('127.0.0.1',18197),Handler).serve_forever()
