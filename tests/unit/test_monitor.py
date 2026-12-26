import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.controller import compute
from hermes_compute.controller import dispatch as d


class Monitor(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manifest = {
            "hello": dict(
                project="/project",
                include=["Hello.java"],
                snapshot="f" * 64,
                operation="java",
                devices=["a", "b", "c"],
            )
        }
        self.store("recipes.json", self.manifest)
        self.registry: list[dict] = [
            dict(
                id=k,
                host="worker-" + k,
                user="priv-user",
                owner=k * 32,
                os="windows",
                root="C:/private",
                python="C:/private/python.exe",
                routes=[dict(name="lan", alias="priv-" + k)],
            )
            for k in "abc"
        ]
        self.store("devices.json", dict(devices=self.registry))
        self.board = Mock()
        self.board.recent.return_value = []

    def store(self, p, data):
        file = self.root / p
        file.parent.mkdir(exist_ok=True, parents=True)
        if p.startswith("results/"):
            (self.root / "results").chmod(0o700)
            file.parent.chmod(0o700)
        file.write_text(json.dumps(data))
        file.chmod(0o600)

    def reading(self, cpu):
        return dict(
            resources=dict(
                cpu_pct=cpu,
                gpu_pct=7,
                ram_total=8 << 30,
                ram_free=3 << 30,
                disk_free=15 << 30,
                sampled_at=time.time() - 1,
                cpu_c=56,
            ),
            connection=dict(windows_snapshot="f" * 64, blocked=[], connect_ms=121, route="lan", pid=17),
            attempts=[],
            operations=["java"],
            limit=1 << 30,
            reserve=1 << 30,
            used=1,
            reasons=[],
        )

    def monitor(self):
        self.assertTrue(hasattr(d, "monitor"), "no device view")
        return d.monitor(self.root, self.board)

    def test_model_discovery_and_current_work_are_independent(self):
        row = dict(self.reading(4), local_model=dict(name='demo', available=True, port=8000))
        with patch.object(compute, 'request', return_value=row), patch('hermes_compute.controller.model_task.running', return_value=False):
            card = self.monitor()['devices'][0]
            self.assertEqual(card['local_model'], dict(name='demo', available=True, running=False))
            row['local_model']['available'] = False
            self.assertFalse(self.monitor()['devices'][0]['local_model']['available'])
            row['local_model']['available'] = 'true'
            self.assertNotIn('local_model', self.monitor()['devices'][0])

    def test_inventory_and_installation_are_not_grants(self):
        observed = dict(state='online', names=['model-b'], approved=False, busy=None)
        row = dict(self.reading(4), hermes_detected=True, model_inventory=observed,
                   local_model=dict(name='model-a', available=False))
        with patch.object(compute, 'request', return_value=row):
            card = self.monitor()['devices'][0]
            self.assertEqual(card.get('agent_check'), 'detected')
            self.assertEqual(card.get('model_inventory'), dict(observed, running=False))
            self.assertNotIn('local_model', card)
            self.assertNotIn('analysis', card['operations'])
            row['model_inventory'] = dict(observed, names=['../bad'])
            self.assertNotIn('model_inventory', self.monitor()['devices'][0])

    def test_project_agent_requires_runtime_and_active_model(self):
        row: dict = dict(self.reading(4), hermes_detected=True, project_agent=True,
                   model_inventory=dict(state='online', names=['desk'], approved=True, busy=None))
        with patch.object(compute, 'request', return_value=row):
            self.assertEqual(self.monitor()['devices'][0]['agent_check'], 'prepared')
            row['model_inventory']['approved'] = False
            self.assertNotEqual(self.monitor()['devices'][0]['agent_check'], 'prepared')
            row['project_agent'] = False
            self.assertEqual(self.monitor()['devices'][0]['agent_check'], 'unavailable')

    def test_explicit_speed_check_is_private_bound_and_never_automatic(self):
        from hermes_compute.controller import fleet
        registry = d.devices(d.load(self.root / "devices.json"))
        a = registry["a"]
        revision = fleet.revision(a)
        stats = dict(route="lan", connect_ms=178, rtt_ms=5, upload_mbps=35, download_mbps=86, bytes_each=1048576)
        with patch.object(compute, "measure_link", return_value=stats, create=True) as transfer, \
                patch.object(compute, "request", return_value=self.reading(8)):
            self.assertNotIn("link", self.monitor()["devices"][0])
            transfer.assert_not_called()
            self.assertTrue(hasattr(d, "measure_device"), "no owner-initiated measurement")
            with self.assertRaises(ValueError):
                d.measure_device(self.root, "a", "2" * 32)
            with patch.object(d, "reserved_devices", return_value={"a"}), self.assertRaises(ValueError):
                d.measure_device(self.root, "a", revision)
            transfer.assert_not_called()
            reply = d.measure_device(self.root, "a", revision)
            self.assertEqual(reply["revision"], revision)
            self.assertEqual(reply["id"], "a")
            link = self.monitor()["devices"][0]["link"]
            self.assertEqual(link, dict(stats, measured_at=reply["measured_at"]))
            self.assertNotIn("owner", json.dumps(reply))
            self.assertEqual(transfer.call_count, 1)
            self.assertEqual(transfer.call_args.args[1], "lan")
            with patch.object(d.time, "time", return_value=reply["measured_at"] + 3601):
                self.assertIsNone(d.saved_link(self.root, a, "lan"))
            self.assertIsNone(d.saved_link(self.root, dict(a, owner="d" * 32), "lan"))
            self.assertIsNone(d.saved_link(self.root, a, "radio"))
            transfer.side_effect = EOFError
            with self.assertRaises(EOFError):
                d.measure_device(self.root, "a", revision)
            self.assertEqual(transfer.call_count, 2)
            self.assertIsNone(d.saved_link(self.root, a, "lan"))

    def test_explicit_checks_report_only_recent_same_route_speed_variation(self):
        from hermes_compute.controller import fleet
        dev = d.devices(d.load(self.root / "devices.json"))["a"]
        rev = fleet.revision(dev)
        stats = dict(route="lan", connect_ms=178, rtt_ms=5, upload_mbps=35, download_mbps=86, bytes_each=1048576)
        with patch.object(compute, "measure_link", return_value=stats) as send:
            first = d.measure_device(self.root, "a", rev)
            self.assertNotIn("variation", first)
            for speed in [40, 42, 44, 45, 50]:
                stats["upload_mbps"] = speed
                reply = d.measure_device(self.root, "a", rev)
            self.assertEqual(reply.get("variation"), {"samples": 5, "spread_pct": 20})
            self.assertEqual(d.saved_link(self.root, dev, "lan")["variation"], reply["variation"])
            self.assertNotIn("samples_raw", reply)
            self.assertEqual(send.call_count, 6)
            with patch.object(d.time, "time", return_value=reply["measured_at"] + 3601):
                self.assertNotIn("variation", d.measure_device(self.root, "a", rev))

    def test_measurement_honors_pause_and_reservation_during_contact(self):
        from hermes_compute.controller import fleet
        self.assertTrue(hasattr(d, "measure_device"), "missing link guard")
        registry = d.devices(d.load(self.root / "devices.json"))
        rev = fleet.revision(registry["a"])
        def measure(device, route, **options):
            with self.assertRaises(BlockingIOError):
                d.measure_device(self.root, "a", rev)
            fleet.action(self.root, "pause", "a", rev)
            return dict(route=route, connect_ms=100, rtt_ms=2, upload_mbps=10, download_mbps=8, bytes_each=1048576)
        with patch.object(compute, "measure_link", side_effect=measure, create=True) as transfer:
            with self.assertRaises(ValueError):
                d.measure_device(self.root, "a", rev)
            paused = d.devices(d.load(self.root / "devices.json"))["a"]
            with self.assertRaises(ValueError):
                d.measure_device(self.root, "a", fleet.revision(paused))
            transfer.assert_called_once()
            self.assertIsNone(d.saved_link(self.root, registry["a"], "lan"))

    def test_profile_enforced_in_rank_direct_request_and_monitor(self):
        from types import SimpleNamespace

        from hermes_compute.network.routes import devices

        for row, profile in zip(
            self.registry,
            [dict(mode="monitor"), dict(mode="inference"), dict(mode="hybrid", gpu_max=7)],
            strict=True,
        ):
            row["profile"] = profile
        self.store("devices.json", dict(devices=self.registry))
        try:
            registry = devices(dict(devices=self.registry))
        except ValueError:
            self.fail("device profiles not integrated")
        with patch.object(compute, "request", side_effect=lambda args, dev: self.reading(5)) as send:
            view = self.monitor()
            self.assertEqual({x.args[1]["id"] for x in send.call_args_list}, {"a", "c"})
            plan = view["plans"]["hello"]
            self.assertIsNone(plan["selected"])
            self.assertIn("profile_gpu_high", plan["reasons"]["c"])
            self.assertEqual([x["mode"] for x in view["devices"]], ["monitor", "inference", "hybrid"])
            self.assertEqual(view["devices"][0]["operations"], [])
            self.assertEqual(view["devices"][0]["status"], "monitor")
            self.assertEqual(view["devices"][1]["status"], "inference")
            send.reset_mock()
            result = compute.select_worker(registry, "java", "f" * 64)
            self.assertEqual([call.args[1]["id"] for call in send.call_args_list], ["c"])
            self.assertIsNone(result["selected"])
        with patch.object(compute, "connect", side_effect=AssertionError("unexpected transport")) as con:
            for k in ("a", "b"):
                with self.assertRaises(ValueError):
                    compute.request(SimpleNamespace(action="run", route=None), registry[k])
            with self.assertRaises(ValueError):
                compute.request(SimpleNamespace(action="probe", route=None), registry["b"])
            con.assert_not_called()
        for profile in (None, {"mode": "other"}, {"gpu_max": True}, {"endpoint": "x"}):
            with self.assertRaises(ValueError):
                devices(dict(devices=[dict(self.registry[0], profile=profile)]))

    def test_availability_and_privacy(self):
        def probe(args, dev):
            self.assertEqual(args.action, "probe")
            if dev["id"] == "c":
                raise EOFError("private SSH message")
            return self.reading(12 if dev["id"] == "a" else 90)

        with (
            patch.object(compute, "request", side_effect=probe) as send,
            patch("hermes_compute.projects.snapshot.collect", side_effect=AssertionError("project read")),
        ):
            info = self.monitor()
            self.assertEqual(send.call_count, 3)
        self.assertEqual(info["plans"]["hello"]["selected"], "a")
        devices = info["devices"]
        self.assertEqual([x["id"] for x in devices], ["a", "b", "c"])
        self.assertEqual(devices[0]["metrics"]["cpu_pct"], 12)
        self.assertEqual(devices[2]["status"], "offline")
        self.assertIn("cpu_high", info["plans"]["hello"]["reasons"]["b"])
        for key in (
            "alias",
            "snapshot",
            "priv-",
            "/project",
            "private",
            "owner",
            "Hello.java",
            "pid",
            "f" * 64,
        ):
            self.assertNotIn(key, json.dumps(info))

    def test_dynamic_plan_checks_scope_without_reading_sources(self):
        (self.root / "sources").mkdir(mode=0o700)
        project = dict(self.manifest["hello"], operation="auto", snapshot="current", devices=["a"])
        self.store("sources/editable.json", dict(entry=project, identity=[1, 2]))
        row = self.reading(5)
        row["connection"]["source_scopes"] = {
            "editable": d.source_scope("editable", project["include"])[1]
        }
        with (
            patch.object(compute, "request", return_value=row) as send,
            patch("hermes_compute.projects.snapshot.collect", side_effect=AssertionError("unexpected read")),
        ):
            info = self.monitor()
            self.assertEqual(send.call_count, 3)
        plan = info["plans"]["editable"]
        self.assertEqual(plan["selected"], "a")
        self.assertFalse(plan["pinned"])
        self.assertIsNone(plan["existing"])
        self.assertEqual(plan["reasons"]["b"], ["not_assigned"])

    def test_offline_device_does_not_consume_another_workers_probe_budget(self):
        started = threading.Event()

        def probe(args, device):
            if device['id'] == 'a':
                self.assertTrue(started.wait(1), 'the second probe waited for the offline worker')
                raise EOFError()
            started.set()
            return self.reading(4)

        with patch.object(compute, 'request', side_effect=probe):
            cards = self.monitor()['devices']
        self.assertEqual([(x['id'], x['status']) for x in cards],
                         [('a', 'offline'), ('b', 'ready'), ('c', 'ready')])

    def test_exhausted_observation_budget_is_not_an_offline_verdict(self):
        with patch.object(compute, 'request', side_effect=EOFError()), \
             patch.object(compute.time, 'monotonic', side_effect=[1.0, 3.0]):
            _, failed = compute.probe_workers({'a': self.registry[0]}, deadline=2, monitor=True)
        self.assertEqual(failed, {'a': ['unchecked']})

    def test_dashboard_reads_retry_only_queue_contention_not_jobs_or_probes(self):
        class Busy(BlockingIOError):
            pass

        self.board.Busy = Busy
        self.board.recent.side_effect = [Busy(), [], Busy(), []]
        with patch.object(d.time, 'sleep'), patch.object(compute, 'request', return_value=self.reading(4)) as send:
            self.assertEqual(self.monitor()['devices'][0]['status'], 'ready')
            self.assertEqual(d.overview(self.root, self.board)['tasks'], [])
        self.assertEqual(send.call_count, 3)
        self.assertEqual(self.board.recent.call_count, 4)
        self.board.enqueue.assert_not_called()
        self.board.claim.assert_not_called()
        self.board.recent.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            self.monitor()

    def test_busy_board_never_fabricates_empty_history_or_hides_telemetry(self):
        self.board.Busy = BlockingIOError
        self.board.recent.side_effect = BlockingIOError()
        with patch.object(d.time, 'sleep'), patch.object(compute, 'request', return_value=self.reading(4)):
            for board in (self.board, None):
                result = d.monitor(self.root, board)
                self.assertEqual(result['devices'][0]['status'], 'ready')
                self.assertEqual(result['plans'], {})
            with self.assertRaises(BlockingIOError):
                d.overview(self.root, self.board)
        self.assertLessEqual(self.board.recent.call_count, 12)

    def test_budget_distinguishes_unchecked_from_offline(self):
        with patch.object(compute, "request") as send:
            samples, failed = compute.probe_workers({"a": self.registry[0]}, deadline=0)
        send.assert_not_called()
        self.assertFalse(samples)
        self.assertEqual(failed, {"a": ["unchecked"]})

    def test_missing_and_remote_unavailable_are_not_empty_success(self):
        self.store("devices.json", {"devices": []})
        self.assertEqual(self.monitor()["devices"], [])
        self.store("devices.json", {"devices": [self.registry[0]]})
        with patch.object(compute, "request", side_effect=TimeoutError()):
            view = self.monitor()
            self.assertEqual(view["devices"][0]["status"], "offline")
            self.assertIsNone(view["plans"]["hello"]["selected"])
        files = list((self.root / "logs").glob("compute-*.jsonl"))
        self.assertEqual(len(files), 1)
        event = json.loads(files[0].read_text())
        self.assertEqual(
            (event["stage"], event["device"], event["error"]), ("probe", "a", "TimeoutError")
        )
        self.assertNotIn("priv-", str(event))
        self.assertNotIn("TimeoutError", str(view))

    def test_connection_exit_and_missing_metric_are_distinct(self):
        self.store("devices.json", {"devices": [self.registry[0]]})
        code = "import sys; sys.stderr.write('private-marker'); sys.exit(255)"
        cmd = [sys.executable, "-ISB", "-c", code]
        with patch.object(compute, "command", return_value=cmd):
            self.assertEqual(self.monitor()["devices"][0]["status"], "offline")
        sample = self.reading(3)
        sample["resources"]["cpu_pct"] = None
        with patch.object(compute, "request", return_value=sample):
            self.assertEqual(self.monitor()["devices"][0]["status"], "limited")
        files = sorted((self.root / "logs").glob("compute-*.jsonl"))
        lines = [line for p in files for line in p.read_text().splitlines()]
        self.assertNotIn("private-marker", str(lines))
        self.assertEqual(len(lines), 2)
        failure, metric = map(json.loads, lines)
        self.assertEqual(failure["transport_exit"], 255)
        self.assertGreaterEqual(failure["elapsed_ms"], 0)
        self.assertIn("cpu_unknown", metric["reasons"])
        self.assertEqual(metric["gpu_pct"], 7)

    def test_unapproved_or_stale_never_selected(self):
        row = self.reading(5)
        row["resources"]["sampled_at"] -= 99
        with patch.object(compute, "request", return_value=row):
            info = self.monitor()
            self.assertIsNone(info["plans"]["hello"]["selected"])
            self.assertIn("time_stale", info["plans"]["hello"]["reasons"]["a"])
        row = self.reading(8)
        row["connection"]["windows_snapshot"] = "e" * 64
        with patch.object(compute, "request", return_value=row):
            self.assertIsNone(self.monitor()["plans"]["hello"]["selected"])

    def test_pinned_result_preview_matches_actual_device_and_cleanup(self):
        rule, key = d.recipe(self.root, "hello")
        task = "t_1234abcd"
        attempt = "0" * 32
        self.board.recent.return_value = [
            dict(task_id=task, key=key, recipe="hello", status="done", snapshot=rule["snapshot"])
        ]
        self.store(
            "results/" + task + "/reservation.json", dict(device="b", snapshot=rule["snapshot"], key=key)
        )
        self.store(
            "results/" + task + "/summary.json",
            dict(
                operation="java",
                status="done",
                attempt=attempt,
                size=260,
                sha256="b" * 64,
                clean=True,
                key=key,
                snapshot=rule["snapshot"],
            ),
        )
        with patch.object(compute, "request", return_value=self.reading(8)):
            info = self.monitor()
            self.assertEqual(info["plans"]["hello"]["existing"], task)
            self.assertEqual(info["plans"]["hello"]["files"], 1)
        row = d.overview(self.root, self.board)["tasks"][0]
        self.assertEqual(row["device"], "b")
        self.assertTrue(row["clean"])

    def test_untrusted_or_mismatched_metadata_is_not_presented(self):
        task = "t_1234abcd"
        self.board.recent.return_value = [
            dict(task_id=task, key="a" * 64, recipe="hello", status="running", snapshot="f" * 64)
        ]
        self.store(
            "results/" + task + "/reservation.json", dict(device="b", snapshot="f" * 64, key="c" * 64)
        )
        self.assertNotIn("device", d.overview(self.root, self.board)["tasks"][0])
        self.store(
            "results/" + task + "/reservation.json", dict(device="a", snapshot="f" * 64, key="a" * 64)
        )
        self.assertEqual(d.overview(self.root, self.board)["tasks"][0]["device"], "a")


if __name__ == "__main__":
    unittest.main()
