#!/usr/bin/env python3
"""Host-side recorder service operations. Never starts a recording.

Install as /home/robot/flash/recorderctl beside recorderctl.json. Before restart,
finish the current recording and do not operate the web UI concurrently. A
shared ROS container is never restarted. Unknown service state fails closed.
"""
import argparse
from contextlib import contextmanager
from http.client import HTTPException
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener


BUSY = {"verifying", "starting", "recording", "stopping", "packing", "awaiting_result"}
INACTIVE = {"idle", "verified", "verify_failed", "error", "done", "aborted", "interrupted"}


class OperationError(RuntimeError):
    pass


class StatusUnavailable(OperationError):
    pass


def checked_config(value):
    if not isinstance(value, dict):
        raise OperationError("recorderctl.json must contain an object")
    config = dict(value)
    for field in ("robot_id", "container"):
        if not isinstance(config.get(field), str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", config[field]):
            raise OperationError("invalid config field: " + field)
    if config.get("mode") not in {"shared", "dedicated"}:
        raise OperationError("mode must be shared or dedicated")
    for field in ("pipeline_root", "profile_path", "output_root", "launcher"):
        item = config.get(field)
        if not isinstance(item, str) or not item.startswith("/") or ".." in item.split("/"):
            raise OperationError("config requires an absolute path: " + field)
    config.setdefault("port", 8081)
    if type(config["port"]) is not int or not 1 <= config["port"] <= 65535:
        raise OperationError("invalid port")
    config.setdefault("base_url", "http://127.0.0.1:%d" % config["port"])
    parsed = urlsplit(config["base_url"])
    try:
        ipaddress.ip_address(parsed.hostname or "")
    except ValueError as exc:
        raise OperationError("base_url must use the recorder's exact local IP address") from exc
    if (parsed.scheme != "http" or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in {"", "/"} or parsed.port != config["port"]):
        raise OperationError("base_url must be http://<profile recorder.host>:<port>")
    config["base_url"] = config["base_url"].rstrip("/")
    if config["mode"] == "dedicated":
        labels = config.get("expected_labels")
        if not isinstance(labels, dict) or not labels or not all(
                isinstance(k, str) and isinstance(v, str) and k and v for k, v in labels.items()):
            raise OperationError("dedicated mode requires expected_labels")
        if config["container"] != "vln-recorder-" + config["robot_id"]:
            raise OperationError("dedicated container must be named vln-recorder-<robot_id>")
    return config


def assert_identity(status, config):
    if not isinstance(status, dict):
        raise OperationError("port 8081 returned invalid recorder data")
    if str(status.get("robot_id")) != config["robot_id"]:
        raise OperationError("API robot_id does not match recorderctl.json; no action taken")
    if str(status.get("output_root", "")).rstrip("/") != config["output_root"].rstrip("/"):
        raise OperationError("API output_root does not match recorderctl.json; no action taken")


def is_busy(status):
    return (status.get("phase") in BUSY or bool(status.get("recording", {}).get("active"))
            or bool(status.get("pending_result")))


def assert_inactive(status):
    if is_busy(status):
        raise OperationError("recording/verification/packing is busy; finish it in the web UI first")
    if status.get("phase") not in INACTIVE or status.get("recording", {}).get("active") is not False:
        raise OperationError("recording state is unknown; refusing to stop any process")


def summarize(status):
    disk = status.get("disk", {})
    worker = status.get("return_worker", {})
    disk_ok = disk.get("probe_ok") is True and disk.get("blocked") is False
    external = disk.get("external_storage", {})
    disk_ok = disk_ok and (not external.get("configured") or external.get("ok") is True)
    worker_ok = worker.get("enabled") is True and worker.get("running") is True and not worker.get("error")
    phase = status.get("phase", "unknown")
    print("WEB: OK  robot=" + str(status.get("robot_id")))
    print("RECORDING: " + phase + "  active=" + str(status.get("recording", {}).get("active")))
    free = disk.get("available_bytes")
    free_text = "unknown" if not isinstance(free, (float, int)) else "%.1f GiB" % (free / 1024 ** 3)
    print("DISK: " + ("OK" if disk_ok else "BLOCKED") + "  free=" + free_text)
    if not disk_ok:
        print("  " + str(disk.get("blocked_reason") or external.get("reason") or "storage probe failed"))
    print("RETURN_WORKER: " + ("OK" if worker_ok else "UNHEALTHY")
          + "  enabled=" + str(worker.get("enabled")) + " running=" + str(worker.get("running")))
    if worker.get("error"):
        print("  " + str(worker["error"]))
    if status.get("error"):
        print("RECORDER_ERROR: " + str(status["error"]))
    return 0 if disk_ok and worker_ok and phase in BUSY | INACTIVE and not status.get("error") else 1


# This code executes inside the selected container's PID namespace. It never
# relies on a stale pidfile or signals a PID in the host's namespace.
PROCESS_SCRIPT = r'''
import json, os, signal, sys
from pathlib import Path
request=json.loads(sys.argv[1])
expected=request['web_script']
robot=request['robot_id']
def snapshot(pid):
    root=Path('/proc')/str(pid)
    raw=(root/'cmdline').read_bytes()
    argv=[x.decode('utf-8','replace') for x in raw.split(b'\0') if x]
    stat=(root/'stat').read_text()
    fields=stat[stat.rfind(')')+2:].split()
    return {'pid':int(pid),'start_time':fields[19],'state':fields[0],'argv':argv}
def matches(item):
    argv=item['argv']
    if expected not in argv: return False
    return any(arg=='--robot-id='+robot or (arg=='--robot-id' and i+1<len(argv) and argv[i+1]==robot)
               for i,arg in enumerate(argv))
action=request['action']
if action=='scan':
    found=[]; other=[]; bags=[]
    for path in Path('/proc').iterdir():
        if not path.name.isdigit(): continue
        try: item=snapshot(path.name)
        except (FileNotFoundError,ProcessLookupError): continue
        if item['state']=='Z': continue
        argv=item['argv']
        if expected in argv:
            (found if matches(item) else other).append(item)
        if any('/rosbag2_transport/record' in a or a.endswith('/rosbag2_recorder') for a in argv) or any(
            argv[i:i+2]==['bag','record'] for i in range(len(argv)-1)):
            bags.append({'pid':item['pid'],'start_time':item['start_time']})
    print(json.dumps({'web':found,'other_web':other,'bag':bags}))
else:
    expected_item=request['process']
    try: item=snapshot(expected_item['pid'])
    except (FileNotFoundError,ProcessLookupError): item=None
    same=bool(item and item['state']!='Z' and item['start_time']==expected_item['start_time'] and matches(item))
    if action=='stop':
        if not same: raise RuntimeError('recorder process identity changed; refusing to signal')
        os.kill(item['pid'],signal.SIGTERM)
        print(json.dumps({'signalled':item['pid']}))
    elif action=='alive': print(json.dumps({'alive':same}))
    else: raise RuntimeError('unknown process action')
'''


PROFILE_SCRIPT = r'''
import json, sys
from pathlib import Path
from urllib.parse import urlsplit
c=json.loads(sys.argv[1]); root=Path(c['pipeline_root'])
p=json.loads(Path(c['profile_path']).read_text())
if str(p.get('robot_id'))!=c['robot_id'] or p.get('output_root','').rstrip('/')!=c['output_root'].rstrip('/'):
    raise RuntimeError('profile identity/output mismatch')
address=urlsplit(c['base_url'])
if p.get('recorder',{}).get('host')!=address.hostname or p.get('recorder',{}).get('port')!=address.port:
    raise RuntimeError('configured API URL does not match profile recorder host/port')
files=[root/'start_record_auto.py',root/'robot_return_worker.py',root/'return_runtime.py',
       root/'return_timing.py',root/'recorder_integrated/scripts/run_web.sh',
       root/'recorder_integrated/scripts/web_recorder.py']
for field,default in [('config','recorder_integrated/config/rec.conf'),('task','recorder_integrated/config/pick_trash_distribute.json')]:
    path=Path(p.get('recorder',{}).get(field) or default)
    files.append(path if path.is_absolute() else root/path)
missing=[str(p) for p in files if not p.is_file()]
if missing: raise RuntimeError('required installation files missing: '+', '.join(missing))
print(json.dumps({'profile_ok':True}))
'''


LOG_SCRIPT = r'''
import json, sys
from pathlib import Path
root=Path(sys.argv[1])
for suffix in ['logs/recorder.log','logs/return_worker/return_worker.log','logs/return_worker/return_runtime.log']:
    path=root/suffix
    print('--- '+str(path)+' ---')
    try:
        with path.open('rb') as handle:
            handle.seek(0,2); handle.seek(max(0,handle.tell()-131072))
            print('\n'.join(handle.read().decode('utf-8','replace').splitlines()[-40:]))
    except FileNotFoundError: print('(not created; dedicated recorder output is in docker logs)')
path=root/'logs/return_runtime.json'
print('--- '+str(path)+' ---')
try:
    data=json.loads(path.read_text())
    keys=['state','updated_at_epoch','cycles','processed','queue_count','storage_error_count','last_error_type','last_error']
    print(json.dumps({k:data.get(k) for k in keys if k in data},ensure_ascii=False,indent=2))
except FileNotFoundError: print('(not created)')
'''


def redact(text):
    return re.sub(r'(?i)((?:password|secret(?:_key)?|access_key|token)\s*[=:]\s*)[^\s,;]+',
                  r'\1[redacted]', text)


class Controller:
    def __init__(self, config):
        self.config = checked_config(config)
        self.url = self.config["base_url"]

    def run(self, argv, *, input_text=None, timeout=15, include_stderr=False):
        try:
            result = subprocess.run(argv, input=input_text, text=True, encoding="utf-8", errors="replace",
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OperationError("command failed: " + argv[0] + ": " + str(exc)) from exc
        if result.returncode:
            raise OperationError("command failed: " + " ".join(argv[:3]) + "\n"
                                 + redact((result.stderr or result.stdout)[-4000:]))
        return result.stdout + (result.stderr if include_stderr else "")

    def status(self):
        try:
            # Robot localhost must never be routed through a corporate proxy.
            with build_opener(ProxyHandler({})).open(self.url + "/api/status", timeout=3) as response:
                status = json.load(response)
        except (OSError, URLError, HTTPException, ValueError) as exc:
            raise StatusUnavailable("WEB: UNAVAILABLE (" + str(exc) + ")") from exc
        assert_identity(status, self.config)
        return status

    def inspect(self):
        info = json.loads(self.run(["docker", "inspect", self.config["container"]]))[0]
        if info.get("Name", "").lstrip("/") != self.config["container"]:
            raise OperationError("container identity mismatch")
        if self.config["mode"] == "dedicated":
            settings = info.get("Config", {})
            labels = settings.get("Labels") or {}
            if any(labels.get(k) != v for k, v in self.config["expected_labels"].items()):
                raise OperationError("dedicated recorder ownership label mismatch; refusing restart")
            expected_cmd = [self.config["pipeline_root"] + "/run_recorder_foreground.py",
                            "--profile", self.config["profile_path"]]
            if settings.get("Cmd") != expected_cmd or settings.get("Entrypoint") != ["/usr/bin/python3"]:
                raise OperationError("dedicated recorder entrypoint/profile mismatch; refusing restart")
        return info

    def inside(self, script, arg, *, timeout=15):
        return self.run(["docker", "exec", "-i", self.config["container"], "python3", "-", arg],
                        input_text=script, timeout=timeout)

    def processes(self, action="scan", process=None):
        request = {"action": action, "web_script": self.config["pipeline_root"]
                   + "/recorder_integrated/scripts/web_recorder.py", "robot_id": self.config["robot_id"]}
        if process is not None:
            request["process"] = process
        return json.loads(self.inside(PROCESS_SCRIPT, json.dumps(request)))

    def preflight(self, info):
        launcher = Path(self.config["launcher"])
        if not launcher.is_file() or not os.access(launcher, os.X_OK):
            raise OperationError("launcher is missing or not executable: " + str(launcher))
        if info.get("State", {}).get("Running"):
            self.inside(PROFILE_SCRIPT, json.dumps(self.config))
        elif self.config["mode"] == "shared":
            raise OperationError("shared ROS container is stopped; ask the robot operator to start ROS first")
        else:
            # Dedicated containers bind the same pipeline path from the host.
            self.run([sys.executable, "-", json.dumps(self.config)], input_text=PROFILE_SCRIPT)

    def safe_scan(self, info):
        if not info.get("State", {}).get("Running"):
            return {"web": [], "other_web": [], "bag": []}
        scan = self.processes()
        if scan["other_web"]:
            raise OperationError("a recorder with another robot_id uses this installation; refusing action")
        if scan["bag"]:
            raise OperationError("a rosbag recording process exists; finish recording before service operations")
        if len(scan["web"]) > 1:
            raise OperationError("multiple recorder web processes exist; refusing ambiguous action")
        return scan

    def wait_ready(self):
        end = time.monotonic() + 60
        last_error = ""
        while time.monotonic() < end:
            try:
                status = self.status()
                worker = status.get("return_worker", {})
                disk = status.get("disk", {})
                external = disk.get("external_storage", {})
                if disk.get("blocked") or external.get("configured") and external.get("ok") is False:
                    return summarize(status)
                if worker.get("enabled") and worker.get("running"):
                    return summarize(status)
                last_error = "web responded, but return worker is not running"
            except StatusUnavailable as exc:
                last_error = str(exc)
            time.sleep(1)
        raise OperationError("service did not become ready within 60 seconds: " + last_error)

    def launch(self):
        result = self.run([self.config["launcher"]], timeout=180)
        if result.strip():
            print(redact(result.strip()))
        return self.wait_ready()

    def operate(self, action):
        try:
            initial = self.status()
        except StatusUnavailable:
            initial = None
        if initial is not None and is_busy(initial):
            summarize(initial)
            print("NO ACTION: recorder is busy; finish the current operation in the web UI first.")
            return 2
        if initial is not None:
            assert_inactive(initial)
        info = self.inspect()
        self.preflight(info)
        scan = self.safe_scan(info)
        if initial is None and scan["web"]:
            raise OperationError("web process exists but API state is unknown; refusing to stop or duplicate it")
        # Repeat immediately before mutation. This reduces UI races; the operator
        # must still avoid simultaneous web operations during a restart.
        try:
            final = self.status()
        except StatusUnavailable:
            final = None
        if final is not None:
            assert_inactive(final)
        elif scan["web"]:
            raise OperationError("API became unavailable; refusing to stop the existing recorder")
        if action == "start" or not scan["web"]:
            return self.launch()
        if self.config["mode"] == "dedicated":
            # Stop the exact inspected ID, so a concurrent name replacement cannot
            # target a different container. Docker uses graceful SIGTERM first.
            self.run(["docker", "restart", "--time", "60", info["Id"]], timeout=90)
        else:
            process = scan["web"][0]
            self.processes("stop", process)
            end = time.monotonic() + 30
            while time.monotonic() < end:
                if not self.processes("alive", process)["alive"]:
                    return self.launch()
                time.sleep(0.5)
            raise OperationError("recorder did not exit within 30 seconds; no forced kill was performed")
        return self.wait_ready()

    def logs(self):
        info = self.inspect()
        if self.config["mode"] == "dedicated":
            print(redact(self.run(["docker", "logs", "--tail", "40", self.config["container"]], include_stderr=True)))
        if info.get("State", {}).get("Running"):
            print(redact(self.inside(LOG_SCRIPT, self.config["pipeline_root"])))
        else:
            print("Container stopped; runtime files: " + self.config["pipeline_root"] + "/logs/")
        return 0


@contextmanager
def operation_lock(path):
    import fcntl
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OperationError("another recorderctl operation is in progress") from exc
        yield


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["status", "start", "restart", "logs"])
    args = parser.parse_args(argv)
    here = Path(__file__).resolve().parent
    try:
        config = json.loads((here / "recorderctl.json").read_text(encoding="utf-8"))
        controller = Controller(config)
        if args.action == "status":
            return summarize(controller.status())
        if args.action == "logs":
            return controller.logs()
        with operation_lock(here / ".recorderctl.lock"):
            return controller.operate(args.action)
    except (OperationError, OSError, ValueError, KeyError) as exc:
        print("ERROR: " + redact(str(exc)), file=sys.stderr)
        print("Inspect logs with: " + str(here / "recorderctl") + " logs", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
