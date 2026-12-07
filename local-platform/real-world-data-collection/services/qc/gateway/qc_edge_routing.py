"""Keep authoritative reads/writes independent of the optional replay tunnel."""
import http.client
import json
import os
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit

class Router:
    def __init__(self, replay_port, authority_port=8097, connection=None, clock=time.monotonic):
        self.replay_port=replay_port;self.authority_port=authority_port
        self.connection=connection or http.client.HTTPConnection;self.clock=clock
        self.session_ports = {}
        self.retry_at=0.;self.lock=threading.Lock()

    @classmethod
    def from_environment(cls, authority_port):
        replay_port = int(os.environ.get("VLN_QC_REPLAY_PORT") or authority_port)
        if not 1 <= replay_port <= 65535:
            raise ValueError("Invalid loopback replay port")
        router = cls(replay_port, authority_port)
        routes_file = os.environ.get("VLN_QC_REPLAY_ROUTES")
        if routes_file:
            routes = json.loads(Path(routes_file).read_text(encoding="utf-8"))
            if not isinstance(routes, dict) or any(type(port) != int or not 1 <= port <= 65535 for port in routes.values()):
                raise ValueError("Expected session IDs mapped to loopback replay ports")
            router.session_ports = routes
        return router

    @staticmethod
    def is_replay(method,path):
        parts=urlsplit(path).path.strip('/').split('/')
        return method=='GET' and len(parts)==4 and parts[:2]==['api','timeline'] and parts[3] in {
            'info','snapshot','image','step','trajectory'}

    def request(self,port,method,path,body,headers):
        h=dict(headers or {})
        h['Host']=f'127.0.0.1:{port}'
        if method=='POST':h['Origin']=f'http://127.0.0.1:{port}'
        conn=self.connection('127.0.0.1',port,timeout=60 if port==self.authority_port else 8)
        try:
            conn.request(method,path,body,h);r=conn.getresponse()
            data=r.read(32*1024*1024+1)
            if len(data)>32*1024*1024:raise ValueError('oversized upstream response')
            return r.status,dict(r.getheaders()),data
        finally:conn.close()

    def __call__(self,method,path,body=None,headers=None):
        # All writes go exactly once to the original QC store. No POST retry.
        parts=urlsplit(path).path.strip("/").split("/")
        if self.is_replay(method,path) and parts[2] in self.session_ports:
            return self.request(self.session_ports[parts[2]],method,path,body,headers)
        # The durable pose index and background jobs live on the QC authority.
        # Polling another process can start a second, cold whole-recording read.
        if method=='GET' and len(parts)==4 and parts[:2]==['api','timeline'] and parts[3]=='trajectory':
            return self.request(self.authority_port,method,path,body,headers)
        if self.replay_port != self.authority_port and self.is_replay(method,path):
            with self.lock:available=self.clock()>=self.retry_at
            if available:
                try:
                    result=self.request(self.replay_port,method,path,body,headers)
                    if result[0] not in {502,503,504}:return result
                except (OSError,TimeoutError,http.client.HTTPException):pass
                with self.lock:self.retry_at=self.clock()+30
        return self.request(self.authority_port,method,path,body,headers)
