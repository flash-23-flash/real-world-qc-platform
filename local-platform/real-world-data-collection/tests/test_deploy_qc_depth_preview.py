"""Production-free checks of preview rollout refusal and recovery guards."""
import ast
import contextlib
import io
import types
import unittest
from unittest.mock import patch

import deploy_qc_depth_preview as deploy


def helpers(*names, **injected):
    nodes=[node for node in ast.parse(deploy.REMOTE).body
           if isinstance(node,(ast.FunctionDef,ast.ClassDef)) and node.name in names]
    result=dict(injected)
    exec(compile(ast.Module(body=nodes,type_ignores=[]),'remote_helpers','exec'),result)
    return result


class PreviewDeploymentTests(unittest.TestCase):
    def test_remote_compiles(self):
        compile(deploy.REMOTE,'remote','exec')

    def test_apply_requires_matching_tested_bundle_and_baseline(self):
        with patch('sys.argv',['deploy','--apply','--expected-bundle-sha256','wrong']):
            with patch.object(deploy.subprocess,'run') as network:
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:deploy.main()
                self.assertEqual(raised.exception.code,2)
                network.assert_not_called()

    def test_contract_literals_read_without_importing_converter(self):
        read=helpers('constants',ast=ast)['constants']
        result=read("EXPORT_SCHEMA='internnav-v2.1'\nEXPORT_CONTRACT_REVISION='same'\nCONVERSION_FILES=('a.py',)\nraise RuntimeError('must not run')")
        self.assertEqual(result['EXPORT_CONTRACT_REVISION'],'same')
        self.assertEqual(result['CONVERSION_FILES'],('a.py',))

    def idle_helpers(self, tasks, rows):
        fake=types.SimpleNamespace(Path=lambda _:types.SimpleNamespace(
            iterdir=lambda:[types.SimpleNamespace(name=str(i)) for i in rows]))
        return helpers('Busy','require_idle',tasks=lambda:tasks,pathlib=fake,
                       proc=lambda i:rows[int(i)],converter='/converter.py')

    def test_queued_work_prevents_implementation_swap(self):
        result=self.idle_helpers({'conversions':[{'status':'queued'}],'scans':[]},{})
        with self.assertRaises(result['Busy']):result['require_idle']()

    def test_argument_pointing_to_converter_is_not_running_conversion(self):
        result=self.idle_helpers({'conversions':[],'scans':[]},{1:{'state':'S','argv':[
            'python','-u','worker.py','--root','/data','--converter','/converter.py']}})
        result['require_idle']()

    def test_actual_converter_execution_blocks_rollout(self):
        result=self.idle_helpers({'conversions':[],'scans':[]},
            {1:{'state':'S','argv':['python','-u','/converter.py']}})
        with self.assertRaises(result['Busy']):result['require_idle']()

    def test_history_and_ready_must_remain_identical(self):
        result=helpers('verify_history',success_snapshot=lambda:{'count':107},
                       digest=lambda _: 'old-ready',ready_sha='old-ready',ready_path='ready.json')
        result['verify_history']({'count':107})
        with self.assertRaises(RuntimeError):result['verify_history']({'count':106})
        result['digest']=lambda _:'changed-ready'
        with self.assertRaises(RuntimeError):result['verify_history']({'count':107})

    def test_busy_sqlite_probe_rolls_back_and_closes_all_connections(self):
        class OperationalError(Exception):pass
        class Connection:
            def __init__(self,busy):self.busy=busy;self.commands=[];self.closed=False;self.rolled_back=False
            def execute(self,sql):
                self.commands.append(sql)
                if self.busy:raise OperationalError('database is locked')
            def rollback(self):self.rolled_back=True
            def close(self):self.closed=True
        connections=[Connection(False),Connection(True)]
        class FakePath:
            def __truediv__(self,_):return self
            def as_uri(self):return 'file:///test'
        sqlite=types.SimpleNamespace(OperationalError=OperationalError,
            connect=lambda *a,**kw:connections[0] if not connections[0].commands else connections[1])
        result=helpers('Busy','quiet_db_transactions',contextlib=contextlib,sqlite3=sqlite,db_root=FakePath())
        with self.assertRaises(result['Busy']):
            with result['quiet_db_transactions']():self.fail('Must refuse active write transaction')
        self.assertTrue(all(con.closed and con.rolled_back for con in connections))
        self.assertTrue(all(con.commands==['BEGIN IMMEDIATE'] for con in connections))


if __name__=='__main__':unittest.main()
