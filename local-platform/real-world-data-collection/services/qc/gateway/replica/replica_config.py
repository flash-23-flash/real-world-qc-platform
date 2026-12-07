"""Local configuration for the optional replay replica and its loopback tunnels."""
import os
from pathlib import Path


def local_port(name, default):
    port = int(os.environ.get(name) or default)
    if not 1 <= port <= 65535:
        raise ValueError(f"Invalid port for {name}")
    return port


CACHE_ROOT = Path(os.environ["VLN_QC_REPLICA_CACHE_DIR"]).expanduser().resolve()
TOKEN_FILE = Path(os.environ["VLN_QC_REPLICA_TOKEN_FILE"]).expanduser().resolve()
API_PORT = local_port("VLN_QC_REPLICA_API_PORT", 8097)
API_HOST = f"127.0.0.1:{local_port('VLN_QC_REPLICA_API_HOST_PORT', API_PORT)}"
LISTEN_PORT = local_port("VLN_QC_REPLICA_LISTEN_PORT", 8098)
EDGE_FORWARD_PORT = local_port("VLN_QC_REPLICA_EDGE_FORWARD_PORT", LISTEN_PORT)
EXPORT_PORT = local_port("VLN_QC_REPLICA_EXPORT_PORT", 18197)
