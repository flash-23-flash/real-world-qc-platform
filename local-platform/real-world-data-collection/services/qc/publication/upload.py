import base64, hashlib, json, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import oss2
from threading import local
from routes import BASE,CATEGORIES

from qc_runtime import oss_bucket as bucket, object_key

def key(path):
    rel=path.relative_to(BASE)
    if '..' in rel.parts or rel.parts[0] not in CATEGORIES:raise ValueError('Outside Episode roots')
    return object_key(rel)

clients=local()

def put(pair):
    src,dest=pair
    if not src.is_file() or src.is_symlink():raise ValueError('Invalid upload source')
    h=hashlib.md5()
    with src.open('rb') as f:
        for chunk in iter(lambda:f.read(4<<20),b''):h.update(chunk)
    headers={'Content-MD5':base64.b64encode(h.digest()).decode(),'x-oss-forbid-overwrite':'true'}
    if not hasattr(clients,'bucket'):
        clients.bucket=bucket()
    b=clients.bucket;k=key(dest)
    try:
        with src.open('rb') as f:b.put_object(k,f,headers=headers)
    except oss2.exceptions.OssError as exc:
        if exc.status!=409:raise
    obj=b.head_object(k)
    if obj.content_length!=src.stat().st_size or obj.etag.lower()!=h.hexdigest():raise IOError('OSS object verification failed: '+k)

def upload(files):
    with ThreadPoolExecutor(max_workers=8) as ex:list(ex.map(put,files))

if __name__=='__main__':
    upload([(Path(a),Path(b)) for a,b in json.load(sys.stdin)])
