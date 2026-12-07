"""Node2 replay compute with one unchanged authoritative annotation/job store."""
import sys,json,time,threading,http.client,gzip,base64
from pathlib import Path
from replica_config import API_PORT, API_HOST, LISTEN_PORT, EDGE_FORWARD_PORT
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit,parse_qs
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
# The archived replica has its own timeline/index and seek scheduler ABI.
replica_dir = Path(__file__).resolve().parent
service_dir = replica_dir.parents[1]
sys.path[0:0] = [str(replica_dir), str(service_dir / 'backend'), str(service_dir / 'backend' / 'vendor'), str(replica_dir.parent)]
from qc_read_cache import decode_body, accepts_gzip
import qc_priority_proxy as policy
from replay_requests import LATEST_SEEKS, SupersededSeek
from remote_replay import ready_engine as engine, engine as trajectory_engine
LOCAL_READ_DEADLINE=6.0
class LocalReadBusy(TimeoutError): pass
local_read_pool=ThreadPoolExecutor(max_workers=8,thread_name_prefix='replay-read')
local_read_slots=threading.BoundedSemaphore(8)
preview_pool=ThreadPoolExecutor(max_workers=6,thread_name_prefix='cold-preview')
CACHE_PATHS={'/api/qc/workflow','/api/timeline/sessions','/api/qc/analytics'}
cache={};cache_lock=threading.Lock();refreshing=set();generation=0
def upstream(method,path,body=None,headers=None):
    conn=http.client.HTTPConnection('127.0.0.1', API_PORT, timeout=90)
    h={'Host':API_HOST,**(headers or {})}
    if method=='POST':h['Origin']='http://' + API_HOST
    else:h['Accept-Encoding']='gzip'
    try:
        conn.request(method,path,body,h);r=conn.getresponse();data=r.read(32*1024*1024+1)
        if len(data)>32*1024*1024:raise ValueError('oversized upstream response')
        data,head=decode_body(data,dict(r.getheaders()))
        return r.status,r.getheader('Content-Type','application/octet-stream'),data,head
    finally:conn.close()
def bounded_read(callback):
    if not local_read_slots.acquire(blocking=False):raise LocalReadBusy('local replay readers busy')
    try:future=local_read_pool.submit(callback)
    except Exception:
        local_read_slots.release();raise
    future.add_done_callback(lambda _:local_read_slots.release())
    try:return future.result(timeout=LOCAL_READ_DEADLINE)
    except TimeoutError as exc:raise LocalReadBusy('local replay read still running') from exc

def local_snapshot(e,t,topics,inline,token,known_samples=frozenset()):
    with e.lock:
        LATEST_SEEKS.check(token)
        value=e.snapshot(t,topics)
        LATEST_SEEKS.check(token)
        if inline:
            value['_node2_images']={s['image_url']:base64.b64encode(e.image(s['sample_id'])).decode() for s in value['samples'] if s.get('image_url') and str(s.get('sample_id')) not in known_samples}
    return value

def attach_authority_images(value,sid,known_samples=frozenset()):
    # During index warming the original reader has already decoded this exact
    # snapshot. Transfer its cached JPEGs together without blocking on raw bags.
    def get_preview(sample):
        url=sample.get('image_url','')
        if str(sample.get('sample_id')) in known_samples:return None
        if sample.get('status')!='ok' or not url.startswith('/api/timeline/'+sid+'/image?sample=') or not policy.allowed_path(url,'GET'):
            return None
        try:
            status,typ,data,_=upstream('GET',url)
            if status==200 and typ.startswith('image/jpeg') and data.startswith(b'\xff\xd8') and len(data)<=8*1024*1024:
                return url,base64.b64encode(data).decode()
        except Exception:
            pass  # The browser retains its existing retry path for this image.
        return None
    images={};total=0
    for result in preview_pool.map(get_preview,value.get('samples',[])[:24]):
        if result:
            url,encoded=result;total+=len(encoded)
            if total<=24*1024*1024:images[url]=encoded
    value['_node2_images']=images
    return value

def refresh(path):
    global generation
    with cache_lock:g=generation
    try:
        result=upstream('GET',path)
        if result[0]==200:
            with cache_lock:
                if generation==g:cache[path]=(time.monotonic(),result)
        return result
    finally:
        with cache_lock:refreshing.discard(path)
def cached(path):
    with cache_lock:
        value=cache.get(path)
        if value and time.monotonic()-value[0]<10:
            if time.monotonic()-value[0]>2 and path not in refreshing:
                refreshing.add(path);threading.Thread(target=refresh,args=(path,),daemon=True).start()
            return value[1]
    return refresh(path)
class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.0'
    def log_message(self,*args):pass
    def reply(self,status,typ,data,route,headers=None):
        compressed = typ.startswith('application/json') and len(data)>=4096 and accepts_gzip(self.headers.get('Accept-Encoding'))
        if compressed:data=gzip.compress(data,compresslevel=3)
        self.send_response(status);self.send_header('Content-Type',typ);self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store')
        if compressed:self.send_header('Content-Encoding','gzip');self.send_header('Vary','Accept-Encoding')
        self.send_header('X-VLN-Compute','Node2-5090');self.send_header('X-VLN-Route',route)
        for name in ['Content-Range','Accept-Ranges']:
            if headers and name in headers:self.send_header(name,headers[name])
        self.end_headers()
        if self.command!='HEAD':self.wfile.write(data)
    def get(self):
        if not policy.allowed_path(self.path,'GET'):self.reply(404,'application/json',b'{}','rejected');return
        parsed=urlsplit(self.path);parts=parsed.path.strip('/').split('/');q=parse_qs(parsed.query);one=lambda k,d='':q.get(k,[d])[0]
        local=len(parts)==4 and parts[:2]==['api','timeline'] and parts[3] in {'info','snapshot','step','trajectory','image'}
        if local:
            sid,action=parts[2:]
            seek_token=None
            if action=='snapshot':
                try:seek_token=LATEST_SEEKS.begin(one('viewer'),one('seq'))
                except SupersededSeek:
                    self.reply(409,'application/json',b'{"error":"superseded seek"}','superseded');return
            if action=='image' and ('depth_x' in q or 'depth_y' in q):
                try:
                    result=upstream('GET',self.path)
                    self.reply(*result[:3],'exact-depth-validation',result[3])
                except Exception:
                    self.reply(422,'application/json',b'{"error":"exact depth validation unavailable"}','exact-depth-validation')
                return
            if action=='trajectory' and one('auto_tags')=='1':
                from trajectory_jobs import JOBS, WHOLE_JOBS
                try:value=WHOLE_JOBS.get(sid,0,1) if one('whole')=='1' else JOBS.get(sid,one('start'),one('stop'))
                except (ValueError,TypeError):value={'status':'invalid_segment','tags':{},'reason':'Invalid segment times'}
                self.reply(200,'application/json',json.dumps(value,ensure_ascii=False,allow_nan=False).encode(),'compact-trajectory-tags');return
            try:
                if action=='trajectory':
                    from trajectory_jobs import CompactEngine
                    e=CompactEngine(sid)
                else:e=engine(sid)
                if action=='info':value=bounded_read(e.info)
                elif action=='snapshot':
                    inline=self.headers.get('X-VLN-Inline-Images')=='1' or one('inline_images')=='1'
                    value=bounded_read(lambda:local_snapshot(e,one('t','0'),one('topics').split(','),inline,seek_token,frozenset(one('known_samples').split(',')[:24])))
                elif action=='image':self.reply(200,'image/jpeg',e.image(int(one('sample','-1'))),'node2-replay');return
                elif action=='step':value=e.step(one('topic'),one('t','0'),one('direction','next'))
                elif one('auto_tags')=='1':
                    from real_trajectory_tags import automatic_tags
                    value=automatic_tags(e,one('start'),one('stop'))
                else:value=e.trajectory(one('topic'),int(one('limit','1200')))
                self.reply(200,'application/json',json.dumps(value,ensure_ascii=False,allow_nan=False).encode(),'node2-replay');return
            except LocalReadBusy:
                self.reply(503,'application/json',b'{"error":"Replay read in progress; retry shortly"}','local-read-busy');return
            except SupersededSeek:
                self.reply(409,'application/json',b'{"error":"superseded seek"}','superseded');return
            except Exception as exc:
                # Availability fallback is read-only. Never retry a write.
                print('REPLAY_FALLBACK',sid,action,type(exc).__name__,str(exc)[:160],flush=True)
        if local and action=='snapshot':
            try:LATEST_SEEKS.check(seek_token)
            except LocalReadBusy:
                self.reply(503,'application/json',b'{"error":"Replay read in progress; retry shortly"}','local-read-busy');return
            except SupersededSeek:
                self.reply(409,'application/json',b'{"error":"superseded seek"}','superseded');return
        result=cached(self.path) if self.path in CACHE_PATHS else upstream('GET',self.path,headers={k:self.headers[k] for k in ['Range','If-Range'] if self.headers.get(k)})
        status,typ,data,h=result
        if local and action=='snapshot':
            try:LATEST_SEEKS.check(seek_token)
            except LocalReadBusy:
                self.reply(503,'application/json',b'{"error":"Replay read in progress; retry shortly"}','local-read-busy');return
            except SupersededSeek:
                self.reply(409,'application/json',b'{"error":"superseded seek"}','superseded');return
        if status==200 and local and action=='snapshot' and (one('inline_images')=='1' or self.headers.get('X-VLN-Inline-Images')=='1'):
            data=json.dumps(attach_authority_images(json.loads(data),sid,frozenset(one('known_samples').split(',')[:24])),ensure_ascii=False,allow_nan=False).encode()
        if parsed.path=='/api/timeline/health' and status==200:
            v=json.loads(data);v.update(compute_backend='Node2-5090',raw_storage='CPFS; on-demand blocks only',annotation_store='original-authoritative-store');data=json.dumps(v).encode()
        self.reply(status,typ,data,'authoritative-store',h)
    def do_GET(self):
        try:self.get()
        except (BrokenPipeError,ConnectionResetError):pass
        except Exception as e:self.reply(502,'application/json',json.dumps({'error':type(e).__name__}).encode(),'error')
    do_HEAD=do_GET
    def do_POST(self):
        global generation
        if not policy.allowed_path(self.path,'POST'):self.reply(405,'application/json',b'{}','rejected');return
        # Only the existing trusted loopback gateways can call this listener.
        origins=self.headers.get_all('Origin',[]);token=self.headers.get_all('X-Annotation-Token',[])
        if origins not in [[f'http://127.0.0.1:{EDGE_FORWARD_PORT}'], [f'http://127.0.0.1:{LISTEN_PORT}']] or len(token)!=1 or not token[0] or self.headers.get('Content-Type')!='application/json' or self.headers.get('Transfer-Encoding'):
            self.reply(403,'application/json',b'{"error":"same-origin token required"}','rejected');return
        try:
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=policy.MAX_REQUEST_BODY:raise ValueError('body too large')
            body=self.rfile.read(length)
            if len(body)!=length or not isinstance(json.loads(body),dict):raise ValueError('invalid JSON body')
            result=upstream('POST',self.path,body,{'Content-Type':'application/json','Sec-Fetch-Site':'same-origin','X-Annotation-Token':token[0]})
            with cache_lock:generation+=1;cache.clear()
            self.reply(*result[:3],'authoritative-store',result[3])
        except Exception as exc:self.reply(502,'application/json',json.dumps({'error':type(exc).__name__,'note':'write was not retried'}).encode(),'error')
    def denied(self):self.reply(405,'application/json',b'{}','rejected')
    do_PUT=do_PATCH=do_DELETE=do_OPTIONS=do_CONNECT=do_TRACE=denied
class Server(ThreadingHTTPServer):daemon_threads=True;request_queue_size=64
if __name__=='__main__':
    from trajectory_jobs import warm_recent
    threading.Thread(target=warm_recent,daemon=True,name='pose-prewarm').start()
    print('NODE2_BACKEND_READY',flush=True)
    Server(('127.0.0.1', LISTEN_PORT), Handler).serve_forever()
