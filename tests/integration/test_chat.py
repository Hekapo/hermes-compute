import importlib.util
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

path = Path(__file__).resolve().parents[2] / "plugins/hermes-compute/__init__.py"


class Chat(unittest.TestCase):
    def setUp(self):
        self.assertTrue(path.is_file())
        spec = importlib.util.spec_from_file_location("compute_chat", path)
        assert spec and spec.loader
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.ctx = Mock()
        self.ctx.get_config.side_effect = lambda k, default=None: {
            "root": "/test",
            "controller": "/opt/site/dispatch.py",
            "enable_tools": True,
        }.get(k, default)
        self.m.register(self.ctx)
        self.handler = self.ctx.register_command.call_args.kwargs["handler"]

    def test_analysis_plan_names_executor_without_exporting_reply(self):
        plan = dict(recipe="review", decision="remote", operation="analysis", executor="agent",
                    reason="agent", output="private", peer="private")
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
            [], 0, json.dumps(plan), ""
        )):
            view = self.handler("plan review")
            self.assertIn("Hermes Agent", view)
            self.assertNotIn("private", view)
            self.assertIn("/compute", self.handler("analysis-result t_12345678"))

    def test_pinned_build_plan_distinguishes_readiness_from_profit(self):
        for op in ("py-test", "android-release"):
            plan = dict(recipe="demo", decision="remote", operation=op, reason="fixed_worker", executor="worker")
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps(plan), ""
            )):
                view = self.handler("plan demo")
                self.assertIn("Worker доступен", view)
                self.assertNotIn("выгоднее", view)

    def test_no_external_action_from_chat(self):
        with patch.object(subprocess, "run") as invoke:
            for text in [
                "once",
                "submit /tmp/build",
                "submit x --project .",
                "status ../x",
                "cancel t_00000000",
                "submit --help",
                "submit x;pwd",
            ]:
                self.handler(text)
            self.assertFalse(invoke.called)

    def test_explicit_tools_only(self):
        self.assertEqual(
            {x.kwargs["name"] for x in self.ctx.register_tool.call_args_list},
            {"compute_submit", "compute_status", "compute_plan", "compute_auto"},
        )
        self.ctx.reset_mock()
        self.ctx.get_config.side_effect = lambda k, default=None: default
        self.m.register(self.ctx)
        self.ctx.register_tool.assert_not_called()

    def test_local_delegate_is_optional_and_bound_to_desktop(self):
        import sys
        import types

        self.ctx.get_config.side_effect = lambda k, default=None: {
            'root': '/test', 'controller': '/opt/dispatch.py', 'enable_tools': True, 'enable_chat_reviews': True
        }.get(k, default)
        with patch.object(Path, 'is_file', return_value=True):
            self.m.register(self.ctx)
        tools = {c.kwargs['name']: c.kwargs['handler'] for c in self.ctx.register_tool.call_args_list}
        self.assertIn('compute_delegate', tools)
        env = dict(HERMES_SESSION_SOURCE='telegram', HERMES_SESSION_ID='saved', HERMES_SESSION_PROFILE='default')
        ctx = types.SimpleNamespace(bound_session_env=env.get)
        with patch.dict(sys.modules, {'gateway.session_context': ctx}), patch.object(subprocess, 'run') as proc:
            call = tools['compute_delegate']
            self.assertIn('error', json.loads(call({'task': 'hi'})))
            env['HERMES_SESSION_SOURCE'] = 'desktop'
            self.assertIn('error', json.loads(call({'task': 'hi', 'device': 'other'})))
            proc.assert_not_called()
            proc.return_value = subprocess.CompletedProcess([], 0, '{}')
            self.assertIn('error', json.loads(call({'task': 'private test'})))
            proc.assert_called_once()
            self.assertNotIn('private test', str(proc.call_args.args))
            self.assertEqual(json.loads(proc.call_args.kwargs['input'])['task'], 'private test')

    def test_no_stderr_or_registration_returned(self):
        for code in (0, 1):
            reply = {"task_id": "t_01234567", "status": "ready", "recipe": "hello", "owner": "private"}
            with patch.object(
                subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], code, json.dumps(reply), "private"),
            ) as runner:
                value = self.handler("submit hello")
                self.assertNotIn("private", value)
                runner.assert_called_once()
                if not code:
                    self.assertIn("t_01234567", value)

    def test_auto_and_plan_do_not_accept_paths_or_emit_identifiers(self):
        handlers = {c.kwargs["name"]: c.kwargs["handler"] for c in self.ctx.register_tool.call_args_list}
        self.assertIn("compute_auto", handlers)
        self.assertIn("compute_plan", handlers)
        for action in ("auto", "plan"):
            with patch.object(subprocess, "run") as call:
                self.handler(action + " ../no")
                self.handler(action + " x --project /tmp")
                call.assert_not_called()
                call.return_value = subprocess.CompletedProcess(
                    [],
                    0,
                    json.dumps(
                        dict(
                            recipe="example",
                            operation="java",
                            decision="local",
                            reason="overhead",
                            device="private",
                            owner="private",
                        )
                    ),
                    "",
                )
                reply = json.loads(handlers["compute_" + action]({"recipe": "example"}))
                self.assertEqual(reply["decision"], "local")
                self.assertNotIn("private", str(reply))
                self.assertIn("локально", self.handler(action + " example"))
                self.assertEqual(call.call_args.args[0][-2:], [action, "example"])


if __name__ == "__main__":
    unittest.main()
