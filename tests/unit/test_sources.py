import io
import json
import subprocess as sp
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.controller import compute
from hermes_compute.controller import dispatch as d
from hermes_compute.projects import snapshot
from hermes_compute.worker import tasks


class SourceSelection(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.base = base
        self.src = base / "src"
        self.src.mkdir()
        self.root = base / "control"
        self.root.mkdir(mode=0o700)
        self.file = self.src / "item.py"
        self.file.write_text("a=1")
        self.cfg = self.root / "recipes.json"
        self.entry = dict(
            project=str(self.src),
            include=["item.py"],
            operation="auto",
            devices=["desk"],
            snapshot="current",
        )
        self.save()

    def save(self):
        self.cfg.write_text(json.dumps({"demo": self.entry}))

    def current(self):
        try:
            return d.recipe(self.root, "demo")
        except ValueError as exc:
            self.fail(f"explicit source approval refused: {exc}")

    def test_allowed_catalog_filters_chat_and_does_not_probe_or_read_sources(self):
        from hermes_compute.controller import fleet
        from hermes_compute.projects import snapshot

        device = dict(id="desk", host="offline-box", os="linux", user="builder", owner="a" * 32,
                      root="/worker", python="/usr/bin/python3", routes=[dict(name="lan", alias="near")])
        compute.save(self.root / "devices.json", dict(devices=[device]))
        origin = d.digest(json.dumps(["default", "one"]).encode())
        self.assertTrue(callable(getattr(d, "catalog", None)), "missing private chat catalog")
        with patch.object(snapshot, "collect", side_effect=AssertionError("no file access")), \
                patch.object(compute, "probe_workers", side_effect=AssertionError("no connections")):
            self.assertEqual(d.catalog(self.root, origin), {"projects": []})
            grants = {"demo": dict(profile="default", session="one", operation="pycheck")}
            compute.save(self.root / "catalog-chats.json", grants)
            self.assertEqual(d.catalog(self.root, origin), {"projects": [dict(
                recipe="demo", operation="pycheck", executor="worker", tool="compute_auto", allowed_devices=1)]})
            self.assertEqual(d.catalog(self.root, "f" * 64), {"projects": []})
            with fleet.transaction(self.root) as cfg:
                fleet.set_state(cfg["devices"][0], "paused")
            self.assertEqual(d.catalog(self.root, origin), {"projects": []})

    def test_dynamic_snapshot(self):
        first, k = self.current()
        self.assertEqual(first["operation"], "pycheck")
        self.assertEqual(first["snapshot"], snapshot.key(snapshot.collect(self.src, ["item.py"])[0]))
        self.assertEqual(self.current()[1], k)
        self.file.write_text("a=2")
        second, k2 = self.current()
        self.assertNotEqual(k, k2)
        self.assertNotEqual(first["snapshot"], second["snapshot"])
        self.assertEqual(first["source_name"], "demo")

    def test_java_auto(self):
        (self.src / "Main.java").write_text("class Main {}")
        self.entry["include"] = ["Main.java"]
        self.save()
        self.assertEqual(self.current()[0]["operation"], "java")

    def test_no_mutable_builds(self):
        for op, files in [
            ("auto", ["setup.py"]),
            ("auto", ["build.gradle.kts"]),
            ("auto", ["a.py", "b.java"]),
            ("auto", ["x.sh"]),
            ("auto", [".env"]),
            ("auto", ["../no.py"]),
            ("py-test", ["item.py"]),
            ("android-release", ["item.py"]),
            ("auto", ["item.py", "item.py"]),
        ]:
            self.entry.update(operation=op, include=files)
            self.save()
            with (
                self.subTest(files=files),
                patch("hermes_compute.projects.snapshot.collect", side_effect=AssertionError("unexpected read")),
                self.assertRaises(ValueError),
            ):
                d.recipe(self.root, "demo")

    def test_stale_waiting_card_is_not_rewritten(self):
        first, key = self.current()
        q = Mock()
        q.ready.return_value = [
            dict(recipe="demo", key=key, snapshot=first["snapshot"], task_id="t_12345678")
        ]
        self.file.write_text("a=3")
        with patch.object(compute, "select_worker") as select:
            self.assertEqual(d.once(self.root, q, {})["status"], "blocked")
            select.assert_not_called()
            q.block.assert_called_once()

    def test_links_and_missing_input(self):
        self.current()
        self.file.unlink()
        self.file.symlink_to(self.cfg)
        with self.assertRaises((ValueError, OSError)):
            d.recipe(self.root, "demo")
        self.file.unlink()
        with self.assertRaises((ValueError, OSError)):
            d.recipe(self.root, "demo")

    def test_worker_must_opt_in_before_manifest(self):

        row, _ = self.current()
        args = SimpleNamespace(
            operation="pycheck",
            project=self.src,
            include=["item.py"],
            expected_snapshot=row["snapshot"],
            source_name="demo",
        )
        link = dict(operations=["pycheck"], blocked=[], windows_snapshot=row["snapshot"])
        dev = dict(os="windows", owner="a" * 32)
        for scopes in ({}, {"demo": "b" * 64}, {"wrong": row["source_scope"]}):
            target = io.BytesIO()
            with (
                self.assertRaisesRegex(ValueError, "source"),
                patch(
                    "hermes_compute.controller.compute.expect", side_effect=AssertionError("manifest sent before source approval")
                ),
            ):
                compute.submit(args, dev, io.BytesIO(), target, dict(link, source_scopes=scopes))
            self.assertEqual(target.getvalue(), b"")

    def test_scope_must_bind_exact_name_and_membership(self):
        self.assertTrue(hasattr(tasks, "source_allowed"))
        op, s = tasks.source_scope("demo", ["a.py", "b.py"])
        allowed = {"demo": s}
        self.assertTrue(tasks.source_allowed(allowed, "demo", op, ["b.py", "a.py"]))
        for paths in (["a.py"], ["a.py", "c.py"], ["a.py", "b.py", "c.py"]):
            self.assertFalse(tasks.source_allowed(allowed, "demo", op, paths))
        self.assertFalse(tasks.source_allowed(allowed, "demo", "py-test", ["a.py", "b.py"]))
        self.assertFalse(tasks.source_allowed(allowed, "other", op, ["a.py", "b.py"]))

    def test_real_worker_denies_tamper_before_creating_attempt(self):

        from hermes_compute.common.wire import packet, send

        w = self.base / "worker"
        w.mkdir()
        bundle = w / "worker.pyz"
        compute.bundle(bundle)
        cmd = [sys.executable, "-ISB", str(bundle)]
        reg = json.loads(sp.check_output([*cmd, "init", "--max-cpu", "101"]))["device"]
        allow = sp.run(
            [*cmd, "approve-source", "demo", "--include", "item.py"], capture_output=True, timeout=8
        )
        self.assertEqual(allow.returncode, 0, allow.stdout)

        def attempt(extra):
            with sp.Popen(cmd, stdin=sp.PIPE, stdout=sp.PIPE) as p:
                assert p.stdout and p.stdin
                hello = packet(p.stdout)
                self.assertEqual(hello["source_scopes"]["demo"], self.current()[0]["source_scope"])
                manifest = {"item.py": "a" * 64, **extra}
                send(
                    p.stdin,
                    op="run",
                    owner=reg["owner"],
                    source_name="demo",
                    operation="pycheck",
                    manifest=manifest,
                    snapshot=snapshot.key(manifest),
                    sizes={"a" * 64: 1},
                )
                reply = packet(p.stdout)
                p.stdin.close()
                p.wait(timeout=10)
                return reply["kind"]

        self.assertEqual(attempt({"extra.py": "a" * 64}), "error")
        self.assertEqual(attempt({}), "ready")
        self.assertEqual(list((w / "data/jobs").iterdir()), [])
        revoke = sp.run([*cmd, "revoke-source", "demo"], capture_output=True, timeout=8)
        self.assertEqual(revoke.returncode, 0)
        with sp.Popen(cmd, stdin=sp.PIPE, stdout=sp.PIPE) as p:
            assert p.stdout and p.stdin
            self.assertEqual(packet(p.stdout)["source_scopes"], {})
            p.stdin.close()
            p.wait(timeout=5)

    def test_operator_registration_is_create_only_and_root_bound(self):
        self.assertTrue(hasattr(d, "register_sources"))
        self.cfg.write_text("{}")
        info = d.register_sources(self.root, "demo", self.src, ["item.py"], ["desk"])
        self.assertEqual(info["operation"], "pycheck")
        self.assertIn("demo", d.overview(self.root, Mock(recent=lambda: []))["recipes"])
        self.assertEqual(self.current()[0]["source_scope"], info["scope"])
        with self.assertRaises((ValueError, FileExistsError)):
            d.register_sources(self.root, "demo", self.src, ["item.py"], ["desk"])
        self.src.rename(self.base / "old")
        self.src.mkdir()
        self.file.write_text("a=1")
        with self.assertRaises(ValueError):
            d.recipe(self.root, "demo")

    def test_cost_cannot_trigger_local_execution_or_replace_inputs(self):
        self.assertTrue(hasattr(d, "decide"))
        local = dict(cpu_pct=15, gpu_pct=30)
        choice = {"selected": "desk", "connect_ms": 20}
        p = self.current()[0]
        est = dict(local_ms=90, worker_ms=100, mbps=100, result_bytes=256)
        self.assertEqual(d.decide(p, local, choice, est)["decision"], "local")
        self.assertEqual(d.decide(p, local, choice, None)["decision"], "measure")
        self.assertEqual(d.decide(p, local, dict(selected=None), est)["decision"], "wait")
        self.assertEqual(d.decide(p, dict(cpu_pct=83, gpu_pct=9), choice, est)["decision"], "remote")
        self.assertEqual(d.decide(p, local, choice, dict(est, local_ms=12000))["decision"], "remote")
        self.assertEqual(
            d.decide(p, local, choice, dict(est, local_ms=12000, result_bytes=20000000, mbps=1))[
                "decision"
            ],
            "local",
        )

    def test_planner_and_dispatch_use_the_same_full_transfer_size(self):
        estimate = dict(local_ms=16000, worker_ms=1000, result_bytes=20_000_000, mbps=1)
        compute.save(self.root / "costs.json", {"demo": {"desk": estimate}})
        rule, key = self.current()
        worker = dict(profile=dict(route_costs={"radio": dict(mbps=200, connect_ms=35, success_pct=98)}))
        q = Mock()
        row = dict(task_id="t_4abcdeff", recipe="demo", key=key, snapshot=rule["snapshot"])
        with patch.object(d.compute, "select_worker", return_value=dict(
                selected="desk", connect_ms=35, route="radio")) as choose, \
                patch("hermes_compute.platform.meters.sample", return_value=dict(cpu_pct=15, gpu_pct=10)), \
                patch.object(d.fleet, "claim_current", return_value=None):
            plan = d.automatic(self.root, q, "demo", {"desk": worker}, enqueue=False)
            self.assertEqual(plan["decision"], "remote")
            self.assertEqual(plan["estimated_ms"], 1936)
            self.assertIsNone(d._assign(self.root, q, {"desk": worker}, row))
            self.assertEqual(choose.call_count, 2)
            for call in choose.call_args_list:
                self.assertEqual(call.kwargs["transfer_bytes"]["desk"], estimate["result_bytes"] + rule["source_bytes"])
            q.enqueue.assert_not_called()

    def test_auto_without_worker_never_submits(self):
        self.assertTrue(hasattr(d, "automatic"))
        q = Mock()
        with patch.object(d.compute, "select_worker", return_value={"selected": None}):
            plan = d.automatic(self.root, q, "demo", {"desk": {}}, enqueue=True)
            self.assertEqual(plan["decision"], "wait")
            q.enqueue.assert_not_called()

    def test_automatic_claim_reconsiders_cost_but_never_turns_into_a_local_run(self):
        rule, key = self.current()
        row = dict(task_id="t_1abcdeff", recipe="demo", key=key, snapshot=rule["snapshot"], automatic=True)
        registry = {"desk": dict(host="one", os="linux", routes=[dict(name="lan", alias="one")])}
        estimate = dict(local_ms=1000, worker_ms=5000, result_bytes=1024, mbps=100)
        choice = dict(selected="desk", connect_ms=35, route="lan")
        q = Mock()
        with patch.object(d, "_choose_build", return_value=(choice, estimate)), \
                patch("hermes_compute.platform.meters.sample", return_value=dict(cpu_pct=12, gpu_pct=0)) as local, \
                patch.object(d.fleet, "claim_current", return_value={}) as claim:
            self.assertIsNone(d._assign(self.root, q, registry, row))
            claim.assert_not_called()
            self.assertFalse(q.mock_calls)
            local.return_value = dict(cpu_pct=88, gpu_pct=0)
            self.assertEqual(d._assign(self.root, q, registry, row)[3], "desk")
            claim.assert_called_once()
            row.pop("automatic")
            local.side_effect = AssertionError("explicit jobs must not be re-planned")
            self.assertEqual(d._assign(self.root, q, registry, row)[3], "desk")

    def test_auto_queues_only_one_approved_revision_on_high_local_load(self):
        q = Mock()
        q.enqueue.return_value = "t_4abcdeff"
        q.get.return_value = dict(task_id="t_4abcdeff", recipe="demo", status="ready")
        row, key = self.current()
        with (
            patch.object(
                d.compute, "select_worker", return_value={"selected": "desk", "connect_ms": 35}
            ),
            patch("hermes_compute.platform.meters.sample", return_value=dict(cpu_pct=88, gpu_pct=30)),
        ):
            plan = d.automatic(self.root, q, "demo", {"desk": {}}, enqueue=False)
            q.enqueue.assert_not_called()
            self.assertEqual(plan["decision"], "remote")
            job = d.automatic(self.root, q, "demo", {"desk": {}}, enqueue=True)
            self.assertEqual(job["status"], "ready")
            q.enqueue.assert_called_once_with("demo", row["snapshot"], key, automatic=True)
            self.file.write_text("a=77")
            q.reset_mock()

            def change(*a, **kw):
                self.file.write_text("a=88")
                return {"selected": "desk", "connect_ms": 35}

            with (
                patch.object(d.compute, "select_worker", side_effect=change),
                self.assertRaises(ValueError),
            ):
                d.automatic(self.root, q, "demo", {"desk": {}}, enqueue=True)
            q.enqueue.assert_not_called()

    def test_binary_renamed_to_python_is_not_a_source(self):
        self.file.write_bytes(b"\x00\x00\x01")
        with self.assertRaises(ValueError):
            d.recipe(self.root, "demo")

    def test_dynamic_grant_never_licenses_a_pinned_operation(self):
        row, _ = self.current()
        args = SimpleNamespace(
            operation="pycheck", project=self.src, include=["item.py"], expected_snapshot=row["snapshot"]
        )
        link = dict(
            operations=["pycheck"],
            fixed_operations=[],
            blocked=[],
            windows_snapshot=row["snapshot"],
            source_scopes={"demo": row["source_scope"]},
        )
        writer = io.BytesIO()
        with self.assertRaisesRegex(ValueError, "fixed operation"):
            compute.submit(args, {"os": "windows"}, io.BytesIO(), writer, link)
        self.assertFalse(writer.getvalue())

    def test_source_registration_cannot_be_substituted_by_identical_content(self):
        self.cfg.write_text("{}")
        d.register_sources(self.root, "demo", self.src, ["item.py"], ["desk"])
        r, _ = self.current()
        self.src.rename(self.base / "moved")
        self.src.mkdir()
        self.file.write_text("a=1")
        writer = io.BytesIO()
        args = SimpleNamespace(
            operation="pycheck",
            project=self.src,
            include=["item.py"],
            source_name="demo",
            expected_snapshot=r["snapshot"],
            source_identity=r.get("source_identity"),
        )
        link = dict(
            operations=["pycheck"],
            fixed_operations=[],
            blocked=[],
            source_scopes={"demo": r["source_scope"]},
        )
        with (
            self.assertRaisesRegex(ValueError, "project replaced"),
            patch("hermes_compute.controller.compute.expect", side_effect=AssertionError("manifest sent")),
        ):
            compute.submit(args, {"os": "windows", "owner": "a" * 32}, io.BytesIO(), writer, link)
        self.assertFalse(writer.getvalue())


if __name__ == "__main__":
    unittest.main()
