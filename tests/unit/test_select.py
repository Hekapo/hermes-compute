import sys
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.controller import compute
from hermes_compute.network import routes


def dev(name, os="windows"):
    return dict(
        id=name,
        host="host-" + name,
        user="builder",
        os=os,
        owner=name * 32,
        root="C:/Builder",
        python="C:/py/python.exe",
        routes=[dict(name="lan", alias="net-" + name)],
    )


def sample(cpu=15):
    return dict(
        kind="probe",
        operations=["java"],
        connection=dict(windows_snapshot="f" * 64, blocked=[], connect_ms=120),
        resources=dict(
            cpu_pct=cpu,
            gpu_pct=6,
            ram_free=3 << 30,
            ram_total=8 << 30,
            disk_free=12 << 30,
            sampled_at=time.time() - 1,
        ),
        used=512,
        limit=1 << 30,
        reserve=1 << 30,
        attempts=[],
        reasons=[],
    )


class Select(unittest.TestCase):
    def choose(self, devices, readings, **kwargs):
        self.assertTrue(hasattr(compute, "select_worker"))

        def probe(args, d):
            self.assertEqual(args.action, "probe")
            row = readings[d["id"]]
            if isinstance(row, Exception):
                raise row
            return row

        with patch.object(compute, "request", side_effect=probe):
            return compute.select_worker(devices, "java", "f" * 64, **kwargs)

    def setUp(self):
        self.ds = {k: dev(k) for k in ["a", "b"]}

    def test_least_loaded_not_first(self):
        self.assertEqual(self.choose(self.ds, dict(a=sample(54), b=sample(12)))["selected"], "b")

    def test_local_never_auto(self):
        self.ds["b"]["routes"] = [dict(name="local", local=True)]
        self.assertIsNone(self.choose(self.ds, dict(a=EOFError()))["selected"])

    def test_declined_stale_and_conflicting(self):
        for key, bad in [
            ("operations", []),
            ("attempts", ["x"]),
            ("reasons", ["on_battery"]),
            ("limit", 500),
            ("connection", dict(windows_snapshot="a" * 64, blocked=[])),
            ("resources", dict(sample()["resources"], sampled_at=time.time() - 45)),
            ("resources", dict(sample()["resources"], gpu_pct=99)),
        ]:
            with self.subTest(key=key):
                report = self.choose(self.ds, dict(a=dict(sample(), **{key: bad}), b=sample(93)))
                self.assertIsNone(report["selected"])
                self.assertTrue(report["reasons"]["a"])

    def test_selected_route_only_and_no_new_device_on_timeout(self):
        case = dev("a")
        case["routes"].append(
            dict(
                name="wifi",
                alias="office",
                target="10.203.45.8",
                source="10.203.45.7",
                trust="10.203.44.8",
            )
        )
        cmd = routes.command(case, "wifi")
        self.assertIn("HostKeyAlias=10.203.44.8", cmd)
        self.assertIn("BindAddress=10.203.45.7", cmd)
        case["routes"][1]["alias"] = case["routes"][0]["alias"]
        self.assertEqual(list(routes.devices({"devices": [case]})), ["a"])
        with self.assertRaises(ValueError):
            routes.devices(
                {
                    "devices": [
                        case,
                        dict(dev("b"), routes=[dict(name="extra", alias=case["routes"][0]["alias"])]),
                    ]
                }
            )
        for value in ("0.0.0.0", "127.0.0.1", "8.8.8.8", "x -ofoo", "169.254.0.2"):
            case["routes"][1]["target"] = value
            with self.assertRaises(ValueError):
                routes.devices({"devices": [case]})

    def test_link_up_reads_carrier_and_refuses_unknown_without_mocking_choice(self):
        import socket
        import tempfile

        device = dev("a")
        device["routes"].append(dict(name="wifi", alias="wireless"))
        device["profile"] = dict(route_links={"lan": "eth0", "wifi": "wlan0"})
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for iface in ("eth0", "wlan0"):
                (base / iface).mkdir()
                (base / iface / "operstate").write_text("up\n")
                (base / iface / "carrier").write_text("1\n")
            with patch.object(socket, "if_nametoindex", return_value=3), \
                    patch.object(compute, "Path", return_value=base):
                self.assertIs(compute.link_up("eth0"), True)
                self.assertEqual(compute.available_route(device), "lan")
                (base / "eth0/carrier").write_text("0\n")
                self.assertIs(compute.link_up("eth0"), False)
                self.assertEqual(compute.available_route(device), "wifi")
                (base / "eth0/carrier").write_text("?\n")
                with self.assertRaises(ValueError):
                    compute.available_route(device)
                (base / "eth0/operstate").write_text("lowerlayerdown\n")
                self.assertIs(compute.link_up("eth0"), False)

    def test_compare_all_admitted_workers_with_full_cost_and_reselect_at_assignment(self):
        from hermes_compute.controller import dispatch
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rule = dict(operation="java", snapshot="f" * 64, project="/fixture", include=["a.java"],
                        devices=["a", "b"])
            compute.save(root / "recipes.json", {"demo": rule})
            estimates = dict(a=dict(local_ms=50000, worker_ms=1000, result_bytes=20_000_000, mbps=1),
                             b=dict(local_ms=50000, worker_ms=4000, result_bytes=20_000_000, mbps=500))
            compute.save(root / "costs.json", {"demo": estimates})
            samples = dict(a=sample(8), b=sample(28))
            _, key = dispatch.recipe(root, "demo")
            row = dict(task_id="t_1234abcd", key=key, recipe="demo", snapshot=rule["snapshot"])
            with patch.object(compute, "probe_workers", return_value=(samples, {})), \
                    patch.object(dispatch.fleet, "claim_current", return_value={}) as claim:
                pick, _ = dispatch._choose_build(root, "demo", rule, self.ds, None)
                self.assertEqual(pick["selected"], "b")
                plan = dispatch.automatic(root, None, "demo", self.ds, enqueue=False)
                self.assertEqual((plan["decision"], plan["reason"]), ("remote", "fixed_worker"))
                claim.assert_not_called()
                first = dispatch._assign(root, None, self.ds, row)
                self.assertEqual(first[3], "b")
                samples["b"]["attempts"] = ["running"]
                second = dispatch._assign(root, None, self.ds, row)
                self.assertEqual(second[3], "a")
                samples["a"]["attempts"] = ["running"]
                self.assertEqual(dispatch.automatic(root, None, "demo", self.ds, enqueue=False)["decision"], "wait")
                self.assertIsNone(dispatch._assign(root, None, self.ds, row))
                self.assertEqual(claim.call_count, 2)

    def test_measured_costs_apply_only_to_complete_admitted_groups(self):
        readings = dict(a=sample(9), b=sample(24))
        for durations, wanted in [({}, "a"), ({"b": 3}, "a"), ({"a": 100, "b": True}, "a"),
                                  ({"a": 100, "b": 10}, "b")]:
            with self.subTest(durations=durations):
                choice = self.choose(self.ds, readings, measured_ms=durations)
                self.assertEqual(choice["selected"], wanted)
        manual = dict(local_ms=30000, worker_ms=1000, result_bytes=1000, mbps=100)
        history = dict(a=100, b=10)
        self.assertEqual(self.choose(self.ds, readings, measured_ms=history,
                                     estimates=dict(a=manual, b=dict(manual, worker_ms=3000)))["selected"], "a")
        readings["b"]["attempts"] = ["active"]
        self.assertEqual(self.choose(self.ds, readings, measured_ms=history)["selected"], "a")

    def test_measured_link_cost_requires_matching_routes_for_all_admitted_workers(self):
        readings = dict(a=sample(9), b=sample(24))
        for entry in readings.values():
            entry["connection"]["route"] = "lan"
        costs = dict(a=dict(route="lan", transfer_ms=2300), b=dict(route="lan", transfer_ms=50))
        history = dict(a=100, b=400)
        plan = lambda: self.choose(self.ds, readings, measured_ms=history, measured_links=costs)
        self.assertEqual(plan()["selected"], "b")
        readings["a"]["connection"]["route"] = "wifi"
        self.assertEqual(plan()["selected"], "a")
        readings["a"]["connection"]["route"] = "lan"
        costs.pop("b")
        self.assertEqual(plan()["selected"], "a")
        history.clear()
        self.assertEqual(plan()["selected"], "a")

    def test_incomplete_or_invalid_costs_preserve_default_priority(self):
        samples = dict(a=sample(9), b=sample(16))
        valid = dict(local_ms=45000, worker_ms=1000, result_bytes=1024, mbps=100)
        for estimates in ({"b": valid}, {"a": dict(valid, mbps=True), "b": valid},
                          {"a": valid, "b": valid}):
            with patch.object(compute, "probe_workers", return_value=(samples, {})):
                pick = compute.select_worker(self.ds, "java", "f" * 64, estimates=estimates,
                                             transfer_bytes=dict(a=1024, b=1024))
                self.assertEqual(pick["selected"], "a")
        samples["a"]["attempts"] = ["job"]
        with patch.object(compute, "probe_workers", return_value=(samples, {})):
            pick = compute.select_worker(self.ds, "java", "f" * 64,
                                         estimates=dict(a=valid, b=dict(valid, worker_ms=50000)),
                                         transfer_bytes=dict(a=1024, b=1024))
            self.assertEqual(pick["selected"], "b")

    def test_route_costs_consider_bytes_stability_and_carrier_before_contact(self):
        item = dev("a")
        item["routes"].append(dict(name="wifi", alias="station"))
        item["profile"] = dict(route_links=dict(lan="eth0", wifi="wlan0"), route_costs=dict(
            lan=dict(connect_ms=60, mbps=800, success_pct=100),
            wifi=dict(connect_ms=10, mbps=20, success_pct=100)))
        with patch.object(compute, "link_up", return_value=True):
            self.assertEqual(compute.available_route(item), "wifi")
            self.assertEqual(compute.available_route(item, 20 << 20), "lan")
            item["profile"]["route_costs"]["wifi"]["success_pct"] = 50
            self.assertEqual(compute.available_route(item), "lan")
            item["profile"]["route_costs"]["wifi"]["success_pct"] = 100
            entry = sample()
            entry["connection"]["route"] = "lan"
            choice = self.choose({"a": item}, {"a": entry}, transfer_bytes=20 << 20)
            self.assertEqual(choice["route"], "lan")
            with patch.object(compute, "request", side_effect=EOFError) as dial:
                self.assertIsNone(compute.select_worker({"a": item}, "java", "f" * 64,
                                                       transfer_bytes=20 << 20)["selected"])
                dial.assert_called_once()
                self.assertEqual(dial.call_args.args[0].route, "lan")
        with patch.object(compute, "link_up", side_effect=lambda n: n == "wlan0"):
            self.assertEqual(compute.available_route(item, 20 << 20), "wifi")
        self.assertIn("a", routes.devices(dict(devices=[item])))
        for invalid in [dict(mbps=True), dict(connect_ms=-1), dict(success_pct=101), dict(other=0)]:
            cost = item["profile"]["route_costs"]
            bad = dict(cost, lan=dict(cost["lan"], **invalid))
            with self.assertRaises(ValueError):
                routes.devices(dict(devices=[dict(item, profile=dict(item["profile"], route_costs=bad))]))

    def test_owner_link_preference_applies_only_before_contact(self):
        case = dev("a")
        case["routes"].append(dict(name="tailscale", alias="peer"))
        case["profile"] = dict(route_links={"lan": "eth0", "tailscale": "tailscale0"})
        for state, expected in [([True], "lan"), ([False, True], "tailscale"), ([False, False], None)]:
            with self.subTest(state=state), patch.object(compute, "link_up", side_effect=state, create=True), \
                    patch.object(compute, "request") as request:
                reading = sample()
                reading["connection"]["route"] = expected
                request.return_value = reading
                result = compute.select_worker({"a": case}, "java", "f" * 64)
                if expected:
                    request.assert_called_once()
                    self.assertEqual(request.call_args.args[0].route, expected)
                    self.assertEqual(result["route"], expected)
                else:
                    request.assert_not_called()
                    self.assertEqual(result["reasons"]["a"], ["link_down"])
        with patch.object(compute, "link_up", return_value=True, create=True), \
                patch.object(compute, "request", side_effect=EOFError()) as send:
            self.assertIsNone(compute.select_worker({"a": case}, "java", "f" * 64)["selected"])
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0].route, "lan")
        with patch.object(compute, "link_up", side_effect=OSError(), create=True), \
                patch.object(compute, "request") as send:
            self.assertIsNone(compute.select_worker({"a": case}, "java", "f" * 64)["selected"])
            send.assert_not_called()

    def test_no_interface_lookup_for_manual_or_legacy_route(self):
        case = dev("a")
        case["routes"].append(dict(name="wifi", alias="wifi-a"))
        with patch.object(compute, "link_up", side_effect=AssertionError("unexpected"), create=True), \
                patch.object(compute, "request", return_value=sample()) as send:
            compute.probe_workers({"a": case})
            self.assertIsNone(send.call_args.args[0].route)
            case["profile"] = dict(route_links={"lan": "eno1", "wifi": "wlan0"})
            compute.probe_workers({"a": case}, route="wifi")
            self.assertEqual(send.call_args.args[0].route, "wifi")
        for mapping in ({}, {"lan": "eth0"}, {"lan": "../x", "wifi": "eth0"},
                        {"lan": "eth0", "unregistered": "wlan0"}):
            case["profile"] = dict(route_links=mapping)
            with self.assertRaises(ValueError):
                routes.devices({"devices": [case]})

    def test_selection_pins_route_for_run_and_never_switches_after_contact(self):
        args = types.SimpleNamespace(operation="java", expected_snapshot="f" * 64, route=None)
        with patch.object(compute, "select_worker", return_value=dict(selected="a", route="wifi")), \
                patch.object(compute, "request", side_effect=EOFError) as send:
            with self.assertRaises(EOFError):
                compute.run_auto(args, self.ds)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0].route, "wifi")
            self.assertIsNone(args.route)

    def test_automatic_request_no_replay_after_unknown_outcome(self):
        self.assertTrue(hasattr(compute, "run_auto"))
        with (
            patch.object(compute, "select_worker", return_value={"selected": "a"}),
            patch.object(compute, "request", side_effect=EOFError) as calls,
        ):
            with self.assertRaises(EOFError):
                compute.run_auto(
                    types.SimpleNamespace(operation="java", expected_snapshot="f" * 64, route=None),
                    self.ds,
                )
            self.assertEqual(calls.call_count, 1)


if __name__ == "__main__":
    unittest.main()
