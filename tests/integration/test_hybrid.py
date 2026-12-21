import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.controller import dispatch as d
from hermes_compute.projects import snapshot
from hermes_compute.network.routes import devices


class Hybrid(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = tmp / "controller"
        self.root.mkdir(mode=0o700)
        self.project = tmp / "src"
        self.project.mkdir()
        (self.project / "sample.py").write_text("def double(x): return x + x\n")
        self.files = ["sample.py"]
        self.pin = snapshot.key(snapshot.collect(self.project, self.files)[0])
        self.agent = dict(address="100.80.1.5", port=51021, recipes={"review": self.pin})
        self.dev = dict(id="lab", host="lab-host", user="lab", os="linux", owner="a" * 32,
                        root="/opt/compute", python="/usr/bin/python3",
                        routes=[dict(name="lan", alias="lab")])
        self.rule = dict(operation="analysis", project=str(self.project), include=self.files,
                         snapshot=self.pin, devices=["lab"])
        self.save("recipes.json", {"review": self.rule})
        self.board = Mock()
        self.board.recent.return_value = []
        self.board.enqueue.return_value = "t_01020304"
        self.board.get.return_value = dict(task_id="t_01020304", recipe="review", status="ready")

    def save(self, name, data):
        path = self.root / name
        path.write_text(json.dumps(data))
        path.chmod(0o600)

    def registry(self, mode="agent"):
        profile = dict(mode=mode)
        if mode in ("agent", "compute-agent"):
            profile["peer"] = self.agent
        cfg = dict(devices=[dict(self.dev, profile=profile)])
        self.save("devices.json", cfg)
        return devices(cfg)

    def sample(self):
        return dict(resources=dict(cpu_pct=3, gpu_pct=4, ram_total=8 << 30, ram_free=4 << 30,
                                   disk_free=10 << 30, sampled_at=time.time()),
                    connection=dict(blocked=[], connect_ms=4, route="lan", host=self.dev["host"]),
                    operations=["pycheck"], reasons=[], attempts=[], limit=1 << 30, used=0, reserve=0)

    def managed(self):
        self.dev.update(os="windows", python="C:/worker/python.exe", root="C:/worker")
        self.agent["launch"] = dict(route="lan", python="D:/apps/python.exe",
                                    receiver="D:/apps/receiver.pyz", model="test-model", model_port=8100)

    def test_managed_launch_is_explicit_and_never_uses_an_arbitrary_command(self):
        self.managed()
        original = self.agent["launch"]
        try:
            reg = self.registry()
        except ValueError:
            self.fail("no managed agent profile")
        self.assertEqual(reg["lab"]["profile"]["peer"]["launch"], original)
        for change in (dict(route="missing"), dict(python="D:/bad & app/python.exe"),
                       dict(receiver="D:/apps/run.cmd"), dict(model_port=True),
                       dict(command="shell"), dict(model="bad\nmodel")):
            self.agent["launch"] = dict(original, **change)
            with self.assertRaises(ValueError):
                self.registry()

    def managed_run(self, *, bad_receipt=False, revoke=False):
        from contextlib import contextmanager

        self.managed()
        api = self.api()
        events = []

        @contextmanager
        def open_session(device, text, attempt):
            self.assertTrue(list(self.root.rglob("reservation.json")))
            self.assertIn("def double", text)
            events.append("open")
            info = SimpleNamespace(client=api, closed=None)
            if revoke:
                self.registry("compute")
            try:
                yield info
            finally:
                events.append("close")
                if not revoke:
                    self.assertTrue(list(self.root.rglob("analysis.txt")))
                info.closed = dict(attempt=attempt, removed=not bad_receipt, free=True, left=0, exit=0,
                                   rows={"user": 1, "assistant": 1}, answers=[d.digest(b"reviewed")])

        with patch.object(d, "managed_session", side_effect=open_session, create=True):
            result = self.run_agent(api)
        self.assertEqual(events, ["open", "close"])
        return api, result

    def test_managed_session_lifetime_encloses_only_one_analysis(self):
        api, result = self.managed_run()
        api.start.assert_called_once()
        self.assertEqual(result["status"], "done")
        path = next(self.root.rglob("session-close.json"))
        self.assertEqual(d.load(path)["attempt"], result["attempt"])
        self.assertNotIn("reviewed", path.read_text())
        self.assertFalse(d.reserved_devices(self.root, self.registry("compute-agent")))

    def test_missing_session_confirmation_blocks_and_retains_reservation(self):
        api, result = self.managed_run(bad_receipt=True)
        api.start.assert_called_once()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(d.reserved_devices(self.root, self.registry("compute-agent")), {"lab"})
        self.assertFalse(list(self.root.rglob("summary.json")))

    def test_revocation_while_session_starts_prevents_submission(self):
        api, result = self.managed_run(revoke=True)
        api.start.assert_not_called()
        self.assertEqual(result["status"], "blocked")

    def test_owner_policy_revoked_during_session_start_prevents_review_submission(self):
        from contextlib import contextmanager
        from hermes_compute.controller import owner_access

        self.managed()
        registry = self.registry()
        self.save('review-chats.json', {'review': dict(session='legacy', profile='default', snapshot=self.pin)})
        self.save('profile-access.json', dict(profile='default', source='desktop', recipes=['review'], model=False))
        origin = owner_access.identify(self.root, 'default', 'second', 'desktop')
        _, key = d.recipe(self.root, 'review')
        row = dict(self.board.get.return_value, snapshot=self.pin, key=key)
        self.board.get.return_value = row
        self.assertEqual(d.chat_review(self.root, self.board, 'review', origin)['status'], 'ready')
        self.board.enqueue.assert_called_once_with('review', self.pin, key, origin=origin, scoped=True)
        self.board.ready.return_value = [row]
        self.board.claim.return_value = dict(row, origin=origin, status='running', attempt='b' * 32)
        api = self.api()

        @contextmanager
        def starting_session(*args):
            (self.root / 'profile-access.json').unlink()
            yield SimpleNamespace(client=api)

        with patch.object(d, 'managed_session', side_effect=starting_session) as launch, \
                patch.object(d, '_agent_choice', return_value={'selected': 'lab'}):
            self.assertEqual(d.once(self.root, self.board, registry)['status'], 'blocked')
        launch.assert_called_once()
        api.start.assert_not_called()
        self.assertFalse(list(self.root.rglob('analysis.txt')))
        self.assertFalse(list(self.root.rglob('summary.json')))

    def test_managed_api_refuses_legacy_shared_credential_even_if_present(self):
        self.managed()
        device = self.registry()["lab"]
        with patch.dict(d.agent_runs._KEYS, {"lab": "x" * 32}, clear=True):
            with self.assertRaises(ValueError):
                d.agent_transport(device)

    def test_isolated_receiver_package_excludes_worker_and_user_config(self):
        import subprocess
        import zipfile

        path = self.root / "receiver.pyz"
        result = subprocess.run([sys.executable, "-IB", Path(d.__file__).with_name("compute.py"),
                                 "bundle-receiver", str(path)], capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, "receiver packaging failed")
        with zipfile.ZipFile(path) as archive:
            self.assertEqual(set(archive.namelist()), {"__main__.py", "session_windows.py",
                                                     "agent_session.py", "storage.py"})
            for name in archive.namelist():
                original = "session_receiver.py" if name == "__main__.py" else name
                from hermes_compute.bundles import flat_source
                section = "worker" if original == "storage.py" else "agents"
                self.assertEqual(archive.read(name), flat_source(f"{section}/{original}"))
        before = path.read_bytes()
        rejected = subprocess.run([sys.executable, "-ISB", path], input=b"{}\n", capture_output=True)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertNotIn(b"Traceback", rejected.stderr)
        self.assertEqual(path.read_bytes(), before)

    def test_analysis_is_not_a_worker_command_or_a_legacy_permission(self):
        self.assertNotIn("analysis", d.OPERATIONS)
        for mode in ("compute", "hybrid", "monitor", "inference"):
            with self.subTest(mode=mode), patch.object(d.compute, "probe_workers",
                                                       return_value=({"lab": self.sample()}, {})):
                self.registry(mode)
                plan = d.monitor(self.root, self.board)["plans"]["review"]
                self.assertEqual(plan.get("operation"), "analysis")
                self.assertIsNone(plan["selected"])
                self.assertIn("agent_not_allowed", plan["reasons"]["lab"])

    def test_owner_holds_one_type_without_extending_or_changing_grants(self):
        reg = self.registry("compute-agent")
        device = reg["lab"]
        rev = d.fleet.revision(device)
        with patch.object(d.compute, "request", side_effect=AssertionError("no contact")):
            first = d.fleet.action(self.root, "pause-compute", "lab", rev)
            self.assertEqual(first["state"], "active")
            with self.assertRaises(ValueError):
                d.fleet.action(self.root, "pause-agent", "lab", rev)
            new = devices(d.load(self.root / "devices.json"))["lab"]
            self.assertEqual(d.agent_runs.binding(new), d.agent_runs.binding(device))
            self.assertEqual(d.compute.profile_mode(new), "agent")
            self.assertTrue(d.fleet.permitted(new, "review", self.rule))
            self.assertFalse(d.fleet.permitted(new, "build", {"operation": "java"}))
            second = d.fleet.action(self.root, "pause-agent", "lab", first["revision"])
            held = devices(d.load(self.root / "devices.json"))["lab"]
            self.assertEqual(d.compute.profile_mode(held), "monitor")
            self.assertFalse(d.fleet.permitted(held, "review", self.rule))
            self.assertFalse(d.profiles.approved_agent(held["profile"], "review", self.pin))
            third = d.fleet.action(self.root, "resume-compute", "lab", second["revision"])
            only = devices(d.load(self.root / "devices.json"))["lab"]
            self.assertEqual(d.compute.profile_mode(only), "compute")
            self.assertFalse(d.fleet.permitted(only, "review", self.rule))
            fourth = d.fleet.action(self.root, "resume-agent", "lab", third["revision"])
            end = devices(d.load(self.root / "devices.json"))["lab"]
            self.assertEqual(end["profile"], device["profile"])
            self.assertNotEqual(fourth["revision"], rev)
            self.assertFalse(d.profiles.approved_agent(end["profile"], "review", "1" * 64))
        with patch.object(d.compute, "connect", side_effect=AssertionError("no connection")):
            with self.assertRaisesRegex(ValueError, "disallows"):
                d.compute.request(SimpleNamespace(action="run", route=None), new)

    def test_controls_cannot_grant_a_type_or_unpause_the_machine(self):
        for mode, kind in [("compute", "agent"), ("agent", "compute"), ("hybrid", "agent"),
                           ("monitor", "compute"), ("inference", "agent")]:
            dev = self.registry(mode)["lab"]
            prev = (self.root / "devices.json").read_bytes()
            for verb in ("pause-", "resume-"):
                with self.assertRaises(ValueError):
                    d.fleet.action(self.root, verb + kind, "lab", d.fleet.revision(dev))
            self.assertEqual((self.root / "devices.json").read_bytes(), prev)
        dev = self.registry("compute-agent")["lab"]
        stopped = d.fleet.action(self.root, "pause", "lab", d.fleet.revision(dev))
        with self.assertRaises(ValueError):
            d.fleet.action(self.root, "pause-agent", "lab", stopped["revision"])
        for holds in (["agent"], ["other"], ["compute", "compute"], "compute", [True]):
            with self.assertRaises(ValueError):
                d.profiles.validate(dict(mode="compute", holds=holds))

    def test_paused_type_prevents_claim_and_preserves_old_recovery(self):
        api = self.api()
        api.status.side_effect = TimeoutError()
        task = self.run_agent(api)["task_id"]
        dev = devices(d.load(self.root / "devices.json"))["lab"]
        d.fleet.action(self.root, "pause-agent", "lab", d.fleet.revision(dev))
        reg = devices(d.load(self.root / "devices.json"))
        self.assertNotEqual(d.fleet.revision(dev), d.fleet.revision(reg["lab"]))
        self.assertIsNone(d.fleet.claim_current(self.root, self.board, task, "review", dev, self.rule))
        with self.assertRaisesRegex(ValueError, "agent not approved"):
            d.submit(self.root, self.board, "review")
        api.status.side_effect = None
        with patch.object(d, "agent_transport", return_value=api):
            self.assertEqual(d.reconcile_agent(self.root, self.board, task)["status"], "recovered")
        api.start.assert_called_once()
        with patch.object(d.compute, "probe_workers", return_value=({"lab": self.sample()}, {})):
            info = d.monitor(self.root, self.board)
            self.assertEqual(info["devices"][0]["permissions"], {"compute": True, "agent": False})
            self.assertNotIn("analysis", info["devices"][0]["operations"])
            self.assertNotIn(self.agent["address"], str(info))

    def test_worker_permission_and_analysis_pin_are_independent(self):
        for mode, build in (("agent", False), ("compute-agent", True)):
            reg = self.registry(mode)
            with patch.object(d.compute, "probe_workers", return_value=({"lab": self.sample()}, {})):
                self.assertEqual(d.monitor(self.root, self.board)["plans"]["review"]["selected"], "lab")
                decision = d.automatic(self.root, self.board, "review", reg, enqueue=False)
                self.assertEqual(decision["decision"], "remote")
                self.assertEqual(decision["executor"], "agent")
                self.board.enqueue.assert_not_called()
            self.assertEqual(d.profiles.capabilities(reg["lab"]["profile"])["compute"], build)
            with patch.object(d.compute, "connect", side_effect=AssertionError("no network")):
                if not build:
                    with self.assertRaisesRegex(ValueError, "profile disallows"):
                        d.compute.request(SimpleNamespace(action="run", route=None), reg["lab"])
            for k, pin in [("other", self.pin), ("review", "f" * 64)]:
                self.assertIsNone(d.compute.rank_workers(
                    reg, {"lab": self.sample()}, {}, "analysis", pin, analysis_name=k
                )["selected"])

    def test_reject_implicit_agent_access_and_unsafe_endpoints(self):
        for bad in [dict(address="127.0.0.1"), dict(address="10.0.0.2"), dict(port=True),
                    dict(recipes={}), dict(secret="bad"), dict(recipes={"review": "current"})]:
            with self.assertRaises(ValueError):
                d.profiles.validate(dict(mode="agent", peer=self.agent | bad))
        for mode in ("compute", "monitor", "inference", "hybrid"):
            with self.assertRaises(ValueError):
                d.profiles.validate(dict(mode=mode, peer=self.agent))

    def test_worker_only_cannot_queue_analysis(self):
        self.registry("compute")
        with self.assertRaisesRegex(ValueError, "agent not approved"):
            d.submit(self.root, self.board, "review")
        self.board.enqueue.assert_not_called()

    def queued(self):
        reg = self.registry("compute-agent")
        d.submit(self.root, self.board, "review")
        key = self.board.enqueue.call_args.args[2]
        row = dict(self.board.get.return_value, snapshot=self.pin, key=key)
        self.board.get.return_value = row
        self.board.ready.return_value = [row]
        self.board.claim.return_value = dict(row, status="running", attempt="b" * 32)
        self.board.finish.side_effect = lambda *a: row.update(status="done")
        self.board.block.side_effect = lambda *a: row.update(status="blocked")
        return reg

    def test_selects_peer_not_worker_and_rechecks_at_claim(self):
        reg = self.queued()
        with patch.object(d.compute, "probe_workers", return_value=({"lab": self.sample()}, {})), \
             patch.object(d.compute, "select_worker", return_value={"selected": None}) as worker:
            row = self.board.ready.return_value[0]
            assignment = d._assign(self.root, self.board, reg, row)
            worker.assert_not_called()
            self.assertIsNotNone(assignment)
            self.registry("compute")
            self.assertIsNone(d._assign(self.root, self.board, reg, row))
            self.board.claim.assert_called_once()

    def run_agent(self, api):
        reg = self.queued()
        with (
            patch.object(d.compute, "probe_workers", return_value=({"lab": self.sample()}, {})),
            patch.object(d.compute, "request", side_effect=AssertionError("no Worker run")) as worker,
            patch.object(d, "agent_transport", return_value=api, create=True),
            patch.object(d.time, "sleep"),
        ):
            outcome = d.once(self.root, self.board, reg)
            worker.assert_not_called()
            return outcome

    def api(self):
        client = Mock()
        client.start.return_value = dict(run_id="run_" + "c" * 32, status="started", replayed=False)
        client.status.return_value = dict(run_id="run_" + "c" * 32, status="completed", output="reviewed")
        return client

    def test_disconnect_after_acceptance_polls_same_id_and_returns_durable_text(self):
        api = self.api()
        api.status.side_effect = [ConnectionResetError(), api.status.return_value]
        res = self.run_agent(api)
        self.assertEqual(res["status"], "done")
        api.start.assert_called_once()
        text, nonce = api.start.call_args.args
        self.assertIn("def double", text)
        self.assertNotIn(str(self.project), text)
        self.assertEqual(nonce, "b" * 32)
        self.assertEqual([x.args for x in api.status.call_args_list], [("run_" + "c" * 32,)] * 2)
        directory = self.root / "results" / res["task_id"] / nonce
        self.assertEqual(d.load(directory / "peer.json")["run_id"], "run_" + "c" * 32)
        self.assertEqual((directory / "analysis.txt").read_bytes(), b"reviewed")
        self.assertEqual(res["sha256"], d.digest(b"reviewed"))
        self.assertTrue(res["clean"])
        self.assertNotIn("reviewed", str(d.overview(self.root, self.board)))
        self.assertFalse(d.reserved_devices(self.root, self.registry("compute-agent")))

    def test_unknown_delivery_and_wrong_reply_never_resubmit_or_release_host(self):
        api = self.api()
        api.start.side_effect = TimeoutError("private-prompt")
        self.assertEqual(self.run_agent(api)["status"], "blocked")
        api.start.assert_called_once()
        api.status.assert_not_called()
        self.assertEqual(d.reserved_devices(self.root, self.registry()), {"lab"})
        self.assertFalse(any("private-prompt" in f.read_text() for f in self.root.rglob("*.jsonl")))

    def test_foreign_run_cannot_complete(self):
        api = self.api()
        api.status.return_value["run_id"] = "run_" + "f" * 32
        self.assertEqual(self.run_agent(api)["status"], "blocked")
        api.start.assert_called_once()
        self.assertTrue(d.reserved_devices(self.root, self.registry()))
        self.assertFalse(list(self.root.rglob("analysis.txt")))

    def test_changed_source_blocks_before_send_and_does_not_consume_host(self):
        api = self.api()
        (self.project / "sample.py").write_text("changed")
        self.assertEqual(self.run_agent(api)["status"], "blocked")
        api.start.assert_not_called()
        self.assertFalse(d.reserved_devices(self.root, self.registry()))

    def test_owner_recovery_uses_exact_run_without_reissuing_or_reviving_old_claim(self):
        api = self.api()
        api.status.side_effect = TimeoutError()
        task = self.run_agent(api)["task_id"]
        reg = self.registry("compute-agent")
        self.assertEqual(d.reserved_devices(self.root, reg), {"lab"})
        self.assertTrue(hasattr(d, "reconcile_agent"))
        api.status.side_effect = None
        with patch.object(d, "agent_transport", return_value=api):
            self.agent["port"] = 51022
            self.registry("compute-agent")
            with self.assertRaisesRegex(ValueError, "endpoint changed"):
                d.reconcile_agent(self.root, self.board, task)
            self.agent["port"] = 51021
            self.registry("compute-agent")
            result = d.reconcile_agent(self.root, self.board, task)
        self.assertEqual(result["status"], "recovered")
        self.assertFalse(d.reserved_devices(self.root, reg))
        self.assertEqual(d.analysis_result(self.root, self.board, task)["output"], "reviewed")
        self.board.finish.assert_not_called()
        api.start.assert_called_once()
        with self.assertRaises(ValueError):
            d.analysis_result(self.root, self.board, "../escape")
        next(self.root.rglob("analysis.txt")).write_text("replacement")
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            d.analysis_result(self.root, self.board, task)

    def test_known_failure_frees_slot_unknown_interruption_does_not(self):
        api = self.api()
        api.status.return_value["status"] = "failed"
        self.assertEqual(self.run_agent(api)["status"], "blocked")
        self.assertFalse(d.reserved_devices(self.root, self.registry("compute-agent")))
        self.assertFalse(list(self.root.rglob("analysis.txt")))

    def test_missing_credential_or_toolful_gateway_never_receives_source(self):
        reg = self.registry()
        with patch.dict(d.agent_runs._KEYS, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "not configured"):
                d.agent_transport(reg["lab"])
        with patch.dict(d.agent_runs._KEYS, {"lab": "x" * 32}, clear=True):
            api = d.agent_transport(reg["lab"])
            with patch.object(api, "_request", return_value={"data": [{"enabled": True}]}) as request:
                with self.assertRaisesRegex(ValueError, "tools enabled"):
                    api.check()
                request.assert_called_once_with("/v1/toolsets")

    def test_agent_respects_pause_reservation_and_resource_checks(self):
        reg = self.queued()
        row = self.board.ready.return_value[0]
        with patch.object(d.compute, "probe_workers", return_value=({"lab": self.sample()}, {})):
            self.assertIsNone(d._assign(self.root, self.board, reg, row, {("host", "lab-host")}))
        sample = self.sample()
        sample["resources"]["cpu_pct"] = 100
        with patch.object(d.compute, "probe_workers", return_value=({"lab": sample}, {})):
            self.assertIsNone(d._assign(self.root, self.board, reg, row))
        reg["lab"]["control"] = dict(state="paused", revision="d" * 32)
        with patch.object(d.compute, "request") as request:
            self.assertIsNone(d._assign(self.root, self.board, reg, row))
            request.assert_not_called()
        self.board.claim.assert_not_called()

    def test_analysis_is_private_even_with_permissive_service_umask(self):
        import os

        previous = os.umask(0o002)
        try:
            self.assertEqual(self.run_agent(self.api())["status"], "done")
        finally:
            os.umask(previous)
        self.assertEqual(next(self.root.rglob("analysis.txt")).stat().st_mode & 0o777, 0o600)

    def test_agent_transport_checks_machine_and_uses_no_personal_chat(self):
        device = self.registry()["lab"]
        agent = d.agent_runs
        state = dict(BackendState="Running", TUN=True, Self=dict(TailscaleIPs=[]), Peer={
            "node": dict(HostName="wrong-laptop", Online=True, TailscaleIPs=[self.agent["address"]])
        })
        with patch.object(agent.subprocess, "run", side_effect=lambda *a, **k: SimpleNamespace(stdout=json.dumps(state))):
            with self.assertRaisesRegex(ValueError, "route unavailable"):
                agent.verify_route(device)
            state["Peer"]["node"]["HostName"] = "lab-host"
            agent.verify_route(device)
        with patch.dict(agent._KEYS, {"lab": "x" * 32}, clear=True):
            client = agent.Client(device)
            with patch.object(client, "_request") as send:
                client.start("sample", "a" * 32)
                send.assert_called_once_with("/v1/runs", payload={"input": "sample"}, attempt="a" * 32)

    def test_revocation_during_agent_preflight_blocks_before_reservation(self):
        api = self.api()
        api.check.side_effect = lambda: self.registry("compute")
        self.assertEqual(self.run_agent(api)["status"], "blocked")
        api.start.assert_not_called()
        self.assertFalse(d.reserved_devices(self.root, self.registry("compute")))

    def test_private_diagnostic_names_agent_refusal_without_input(self):
        api = self.api()
        api.check.side_effect = ValueError("agent tools enabled")
        self.run_agent(api)
        logs = "".join(p.read_text() for p in (self.root / "logs").glob("*.jsonl"))
        self.assertIn("agent tools enabled", logs)
        self.assertNotIn("def double", logs)
        self.assertNotIn(self.agent["address"], logs)

    def test_unknown_task_never_frees_slot_with_foreign_cleanup(self):
        api = self.api()
        api.status.side_effect = TimeoutError()
        self.run_agent(api)
        folder = next(self.root.rglob("peer.json")).parent
        d.compute.save(folder / "cleanup.json", dict(
            attempt="b" * 32, status="done", clean=True, run_id="run_" + "f" * 32
        ))
        self.assertEqual(d.reserved_devices(self.root, self.registry()), {"lab"})

    def test_gateway_rejection_has_no_worker_fallback(self):
        api = self.api()
        api.check.side_effect = ValueError("agent tools enabled")
        self.assertEqual(self.run_agent(api)["status"], "blocked")
        api.start.assert_not_called()
        self.assertFalse(d.reserved_devices(self.root, self.registry()))
