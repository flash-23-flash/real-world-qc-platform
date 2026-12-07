import json,tempfile,subprocess,sys
from pathlib import Path
from routes import BASE,WORK,CATEGORIES

from qc_runtime import OSS_PYTHON

def process(item,process_scene):
    path=Path(item['source'])
    rel=path.relative_to(BASE)
    if rel.parts[0] not in CATEGORIES or rel.parts[1]!='PointNav' or '..' in rel.parts:raise ValueError('Invalid OSS label source')
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        scene=Path(tmp)/'scene';scene.mkdir()
        for child in path.iterdir():
            if child.name!='auto_labels':(scene/child.name).symlink_to(child,target_is_directory=child.is_dir())
        report=process_scene(scene,item['job_id'])
        output=Path(report['output']);assert output.is_relative_to(scene/'auto_labels')
        report['output']=str(path/output.relative_to(scene));report['source']=str(path)
        # Resume an interrupted publication with its original creation time.
        prior=Path(report['output'])/'report.json'
        if prior.is_file():
            saved=json.loads(prior.read_bytes())
            if saved['source_hashes']!=report['source_hashes'] or saved['source_job_id']!=item['job_id']:
                raise ValueError('Label report provenance differs from the current Episode')
            report['created_at']=saved['created_at']
        (output/'report.json').write_text(json.dumps(report,ensure_ascii=False))
        def upload(files):
            pairs=[(str(f),str(path/f.relative_to(scene))) for f in files]
            subprocess.run([OSS_PYTHON, str(Path(__file__).with_name('upload.py'))],input=json.dumps(pairs).encode(),check=True)
        success=output/'SUCCESS.json'
        # Idempotent result of an earlier successful upload.
        if (Path(report['output'])/'SUCCESS.json').exists():
            saved=json.loads((Path(report['output'])/'report.json').read_bytes())
            if saved['source_hashes']==report['source_hashes'] and saved['source_job_id']==item['job_id']:return saved
        upload([f for f in output.rglob('*') if f.is_file() and f!=success]);upload([success])
        return report
