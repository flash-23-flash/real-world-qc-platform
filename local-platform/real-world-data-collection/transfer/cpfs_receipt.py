"""Ed25519 CPFS acknowledgements. Only the development machine holds the private key.

MinIO credentials (including credentials able to overwrite objects) cannot forge
an acknowledgement. The robot pins a locally provisioned public key; keys found
in an object or in a receipt are never trusted.
"""
from __future__ import annotations

import base64
import json
import os
from datetime import datetime
from pathlib import Path
import re
import stat

ENVELOPE_SCHEMA = 'vln-cpfs-receipt-1'
PAYLOAD_SCHEMA = 'vln-cpfs-verification-1'
REQUIRED = ('robot_id', 'episode_id', 'remote_root', 'manifest_sha256',
            'file_count', 'total_bytes', 'cpfs_destination', 'verified_at')


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                      allow_nan=False).encode('utf-8')


def _key_bytes(path, private=False):
    path = Path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        raise ValueError('receipt key must be a non-symlink regular file')
    if private and os.name == 'posix' and info.st_mode & 0o077:
        raise ValueError('private receipt key permissions must be 0600 or stricter')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        current = os.fstat(fd)
        if (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_size) != (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size):
            raise ValueError('receipt key changed while opening')
        data = os.read(fd, 16385)
        if len(data) > 16384:
            raise ValueError('receipt key file too large')
        return data
    finally:
        os.close(fd)


def _validate_payload(payload):
    if not isinstance(payload, dict) or payload.get('schema_version') != PAYLOAD_SCHEMA:
        raise ValueError('unsupported CPFS receipt schema')
    if any(name not in payload for name in REQUIRED):
        raise ValueError('incomplete CPFS receipt')
    for name in ('robot_id', 'episode_id', 'remote_root', 'cpfs_destination', 'verified_at'):
        if not isinstance(payload[name], str) or not payload[name] or any(ord(c) < 32 for c in payload[name]):
            raise ValueError('invalid CPFS receipt identity')
    if not re.fullmatch(r'[a-f0-9]{64}', payload['manifest_sha256']):
        raise ValueError('invalid CPFS receipt digest')
    if type(payload['file_count']) is not int or payload['file_count'] < 1:
        raise ValueError('invalid CPFS receipt file count')
    if type(payload['total_bytes']) is not int or payload['total_bytes'] < 0:
        raise ValueError('invalid CPFS receipt byte count')
    if not payload['cpfs_destination'].startswith('/') or '..' in payload['cpfs_destination'].split('/'):
        raise ValueError('invalid CPFS destination')
    if datetime.fromisoformat(payload['verified_at'].replace('Z', '+00:00')).utcoffset() is None:
        raise ValueError('CPFS verification time needs an offset')
    canonical_json(payload)
    return payload


def sign_receipt(payload: dict, private_key_path: Path) -> dict:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    _validate_payload(payload)
    key = serialization.load_pem_private_key(_key_bytes(private_key_path, private=True), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError('CPFS receipt signing key must be Ed25519')
    return {'schema_version': ENVELOPE_SCHEMA, 'algorithm': 'Ed25519', 'payload': payload,
            'signature': base64.b64encode(key.sign(canonical_json(payload))).decode('ascii')}


def verify_receipt(envelope: dict, public_key_path: Path, expected: dict) -> dict:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    if (not isinstance(envelope, dict) or envelope.get('schema_version') != ENVELOPE_SCHEMA
            or envelope.get('algorithm') != 'Ed25519'):
        raise ValueError('unsupported CPFS receipt envelope')
    payload = _validate_payload(envelope.get('payload'))
    key_path = Path(public_key_path)
    if key_path.is_symlink() or not key_path.is_file():
        raise ValueError('missing or symlinked pinned CPFS public key')
    key = serialization.load_pem_public_key(_key_bytes(key_path))
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError('CPFS receipt verification key must be Ed25519')
    try:
        key.verify(base64.b64decode(envelope['signature'], validate=True), canonical_json(payload))
    except (InvalidSignature, KeyError, TypeError, ValueError) as exc:
        raise ValueError('invalid CPFS receipt signature') from exc
    if any(payload.get(name) != value for name, value in expected.items()):
        raise ValueError('CPFS receipt does not match this frozen recording')
    return dict(payload)
