"""Existing access/CSRF policy plus bounded edge cache for Node2 compute."""
import io,time,threading,json,base64,http.client
from urllib.parse import urlsplit,parse_qs
from collections import OrderedDict
import qc_priority_proxy as original
from qc_read_cache import decode_body
from qc_edge_routing import Router
class Response:
    def __init__(self,status,headers,body):self.status=status;self.headers={k.lower():v for k,v in headers.items()};self.stream=io.BytesIO(body)
    def getheader(self,k,default=None):return self.headers.get(k.lower(),default)
    def read(self,n=-1):return self.stream.read(n)
class Connection:
    def close(self):pass
class Edge(original.QCShareServer):
    def __init__(self,*a,**kw):
        super().__init__(*a,**kw);self.entries=OrderedDict();self.cache_lock=threading.Lock();self.refreshing=set();self.generation=0;self.total=0
        self.router=Router.from_environment(self.upstream_port)
        threading.Thread(target=self.warm_board,daemon=True).start()
    def warm_board(self):
        while True:
            try:self.upstream('GET','/api/qc/workflow')
            except Exception as e:print('BOARD_WARM_RETRY',type(e).__name__,flush=True)
            time.sleep(10)
    def remember(self,path,result,generation):
        status,headers,data=result
        # Aggregate boards have grown past 8 MiB; rejecting them here silently
        # disabled the existing stale-while-refresh cache on every page poll.
        aggregate = path in {'/api/qc/workflow','/api/timeline/sessions','/api/qc/analytics'}
        limit = original.MAX_RESPONSE_BODY if aggregate else 8*1024*1024
        if status!=200 or len(data)>limit:return
        with self.cache_lock:
            if generation!=self.generation:return
            if path in self.entries:self.total-=len(self.entries.pop(path)[1][2])
            self.entries[path]=(time.monotonic(),result);self.total+=len(data)
            while self.total>128*1024*1024 or len(self.entries)>1024:
                _,(_,old)=self.entries.popitem(last=False);self.total-=len(old[2])
    def retrieve(self,method,path,body,headers):
        h=dict(headers or {})
        if method=='GET':h['Accept-Encoding']='gzip'
        if '/snapshot?' in path:h['X-VLN-Inline-Images']='1'
        status,head,data=self.router(method,path,body,h)
        data,head=decode_body(data,head)
        with self.cache_lock:g=self.generation
        if status==200 and '/snapshot?' in path:
            value=json.loads(data);images=value.pop('_node2_images',{})
            include_images=parse_qs(urlsplit(path).query).get('inline_images')==['1']
            for url,encoded in images.items():
                if not original.allowed_path(url,'GET') or '/image?sample=' not in url:raise ValueError('invalid inline image URL')
                raw=base64.b64decode(encoded,validate=True)
                if not raw.startswith(b'\xff\xd8') or len(raw)>8*1024*1024:raise ValueError('invalid inline JPEG')
                self.remember(url,(200,{'Content-Type':'image/jpeg','Content-Length':str(len(raw))},raw),g)
            if include_images:value['_node2_images']=images
            data=json.dumps(value,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()
        head['Content-Length']=str(len(data));return status,head,data
    def update(self,path,headers,g):
        try:
            result=self.retrieve('GET',path,None,headers);self.remember(path,result,g);return result
        finally:
            with self.cache_lock:self.refreshing.discard(path)
    def upstream(self,method,target,body=None,headers=None):
        if method=='GET' and target.split('?',1)[0].endswith('/video'):
            conn=http.client.HTTPConnection('127.0.0.1',self.upstream_port,timeout=120)
            try:conn.request(method,target,body,headers or {});return conn,conn.getresponse()
            except Exception:conn.close();raise
        if method=='POST':
            result=self.retrieve(method,target,body,headers)
            with self.cache_lock:self.generation+=1;self.entries.clear();self.total=0
        else:
            live=target in {'/api/qc/workflow','/api/timeline/sessions','/api/qc/analytics'}
            immutable='/image?sample=' in target or '/snapshot?' in target or '/info'==target[-5:] or target in original.STATIC
            ttl=5 if target=='/api/qc/workflow' else 2 if live else 60
            max_live_age=15 if target=='/api/qc/workflow' else 10
            with self.cache_lock:
                g=self.generation;entry=self.entries.get(target);age=time.monotonic()-entry[0] if entry else float('inf')
                if entry and (live and age<max_live_age or immutable and age<ttl):
                    result=entry[1];self.entries.move_to_end(target)
                    if live and age>ttl and target not in self.refreshing:
                        self.refreshing.add(target);threading.Thread(target=self.update,args=(target,headers,g),daemon=True).start()
                else:result=None
            if result is None:
                result=self.retrieve(method,target,body,headers)
                if live or immutable:self.remember(target,result,g)
        return Connection(),Response(*result)
original.QCShareServer=Edge
if __name__=='__main__':original.main()
