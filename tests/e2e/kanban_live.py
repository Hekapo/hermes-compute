"""Real Kanban and scheduler tests; run via run_kanban.py, not in a live profile."""

import fcntl
import inspect
import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path[:0] = ["/src", "/code/src"]
SNAPSHOT = "a" * 64
KEY = "b" * 64


def present[T](value: T | None) -> T:
    assert value is not None
    return value


def setUpModule():
    if not (
        sys.flags.isolated
        and sys.flags.dont_write_bytecode
        and __debug__
        and os.environ.get("HOME") == "/qa/home"
        and os.environ.get("HERMES_HOME") == "/qa/profile"
        and os.environ.get("COMPUTE_QA_OUTER_NETNS")
        and os.readlink("/proc/self/ns/net") != os.environ["COMPUTE_QA_OUTER_NETNS"]
        and os.environ.get("COMPUTE_QA_OUTER_PROFILE")
        and not Path(os.environ["COMPUTE_QA_OUTER_PROFILE"]).exists()
        and not Path("/src/.git/HEAD").exists()
    ):
        raise RuntimeError("Missing offline QA namespace")
    for path in ("/src", "/code", "/"):
        assert os.statvfs(path).f_flag & os.ST_RDONLY, path
    from hermes_cli import kanban_db, kanban_db_connect, kanban_db_dispatch

    for module in (kanban_db, kanban_db_connect, kanban_db_dispatch):
        assert Path(module.__file__).resolve() == Path(
            "/src/hermes_cli", module.__name__.split(".")[-1] + ".py"
        )
    print(
        f"Isolation verified; Python {sys.version.split()[0]}; Kanban imported from /src/hermes_cli",
        flush=True,
    )


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="board-", dir="/qa/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_enqueue_read_ready_and_deduplicate(self):
        self.assertIsNotNone(find_spec("hermes_compute.controller.compute_kanban"), "missing Compute adapter")
        from hermes_compute.controller.compute_kanban import Queue

        q = Queue(self.root)
        task_id = q.enqueue("build_debug", SNAPSHOT, KEY)
        self.assertIsInstance(task_id, str)
        expected = dict(
            task_id=task_id, recipe="build_debug", snapshot=SNAPSHOT, key=KEY, status="ready"
        )
        self.assertEqual(q.get(task_id), expected)
        other = Queue(self.root)
        self.assertEqual(other.ready(), [expected])
        self.assertEqual(other.enqueue("build_debug", SNAPSHOT, KEY), task_id)
        with self.assertRaises(ValueError):
            other.enqueue("other", SNAPSHOT, KEY)
        with self.assertRaises(ValueError):
            other.enqueue("build_debug", "f" * 64, KEY)
        self.assertEqual(q.ready(), [expected])
        self.assertEqual([p.name for p in self.root.glob("*.db")], ["compute-kanban.db"])
        self.assertFalse(Path("/qa/profile/kanban.db").exists())

    def test_offline_observation_expires_without_blocking_or_creating_runs(self):
        from hermes_compute.controller.compute_kanban import Queue

        q = Queue(self.root)
        task = q.enqueue('build_debug', SNAPSHOT, KEY)
        for _ in range(2):
            q.observe_offline(task, True)
        self.assertEqual(q.ready()[0]['reason'], 'no_online_device')
        with self.native() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM task_runs').fetchone()[0], 0)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM compute_offline').fetchone()[0], 1)
            conn.execute('UPDATE compute_offline SET observed=observed-91')
            conn.commit()
        self.assertNotIn('reason', q.get(task))
        self.assertEqual(q.ready(), [q.get(task)])
        q.observe_offline(task, True)
        claim = q.claim(task)
        self.assertNotIn('reason', claim)
        q.block(claim, 'test')
        q.retry(task)
        self.assertNotIn('reason', q.get(task))

    def native(self):
        from hermes_cli import kanban_db_connect as kbc

        return kbc.connect_closing(db_path=self.root / "compute-kanban.db")

    def test_chat_scoped_identity_preserves_existing_tasks(self):
        from hermes_compute.controller.compute_kanban import Queue
        import inspect
        q = Queue(self.root)
        self.assertIn('scoped', inspect.signature(q.enqueue).parameters)
        first = q.enqueue('work', SNAPSHOT, KEY, origin='1' * 64)
        second = q.enqueue('work', SNAPSHOT, KEY, origin='2' * 64, scoped=True)
        third = q.enqueue('work', SNAPSHOT, KEY, origin='3' * 64, scoped=True)
        self.assertEqual(len({first, second, third}), 3)
        q = Queue(self.root)
        self.assertEqual(q.enqueue('work', SNAPSHOT, KEY, origin='2' * 64, scoped=True), second)
        self.assertEqual(q.get(second, origin='2' * 64)['key'], KEY)
        with self.assertRaises(ValueError):
            q.get(second, origin='1' * 64)
        with self.assertRaises(ValueError):
            q.enqueue('work', SNAPSHOT, KEY, scoped=True)
        self.assertNotIn('2' * 64, str(q.recent()))
        self.assertEqual(q.claim(second)['origin'], '2' * 64)

    def test_automatic_intent_survives_reopen_without_changing_explicit_jobs(self):
        from hermes_compute.controller.compute_kanban import Queue

        q = Queue(self.root)
        task = q.enqueue("auto", SNAPSHOT, KEY, automatic=True)
        self.assertEqual(q.enqueue("auto", SNAPSHOT, KEY), task)
        other = Queue(self.root)
        [entry] = other.ready()
        self.assertIs(entry.pop("automatic"), True)
        self.assertEqual(entry, q.get(task))
        explicit = other.enqueue("explicit", SNAPSHOT, "e" * 64)
        self.assertEqual(other.enqueue("explicit", SNAPSHOT, "e" * 64, automatic=True), explicit)
        self.assertEqual([x for x in other.ready() if x["task_id"] == explicit], [q.get(explicit)])
        with self.assertRaises(ValueError):
            other.enqueue("bad", SNAPSHOT, "7" * 64, automatic=1)

    def test_claim_and_heartbeat_with_two_contenders(self):
        from hermes_cli import kanban_db as kb

        from hermes_compute.controller.compute_kanban import Queue

        q, other = Queue(self.root), Queue(self.root)
        task_id = q.enqueue("build_debug", SNAPSHOT, KEY)
        self.assertTrue(callable(getattr(q, "claim", None)), "missing claim")
        self.assertTrue(callable(getattr(q, "heartbeat", None)), "missing heartbeat")
        with self.native() as conn:
            self.assertIsNone(kb.claim_task(conn, task_id, expect_assignee="wrong-lane"))
        claim = q.claim(task_id)
        self.assertEqual(
            q.get(task_id),
            dict(task_id=task_id, recipe="build_debug", snapshot=SNAPSHOT, key=KEY, status="running"),
        )
        self.assertEqual({k: claim[k] for k in q.get(task_id)}, q.get(task_id))
        self.assertIs(type(claim["run_id"]), int)
        self.assertTrue(isinstance(claim["owner"], str) and bool(claim["owner"]))
        self.assertRegex(claim["attempt"], r"^[0-9a-f]{32}$")
        self.assertNotIn(claim["owner"], repr(claim))
        self.assertEqual(other.ready(), [])
        with self.assertRaises(RuntimeError):
            other.claim(task_id)
        with self.native() as conn:
            old = present(kb.get_task(conn, task_id))
            self.assertIsNone(old.worker_pid)
            self.assertFalse(kb.heartbeat_claim(conn, task_id, claimer="wrong-local-owner"))
        owner = claim["owner"]
        wrong_owner = owner[:-1] + ("1" if owner[-1] == "0" else "0")
        with self.assertRaises(RuntimeError):
            other.heartbeat(dict(claim, owner=wrong_owner))
        with self.assertRaises(RuntimeError):
            other.heartbeat(dict(claim, run_id=claim["run_id"] + 1))
        with self.native() as conn:
            self.assertEqual(present(kb.get_task(conn, task_id)).claim_expires, old.claim_expires)
        time.sleep(max(0, int(time.time()) + 1 - time.time()) + 0.02)
        q.heartbeat(claim)
        with self.native() as conn:
            task = present(kb.get_task(conn, task_id))
            run = present(kb.get_run(conn, claim["run_id"]))
            self.assertGreater(present(task.claim_expires), present(old.claim_expires))
            self.assertEqual(run.claim_expires, task.claim_expires)
            self.assertEqual(run.last_heartbeat_at, task.last_heartbeat_at)
            self.assertIs(type(task.last_heartbeat_at), int)
            self.assertEqual(
                [(e.kind, e.run_id) for e in kb.list_events(conn, task_id)],
                [("created", None), ("claimed", run.id), ("heartbeat", run.id)],
            )

    @staticmethod
    def receipt(claim):
        return dict(
            status="done",
            exit=0,
            clean=True,
            attempt=claim["attempt"],
            snapshot=SNAPSHOT,
            operation="assemble-debug",
            sha256="c" * 64,
            size=173,
        )

    def test_finish_fences_owner_run_and_receipt(self):
        from hermes_cli import kanban_db as kb

        from hermes_compute.controller.compute_kanban import Queue

        q = Queue(self.root)
        task_id = q.enqueue("build_debug", SNAPSHOT, KEY)
        claim = q.claim(task_id)
        receipt = self.receipt(claim)
        self.assertTrue(callable(getattr(q, "finish", None)), "missing finish")
        with self.native() as conn:
            self.assertFalse(
                kb.complete_task(
                    conn, task_id, summary="synthetic stale", expected_run_id=claim["run_id"] + 1
                )
            )
        for change in ({"owner": "wrong"}, {"run_id": claim["run_id"] + 1}):
            with self.assertRaises(RuntimeError):
                q.finish(dict(claim, **change), receipt)
        for change in (
            {"status": "failed"},
            {"exit": False},
            {"exit": 1},
            {"clean": 1},
            {"clean": False},
            {"attempt": "d" * 32},
            {"snapshot": "d" * 64},
            {"sha256": "C" * 64},
            {"size": True},
            {"size": -1},
            {"operation": ""},
            {"extra": "unapproved"},
        ):
            with self.subTest(field=next(iter(change))):
                with self.assertRaises(ValueError):
                    q.finish(claim, dict(receipt, **change))
        self.assertEqual(q.get(task_id)["status"], "running")
        q.finish(claim, receipt)
        other = Queue(self.root)
        self.assertEqual(other.get(task_id)["status"], "done")
        self.assertEqual(other.enqueue("build_debug", SNAPSHOT, KEY), task_id)
        with self.assertRaises(RuntimeError):
            other.finish(claim, receipt)
        with self.native() as conn:
            runs = kb.list_runs(conn, task_id)
            self.assertEqual(
                [(r.id, r.status, r.outcome) for r in runs], [(claim["run_id"], "done", "completed")]
            )
            self.assertEqual(runs[0].metadata, receipt)
            self.assertEqual(
                [(e.kind, e.run_id) for e in kb.list_events(conn, task_id)],
                [("created", None), ("claimed", claim["run_id"]), ("completed", claim["run_id"])],
            )

    def test_block_is_sticky_and_fences_owner(self):
        from hermes_cli import kanban_db as kb

        from hermes_compute.controller.compute_kanban import Queue

        q = Queue(self.root)
        task_id = q.enqueue("build_debug", SNAPSHOT, KEY)
        claim = q.claim(task_id)
        self.assertTrue(callable(getattr(q, "block", None)), "missing block")
        with self.assertRaises(RuntimeError):
            q.block(dict(claim, owner="wrong"), "worker outcome unknown")
        self.assertEqual(q.get(task_id)["status"], "running")
        q.block(claim, "worker outcome unknown")
        other = Queue(self.root)
        self.assertEqual(other.get(task_id)["status"], "blocked")
        self.assertEqual(other.ready(), [])
        with self.assertRaises(RuntimeError):
            other.claim(task_id)
        with self.assertRaises(RuntimeError):
            other.block(claim, "retry forbidden")
        with self.native() as conn:
            self.assertEqual(kb.recompute_ready(conn), 0)
            self.assertEqual(present(kb.get_task(conn, task_id)).block_kind, "needs_input")
            (run,) = kb.list_runs(conn, task_id)
            self.assertEqual((run.id, run.status, run.outcome), (claim["run_id"], "blocked", "blocked"))
            events = kb.list_events(conn, task_id)
            self.assertEqual(
                [(e.kind, e.run_id) for e in events],
                [("created", None), ("claimed", run.id), ("blocked", run.id)],
            )
            self.assertEqual(present(events[-1].payload)["reason"], "worker outcome unknown")

    def test_retry_requeues_blocked_card_and_archives_journal(self):
        from hermes_cli import kanban_db as kb

        from hermes_compute.controller.compute_kanban import Queue

        q = Queue(self.root)
        task_id = q.enqueue("build_debug", SNAPSHOT, KEY)
        claim = q.claim(task_id)
        q.block(claim, "wrong approved APK")
        self.assertEqual(q.block_reason(task_id), "wrong approved APK")
        view = q.retry(task_id)
        self.assertEqual((view["status"], view["archived_runs"]), ("ready", 1))
        self.assertIsNone(q.block_reason(task_id))
        self.assertEqual(q.get(task_id)["status"], "ready")
        self.assertEqual([t["task_id"] for t in q.ready()], [task_id])
        with self.native() as conn:
            self.assertEqual(kb.list_runs(conn, task_id), [])
            archived = conn.execute(
                "SELECT id FROM compute_run_archive WHERE task_id = ?", (task_id,)
            ).fetchall()
            self.assertEqual(len(archived), 1)
            self.assertEqual([e.kind for e in kb.list_events(conn, task_id)][-1], "compute_retry")
        again = q.claim(task_id)
        self.assertEqual(again["status"], "running")
        with self.native() as conn:
            self.assertEqual(len(kb.list_runs(conn, task_id)), 1)
        with self.assertRaises(RuntimeError):
            q.retry(task_id)

    def test_retry_refuses_archive_schema_drift(self):
        from hermes_compute.controller.compute_kanban import Queue

        q = Queue(self.root)
        task_id = q.enqueue("build_debug", SNAPSHOT, KEY)
        claim = q.claim(task_id)
        q.block(claim, "wrong approved APK")
        with self.native() as conn:
            conn.execute("CREATE TABLE compute_run_archive (bogus TEXT)")
            conn.commit()
        with self.assertRaises(RuntimeError):
            q.retry(task_id)
        self.assertEqual(q.get(task_id)["status"], "blocked")

    def test_state_root_with_board_subdirectory_is_refused(self):
        from hermes_compute.controller.compute_kanban import Queue

        (self.root / "board").mkdir()
        with self.assertRaises(ValueError):
            Queue(self.root)
        self.assertEqual(list(self.root.glob("*.db")), [])

    def test_expiry_blocks_and_native_reclaim_cannot_repeat_after_restart(self):
        from unittest.mock import patch

        from hermes_cli import kanban_db as kb

        from hermes_compute.controller.compute_kanban import Queue

        q = Queue(self.root)
        first = q.enqueue("build_debug", SNAPSHOT, KEY)
        second = q.enqueue("build_debug", SNAPSHOT, "e" * 64)
        # Stock TTL resolver reads the env; do not mock clock, lease fields, or API.
        with patch.dict(os.environ, {"HERMES_KANBAN_CLAIM_TTL_SECONDS": "2"}):
            c1, c2 = q.claim(first), q.claim(second)
        with self.native() as conn:
            cutoff = max(present(present(kb.get_task(conn, t)).claim_expires) for t in (first, second))
        time.sleep(max(0, cutoff + 1 - time.time()) + 0.02)
        self.assertGreater(int(time.time()), cutoff)
        for action in (
            lambda: q.heartbeat(c1),
            lambda: q.finish(c1, self.receipt(c1)),
            lambda: q.block(c1, "stale owner"),
            lambda: q.claim(first),
        ):
            with self.assertRaises(RuntimeError):
                action()
        self.assertEqual(q.get(first)["status"], "blocked")
        with self.native() as conn:
            self.assertEqual(kb.release_stale_claims(conn), 1)
            self.assertEqual(present(kb.get_task(conn, second)).status, "ready")
            self.assertEqual(present(kb.get_run(conn, c2["run_id"])).status, "reclaimed")
        code = """
import sys
from pathlib import Path
sys.path[:0] = ['/src', '/code/src']
from hermes_compute.controller.compute_kanban import Queue
q = Queue(Path(sys.argv[1]))
assert q.ready() == []
for task_id in sys.argv[2:]:
    assert q.get(task_id)['status'] == 'blocked'
    try:
        q.claim(task_id)
    except RuntimeError:
        pass
    else:
        raise AssertionError('duplicate dispatch')
"""
        proc = subprocess.run(
            [sys.executable, "-IB", "-c", code, str(self.root), first, second],
            capture_output=True,
            timeout=6,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertEqual(q.enqueue("build_debug", SNAPSHOT, "e" * 64), second)
        with self.native() as conn:
            self.assertEqual([r.status for r in kb.list_runs(conn, first)], ["blocked"])
            self.assertEqual([r.status for r in kb.list_runs(conn, second)], ["reclaimed"])
            self.assertTrue(kb.unblock_task(conn, first))
            self.assertEqual(present(kb.get_task(conn, first)).status, "ready")
        with self.assertRaises(RuntimeError):
            q.claim(first)
        self.assertEqual(q.get(first)["status"], "triage")  # native repeated-block escalation

    def test_dispatcher_skips_nonprofile_lane_and_preserves_live_external_lease(self):
        from unittest.mock import patch

        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_dispatch as kbd

        from hermes_compute.controller.compute_kanban import Queue

        q = Queue(self.root)
        task_id = q.enqueue("build_debug", SNAPSHOT, KEY)
        spawn_attempts = []

        def forbidden_spawn(*args, **kwargs):
            spawn_attempts.append(True)
            self.fail("unexpected native spawn")

        with patch.dict(os.environ, {"HERMES_KANBAN_DB": str(self.root / "compute-kanban.db")}):
            with self.native() as conn:
                before = kbd.dispatch_once(conn, max_spawn=1, spawn_fn=forbidden_spawn)
                self.assertEqual(before.skipped_nonspawnable, [task_id])
                self.assertEqual(present(kb.get_task(conn, task_id)).status, "ready")
            claim = q.claim(task_id)
            q.heartbeat(claim)
            with self.native() as conn:
                kbd.dispatch_once(conn, max_spawn=1, spawn_fn=forbidden_spawn)
                current = present(kb.get_task(conn, task_id))
                self.assertEqual(current.status, "running")
                self.assertEqual(current.current_run_id, claim["run_id"])
                self.assertTrue(current.claim_lock == claim["owner"])
                self.assertIsNone(current.worker_pid)
        self.assertEqual(spawn_attempts, [])

    def test_foreign_cards_are_ignored_even_with_same_assignee(self):
        from hermes_cli import kanban_db as kb

        from hermes_compute.controller.compute_kanban import Queue

        q = Queue(self.root)
        owned = q.enqueue("build_debug", SNAPSHOT, KEY)
        with self.native() as conn:
            ours = present(kb.get_task(conn, owned))
            unrelated = kb.create_task(
                conn, title="unrelated", assignee=ours.assignee, tenant=ours.tenant
            )
            malformed = kb.create_task(
                conn,
                title="malformed",
                body='{"recipe":1}',
                assignee=ours.assignee,
                tenant=ours.tenant,
                created_by=ours.created_by,
                idempotency_key=present(ours.idempotency_key)[:-64] + "c" * 64,
            )
        self.assertEqual([v["task_id"] for v in q.ready()], [owned])
        self.assertEqual([v["task_id"] for v in q.recent()], [owned])
        for task_id in (unrelated, malformed, "unknown"):
            with self.assertRaises(KeyError):
                q.get(task_id)
            with self.assertRaises(KeyError):
                q.claim(task_id)
        with self.assertRaises(ValueError):
            q.enqueue("build_debug", SNAPSHOT, "c" * 64)
        claim = q.claim(owned)
        q.finish(claim, self.receipt(claim))
        with self.native() as conn:
            for task_id in (unrelated, malformed):
                self.assertEqual(present(kb.get_task(conn, task_id)).status, "ready")
                self.assertEqual([e.kind for e in kb.list_events(conn, task_id)], ["created"])

    def test_completion_cannot_promote_foreign_dependents(self):
        from hermes_cli import kanban_db as kb

        from hermes_compute.controller.compute_kanban import Queue

        q = Queue(self.root)
        owned = q.enqueue("build_debug", SNAPSHOT, KEY)
        claim = q.claim(owned)
        with self.native() as conn:
            child = kb.create_task(conn, title="unrelated dependent", parents=[owned])
            self.assertEqual(present(kb.get_task(conn, child)).status, "todo")
        with self.assertRaises(RuntimeError):
            q.finish(claim, self.receipt(claim))
        with self.native() as conn:
            self.assertEqual(present(kb.get_task(conn, child)).status, "todo")
            self.assertNotIn("promoted", [e.kind for e in kb.list_events(conn, child)])
            self.assertEqual(present(kb.get_task(conn, owned)).status, "running")

    def test_completion_cannot_wake_unrelated_scheduled_card(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_schedule import schedule_task

        from hermes_compute.controller.compute_kanban import Queue

        q = Queue(self.root)
        owned = q.enqueue("build_debug", SNAPSHOT, KEY)
        claim = q.claim(owned)
        with self.native() as conn:
            foreign = kb.create_task(conn, title="unrelated scheduled card")
            self.assertTrue(schedule_task(conn, foreign, until="2000-01-01T00:00:00Z"))
            self.assertLess(
                present(present(kb.get_task(conn, foreign)).scheduled_until), int(time.time())
            )
        with self.assertRaises(RuntimeError):
            q.finish(claim, self.receipt(claim))
        with self.native() as conn:
            self.assertEqual(present(kb.get_task(conn, foreign)).status, "scheduled")
            self.assertEqual([e.kind for e in kb.list_events(conn, foreign)], ["created", "scheduled"])
            self.assertEqual(present(kb.get_task(conn, owned)).status, "running")

    def test_real_lock_contention_without_parallel_test_workers(self):
        from hermes_compute.controller.compute_kanban import Queue, QueueBusy

        q, second = Queue(self.root), Queue(self.root)
        task_id = q.enqueue("build_debug", SNAPSHOT, KEY)
        fd = os.open(self.root, os.O_DIRECTORY | os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(QueueBusy):
                second.enqueue("build_debug", SNAPSHOT, KEY)
            with self.assertRaises(QueueBusy):
                second.claim(task_id)
        finally:
            os.close(fd)
        self.assertEqual(second.enqueue("build_debug", SNAPSHOT, KEY), task_id)
        self.assertEqual(second.claim(task_id)["status"], "running")

    def test_input_and_root_validation_and_no_env_database_fallback(self):
        from unittest.mock import patch

        from hermes_cli import kanban_db as kb

        from hermes_compute.controller.compute_kanban import Queue

        for root in (Path("relative"), self.root / "not-created"):
            with self.assertRaises(ValueError):
                Queue(root)
        q = Queue(self.root)
        for recipe, snap, key in [
            ("R", SNAPSHOT, KEY),
            ("a" * 49, SNAPSHOT, KEY),
            ("a\n", SNAPSHOT, KEY),
            ("a", "F" * 64, KEY),
            ("a", SNAPSHOT, "f" * 63),
            ("a", SNAPSHOT, None),
        ]:
            with self.assertRaises(ValueError):
                q.enqueue(recipe, snap, key)  # ty: ignore[invalid-argument-type]
        self.assertEqual(q.ready(), [])
        alternate = self.root / "must-not-open.db"
        with patch.dict(os.environ, {"HERMES_KANBAN_DB": str(alternate)}):
            task_id = q.enqueue("build_debug", SNAPSHOT, KEY)
            self.assertFalse(alternate.exists())
        with self.native() as conn:
            self.assertTrue(kb.archive_task(conn, task_id))
        self.assertEqual(q.enqueue("build_debug", SNAPSHOT, KEY), task_id)
        self.assertEqual(q.get(task_id)["status"], "archived")
        second = self.root / "second"
        second.mkdir(mode=0o700)
        (second / "compute-kanban.db").symlink_to(self.root / "compute-kanban.db")
        with self.assertRaises(PermissionError):
            Queue(second)
        (second / "compute-kanban.db").unlink()
        os.link(self.root / "compute-kanban.db", second / "compute-kanban.db")
        with self.assertRaises(PermissionError):
            Queue(second)


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        from hermes_compute.controller import dispatch
        from hermes_compute.controller.compute_kanban import Queue

        self.dispatch = dispatch
        tmp = TemporaryDirectory(prefix="scheduler-", dir="/qa/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.board_path = self.root / "board"
        self.board_path.mkdir(mode=0o700)
        self.board = Queue(self.board_path)
        self.stop = threading.Event()
        self.devices = [self.device("left", "host-left", "1"), self.device("right", "host-right", "2")]
        self.cards = self.enqueue(self.devices)

    @staticmethod
    def device(name, host, owner):
        return dict(
            id=name,
            host=host,
            owner=owner * 32,
            user="fixture",
            os="linux",
            root="/worker",
            python="/usr/bin/python3",
            routes=[dict(name="lan", alias=name)],
        )

    def enqueue(self, devices):
        (self.root / "devices.json").write_text(json.dumps({"devices": devices}))
        recipes = {
            item["id"]: dict(
                operation="java", project="/fixture", include=["Main.java"],
                snapshot=SNAPSHOT, devices=[item["id"]],
            )
            for item in devices
        }
        (self.root / "recipes.json").write_text(json.dumps(recipes))
        return {name: self.dispatch.submit(self.root, self.board, name)["task_id"] for name in recipes}

    def watch(self, *, parallel=True):
        # Exercise the former public entry point on RED rather than fail on a new kwarg.
        watch = self.dispatch.watch
        options = (
            {"parallelism": 2}
            if parallel and "parallelism" in inspect.signature(watch).parameters
            else {}
        )
        return watch(self.root, self.board, self.stop, 2, **options)

    @staticmethod
    def choose(allowed, *_args, **_kwargs):
        return dict(selected=next(iter(allowed), None))

    @staticmethod
    def receipt(attempt):
        return dict(
            status="done", exit=0, clean=True, attempt=attempt, snapshot=SNAPSHOT,
            operation="java", sha256=KEY, size=1,
        )

    def test_analysis_reconcile_after_controller_restart_without_second_launch(self):
        from unittest.mock import Mock, patch
        from hermes_compute.projects import snapshot
        from hermes_compute.controller.compute_kanban import Queue

        d = self.dispatch
        project = TemporaryDirectory(prefix="approved-", dir="/qa/tmp")
        self.addCleanup(project.cleanup)
        folder = Path(project.name)
        (folder / "sample.py").write_text("def add(a,b): return a-b\n")
        pin = snapshot.key(snapshot.collect(folder, ["sample.py"])[0])
        rule = dict(operation="analysis", project=str(folder), include=["sample.py"],
                    snapshot=pin, devices=["left"])
        left = self.devices[0]
        left["profile"] = dict(mode="agent", peer=dict(
            address="100.111.222.33", port=51021, recipes={"review": pin}
        ))
        (self.root / "devices.json").write_text(json.dumps(dict(devices=self.devices)))
        rules = d.registered(self.root)
        (self.root / "recipes.json").write_text(json.dumps(dict(rules, review=rule)))
        task = d.submit(self.root, self.board, "review")["task_id"]
        reg = d.devices(d.load(self.root / "devices.json"))
        api = Mock()
        run = "run_" + "7" * 32
        api.start.return_value = dict(run_id=run, status="started", replayed=False)
        api.status.side_effect = TimeoutError()
        with (
            patch.object(d, "agent_transport", return_value=api),
            patch.object(d, "_agent_choice", return_value={"selected": "left"}),
            patch.object(d.agent_runs.time, "sleep"),
        ):
            row = self.board.get(task)
            assignment = d._assign(self.root, self.board, reg, row)
            self.assertEqual(d._run_assignment(self.root, self.board, *assignment)["status"], "blocked")
            reopened = Queue(self.board_path)
            self.assertEqual(d.reserved_devices(self.root, reg), {"left"})
            self.assertEqual(d.submit(self.root, reopened, "review")["task_id"], task)
            self.assertNotIn(task, [x["task_id"] for x in reopened.ready()])
            api.status.side_effect = None
            api.status.return_value = dict(run_id=run, status="completed", output="use +")
            self.assertEqual(d.reconcile_agent(self.root, reopened, task)["status"], "recovered")
            self.assertEqual(d.analysis_result(self.root, reopened, task)["output"], "use +")
            self.assertEqual(reopened.get(task)["status"], "blocked")
            self.assertFalse(d.reserved_devices(self.root, reg))
            api.start.assert_called_once()
            self.assertEqual({x.args for x in api.status.call_args_list}, {(run,)})

    def test_watch_overlaps_distinct_workers(self):
        from unittest.mock import patch

        self.assertEqual({row["task_id"] for row in self.board.ready()}, set(self.cards.values()))
        barrier = threading.Barrier(2)
        overlap = set()

        def request(args, device):
            try:
                barrier.wait(timeout=1.5)
            except threading.BrokenBarrierError:
                pass
            else:
                overlap.add(device["id"])
            self.stop.set()
            return self.receipt(args.scheduled_attempt)

        with (
            patch.object(self.dispatch.compute, "select_worker", side_effect=self.choose),
            patch.object(self.dispatch.compute, "request", side_effect=request),
        ):
            self.assertEqual(self.watch(), {"status": "stopped"})
        self.assertEqual(overlap, {"left", "right"}, "both run requests must be in flight together")
        self.assertEqual({self.board.get(task)["status"] for task in self.cards.values()}, {"done"})

    def test_watch_skips_busy_physical_host_under_different_alias(self):
        from unittest.mock import patch

        self.devices[1]["host"] = "HOST-LEFT."
        peer = self.device("third", "host-third", "3")
        self.cards = self.enqueue([*self.devices, peer])
        barrier = threading.Barrier(2)
        started = []

        def request(args, device):
            started.append(device["id"])
            try:
                barrier.wait(timeout=1.5)
            except threading.BrokenBarrierError:
                pass
            self.stop.set()
            return self.receipt(args.scheduled_attempt)

        with (
            patch.object(self.dispatch.compute, "select_worker", side_effect=self.choose),
            patch.object(self.dispatch.compute, "request", side_effect=request),
        ):
            self.watch()
        self.assertIn("third", started, f"an independent host should take the second slot: {started}")
        self.assertEqual(len(started), 2)
        unused = set(self.cards) - set(started)
        self.assertEqual([self.board.get(self.cards[name])["status"] for name in unused], ["ready"])

    def test_watch_uses_registry_wide_host_identity_matches(self):
        from unittest.mock import patch

        bridge = self.device("bridge", self.devices[0]["host"], "3")
        bridge["routes"][0].update(target="192.168.10.3", source="192.168.10.1", trust="route-one")
        self.devices[1]["routes"][0].update(
            target="192.168.10.3", source="192.168.10.2", trust="route-two"
        )
        (self.root / "devices.json").write_text(json.dumps({"devices": [*self.devices, bridge]}))
        started = []

        def request(args, device):
            started.append(device["id"])
            self.stop.wait(0.5)
            self.stop.set()
            return self.receipt(args.scheduled_attempt)

        with (
            patch.object(self.dispatch.compute, "select_worker", side_effect=self.choose),
            patch.object(self.dispatch.compute, "request", side_effect=request),
        ):
            self.watch()
        self.assertEqual(len(started), 1, started)
        self.assertEqual(
            sorted(self.board.get(task)["status"] for task in self.cards.values()), ["done", "ready"]
        )

    def test_restart_after_process_death_fences_uncertain_host(self):
        from unittest.mock import patch

        from hermes_compute.controller.compute_kanban import Queue

        bridge = self.device("bridge", self.devices[0]["host"], "4")
        bridge["routes"][0].update(target="192.168.10.3", source="192.168.10.1", trust="route-one")
        self.devices[1]["routes"][0].update(
            target="192.168.10.3", source="192.168.10.2", trust="route-two"
        )
        (self.root / "devices.json").write_text(json.dumps({"devices": [*self.devices, bridge]}))
        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                os.close(read_fd)

                def request(args, device):
                    os.write(write_fd, device["id"].encode())
                    signal.pause()
                    raise AssertionError("runner should have been killed")

                with (
                    patch.object(self.dispatch.compute, "select_worker", side_effect=self.choose),
                    patch.object(self.dispatch.compute, "request", side_effect=request),
                ):
                    self.watch(parallel=False)
            finally:
                os._exit(1)
        os.close(write_fd)
        try:
            self.assertTrue(select.select([read_fd], [], [], 3)[0], "child did not start an attempt")
            started = os.read(read_fd, 64).decode()
            self.assertIn(started, self.cards)
        finally:
            os.close(read_fd)
            os.kill(pid, signal.SIGKILL)
            _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), -signal.SIGKILL)
        self.assertFalse(self.dispatch.watching(self.root))
        restarted = Queue(self.board_path)
        self.assertEqual(restarted.get(self.cards[started])["status"], "running")
        changed = [
            dict(device, id="replacement", routes=[dict(name="lan", alias="replacement")])
            for device in self.devices
            if device["id"] != started
        ]
        new_devices = [*changed, self.device("third", "host-third", "3")]
        cards = self.enqueue([*self.devices, *new_devices])
        (self.root / "devices.json").write_text(json.dumps({"devices": new_devices}))
        registry = self.dispatch.devices(self.dispatch.load(self.root / "devices.json"))

        def finish(args, device):
            self.assertEqual(device["id"], "third", "restart must fence even a renamed alias")
            return self.receipt(args.scheduled_attempt)

        with (
            patch.object(self.dispatch.compute, "select_worker", side_effect=self.choose),
            patch.object(self.dispatch.compute, "request", side_effect=finish) as request,
            self.dispatch.scheduler_lock(self.root),
        ):
            result = self.dispatch.once(self.root, restarted, registry)
        self.assertEqual(result.get("task_id"), cards["third"])
        self.assertEqual(result["status"], "done")
        self.assertEqual(restarted.get(cards["replacement"])["status"], "ready")
        self.assertEqual(request.call_count, 1)

    def test_default_watch_stops_even_during_admission(self):
        from unittest.mock import patch

        def choose(*args, **kwargs):
            self.stop.set()  # equivalent to the main signal handler during a probe
            return self.choose(*args, **kwargs)

        with (
            patch.object(self.dispatch.compute, "select_worker", side_effect=choose),
            patch.object(self.dispatch.compute, "request") as request,
        ):
            self.assertEqual(self.watch(parallel=False), {"status": "stopped"})
        self.assertEqual(request.call_count, 0, "stop during selection must not launch")
        self.assertEqual({self.board.get(task)["status"] for task in self.cards.values()}, {"ready"})

    def test_watch_does_not_launch_if_stop_arrives_while_claiming(self):
        from unittest.mock import patch

        native_claim = self.board.claim

        def claim(task):
            result = native_claim(task)
            self.stop.set()
            return result

        with (
            patch.object(self.board, "claim", side_effect=claim),
            patch.object(self.dispatch.compute, "select_worker", side_effect=self.choose),
            patch.object(self.dispatch.compute, "request") as request,
        ):
            self.assertEqual(self.watch(), {"status": "stopped"})
        request.assert_not_called()
        self.assertEqual(self.board.get(self.cards["left"])["status"], "blocked")
        self.assertEqual(self.board.get(self.cards["right"])["status"], "ready")

    def test_confirmed_completion_survives_transient_kanban_lock(self):
        from unittest.mock import patch

        from hermes_compute.controller.compute_kanban import QueueBusy

        left = self.cards["left"]
        current_finish = self.board.finish
        current_block = self.board.block
        release = threading.Event()
        unlocked = threading.Event()
        observed = threading.Event()
        fd = os.open(self.board_path, os.O_RDONLY | os.O_DIRECTORY)

        def unlock():
            release.wait(3)
            fcntl.flock(fd, fcntl.LOCK_UN)
            unlocked.set()

        thread = threading.Thread(target=unlock)

        def request(args, _device):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            thread.start()
            self.stop.set()
            return self.receipt(args.scheduled_attempt)

        def finish(*args):
            try:
                current_finish(*args)
            except QueueBusy:
                observed.set()
                release.set()
                raise

        def block(*args):
            self.assertTrue(unlocked.wait(2))
            return current_block(*args)

        try:
            with (
                patch.object(self.dispatch.compute, "select_worker", side_effect=self.choose),
                patch.object(self.dispatch.compute, "request", side_effect=request),
                patch.object(self.board, "finish", side_effect=finish),
                patch.object(self.board, "block", side_effect=block),
            ):
                self.watch(parallel=False)
        finally:
            release.set()
            if thread.ident is not None:
                thread.join()
            os.close(fd)
        self.assertTrue(observed.is_set(), "completion must encounter the real Kanban lock")
        self.assertEqual(self.board.get(left)["status"], "done")

    def test_unknown_attempt_fences_host_until_matching_cleanup(self):
        from unittest.mock import patch

        self.devices[1]["host"] = self.devices[0]["host"]
        cards = self.enqueue(self.devices)
        registry = self.dispatch.devices(self.dispatch.load(self.root / "devices.json"))
        calls = []

        def drop_before_active(args, device):
            calls.append((args.action, args.scheduled_attempt, device["id"]))
            raise EOFError("lost reply; no trustworthy evidence of remote cleanup")

        with (
            patch.object(self.dispatch.compute, "select_worker", side_effect=self.choose),
            patch.object(self.dispatch.compute, "request", side_effect=drop_before_active),
        ):
            outcome = self.dispatch.once(self.root, self.board, registry)
            self.assertEqual(outcome["status"], "blocked")
            self.assertEqual(len(calls), 1)
            self.assertEqual(self.dispatch.once(self.root, self.board, registry)["status"], "waiting")
        self.assertEqual(len(calls), 1)
        _, attempt, name = calls[0]
        task = cards[name]
        other = next(task_id for task_id in cards.values() if task_id != task)
        folder = self.root / "results" / task / attempt
        folder.mkdir(mode=0o700)
        self.dispatch.compute.save(
            folder / "request.json",
            dict(
                device=name, owner=registry[name]["owner"], attempt=attempt, snapshot=SNAPSHOT,
                operation="java", route="lan",
            ),
        )
        cleanup = folder / "cleanup.json"
        self.dispatch.compute.save(cleanup, dict(attempt="0" * 32, clean=True))
        with (
            patch.object(self.dispatch.compute, "select_worker", side_effect=self.choose),
            patch.object(self.dispatch.compute, "request") as request,
        ):
            self.assertEqual(self.dispatch.once(self.root, self.board, registry)["status"], "waiting")
            request.assert_not_called()
        cleanup.unlink()
        self.dispatch.compute.save(cleanup, dict(attempt=attempt, clean=True))
        with (
            patch.object(self.dispatch.compute, "select_worker", side_effect=self.choose),
            patch.object(
                self.dispatch.compute, "request", side_effect=lambda a, _: self.receipt(a.scheduled_attempt)
            ),
        ):
            result = self.dispatch.once(self.root, self.board, registry)
            self.assertEqual(result.get("task_id"), other, result)
        self.assertEqual(self.board.get(other)["status"], "done")
        self.assertEqual(
            self.board.get(task)["status"], "blocked", "cleanup does not retry the old card"
        )

    def test_watch_drains_and_rejects_second_scheduler(self):
        from unittest.mock import patch

        started = threading.Event()
        release = threading.Event()
        calls = []
        results = []

        def choose(allowed, *args, **kwargs):
            if "right" in allowed:
                self.assertTrue(self.stop.wait(2))
            return self.choose(allowed, *args, **kwargs)

        def request(args, device):
            calls.append(device["id"])
            started.set()
            self.assertTrue(release.wait(3))
            return self.receipt(args.scheduled_attempt)

        with (
            patch.object(self.dispatch.compute, "select_worker", side_effect=choose),
            patch.object(self.dispatch.compute, "request", side_effect=request),
        ):
            thread = threading.Thread(target=lambda: results.append(self.watch()))
            thread.start()
            try:
                self.assertTrue(started.wait(2))
                self.stop.set()
                self.assertTrue(self.dispatch.watching(self.root))
                with self.assertRaises(BlockingIOError):
                    self.watch()
            finally:
                self.stop.set()
                release.set()
                thread.join(4)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results, [{"status": "stopped"}])
        self.assertEqual(calls, ["left"])
        self.assertEqual(self.board.get(self.cards["left"])["status"], "done")
        self.assertEqual(self.board.get(self.cards["right"])["status"], "ready")
        self.assertFalse(self.dispatch.watching(self.root))

    def test_parallel_recovery_uses_same_attempt_and_original_route(self):
        from unittest.mock import patch

        barrier = threading.Barrier(2)
        left_attempts = []

        def request(args, device):
            if args.action == "recover":
                left_attempts.append((args.action, args.attempt, device["id"], args.route))
                self.stop.set()
                return self.receipt(args.attempt)
            barrier.wait(timeout=1.5)
            attempt = args.scheduled_attempt
            if device["id"] == "right":
                return self.receipt(attempt)
            left_attempts.append((args.action, attempt, device["id"], "lan"))
            folder = args.output / attempt
            folder.mkdir(mode=0o700)
            self.dispatch.compute.save(
                folder / "request.json",
                dict(
                    attempt=attempt, device=device["id"], owner=device["owner"], route="lan",
                    operation=args.operation, snapshot=args.expected_snapshot,
                ),
            )
            self.dispatch.compute.save(folder / "active.json", dict(attempt=attempt))
            raise EOFError("lost result")

        with (
            patch.object(self.dispatch.compute, "select_worker", side_effect=self.choose),
            patch.object(self.dispatch.compute, "request", side_effect=request) as transport,
        ):
            self.assertEqual(self.watch(), {"status": "stopped"})
        self.assertEqual(transport.call_count, 3)
        self.assertEqual(len(left_attempts), 2)
        original, recovered = left_attempts
        self.assertEqual(original[0], "run")
        self.assertEqual(recovered, ("recover", *original[1:]))
        result = self.dispatch.status(self.root, self.board, self.cards["left"])
        self.assertEqual(result["attempt"], original[1])
        self.assertEqual({self.board.get(task)["status"] for task in self.cards.values()}, {"done"})


if __name__ == "__main__":
    unittest.main()