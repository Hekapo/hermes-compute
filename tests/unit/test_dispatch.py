import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.controller import dispatch as d


class Dispatch(unittest.TestCase):
    def test_watch_initialization_waits_for_panel_and_never_retries_arbitrary_errors(self):
        class Busy(BlockingIOError):
            pass

        factory = Mock(Busy=Busy, side_effect=[Busy(), self.board])
        self.assertTrue(hasattr(d, "open_queue"), "watch exits on transient QueueBusy")
        with patch.object(d.time, "sleep"):
            self.assertIs(d.open_queue(factory, self.root), self.board)
            self.assertEqual(factory.call_count, 2)
            failed = Mock(Busy=Busy, side_effect=PermissionError())
            with self.assertRaises(PermissionError):
                d.open_queue(failed, self.root)
            failed.assert_called_once()
            stuck = Mock(Busy=Busy, side_effect=Busy())
            with self.assertRaises(Busy):
                d.open_queue(stuck, self.root)
            self.assertLessEqual(stuck.call_count, 21)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.board = Mock()
        self.testid = "t_01acdef2"
        self.row = {"task_id": self.testid, "recipe": "hello", "snapshot": "f" * 64, "status": "ready"}
        self.recipe = dict(
            project="/project",
            include=["Hello.java"],
            snapshot="f" * 64,
            operation="java",
            devices=["build"],
        )
        self.root.joinpath("recipes.json").write_text(json.dumps({"hello": self.recipe}))
        self.board.enqueue.return_value = self.testid
        self.board.get.return_value = self.row
        d.submit(self.root, self.board, "hello")
        self.row["key"] = self.board.enqueue.call_args.args[2]
        self.board.ready.return_value = [self.row]
        self.board.claim.return_value = dict(self.row, attempt="c" * 32, run_id=2, status="running")
        from hermes_compute.network.routes import devices

        cfg = {
            "devices": [
                dict(
                    id=k,
                    host="test-" + k,
                    os="linux",
                    owner=letter * 32,
                    user="test",
                    root="/srv/build",
                    python="/usr/bin/python3",
                    routes=[dict(name="lan", alias=k)],
                )
                for k, letter in [("build", "a"), ("other", "b")]
            ]
        }
        (self.root / "devices.json").write_text(json.dumps(cfg))
        (self.root / "devices.json").chmod(0o600)
        self.registry = devices(cfg)

    def pinned_chat(self):
        grant = dict(profile="default", session="source-chat", operation="java", snapshot=self.recipe["snapshot"])
        d.compute.save(self.root / "catalog-chats.json", {"hello": grant})
        self.assertTrue(hasattr(d, "chat_build"), "missing verified file delivery")
        return d.digest(json.dumps([grant["profile"], grant["session"]]).encode())

    def test_owner_grants_per_chat_preserve_previous_binding_and_isolate_claims(self):
        legacy = self.pinned_chat()
        self.assertTrue(hasattr(d, 'chat_access'), 'missing chat access management')
        target = 'b' * 64
        initial = d.chat_access(self.root, target)
        self.assertFalse(initial['projects'][0]['enabled'])
        self.assertNotIn('/project', str(initial))
        self.assertNotIn('source-chat', str(initial))
        self.assertEqual(d.catalog(self.root, target), {'projects': []})
        enable = dict(recipe='hello', revision=initial['revision'], enabled=True)
        updated = d.chat_access(self.root, target, enable)
        self.assertEqual(updated, d.chat_access(self.root, target))
        self.assertTrue(updated['projects'][0]['enabled'])
        self.assertNotEqual(updated['revision'], initial['revision'])
        self.assertEqual((self.root / 'chat-access.json').stat().st_mode & 0o777, 0o600)
        for invalid in (enable, dict(enable, revision=updated['revision'], enabled=0),
                        dict(enable, revision=updated['revision'], enabled=False, path='/x')):
            with self.assertRaises(ValueError):
                d.chat_access(self.root, target, invalid)
        self.assertEqual(d.catalog(self.root, legacy), d.catalog(self.root, target))
        self.assertTrue(d.catalog(self.root, target)['projects'])
        self.assertFalse(d.catalog(self.root, 'c' * 64)['projects'])
        self.board.reset_mock()
        d.chat_build(self.root, self.board, 'hello', target)
        self.assertTrue(self.board.enqueue.call_args.kwargs['scoped'])
        disable = dict(enable, revision=updated['revision'], enabled=False)
        off = d.chat_access(self.root, target, disable)
        self.assertFalse(off['projects'][0]['enabled'])
        self.assertNotEqual(initial['revision'], off['revision'])
        with self.assertRaises(ValueError):
            d.chat_build(self.root, self.board, 'hello', target)
        self.assertTrue(d.catalog(self.root, legacy)['projects'])
        old = d.chat_access(self.root, legacy)
        d.chat_access(self.root, legacy, dict(disable, revision=old['revision']))
        self.assertFalse(d.catalog(self.root, legacy)['projects'])
        with self.assertRaises(ValueError):
            d.submit(self.root, self.board, 'hello')
        self.assertFalse((self.root / 'results').exists())

    def test_chat_build_verifies_each_read_and_is_scoped_to_initiator(self):
        origin = self.pinned_chat()
        self.assertEqual(d.catalog(self.root, origin)["projects"][0]["tool"], "compute_build")
        self.board.reset_mock()
        with self.assertRaises(ValueError):
            d.chat_build(self.root, self.board, "hello", "0" * 64)
        self.board.enqueue.assert_not_called()
        self.assertEqual(d.chat_build(self.root, self.board, "hello", origin)["status"], "ready")
        self.board.enqueue.assert_called_once_with("hello", self.row["snapshot"], self.row["key"], origin=origin)
        claim = dict(self.board.claim.return_value, origin=origin)
        dev = self.registry["build"]
        d._reserve(self.root, claim, dev, d._host_keys(dev))
        folder = self.root / "results" / self.testid / claim["attempt"]
        folder.mkdir(mode=0o700)
        content = b"verified jar bytes"
        information = dict(attempt=claim["attempt"], operation="java", snapshot=claim["snapshot"], sent_bytes=17)
        receipt = dict(information, status="done", exit=0, sha256=d.digest(content), size=len(content))
        d.compute.save(folder / "request.json", dict(information, owner=dev["owner"], device="build"))
        d.compute.save(folder / "receipt.json", receipt)
        d.compute.save(folder / "cleanup.json", dict(attempt=claim["attempt"], clean=True))
        path = folder / "result.jar"
        d.compute.durable(path, content)
        d._finish(self.root, self.board, claim, self.recipe, dict(receipt, clean=True))
        self.row["status"] = "done"
        result = d.chat_build(self.root, self.board, "hello", origin)
        self.assertEqual(result["file"], str(path))
        self.assertEqual(result["sha256"], d.digest(content))
        self.assertNotIn("file", d.status(self.root, self.board, self.testid))
        path.write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            d.chat_build(self.root, self.board, "hello", origin)
        path.unlink()
        outside = self.root / "private.jar"
        outside.write_bytes(content)
        path.symlink_to(outside)
        with self.assertRaises(ValueError):
            d.chat_build(self.root, self.board, "hello", origin)

    def test_revoked_chat_worker_permission_refuses_launch_after_claim(self):
        origin = self.pinned_chat()
        claim = dict(self.board.claim.return_value, origin=origin)
        (self.root / "catalog-chats.json").unlink()
        dev = self.registry["build"]
        with patch.object(d.compute, "request") as send:
            outcome = d._run_assignment(self.root, self.board, self.row, claim, self.recipe,
                                        "build", dev, d._host_keys(dev))
            self.assertEqual(outcome["status"], "blocked")
            send.assert_not_called()
            self.assertFalse((self.root / "results").exists())

    def test_only_confirmed_comparable_execution_times_inform_selection(self):
        import statistics

        rows = []
        durations = [10, 70, 40, 1000, 30, 2000, True, 0, None, 3600001]
        for number, duration in enumerate(durations):
            snapshot = f"{number:064x}"
            rule = dict(self.recipe, snapshot=snapshot)
            _, key = d._resolve(self.root, "hello", rule)
            claim = dict(self.row, key=key, snapshot=snapshot, task_id=f"t_{number:08x}",
                         attempt=f"{number:032x}", status="done")
            device = self.registry["build"]
            d._reserve(self.root, claim, device, d._host_keys(device))
            folder = self.root / "results" / claim["task_id"] / claim["attempt"]
            folder.mkdir(mode=0o700)
            common = dict(operation="java", attempt=claim["attempt"], snapshot=snapshot, sent_bytes=2)
            d.compute.save(folder / "request.json", dict(common, device="build", owner=device["owner"]))
            receipt = dict(common, exit=0, status="done", size=15, sha256="4" * 64)
            if duration is not None:
                receipt["worker_elapsed_ms"] = duration
            d.compute.save(folder / "receipt.json", receipt)
            d.compute.save(folder / "cleanup.json", dict(attempt=claim["attempt"], clean=True))
            d._finish(self.root, self.board, claim, rule, dict(receipt, clean=True))
            self.assertNotIn("worker_elapsed_ms", self.board.finish.call_args.args[1])
            self.assertNotIn("worker_elapsed_ms", d._summary(self.root, claim))
            rows.append(claim)
        self.assertIn("worker_elapsed_ms", d.load(self.root / "results/t_00000000/summary.json"))
        history = lambda: d._measured_times(self.root, "hello", self.recipe, self.registry, rows)
        self.assertEqual(history(), {"build": statistics.median(durations[:5])})
        self.assertEqual(d._measured_times(self.root, "hello", self.recipe, self.registry, rows[6:]), {})
        self.board.recent.return_value = rows
        with patch.object(d.compute, "select_worker", return_value={"selected": "build"}) as choose:
            _, estimate = d._choose_build(self.root, "hello", self.recipe, self.registry, None, board=self.board)
            self.assertEqual(choose.call_args.kwargs["measured_ms"], history())
            self.assertIsNone(estimate)
            stats = dict(route="lan", connect_ms=10, rtt_ms=6, upload_mbps=8, download_mbps=1,
                         bytes_each=1048576, measured_at=1)
            with patch.object(d, "saved_link", return_value=stats):
                d._choose_build(self.root, "hello", dict(self.recipe, source_bytes=9000),
                                self.registry, None, board=self.board)
            self.assertEqual(choose.call_args.kwargs.get("measured_links"),
                             {"build": dict(route="lan", transfer_ms=16)})
            self.assertIsNone(choose.call_args.kwargs["estimates"].get("build"))
        self.assertEqual(d._measured_times(self.root, "hello", dict(self.recipe, project="/different"), self.registry, rows), {})
        rows[0]["key"] = "0" * 64
        rows[1]["status"] = "running"
        (self.root / "results/t_00000002" / rows[2]["attempt"] / "cleanup.json").unlink()
        rows[3]["snapshot"] = "b" * 64
        self.assertEqual(history(), {"build": 1015})
        self.registry["build"]["owner"] = "1" * 32
        self.assertEqual(history(), {})

    def test_explicit_measurement_excludes_claim_without_blocking_a_different_host(self):
        from hermes_compute.controller import fleet
        dev = self.registry["build"]
        self.board.reset_mock()

        def during(device, route, **kwargs):
            with patch.object(d.compute, "select_worker", return_value={"selected": "build"}):
                result = d.once(self.root, self.board, self.registry)
                self.assertEqual(result, {"status": "waiting"})
                self.board.claim.assert_not_called()
            with d.ExitStack() as other:
                d._take_slots(other, self.root, d._host_keys(self.registry["other"]))
            return dict(route=route, connect_ms=8, rtt_ms=1, upload_mbps=20, download_mbps=40, bytes_each=1048576)

        with patch.object(d.compute, "measure_link", side_effect=during, create=True):
            self.assertEqual(d.measure_device(self.root, "build", fleet.revision(dev))["route"], "lan")
        with d.ExitStack() as fresh:
            d._take_slots(fresh, self.root, d._host_keys(dev))

    def test_scoped_delivery_cannot_be_preempted_by_an_unbound_submit(self):
        self.pinned_chat()
        self.board.reset_mock()
        with self.assertRaises(ValueError):
            d.submit(self.root, self.board, "hello")
        self.board.enqueue.assert_not_called()

    def diagnostics(self):
        return [
            json.loads(line)
            for path in sorted((self.root / "logs").glob("compute-*.jsonl"))
            for line in path.read_text().splitlines()
        ]

    def test_unexpected_error_is_recorded_privately_before_blocking(self):
        def fail(*args):
            raise PermissionError(13, "private-marker", "/secret/private-marker")

        with (
            patch.object(d.compute, "select_worker", return_value={"selected": "build"}),
            patch.object(d.compute, "request", side_effect=fail),
        ):
            self.board.block.side_effect = lambda *_: self.assertTrue(self.diagnostics())
            row = d.once(self.root, self.board, self.registry)
        self.assertEqual(row, {"task_id": self.testid, "status": "blocked"})
        (event,) = self.diagnostics()
        self.assertEqual(event["device"], "build")
        self.assertEqual(event["task"], self.testid)
        self.assertEqual(event["attempt"], "c" * 32)
        self.assertEqual(event["error"], "PermissionError")
        self.assertEqual(event["errno"], 13)
        self.assertIn("dispatch.py:_execute:", str(event["stack"]))
        self.assertNotIn("private-marker", str(event))
        self.assertNotIn("a" * 32, str(event))

    def test_failed_result_preserves_exit_and_cleanup_without_worker_output(self):
        reply = dict(status="timeout", clean=True, exit=124, stdout="private-marker")
        with (
            patch.object(d.compute, "select_worker", return_value={"selected": "build"}),
            patch.object(d.compute, "request", return_value=reply),
        ):
            self.assertEqual(d.once(self.root, self.board, self.registry)["status"], "blocked")
        (event,) = self.diagnostics()
        self.assertEqual((event["status"], event["exit"], event["clean"]), ("timeout", 124, True))
        self.assertNotIn("private-marker", str(event))

    def test_receipt_must_match_leased_attempt(self):
        reply = dict(
            status="done",
            attempt="b" * 32,
            snapshot="f" * 64,
            operation="java",
            sha256="a" * 64,
            size=100,
            clean=True,
            exit=0,
        )
        with (
            patch.object(d.compute, "select_worker", return_value={"selected": "build"}),
            patch.object(d.compute, "request", return_value=reply) as request,
        ):
            self.assertEqual(d.once(self.root, self.board, self.registry)["status"], "blocked")
            self.board.finish.assert_not_called()
            self.assertEqual(request.call_args.args[0].scheduled_attempt, "c" * 32)

    def test_disconnect_fetches_same_attempt_without_resubmitting(self):
        attempts = []

        def request(args, device):
            attempts.append(args.action)
            if args.action == "run":
                folder = args.output / args.scheduled_attempt
                folder.mkdir()
                d.compute.save(
                    folder / "request.json",
                    dict(
                        operation="java",
                        snapshot="f" * 64,
                        device="build",
                        attempt="c" * 32,
                        route="lan",
                    ),
                )
                d.compute.save(folder / "active.json", dict(attempt="c" * 32))
                raise EOFError("receipt interrupted")
            self.assertEqual((args.action, args.attempt, args.route), ("recover", "c" * 32, "lan"))
            return dict(
                status="done",
                attempt="c" * 32,
                snapshot="f" * 64,
                operation="java",
                sha256="a" * 64,
                size=100,
                clean=True,
                exit=0,
            )

        self.board.get.return_value = dict(self.row, status="done")
        with (
            patch.object(d.compute, "select_worker", return_value={"selected": "build"}),
            patch.object(d.compute, "request", side_effect=request),
        ):
            self.assertEqual(d.once(self.root, self.board, self.registry)["status"], "done")
            self.assertEqual(attempts, ["run", "recover"])
            self.board.finish.assert_called_once()
            events = self.diagnostics()
            self.assertEqual([x["stage"] for x in events], ["disconnect", "recovered"])
            self.assertTrue(events[-1]["clean"])
            self.assertEqual({x["attempt"] for x in events}, {"c" * 32})

    def test_watch_processes_later_work_and_releases_lock(self):
        self.assertTrue(hasattr(d, "watch"))
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = [False, True]
        steps = iter(["empty", "done"])

        def one(*args):
            self.assertTrue(d.watching(self.root))
            with self.assertRaises(BlockingIOError):
                d.watch(self.root, self.board, stop, 5)
            return dict(status=next(steps))

        (self.root / "devices.json").write_text('{"devices":[]}')
        with patch.object(d, "once", side_effect=one) as calls:
            d.watch(self.root, self.board, stop, 5)
            self.assertEqual(calls.call_count, 2)
            self.assertFalse(d.watching(self.root))

    def test_monitor_returns_only_permitted_fields(self):
        self.assertTrue(hasattr(d, "overview"))
        self.board.recent.return_value = [dict(self.row, body="private", owner="private")]
        data = d.overview(self.root, self.board)
        self.assertEqual(data["recipes"], ["hello"])
        self.assertFalse(data["watching"])
        self.assertEqual(data["tasks"][0]["task_id"], self.testid)
        for value in ("private", "/project", "snapshot", "devices", "owner"):
            self.assertNotIn(value, json.dumps(data))

    def test_no_unassigned_worker(self):
        with patch.object(d.compute, "select_worker", return_value={"selected": None}) as pick:
            self.assertEqual(d.once(self.root, self.board, self.registry)["status"], "waiting")
            self.board.claim.assert_not_called()
            self.assertEqual(set(pick.call_args.args[0]), {"build"})

    def test_refusal_has_resource_context_but_no_raw_peer_data(self):
        import time

        sample = dict(
            resources=dict(
                cpu_pct=91,
                gpu_pct=7,
                disk_free=9 << 30,
                ram_free=4 << 30,
                ram_total=8 << 30,
                sampled_at=time.time(),
                ac_power=True,
            ),
            connection=dict(connect_ms=34, blocked=[], host="private-marker"),
            operations=["java"],
            attempts=[],
            reasons=["game_active", "private-marker"],
            limit=4 << 30,
            used=0,
            reserve=1 << 30,
        )
        with patch.object(d.compute, "request", return_value=sample):
            self.assertEqual(d.once(self.root, self.board, self.registry)["status"], "waiting")
        self.board.claim.assert_not_called()
        (event,) = self.diagnostics()
        self.assertIn("cpu_high", event["reasons"])
        self.assertIn("game_active", event["reasons"])
        self.assertEqual((event["cpu_pct"], event["task"], event["device"]), (91, self.testid, "build"))
        self.assertNotIn("private-marker", str(event))

    def test_ambiguous_never_retry(self):
        with (
            patch.object(d.compute, "select_worker", return_value={"selected": "build"}),
            patch.object(d.compute, "request", side_effect=EOFError) as request,
        ):
            self.assertEqual(d.once(self.root, self.board, self.registry)["status"], "blocked")
            self.board.block.assert_called_once()
            self.board.finish.assert_not_called()
            self.assertEqual(request.call_count, 1)

    def test_changed_recipe_never_sent(self):
        self.recipe["operation"] = "pycheck"
        self.root.joinpath("recipes.json").write_text(json.dumps({"hello": self.recipe}))
        with patch.object(d.compute, "request") as call:
            self.assertEqual(d.once(self.root, self.board, self.registry)["status"], "blocked")
            call.assert_not_called()

    def test_missing_cleanup_or_wrong_snapshot(self):
        for wrong in [{"clean": False}, {"snapshot": "a" * 64}, {"operation": "pycheck"}, {"exit": 1}]:
            reply = dict(
                status="done",
                attempt="c" * 32,
                snapshot="f" * 64,
                operation="java",
                sha256="b" * 64,
                size=100,
                clean=True,
                exit=0,
            )
            reply.update(wrong)
            with (
                self.subTest(wrong=wrong),
                tempfile.TemporaryDirectory(dir=self.root) as isolated,
                patch.object(d.compute, "select_worker", return_value={"selected": "build"}),
                patch.object(d.compute, "request", return_value=reply),
            ):
                isolated = Path(isolated)
                (isolated / "recipes.json").write_bytes((self.root / "recipes.json").read_bytes())
                (isolated / "devices.json").write_bytes((self.root / "devices.json").read_bytes())
                (isolated / "devices.json").chmod(0o600)
                self.board.reset_mock()
                self.assertEqual(d.once(isolated, self.board, self.registry)["status"], "blocked")
                self.board.finish.assert_not_called()
                self.board.heartbeat.assert_called_once()

    def test_no_user_paths_and_no_raw_results(self):
        for key in ["../hello", "hello x", "--help", "/root", "HELLO"]:
            with self.assertRaises(ValueError):
                d.submit(self.root, self.board, key)
        self.board.get.return_value = dict(self.row, owner="fake", body="private")
        self.assertEqual(
            set(d.status(self.root, self.board, self.testid)), {"task_id", "recipe", "status"}
        )

    def test_blocked_status_reports_reason_and_retry_hint(self):
        self.board.get.return_value = dict(self.row, status="blocked")
        self.board.block_reason.return_value = "wrong approved APK"
        out = d.status(self.root, self.board, self.testid)
        self.assertEqual(out["status"], "blocked")
        self.assertEqual(out["reason"], "wrong approved APK")
        self.assertIn("retry", out["hint"])
        self.board.block_reason.return_value = None
        self.assertNotIn("reason", d.status(self.root, self.board, self.testid))

    def test_retry_reclaims_empty_claim_and_refuses_nonempty_archive(self):
        self.board.get.return_value = dict(self.row, status="blocked")
        self.board.retry.return_value = dict(self.row, status="ready", archived_runs=0)
        results = self.root / "results"
        results.mkdir(mode=0o700)
        journal = results / self.testid
        journal.mkdir()
        (journal / "reservation.json").write_text(json.dumps({"attempt": "1" * 32}))
        claim = results / (self.testid + ".archived-" + "1" * 32)
        claim.mkdir()
        (claim / "junk").write_text("x")
        with self.assertRaises(RuntimeError):
            d.retry(self.root, self.board, self.testid)
        self.assertTrue(journal.is_dir())
        (claim / "junk").unlink()
        claim.rmdir()  # leftover empty claim from a crashed run is reclaimed
        out = d.retry(self.root, self.board, self.testid)
        self.assertFalse(journal.exists())
        self.assertEqual(out["archived_journal"], claim.name)

    def test_retry_archives_attempt_journal(self):
        self.board.get.return_value = dict(self.row, status="blocked")
        results = self.root / "results"
        results.mkdir(mode=0o700)
        results = results / self.testid
        results.mkdir()
        (results / "reservation.json").write_text(json.dumps({"attempt": "a" * 32}))
        self.board.retry.return_value = dict(self.row, status="ready", archived_runs=1)
        out = d.retry(self.root, self.board, self.testid)
        self.assertEqual(out["status"], "ready")
        self.assertEqual(out["archived_runs"], 1)
        self.assertEqual(out["archived_journal"], self.testid + ".archived-" + "a" * 32)
        self.assertFalse(results.exists())
        self.assertTrue((self.root / "results" / out["archived_journal"]).is_dir())
        self.board.retry.assert_called_once_with(self.testid)

    def test_retry_refuses_ready_cards_and_restores_journal_on_refusal(self):
        with self.assertRaises(ValueError):
            d.retry(self.root, self.board, self.testid)
        self.board.get.return_value = dict(self.row, status="blocked")
        results = self.root / "results"
        results.mkdir(mode=0o700)
        results = results / self.testid
        results.mkdir()
        self.board.retry.side_effect = RuntimeError("Compute retry was refused")
        with self.assertRaises(RuntimeError):
            d.retry(self.root, self.board, self.testid)
        self.assertTrue(results.is_dir())
        self.assertEqual(list((self.root / "results").glob(self.testid + ".archived-*")), [])


if __name__ == "__main__":
    unittest.main()
