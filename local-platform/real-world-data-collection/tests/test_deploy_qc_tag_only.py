"""Safety checks for the scoped deployment, without contacting production."""
import ast
import contextlib
import io
import types
import unittest
from unittest.mock import patch

import deploy_qc_tag_only as deploy


def remote_helpers(*names, **injected):
    tree = ast.parse(deploy.REMOTE)
    nodes = [node for node in tree.body
             if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
    namespace = dict(injected)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "candidate_remote", "exec"), namespace)
    return namespace


class DeploymentSafetyTests(unittest.TestCase):
    def test_embedded_remote_compiles(self):
        compile(deploy.REMOTE, "candidate_remote", "exec")

    def test_apply_requires_exact_tested_bundle_before_ssh(self):
        with patch("sys.argv", ["deploy", "--apply", "--expected-bundle-sha256", "wrong"]):
            with patch.object(deploy.subprocess, "run") as network:
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        deploy.main()
                self.assertEqual(raised.exception.code, 2)
                network.assert_not_called()

    def require_idle(self, rows, processes):
        fake_pathlib = types.SimpleNamespace(Path=lambda _: types.SimpleNamespace(
            iterdir=lambda: [types.SimpleNamespace(name=str(i)) for i in processes]))
        return remote_helpers("Busy", "require_idle", tasks=lambda: rows,
                              pathlib=fake_pathlib, proc=lambda pid: processes[int(pid)],
                              converter="/converter.py")

    def test_configured_converter_argument_does_not_count_as_running_converter(self):
        rows = {"conversions": [], "scans": []}
        helpers = self.require_idle(rows, {1: {"state": "S", "argv": [
            "/python", "-u", "/qc_team_server.py", "--root", "/data", "--converter", "/converter.py"]}})
        self.assertEqual(helpers["require_idle"](), rows)

    def test_actually_running_converter_prevents_restart(self):
        helpers = self.require_idle({"conversions": [], "scans": []},
                                    {1: {"state": "S", "argv": ["/python", "-u", "/converter.py"]}})
        with self.assertRaises(helpers["Busy"]):
            helpers["require_idle"]()

    def test_running_scan_prevents_restart(self):
        helpers = self.require_idle({"conversions": [], "scans": [{"status": "running"}]}, {})
        with self.assertRaises(helpers["Busy"]):
            helpers["require_idle"]()

    def test_inflight_http_write_prevents_restart(self):
        helpers = remote_helpers("Busy", "ensure_no_requests", json=__import__("json"),
                                  active_requests=lambda _: [{"state": "01", "inode": "123"}])
        with self.assertRaises(helpers["Busy"]):
            helpers["ensure_no_requests"]({"pid": 123})

    def test_identity_ignores_normal_process_state_changes(self):
        identity = remote_helpers("identity")["identity"]
        before = {"pid": 1, "starttime": "9", "ppid": 2, "argv": ["python"], "cwd": "/code", "state": "S"}
        self.assertEqual(identity(before), identity(dict(before, state="R")))
        self.assertNotEqual(identity(before), identity(dict(before, starttime="10")))


if __name__ == "__main__":
    unittest.main()
