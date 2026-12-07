"""Isolated startup probe: production sources read only, QC writes in /tmp."""
from contextlib import closing
import faulthandler
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from urllib.request import urlopen
from unittest.mock import patch

from qc_team_server import TeamCatalog, TeamServer

pid = int(sys.argv[1])
for item in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
    if item.startswith(b"VLN_RECORDING_SOURCES_CONFIG="):
        os.environ["VLN_RECORDING_SOURCES_CONFIG"] = item.split(b"=", 1)[1].decode()
temporary = Path(tempfile.mkdtemp(prefix="qc-auto-probe-"))
(temporary / "qc").mkdir()
origin = Path("/opt/vln-data/USERS/flash/vln-timeline/qc")
with closing(sqlite3.connect((origin / "qc.sqlite3").as_uri() + "?mode=ro", uri=True)) as source:
    with closing(sqlite3.connect(temporary / "qc/qc.sqlite3")) as destination:
        source.backup(destination)
catalog = TeamCatalog(Path("/opt/vln-data/USERS/flash/vln-recordings"),
                      Path("/opt/vln-data/USERS/flash/vln-timeline/cache"),
                      Path("/opt/vln-data/USERS/flash/vln-qc-team/release_20261009/replay_static"),
                      temporary / "annotations", temporary / "qc", output_root=temporary / "episodes",
                      converter=Path(__file__).with_name("mcap_to_episode.py"), export_date="20261007")
faulthandler.dump_traceback_later(15, repeat=False)
with patch("qc_team_server.scan_session", return_value={"mode": "full", "overall_status": "needs_review", "checks": []}):
    server = TeamServer(("127.0.0.1", 0), catalog)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=catalog.list_sessions, daemon=True).start()
    print("probe started", temporary, server.server_port, flush=True)
    def probe():
        for endpoint in ("sessions", "sessions"):
            start = time.monotonic()
            try:
                with urlopen(f"http://127.0.0.1:{server.server_port}/api/timeline/{endpoint}", timeout=10) as response:
                    rows = json.load(response)
                print(endpoint, time.monotonic() - start, len(rows["sessions"]), flush=True)
            except Exception as exc:
                print(endpoint, type(exc).__name__, time.monotonic() - start, flush=True)
    threading.Thread(target=probe, daemon=True).start()
    time.sleep(20)
    print("auto status", server.automatic_scans.status(), flush=True)
    os._exit(0)
