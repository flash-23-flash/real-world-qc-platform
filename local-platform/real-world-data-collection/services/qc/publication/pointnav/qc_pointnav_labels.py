"""Versioned PointNav supervision using Morris' pinned geometry pipeline.

Only derived Parquet and its audit are published under scene/auto_labels/.
Original recordings, converted Parquet, QC decisions and media are read-only.
"""
from __future__ import annotations
import argparse
from collections import Counter, OrderedDict
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import random
import shutil
import sys
import tempfile
from types import SimpleNamespace

for key in ('OPENBLAS_NUM_THREADS','OMP_NUM_THREADS','MKL_NUM_THREADS','NUMEXPR_NUM_THREADS'):
    os.environ[key]='1'
os.environ['CUDA_VISIBLE_DEVICES']=''
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from PIL import Image

HERE=Path(__file__).resolve().parent
UPSTREAM_COMMIT='6688f3fd5c802551774cd559eda843128b638ec6'
CONFIG={'goal_camera':'head','project_cameras':['chassis'],'depth_scale':1000.0,
        'depth_sample_radius':0,'depth_tolerance':0.25,'max_horizon':100,'fallback_steps':40}

def now():return datetime.now(timezone.utc).isoformat()
def read_json(p):return json.loads(Path(p).read_text(encoding='utf-8'))
def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def canonical(v):return json.dumps(v,sort_keys=True,separators=(',',':'),ensure_ascii=False)
def recipe():
    digest = hashlib.sha256(canonical({'config':CONFIG,'commit':UPSTREAM_COMMIT,'adapter':sha(__file__),
                         'pipeline':sha(HERE/'pointnav_upstream.py')}).encode()).hexdigest()[:16]
    # Packaging removed site paths from comments only. Preserve existing
    # labels for that exact recipe; edits to sources or settings get a new ID.
    aliases = read_json(HERE / "recipe_aliases.json")
    return aliases.get(digest, digest)

def atomic_json(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_name(path.name+'.tmp-'+str(os.getpid()))
    with temp.open('w',encoding='utf-8') as f:
        json.dump(value,f,ensure_ascii=False,allow_nan=False);f.flush();os.fsync(f.fileno())
    temp.replace(path)

def upstream():
    name='qc_morris_pointnav_pipeline'
    if name not in sys.modules:
        spec=importlib.util.spec_from_file_location(name,HERE/'pointnav_upstream.py')
        module=importlib.util.module_from_spec(spec);sys.modules[name]=module;spec.loader.exec_module(module)
    return sys.modules[name]

class Source:
    """PNG/JPEG and lossless video access, bounded to two cached images."""
    def __init__(self,scene):
        self.scene_dir=Path(scene);self.scene_id=self.scene_dir.name
        self.delegate=upstream().EpisodeSource(self.scene_dir,None,self.scene_id)
        self.cache=OrderedDict();self.streams={}
    def load_camera_config(self,name):return self.delegate.load_camera_config(name)
    def read_image(self,episode,frame,setting,kind):
        key=(episode,frame,setting,kind)
        if key in self.cache:return self.cache[key]
        folder=self.scene_dir/f'videos/chunk-{episode//1000:03d}/observation.images.{kind}.{setting}'
        path=folder/f"episode_{episode:06d}_{frame}.{'jpg' if kind=='rgb' else 'png'}"
        if path.is_file():
            with Image.open(path) as image:image.load();result=image.copy()
        else:
            movie=folder/f"episode_{episode:06d}.{'mp4' if kind=='rgb' else 'mkv'}"
            if not movie.is_file():raise FileNotFoundError(f'{kind} 图像/视频缺失: {setting}, episode {episode}, frame {frame}')
            import av
            state=self.streams.get(str(movie))
            if state is None or frame<=state[2]:
                if state:state[0].close()
                container=av.open(str(movie));state=[container,iter(container.decode(video=0)),-1];self.streams[str(movie)]=state
            decoded=None
            while state[2]<frame:
                decoded=next(state[1]);state[2]+=1
            result=Image.fromarray(decoded.to_ndarray(format='rgb24' if kind=='rgb' else 'gray16le'))
        self.cache[key]=result
        while len(self.cache)>2:self.cache.popitem(last=False)
        return result
    def close(self):
        for state in self.streams.values():state[0].close()
        self.streams.clear();self.cache.clear()

def signature(scene):
    paths=[scene/'qc_export.json',scene/'meta/camera_config.json',scene/'meta/info.json',scene/'meta/episodes.jsonl']
    paths+=sorted((scene/'data').glob('chunk-*/*.parquet'))
    if len(paths)==4:raise ValueError('缺少已转换的 Parquet')
    return {str(p.relative_to(scene)):sha(p) for p in paths}

def validate_camera(df,camera,driver=False):
    name=camera['name'];key='pose.'+name
    if camera.get('pose_available') is False or key not in df:
        raise ValueError(f'{name}: 缺少可信相机位姿/TF，不能生成像素目标')
    poses=np.asarray([upstream().as_pose(v) for v in df[key]],dtype=np.float64)
    if poses.shape!=(len(df),4,4) or not np.isfinite(poses).all():
        raise ValueError(f'{name}: 相机位姿为空或无效')
    rotations=poses[:,:3,:3]
    if not np.allclose(poses[:,3,:],[0,0,0,1],atol=1e-4) or not np.allclose(np.linalg.det(rotations),1,atol=.01):
        raise ValueError(f'{name}: 相机位姿不是有效刚体变换')
    if not np.allclose(rotations@rotations.transpose(0,2,1),np.eye(3),atol=.01):
        raise ValueError(f'{name}: 相机旋转矩阵无效')
    if any(not isinstance(camera.get(k),(int,float)) or not np.isfinite(camera[k]) for k in ('fx','fy','cx','cy','width','height')):
        raise ValueError(f'{name}: 相机内参或图像尺寸缺失')
    if camera['fx']<=0 or camera['fy']<=0 or camera['width']<=0 or camera['height']<=0:
        raise ValueError(f'{name}: 相机内参或尺寸无效')
    if driver and (not camera.get('render_depth') or camera.get('depth_alignment')!='registered_to_rgb'):
        raise ValueError(f'{name}: 缺少已对齐 RGB 的深度，不能做可见性筛选')

def label_episode(scene,episode,work):
    u=upstream();index=episode['episode_index']
    rel=Path(f'data/chunk-{index//1000:03d}/episode_{index:06d}.parquet')
    original=pq.read_table(scene/rel);df=original.to_pandas();n=len(df)
    if not n or not df['goal_type'].isin(['point','position']).all():raise ValueError('仅处理 PointNav 点导航数据')
    if df['frame_index'].tolist()!=list(range(n)) or set(df['episode_index'])!={index}:
        raise ValueError('帧号与导出的图像索引不一致')
    states=np.asarray(list(df['observation.state']),dtype=np.float64)
    if states.shape!=(n,9) or not np.isfinite(states).all() or not np.allclose(np.linalg.norm(states[:,3:7],axis=1),1,atol=.01):
        raise ValueError('机器人位姿/四元数缺失或无效')
    cameras={c['name']:c for c in read_json(scene/'meta/camera_config.json')['cameras']}
    settings=[name for name,c in cameras.items() if c.get('render_rgb')]
    goal,followers=u.split_camera_roles(settings,CONFIG['goal_camera'],CONFIG['project_cameras'])
    validate_camera(df,cameras[goal],True)
    warnings=[];valid_followers=[]
    for name in followers:
        try:validate_camera(df,cameras[name]);valid_followers.append(name)
        except ValueError as e:warnings.append(str(e))
    settings=[goal,*valid_followers]
    # The upstream script assumes list-valued existing goals. Initialize only
    # derived fields; observations/actions are never rewritten through pandas.
    defaults={'goal.':[-1,-1],'relative_goal_frame_id.':-1,'local_point_goal.':[0.,0.,-1.],
              'object_goal.':[-1,-1],'relative_nearest_visible_frame_id.':-1,
              'pixel_traj.':[[-1,-1],[-1,-1],[-1,-1]]}
    for name in settings:
        for prefix,default in defaults.items():df[prefix+name]=[default for _ in range(n)]
    df['final_point']=[[0.,0.] for _ in range(n)]
    args=SimpleNamespace(**CONFIG,scene_dir=work,write_parquet=True,save_images=False,frame_artifacts=False)
    source=Source(scene)
    random.seed(0)
    try:
        selections=u.select_goal_frames(args,source,index,df,list(range(n)),goal)
        per_camera=[]
        for name in settings:
            per_camera.append(u.process_episode_setting(args,source,index,df,list(range(n)),name,selections,
                              has_depth=u.setting_has_depth(source,index,name),goal_camera=goal))
    finally:source.close()
    output=original
    updates={'final_point':pa.list_(pa.float64(),2)}
    for name in settings:
        updates.update({'goal.'+name:pa.list_(pa.int32(),2),'relative_goal_frame_id.'+name:pa.int64(),
                        'local_point_goal.'+name:pa.list_(pa.float64(),3),'object_goal.'+name:pa.list_(pa.int32(),2),
                        'relative_nearest_visible_frame_id.'+name:pa.int64(),
                        'pixel_traj.'+name:pa.list_(pa.list_(pa.int32(),2),3)})
    for name,typ in updates.items():
        if name in original.column_names:
            field=original.schema.field(name);array=pa.array(df[name].tolist(),type=field.type)
            output=output.set_column(output.schema.get_field_index(name),field,array)
        else:output=output.append_column(name,pa.array(df[name].tolist(),type=typ))
    provenance={'autolabel.goal_source':([selections[i].source for i in range(n)],pa.string()),
                'autolabel.goal_frame_id':([selections[i].goal_frame_id for i in range(n)],pa.int64())}
    for name in settings:
        pixels=df['goal.'+name].tolist();rels=df['relative_goal_frame_id.'+name].tolist()
        valid=[]
        for i,(pixel,relid) in enumerate(zip(pixels,rels)):
            ok=list(pixel)!=[-1,-1]
            if ok and not (0<=pixel[0]<cameras[name]['width'] and 0<=pixel[1]<cameras[name]['height'] and 0<relid<n-i):
                raise ValueError('自动标注产生越界像素或目标帧号')
            if ok and i+relid!=selections[i].goal_frame_id:raise ValueError('多相机目标帧不一致')
            valid.append(ok)
        provenance['autolabel.pixel_valid.'+name]=(valid,pa.bool_())
        # A projected follower pixel need not be visible in that camera; only
        # the driver's depth visibility is asserted by this field's name.
    for name,(values,typ) in provenance.items():
        arr=pa.array(values,type=typ)
        if name in output.column_names:output=output.set_column(output.schema.get_field_index(name),name,arr)
        else:output=output.append_column(name,arr)
    for name in original.column_names:
        if name not in updates and name not in provenance and not original[name].equals(output[name]):
            raise ValueError('非标注字段发生变化: '+name)
    output_path=work/rel;output_path.parent.mkdir(parents=True,exist_ok=True);pq.write_table(output,output_path)
    check=pq.read_table(output_path)
    if check.num_rows!=original.num_rows or not check.equals(output):raise ValueError('派生 Parquet 回读校验失败')
    counts=Counter(s.source for s in selections.values())
    return {'episode_index':index,'frames':n,'goal_camera':goal,'selection_counts':dict(counts),
            'cameras':per_camera,'warnings':warnings,'parquet':str(rel),'sha256':sha(output_path),
            'preserved_source_columns':len(original.column_names)-len(set(updates)&set(original.column_names))}

def process_scene(scene,expected_job=None):
    scene=Path(scene).resolve()
    marker=read_json(scene/'qc_export.json')
    if marker.get('task_type')!='PointNav' or (expected_job and marker.get('job_id')!=expected_job):
        raise ValueError('PointNav 发布版本已变化，等待重新发现')
    before=signature(scene);rid=recipe();input_id=hashlib.sha256(canonical(before).encode()).hexdigest()[:16]
    final=scene/'auto_labels'/f'{rid}-{input_id}'
    if (final/'SUCCESS.json').is_file():
        prior=read_json(final/'report.json')
        if prior['source_hashes']!=before or any(sha(final/r['parquet'])!=r['sha256'] for r in prior['episodes']):
            raise ValueError('已发布自动标注校验失败，需人工核查')
        return prior
    final.parent.mkdir(exist_ok=True)
    # The staging tree has only small derived files. Source media is read in
    # place and is not copied, linked, renamed or deleted.
    with tempfile.TemporaryDirectory(prefix='pointnav-labels-') as temp:
        work=Path(temp)
        episodes=[json.loads(line) for line in (scene/'meta/episodes.jsonl').read_text().splitlines() if line.strip()]
        reports=[label_episode(scene,e,work) for e in episodes]
        if signature(scene)!=before:raise ValueError('计算期间源数据已更新；派生结果未发布')
        report={'schema':'qc-pointnav-auto-label/1','recipe':rid,'upstream_commit':UPSTREAM_COMMIT,'config':CONFIG,
                'source':str(scene),'source_job_id':marker['job_id'],'source_hashes':before,
                'session_id':marker['session_id'],'segment_id':marker['segment_id'],'created_at':now(),
                'output':str(final),'episodes':reports,'frames':sum(r['frames'] for r in reports),
                'state':'completed','raw_and_original_export_unchanged':True,
                'training_ready':False,'readiness_note':'自动监督标签；fallback 未经深度可见性确认，按逐帧有效性与来源筛选。',
                'media_base':'../..','provenance_columns':['autolabel.goal_source','autolabel.goal_frame_id','autolabel.pixel_valid.<camera>']}
        report['usable_visible']=sum(r['cameras'][0]['usable_visible'] for r in reports)
        report['usable_fallback']=sum(r['cameras'][0]['usable_fallback'] for r in reports)
        report['coverage']=(report['usable_visible']+report['usable_fallback'])/report['frames']
        atomic_json(work/'report.json',report)
        atomic_json(work/'SUCCESS.json',{'recipe':rid,'source_hashes':before})
        stage=final.with_name('.'+final.name+'.staging-'+str(os.getpid()))
        try:
            shutil.copytree(work,stage)
            for row in reports:
                if sha(stage/row['parquet'])!=row['sha256']:raise ValueError('CPFS 写入校验失败')
            if signature(scene)!=before:raise ValueError('发布前源数据已变化')
            for p in stage.rglob('*'):p.chmod(0o2775 if p.is_dir() else 0o664)
            stage.chmod(0o2775);stage.rename(final)
        finally:
            if stage.exists():shutil.rmtree(stage)
        return report

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('scene');parser.add_argument('--job-id');args=parser.parse_args()
    print(json.dumps(process_scene(args.scene,args.job_id),ensure_ascii=False))
