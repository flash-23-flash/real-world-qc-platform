import os, sys, json, hashlib
from pathlib import Path

cred_path = Path('/opt/vln-data/USERS/flash/vln-pipeline/credentials.json')
if cred_path.is_file():
    os.environ.update(json.loads(cred_path.read_text(encoding='utf-8')))
sys.path.insert(0, '/opt/vln-data/USERS/flash/vln-pipeline/code')
from pipeline_common import minio_client, now
from sync_cpfs_session import get_small, validate_manifest, verify_files, verify_episode, publish_no_replace
from publish_cpfs_receipt import publish_receipt

bucket = os.environ.get('MINIO_BUCKET', 'vln-test')
prefix = os.environ.get('MINIO_PREFIX', 'vln-recordings')
dest = Path('/opt/vln-data/USERS/flash/vln-recordings')
work = Path('/opt/vln-data/USERS/flash/.vln-recordings-syncing')
candidates = {
    'vln-recordings/raw/ex001_robot7/2026-09-24/rec_20260924_151957_6944e678': work / 'rec_20260924_151957_6944e678-k0dqfpuy',
    'vln-recordings/raw/ex001_robot7/2026-09-23/nav_only_20min_20260923_120216_1f4275f6': work / 'nav_only_20min_20260923_120216_1f4275f6-8ql9oaqk',
    'vln-recordings/raw/ex001_robot7/2026-09-24/rec_20260924_111443_f0262fcb': work / 'rec_20260924_111443_f0262fcb-9hvus5so',
    'vln-recordings/raw/ex001_robot7/2026-09-22/rec_20260922_112737_9128ef50': work / 'rec_20260922_112737_9128ef50-zfphfu84',
}
client = minio_client()
for key, staging in candidates.items():
    rel = Path(key[len(prefix) + 1:])
    final = dest.joinpath(*rel.parts)
    print('BEGIN', key, 'staging=', staging, flush=True)
    marker = get_small(client, bucket, key + '/_SUCCESS')
    manifest_bytes = get_small(client, bucket, key + '/manifest.json')
    manifest, rows = validate_manifest(marker, manifest_bytes)
    total = sum(int(row['bytes']) for row in rows)
    if final.exists() and (final / 'CPFS_READY').is_file() and (final / '_SUCCESS').is_file():
        print('FINAL_EXISTS', final, flush=True)
        continue
    if not staging.is_dir():
        raise RuntimeError(f'missing staging {staging}')
    print('VERIFY_CANDIDATE', total, flush=True)
    verify_files(staging, rows)
    verify_episode(staging, rel.parts[1], rel.name)
    (staging / 'manifest.json').write_bytes(manifest_bytes)
    (staging / '_SUCCESS').write_bytes(marker)
    ready = {
        'schema_version': 'vln-cpfs-ready-1', 'verified': True, 'verified_at': now(),
        'remote_root': key, 'manifest_sha256': hashlib.sha256(manifest_bytes).hexdigest(),
        'file_count': len(rows), 'total_bytes': total, 'source': 'recovery_from_verified_staging',
    }
    (staging / 'CPFS_READY').write_text(json.dumps(ready, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    final.parent.mkdir(parents=True, exist_ok=True)
    publish_no_replace(staging, final)
    print('PUBLISHED', final, flush=True)
    signed = publish_receipt(client, bucket, key, prefix, dest,
                             Path('/opt/vln-data/USERS/flash/vln-pipeline/keys/cpfs_receipt_ed25519.pem'))
    print('RECEIPT', key, signed.get('payload', {}).get('total_bytes'), flush=True)
print('ALL_RECOVERY_COMPLETE', flush=True)
