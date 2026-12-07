"""Run one component of the real-world QC service from this checkout."""
import argparse
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parent


def variable(name, default=None):
    return os.environ.get(name) or default


def folder(name, default=None):
    value = variable(name, default)
    if not value:
        raise ValueError(f"set {name} to an absolute directory")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{name} must be absolute")
    return path.resolve()


def port(name, default):
    value = int(variable(name, default))
    if not 0 < value < 65536:
        raise ValueError(f"invalid {name}")
    return str(value)


def command(role):
    api = port("VLN_QC_API_PORT", 8097)
    web = port("VLN_QC_WEB_PORT", 43194)
    stats = port("VLN_QC_STATS_PORT", 43195)
    if len({api, web, stats}) != 3:
        raise ValueError("QC API, workbench and analytics require distinct ports")
    if role in ("web", "analytics"):
        number = web if role == "web" else stats
        args = ["--bind", variable("VLN_QC_BIND", "127.0.0.1"), "--port", number, "--upstream-port", api]
        for net in variable("VLN_QC_ALLOW_NETS", "127.0.0.0/8").split(","):
            args.extend(["--allow-net", net.strip()])
        for host in [f"localhost:{number}", f"127.0.0.1:{number}", *variable("VLN_QC_ALLOW_HOSTS", "").split(",")]:
            if host.strip():
                args.extend(["--allow-host", host.strip()])
        if role == "analytics":
            entry = ROOT/"analytics/qc_analytics_gateway.py"
            args.extend(["--qc-url", variable("VLN_QC_WEB_URL", f"http://127.0.0.1:{web}/")])
        else:
            entry = ROOT/"gateway/node2_edge.py"
        return [entry, *args]

    raw = folder("VLN_RECORDINGS_ROOT")
    if not raw.is_dir():
        raise ValueError(f"recordings directory is not mounted: {raw}")
    state = folder("VLN_QC_STATE_DIR", variable("VLN_QC_STATE_ROOT", Path.home()/".local/state/vln-qc"))
    cache = folder("VLN_TIMELINE_CACHE", state/"cache")
    qc = folder("VLN_QC_ROOT", state/"quality")
    output = folder("VLN_EPISODES_ROOT", state/"episodes")
    annotations = folder("VLN_ANNOTATIONS_ROOT", state/"annotations")
    for path in [state, cache, qc, output, annotations]:
        if raw == path or raw in path.parents or path in raw.parents:
            raise ValueError(f"recordings and writable data must be separate: {path}")
    os.environ.update(VLN_QC_STATE_ROOT=str(state), VLN_QC_STORE=str(qc), VLN_QC_OUTPUT_ROOT=str(output))
    if variable("VLN_QC_OSS_PUBLICATION") == "1":
        if not variable("VLN_QC_EXPORT_DATE"):
            raise ValueError("set VLN_QC_EXPORT_DATE to the queue's fixed YYYYMMDD batch label")
        os.environ.setdefault("VLN_QC_DEFER_READY_INDEX", "1")
    if role == "indexer":
        return [ROOT/"maintenance/warm_indexes.py", "--root", raw, "--cache", cache, "--watch"]
    if role == "pointnav":
        if not variable("VLN_QC_EXPORT_DATE"):
            raise ValueError("PointNav labeling requires a fixed VLN_QC_EXPORT_DATE for task-grouped Episodes")
        return [ROOT/"publication/pointnav/qc_pointnav_worker.py", "--root", output, "--state",
                folder("VLN_QC_POINTNAV_STATE", state/"pointnav")]
    if role == "catalog":
        if variable("VLN_QC_OSS_PUBLICATION") != "1":
            raise ValueError("catalog is for VLN_QC_OSS_PUBLICATION=1")
        return [ROOT/"publication/catalog.py"]
    if not variable("VLN_EPISODES_ROOT"):
        output.mkdir(parents=True, exist_ok=True)
    elif not output.is_dir():
        raise ValueError(f"configured Episode destination is missing: {output}")
    args = ["--root", raw, "--cache", cache, "--qc-root", qc, "--output-root", output,
            "--converter", ROOT/"converter/mcap_to_internnav.py"]
    if variable("VLN_QC_SHARED_OUTPUT") == "1":
        args.append("--shared-output")
    date = variable("VLN_QC_EXPORT_DATE")
    if date:
        args.extend(["--export-date", date])
    if role == "api":
        return [ROOT/"backend/qc_team_server.py", *args, "--annotations-root", annotations,
                "--port", api, "--static", ROOT/"web"]
    return [ROOT/"backend/qc_conversion_worker.py", *args]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["api", "worker", "web", "analytics", "indexer", "catalog", "pointnav"])
    role = parser.parse_args().role
    try:
        args = command(role)
    except ValueError as exc:
        parser.error(str(exc))
    os.environ.setdefault("VLN_QC_ANALYTICS_URL", f"http://127.0.0.1:{port('VLN_QC_STATS_PORT',43195)}/")
    # Flat modules in the original services import one another by module name.
    # Python puts the selected entry point first, preserving its own schema.
    search = [str(ROOT/name) for name in ("backend", "converter", "publication", "gateway", "analytics")]
    if os.environ.get("PYTHONPATH"):
        search.append(os.environ["PYTHONPATH"])
    os.environ["PYTHONPATH"] = os.pathsep.join(search)
    if os.name == "nt":
        # Keep the service in the process that holds its Windows startup lock.
        import runpy
        sys.path[:0] = [str(args[0].parent), *os.environ["PYTHONPATH"].split(os.pathsep)]
        sys.argv = list(map(str, args))
        runpy.run_path(sys.argv[0], run_name="__main__")
        return
    os.execv(sys.executable, [sys.executable, "-u", *map(str, args)])


if __name__ == "__main__":
    main()
