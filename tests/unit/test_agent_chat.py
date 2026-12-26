import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.agents import agent_chat as chat


class FakeClient:
    def __init__(self, states):
        self.states = list(states)
        self.started = []
        self.stopped = []
        self.events = []

    def start(self, task, attempt, session_id=None):
        self.started.append((task, attempt, session_id))
        return {"run_id": "run_" + "a" * 32, "status": "started", "replayed": False}

    def status(self, run_id):
        view = self.states.pop(0)
        self.events.append(view["status"])
        return view

    def stop(self, run_id):
        self.stopped.append(run_id)
        return {"status": "cancelled"}


class Chat(unittest.TestCase):
    def test_session_slug(self):
        self.assertEqual(chat.session_for("compute-job42"), "compute-job42")
        self.assertEqual(chat.session_for("COMPUTE-JOB42"), "compute-job42")
        with self.assertRaises(AssertionError):
            chat.session_for("job42")

    def test_launch_passes_session_and_attempt(self):
        client = FakeClient([])
        run_id = chat.launch(client, "сделай", "compute-job42", "a1b2c3d4e5f60718293a4b5c6d7e8f90")
        self.assertEqual(run_id, "run_" + "a" * 32)
        self.assertEqual(client.started, [("сделай", "a1b2c3d4e5f60718293a4b5c6d7e8f90", "compute-job42")])

    def test_launch_rejects_bad_task(self):
        client = FakeClient([])
        for bad in ("", "   ", "x" * (chat.MAX_TASK + 1), None, 7):
            with self.assertRaises(chat.AgentTaskError):
                chat.launch(client, bad, "compute-job42", "a1b2c3d4e5f60718293a4b5c6d7e8f90")
        self.assertEqual(client.started, [])

    def test_watch_reports_each_state_change_once(self):
        client = FakeClient([
            {"status": "started"}, {"status": "running"}, {"status": "running"},
            {"status": "waiting_for_approval"}, {"status": "running"},
            {"status": "completed", "output": "готово", "usage": {"tokens": 10}},
        ])
        seen = []
        view = chat.watch(client, "run_" + "a" * 32, report=lambda **kw: seen.append(kw), poll=0,
                          clock=lambda: 0.0)
        self.assertEqual(view["output"], "готово")
        self.assertEqual([s["state"] for s in seen],
                         ["started", "running", "waiting_for_approval", "running", "completed"])

    def test_watch_failed_and_timeout(self):
        client = FakeClient([{"status": "failed"}])
        with self.assertRaisesRegex(chat.AgentTaskError, "agent failed"):
            chat.watch(client, "run_" + "a" * 32, poll=0, clock=lambda: 0.0)
        client = FakeClient([{"status": "running"}] * 10)
        with self.assertRaisesRegex(chat.AgentTaskError, "deadline"):
            chat.watch(client, "run_" + "a" * 32, deadline=6.0, poll=0, clock=lambda: 100.0)

    def test_watch_rejects_unknown_state(self):
        client = FakeClient([{"status": "teleporting"}])
        with self.assertRaisesRegex(chat.AgentTaskError, "unexpected agent state"):
            chat.watch(client, "run_" + "a" * 32, poll=0, clock=lambda: 0.0)

    def test_watch_rejects_empty_or_huge_output(self):
        for output in ("", " ", "x" * (chat.MAX_OUTPUT + 1)):
            client = FakeClient([{"status": "completed", "output": output}])
            with self.assertRaises(chat.AgentTaskError):
                chat.watch(client, "run_" + "a" * 32, poll=0, clock=lambda: 0.0)

    def test_stop_and_receipt(self):
        client = FakeClient([])
        chat.stop(client, "run_" + "b" * 32)
        self.assertEqual(client.stopped, ["run_" + "b" * 32])
        view = {"status": "completed", "output": "ответ", "usage": {"tokens": 3}}
        row = chat.receipt("run_" + "b" * 32, "compute-job42", view, "задача")
        self.assertEqual(row["session_id"], "compute-job42")
        self.assertEqual(row["output"], "ответ")
        self.assertEqual(row["status"], "done")
        from hermes_compute.common.wire import digest
        self.assertEqual(row["sha256"], digest("ответ".encode()))


class ClientContract(unittest.TestCase):
    """agent_runs.Client must send the visible-session payload over the runs contract."""

    def setUp(self):
        from hermes_compute.agents import agent_runs
        self.agent_runs = agent_runs

    def _client(self):
        from types import SimpleNamespace
        client = self.agent_runs.Client.__new__(self.agent_runs.Client)
        client.device = {}
        client.peer = {}
        client._key = "k" * 32
        self.requests = []
        client._request = lambda path, **kw: (self.requests.append((path, kw)),
                                              {"run_id": "run_" + "c" * 32, "replayed": False})[1]
        return client

    def test_start_with_session_id(self):
        self._client().start("текст", "a1b2c3d4e5f60718293a4b5c6d7e8f90", session_id="compute-job42")
        path, kw = self.requests[0]
        self.assertEqual(path, "/v1/runs")
        self.assertEqual(kw["payload"], {"input": "текст", "session_id": "compute-job42"})
        self.assertEqual(kw["attempt"], "a1b2c3d4e5f60718293a4b5c6d7e8f90")

    def test_start_rejects_foreign_session(self):
        with self.assertRaises(ValueError):
            self._client().start("текст", "a1b2c3d4e5f60718293a4b5c6d7e8f90", session_id="personal-chat")

    def test_stop_path_without_idempotency_key(self):
        self._client().stop("run_" + "d" * 32)
        path, kw = self.requests[0]
        self.assertEqual(path, "/v1/runs/run_" + "d" * 32 + "/stop")
        self.assertNotIn("attempt", kw)


if __name__ == "__main__":
    unittest.main()
