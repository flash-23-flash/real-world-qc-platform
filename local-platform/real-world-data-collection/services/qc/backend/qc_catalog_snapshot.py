"""Local display metadata only; QC decisions and job states always come from SQL."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import uuid

SCHEMA = 'qc-catalog-display/1'
MAX_BYTES = 32 * 1024 * 1024
MAX_ROWS = 20000
FIELDS = frozenset(('id','title','robot_id','started_at','duration_s','topics_count',
    'message_count','size_bytes','status','local_verified','cpfs_verified','videos',
    'recording_mode','dagger_reason','dagger_reason_code','dagger_reason_label','is_dagger'))


def metadata_rows(rows):
    if not isinstance(rows,list) or len(rows)>MAX_ROWS:
        raise ValueError('invalid catalog display rows')
    result=[];seen=set()
    for row in rows:
        if not isinstance(row,dict):raise ValueError('invalid catalog row')
        sid=row.get('id')
        if not isinstance(sid,str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}',sid) or sid in seen:
            raise ValueError('invalid or duplicate catalog ID')
        if sid.startswith('.oss-verified-cleanup-'):continue
        seen.add(sid)
        clean={key:value for key,value in row.items() if key in FIELDS}
        if row.get('original_title') is not None:clean['title']=row['original_title']
        result.append(clean)
    return result


def _path(qc_root):
    root=Path(qc_root)
    if root.as_posix().startswith(('/mnt/cpfs/','/mnt/oss/')):
        raise ValueError('catalog snapshots require a local QC store')
    return root/'catalog_display_snapshot.json'


def load(qc_root,dataset_root):
    try:
        path=_path(qc_root)
        with os.fdopen(os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)),'r',encoding='utf-8') as stream:
            info=os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size>MAX_BYTES:
                return None
            value=json.load(stream)
        if (value.get('schema')!=SCHEMA or value.get('dataset_root')!=str(dataset_root)
                or not isinstance(value.get('metadata_updated_at'),str)):
            return None
        datetime.fromisoformat(value['metadata_updated_at'].replace('Z','+00:00'))
        return {'sessions':metadata_rows(value['sessions']), 'read_only':True,
                'annotations_enabled':True,'qc_enabled':True,'root':str(dataset_root),
                'storage_mode':'cpfs' if str(dataset_root).startswith('/mnt/cpfs/') else 'local',
                'download':{},'catalog_metadata_updated_at':value['metadata_updated_at'],
                'catalog_refreshing':True}
    except (OSError,ValueError,TypeError,KeyError):
        return None


def save(qc_root,dataset_root,catalog, *, metadata_updated_at=None):
    path=_path(qc_root)
    value={'schema':SCHEMA,'dataset_root':str(dataset_root),
           'metadata_updated_at':metadata_updated_at or datetime.now(timezone.utc).isoformat(),
           'sessions':metadata_rows(catalog['sessions'])}
    raw=json.dumps(value,ensure_ascii=False,separators=(',',':')).encode()
    if len(raw)>MAX_BYTES:raise ValueError('catalog snapshot exceeds bounded size')
    temporary=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    descriptor=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    try:
        with os.fdopen(descriptor,'wb') as stream:
            stream.write(raw);stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
    finally:
        if temporary.exists():temporary.unlink()
    return value['metadata_updated_at']
