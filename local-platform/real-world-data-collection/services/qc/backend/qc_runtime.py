"""Installation paths shared by QC, its cache, and the publication services."""
import json
import os
from pathlib import Path
import sys


def configured(name, default):
    return Path(os.environ.get(name) or default).expanduser().resolve()


PACKAGE = Path(__file__).resolve().parents[1]
STATE = configured("VLN_QC_STATE_ROOT", Path.home() / ".local/state/vln-qc")
STORE = configured("VLN_QC_STORE", STATE / "qc")
OUTPUT = configured("VLN_QC_OUTPUT_ROOT", STATE / "episodes")
OSS_ROOT = configured("VLN_QC_OSS_ROOT", "/mnt/oss/VLN_RealData")
WORK = configured("VLN_QC_PUBLISH_WORK", STATE / "publication")
POINTNAV = configured("VLN_QC_POINTNAV_STATE", STATE / "pointnav")
OSS_PYTHON = os.environ.get("VLN_QC_OSS_PYTHON") or sys.executable
OSS_PUBLICATION = os.environ.get("VLN_QC_OSS_PUBLICATION") == "1"


def object_key(relative_path):
    prefix = os.environ.get("VLN_QC_OSS_PREFIX", "VLN_RealData").strip("/")
    return "/".join(filter(None, (prefix, relative_path.as_posix())))


def oss_bucket():
    import oss2

    config_path = os.environ.get("VLN_QC_OSS_CREDENTIALS_FILE")
    config = json.loads(Path(config_path).read_text(encoding="utf-8")) if config_path else {}
    endpoint = os.environ.get("VLN_QC_OSS_ENDPOINT") or config.get("endpoint")
    bucket = os.environ.get("VLN_QC_OSS_BUCKET") or config.get("bucket")
    access = os.environ.get("OSS_ACCESS_KEY_ID") or config.get("access_key_id")
    secret = os.environ.get("OSS_ACCESS_KEY_SECRET") or config.get("access_key_secret")
    token = os.environ.get("OSS_SESSION_TOKEN") or config.get("security_token")
    if not all((endpoint, bucket, access, secret)):
        raise ValueError("Configure the OSS endpoint, bucket and service credentials")
    auth = oss2.StsAuth(access, secret, token) if token else oss2.Auth(access, secret)
    return oss2.Bucket(auth, endpoint, bucket, enable_crc=True)
