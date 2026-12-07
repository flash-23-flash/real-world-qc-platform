"""Run the five desktop QC services from one Windows checkout."""
import _thread
import argparse
from datetime import datetime
import http.client
import json
import os
from pathlib import Path
import runpy
import signal
import socket
import subprocess
import sys
import threading
import time


BASE = Path(__file__).resolve().parent
REPO = BASE / "real-world-data-collection"
SERVICE = REPO / "services" / "qc"
RUN = BASE / ".run"
ROLES = ("indexer", "api", "worker", "web", "analytics")
PORTS = {"api": "VLN_QC_API_PORT", "web": "VLN_QC_WEB_PORT", "analytics": "VLN_QC_STATS_PORT"}
PATHS = {
    "VLN_RECORDINGS_ROOT", "VLN_QC_STATE_DIR", "VLN_QC_ROOT", "VLN_TIMELINE_CACHE",
    "VLN_ANNOTATIONS_ROOT", "VLN_EPISODES_ROOT", "VLN_RECORDING_SOURCES_CONFIG",
    "VLN_VERIFIED_RELOCATIONS", "VLN_QC_ROBOTS_FILE", "VLN_QC_REGIONAL_STATE",
}
sys.path.insert(0, str(SERVICE / "backend"))
from qc_process_lock import lock_exclusive


def configuration():
    values = json.loads((BASE / "qc.config.example.json").read_text(encoding="utf-8-sig"))
    private = BASE / "qc.config.json"
    if private.exists():
        override = json.loads(private.read_text(encoding="utf-8-sig"))
        if not isinstance(override, dict):
            raise ValueError(f"{private.name} 需要一个 JSON 对象")
        values.update(override)
    unknown = values.keys() - PATHS - set(PORTS.values()) - {"VLN_QC_EXPORT_DATE"}
    if unknown:
        raise ValueError("未知配置项 " + ", ".join(sorted(unknown)))
    for key in PATHS & values.keys():
        if not isinstance(values[key], str) or not values[key].strip():
            raise ValueError(f"{key} 需要路径字符串")
        values[key] = str((BASE / Path(values[key]).expanduser()).resolve())
    raw = Path(values["VLN_RECORDINGS_ROOT"])
    if not raw.is_dir():
        raise ValueError(f"找不到录制目录 {raw}")
    for key in ("VLN_QC_STATE_DIR", "VLN_QC_ROOT", "VLN_TIMELINE_CACHE", "VLN_ANNOTATIONS_ROOT", "VLN_EPISODES_ROOT"):
        if key in values:
            target = Path(values[key])
            if raw.is_relative_to(target) or target.is_relative_to(raw):
                raise ValueError(f"录制目录与 {key} 必须相互独立")
    if "VLN_EPISODES_ROOT" in values and not Path(values["VLN_EPISODES_ROOT"]).is_dir():
        raise ValueError("请先创建设置为 VLN_EPISODES_ROOT 的目录")
    ports = [values[key] for key in PORTS.values()]
    if not all(type(p) is int and 1 <= p <= 65535 for p in ports) or len(set(ports)) != 3:
        raise ValueError("三个端口必须是 1 到 65535 之间互不相同的整数")
    date = values["VLN_QC_EXPORT_DATE"]
    if not isinstance(date, str) or not date.isascii() or not date.isdigit() or len(date) != 8:
        raise ValueError("VLN_QC_EXPORT_DATE 需要 YYYYMMDD 格式的日期字符串")
    datetime.strptime(date, "%Y%m%d")
    return {key: str(value) for key, value in values.items()}


def is_running(role):
    with (RUN / f"{role}.lock").open("a+b") as lock:
        try:
            lock_exclusive(lock, blocking=False)
        except BlockingIOError:
            return True
    return False


def stop_when_requested(role):
    while not (RUN / f"{role}.stop").exists():
        time.sleep(0.2)
    # The worker and indexer register handlers that set their own stop events.
    # Let them finish in-flight jobs, even when their main threads are waiting.
    handler = signal.getsignal(signal.SIGINT)
    if role in ("worker", "indexer") and callable(handler) and handler != signal.default_int_handler:
        handler(signal.SIGINT, None)
    else:
        _thread.interrupt_main()


def serve(role):
    with (RUN / f"{role}.lock").open("a+b") as lock:
        lock_exclusive(lock)
        threading.Thread(target=stop_when_requested, args=(role,), daemon=True).start()
        entry = SERVICE / "run.py"
        sys.argv = [str(entry), role]
        try:
            runpy.run_path(str(entry), run_name="__main__")
        except KeyboardInterrupt:
            pass


def stop(roles):
    for role in roles:
        (RUN / f"{role}.stop").touch()
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        remaining = [role for role in roles if is_running(role)]
        if not remaining:
            return
        time.sleep(0.25)
    raise RuntimeError("仍在收尾的服务为 " + ", ".join(remaining) + "。可稍后再运行停止命令。")


def wait_ready(role, proc, config):
    state = Path(config["VLN_QC_STATE_DIR"])
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if proc and proc.poll() is not None:
            break
        try:
            if role in PORTS:
                conn = http.client.HTTPConnection("127.0.0.1", int(config[PORTS[role]]), timeout=2)
                try:
                    conn.request("GET", "/" if role == "analytics" else "/api/timeline/health")
                    response = conn.getresponse()
                    if response.status == 200:
                        if role == "analytics":
                            ready = b"qc_analytics.js" in response.read()
                        else:
                            health = json.load(response)
                            ready = health.get("qc_enabled") and Path(health["root"]) == Path(config["VLN_RECORDINGS_ROOT"])
                    else:
                        ready = False
                finally:
                    conn.close()
            elif role == "indexer":
                cache = Path(config.get("VLN_TIMELINE_CACHE", state / "cache"))
                ready = (cache / ".discovery.lock").is_file()
            else:
                quality = Path(config.get("VLN_QC_ROOT", state / "quality"))
                heartbeat = quality / "conversion_status.json"
                ready = (time.time() - heartbeat.stat().st_mtime < 30
                         and json.loads(heartbeat.read_text(encoding="utf-8")).get("state") == "running")
            if ready and is_running(role):
                return
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            pass
        time.sleep(0.25)
    raise RuntimeError(f"{role} 启动失败。日志见 {RUN / (role + '.log')}")


def start(config):
    running = {role for role in ROLES if is_running(role)}
    current = RUN / "active.json"
    if running and (not current.exists() or json.loads(current.read_text(encoding="utf-8")) != config
                    or any((RUN / f"{role}.stop").exists() for role in running)):
        raise RuntimeError("请先运行本仓库的「停止质检平台.cmd」，待服务停止后再打开。")
    # Check every new listener before starting any service. Another checkout
    # can have the same recording root and return an identical health response.
    for role, key in PORTS.items():
        if role not in running:
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                try:
                    probe.bind(("127.0.0.1", int(config[key])))
                except OSError as exc:
                    raise RuntimeError(f"无法使用 {role} 端口 {config[key]}。请在 qc.config.json 调整 {key}。") from exc
    tmp = current.with_suffix(".tmp")
    tmp.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    tmp.replace(current)
    env = {k: v for k, v in os.environ.items() if not k.startswith("VLN_") and k != "PYTHONPATH"}
    env.update(config, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    started = {}
    try:
        for role in ROLES:
            if role not in running:
                (RUN / f"{role}.stop").unlink(missing_ok=True)
                with (RUN / f"{role}.log").open("ab") as log:
                    started[role] = subprocess.Popen(
                        [sys.executable, "-u", str(Path(__file__).resolve()), "--serve", role],
                        cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
            wait_ready(role, started.get(role), config)
    except (Exception, KeyboardInterrupt):
        stop(started)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", choices=ROLES, help=argparse.SUPPRESS)
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    RUN.mkdir(exist_ok=True)
    if args.serve:
        serve(args.serve)
        return
    with (RUN / "startup.lock").open("a+b") as lock:
        lock_exclusive(lock)
        if args.stop:
            stop(ROLES)
            print("本仓库的质检服务已停止。")
            return
        config = configuration()
        print("正在启动本机质检平台…", flush=True)
        start(config)
    url = f"http://127.0.0.1:{config['VLN_QC_WEB_PORT']}/"
    print(f"质检工作台  {url}\n数据看板    http://127.0.0.1:{config['VLN_QC_STATS_PORT']}/", flush=True)
    if not args.no_browser:
        os.startfile(url)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError) as exc:
        sys.exit(str(exc))
