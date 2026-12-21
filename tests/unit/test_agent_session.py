import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.agents import agent_session as session


class Disposable(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.personal = self.base / "state.db"
        self.personal.write_bytes(b"not a test database")
        self.job = session.Profile(self.base)

    def tearDown(self):
        self.assertEqual(self.personal.read_bytes(), b"not a test database")

    def test_isolated_profile_removes_history_even_on_error(self):
        with patch.dict(os.environ, {"API_SERVER_KEY": "private", "HOME": "personal"}):
            with self.assertRaisesRegex(RuntimeError, "refused"):
                with self.job as profile:
                    env = profile.environment(self.base, self.base)
                    self.assertNotIn("API_SERVER_KEY", env)
                    self.assertNotEqual(env["HOME"], "personal")
                    for key in ("HOME", "TMP", "USERPROFILE", "HERMES_HOME", "HERMES_RUNTIME_DIR",
                                "HERMES_SHARED_AUTH_DIR", "XDG_CACHE_HOME", "LOCALAPPDATA"):
                        self.assertTrue(Path(env[key]).is_relative_to(profile.path))
                    self.assertEqual(env["HERMES_BASE_HOME"], str(profile.home))
                    self.assertFalse((profile.home / "state.db").exists())
                    (profile.home / "state.db").write_bytes(b"chat")
                    (profile.home / "state.db-wal").write_bytes(b"history")
                    raise RuntimeError("refused")
        self.assertFalse(self.job.path.exists())
        self.assertTrue(self.job.cleaned)
        self.assertEqual(list(self.base.iterdir()), [self.personal])

    def test_no_reuse_no_deletion_during_execution(self):
        with self.assertRaisesRegex(RuntimeError, "still running"):
            with self.job as profile:
                profile.active = True
        self.assertTrue(self.job.path.exists())
        self.assertFalse(self.job.cleaned)
        self.job.active = False
        self.job.remove()
        self.assertTrue(self.job.cleaned)
        with self.assertRaises(RuntimeError):
            with self.job:
                self.fail("profile reused")

    def test_pid_file_refuses_cleanup(self):
        with self.assertRaises(RuntimeError):
            with self.job as profile:
                (profile.home / "gateway.pid").write_text("{}")
        self.assertTrue(self.job.path.is_dir())

    def test_replaced_profile_and_link_are_preserved(self):
        with self.assertRaises((ValueError, OSError, RuntimeError)):
            with self.job as profile:
                profile.path.rename(self.base / "moved")
                profile.path.mkdir()
                (profile.path / "keep").touch()
        self.assertTrue((profile.path / "keep").exists())
        other = session.Profile(self.base)
        with self.assertRaises(OSError):
            with other:
                os.link(self.personal, other.home / "external")
        self.assertTrue((other.home / "external").exists())
        self.assertFalse(other.cleaned)

    def test_publish_only_text_and_drop_untrusted_extension_fields(self):
        raw = json.dumps({"choices": [{"message": {"role": "assistant", "content": "ok",
                          "untrusted": "discard"}, "finish_reason": "stop"}]}).encode()
        for stream in (False, True):
            encoded = session.completion("reviewer", session.checked_text(raw, False), stream)
            self.assertNotIn(b"discard", encoded)
            self.assertEqual(session.checked_text(encoded, stream), "ok")

    def test_supervisor_verifies_shutdown_before_removing_profile(self):
        from unittest.mock import Mock
        peer = Mock()
        peer.start.return_value = {"ready": True}
        peer.stop.return_value = {"free": True, "left": 0, "exit": 0}
        def abort(info):
            self.assertTrue(self.job.active)
            self.assertTrue(info["ready"])
            raise ConnectionError("controller left")
        with self.assertRaises(ConnectionError):
            session.supervise(self.job, peer, abort)
        peer.stop.assert_called_once()
        self.assertTrue(self.job.cleaned)
        refused = session.Profile(self.base)
        peer.stop.return_value = {"free": True, "left": 1, "exit": 0}
        with self.assertRaises(RuntimeError):
            session.supervise(refused, peer, lambda info: None)
        self.assertFalse(refused.cleaned)
        self.assertTrue(refused.path.is_dir())

    def test_no_model_on_setup_failure_and_no_leftover_profile(self):
        from unittest.mock import Mock
        peer, receive = Mock(), Mock()
        peer.start.side_effect = ValueError("bad local settings")
        peer.stop.return_value = {"free": True, "left": 0, "exit": None}
        with self.assertRaises(ValueError):
            session.supervise(self.job, peer, receive)
        receive.assert_not_called()
        peer.stop.assert_called_once()
        self.assertTrue(self.job.cleaned)

    def test_only_text_one_request_and_no_override(self):
        gate = session.TextGate("reviewer", "approved")
        msg = {"role": "user", "content": "approved"}
        payload = dict(messages=[msg], model="reviewer", stream=True, metadata={"debug": True})
        for fields in [dict(model="different"), dict(messages=[dict(msg, content="different")]),
                       dict(messages=[msg, msg]), dict(tools=[{}]), dict(functions=[{}]),
                       dict(tool_choice="required"), dict(messages=[dict(msg, tool_calls=[{}])])]:
            with self.assertRaises(ValueError):
                gate.request(payload | fields)
        sent = gate.request(payload)
        self.assertEqual(set(sent), {"messages", "model", "stream", "max_tokens"})
        self.assertEqual(sent["messages"], [msg])
        with self.assertRaises(ValueError):
            gate.request(payload)

    def test_reject_tool_call_before_any_stream_chunk_reaches_agent(self):
        msg = {"role": "assistant", "content": "answer"}
        def encoded(entry):
            return json.dumps({"choices": [{"message": entry, "finish_reason": "stop"}]}).encode()
        self.assertEqual(session.checked_text(encoded(msg), False), "answer")
        for changes in [dict(tool_calls=[{}]), dict(function_call={"name": "x"}), dict(content=[])]:
            with self.assertRaises(ValueError):
                session.checked_text(encoded(msg | changes), False)
        start = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
        self.assertEqual(session.checked_text(start + b'data: [DONE]\n\n', True), "ok")
        for tail in [b'', b'data: {"choices":[{"delta":{"tool_calls":[{}]}}]}\n\ndata: [DONE]\n',
                     b'data: [DONE]\n\nextra', b'data: {"choices":[]}\nmalformed\n']:
            with self.assertRaises(ValueError):
                session.checked_text(start + tail, True)
