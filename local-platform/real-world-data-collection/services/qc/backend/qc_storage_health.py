"""Require a durable output write before claiming a conversion job."""
import os
from pathlib import Path
import tempfile


def ensure_output_writable(output_root):
    path = None
    try:
        fd, name = tempfile.mkstemp(prefix='.qc-storage-check-', dir=Path(output_root))
        path = Path(name)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(b'QC storage durability check\n')
            stream.flush()
            os.fsync(stream.fileno())
        path.unlink()
        path = None
    finally:
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass
