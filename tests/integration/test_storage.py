import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes_compute.worker.storage import Store

OWNER = "a" * 32
A, B = "1" * 32, "2" * 32


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name).resolve()
        self.root = self.parent / "compute"

    def store(self, *, owner=OWNER, limit=1_000_000, reserve=0, ttl=20, cache_bytes=0):
        return Store(self.root, owner, limit, reserve, ttl, cache_bytes)

    def test_explicit_init_and_read_only_check(self):
        store = self.store()
        with self.assertRaises(OSError):
            store.check()
        self.assertFalse(self.root.exists())
        store.init()
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*")}
        self.store().check()
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.root.rglob("*")})
        with self.assertRaises(OSError):
            self.store(owner=B).check()
        with self.assertRaises(FileExistsError):
            store.init()

    def test_never_adopts_existing_empty_or_nonempty_root(self):
        self.root.mkdir()
        with self.assertRaises(FileExistsError):
            self.store().init()
        self.assertEqual(list(self.root.iterdir()), [])
        keep = self.root / "keep"
        keep.write_bytes(b"foreign")
        with self.assertRaises(FileExistsError):
            self.store().init()
        self.assertEqual(keep.read_bytes(), b"foreign")

    def test_missing_parent_is_not_created(self):
        self.root = self.parent / "missing" / "compute"
        with self.assertRaises(FileNotFoundError):
            self.store().init()
        self.assertFalse(self.root.parent.exists())

    def test_copied_root_cannot_be_adopted(self):
        import shutil

        self.store().init()
        old = self.root.rename(self.parent / "old")
        shutil.copytree(old, self.root)
        with self.assertRaises(OSError):
            self.store().check()

    def test_rejects_malformed_owner_and_sizes(self):
        for kwargs in (
            {"owner": "A" * 32},
            {"owner": OWNER + "\n"},
            {"limit": -1},
            {"reserve": True},
            {"ttl": -1},
            {"cache_bytes": 0.1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.store(**kwargs)

    def test_controller_paths_are_counted_and_not_touched(self):
        store = self.store()
        store.init()
        baseline = store.used()
        files = [self.root / name for name in ("worker.pyz", "policy.json", "worker.lock")]
        runtime = self.root / "runtime"
        runtime.mkdir()
        files.append(runtime / "probe.txt")
        for path in files:
            path.write_bytes(b"controller")
        store.check()
        self.assertEqual(store.used(), baseline + 4 * len(b"controller"))
        store.begin(A, 0)
        store.cleanup(A)
        self.assertEqual([p.read_bytes() for p in files], [b"controller"] * 4)

    def test_begin_persists_identity_and_counts_arbitrary_outputs(self):
        store = self.store()
        store.init()
        baseline = store.used()
        job = store.begin(A, 0)
        self.assertEqual(job, self.root / "jobs" / A)
        self.assertEqual(list(job.iterdir()), [])
        metadata_bytes = store.used() - baseline
        self.assertGreater(metadata_bytes, 0)
        (job / "nested").mkdir()
        (job / "nested" / "log with spaces").write_bytes(b"123")
        (job / "result").write_bytes(b"12345")
        self.assertEqual(self.store().attempts(), [A])
        self.assertEqual(self.store().used(), baseline + metadata_bytes + 8)
        with self.assertRaises(FileExistsError):
            store.begin(A, 0)

    def test_budget_counts_all_attempts_and_projects_extra(self):
        store = self.store()
        store.init()
        for attempt in (A, B):
            (store.begin(attempt, 0) / "data").write_bytes(b"x" * 40)
        exact = self.store(limit=store.used())
        exact.budget()
        with self.assertRaises(OSError):
            exact.budget(1)
        with self.assertRaises(OSError):
            exact.begin("3" * 32, 1)
        self.assertEqual(exact.attempts(), [A, B])

    def test_budget_accounts_for_reserve_and_attempt_metadata(self):
        store = self.store()
        store.init()
        full = self.store(limit=store.used())
        with self.assertRaises(OSError):
            full.begin(A, 0)
        self.assertFalse((self.root / "jobs" / A).exists())
        self.assertEqual(full.attempts(), [])
        tight = self.store(reserve=90)
        with patch("hermes_compute.worker.storage.shutil.disk_usage", return_value=type("Disk", (), {"free": 100})()):
            tight.budget(10)
            with self.assertRaises(OSError):
                tight.budget(11)

    def test_new_process_can_reconcile_and_cleanup_owned_attempt(self):
        store = self.store()
        store.init()
        job = store.begin(A, 0)
        (job / "result").write_bytes(b"owned")
        code = (
            "from pathlib import Path; from hermes_compute.worker.storage import Store; import sys; "
            "s = Store(Path(sys.argv[1]), sys.argv[2], 1000000, 0, 20); "
            "assert s.attempts() == [sys.argv[3]]; s.cleanup(sys.argv[3])"
        )
        subprocess.run(
            [sys.executable, "-B", "-c", code, str(self.root), OWNER, A],
            cwd=Path(__file__).resolve().parents[2] / "src",
            check=True,
            timeout=5,
        )
        self.assertFalse(job.exists())
        self.assertEqual(store.attempts(), [])

    @unittest.skipUnless(sys.platform == "win32", "requires Windows file sharing")
    def test_locked_windows_file_leaves_attempt_recoverable(self):
        store = self.store()
        store.init()
        job = store.begin(A, 0)
        record = job / "result"
        record.write_bytes(b"owned")
        with record.open("rb") as locked:
            with self.assertRaises(PermissionError):
                store.cleanup(A)
            self.assertEqual(locked.read(), b"owned")
        self.assertEqual(self.store().attempts(), [A])
        self.store().cleanup(A)
        self.assertFalse(job.exists())

    @unittest.skipUnless(sys.platform == "win32", "requires Windows volume lookup")
    def test_windows_mapped_drive_is_refused_without_root_creation(self):
        with patch("hermes_compute.worker.storage._drive_type", return_value=4), self.assertRaises(OSError):
            self.store().init()
        self.assertFalse(self.root.exists())

    def test_cleanup_retries_after_partial_failure(self):
        store = self.store()
        store.init()
        baseline = store.used()
        job = store.begin(A, 0)
        other = store.begin(B, 0)
        (job / "nested").mkdir()
        (job / "nested" / "data").write_bytes(b"owned")
        (other / "keep").write_bytes(b"other")
        rmdir = Path.rmdir

        def fail_final_rmdir(path):
            if path.name == A:
                raise PermissionError("simulated locked attempt directory")
            return rmdir(path)

        with patch.object(Path, "rmdir", fail_final_rmdir), self.assertRaises(PermissionError):
            store.cleanup(A)
        self.assertEqual(self.store().attempts(), [A, B])
        self.store().cleanup(A)
        self.store().cleanup(A)
        self.assertFalse(job.exists())
        self.assertEqual((other / "keep").read_bytes(), b"other")
        self.store().cleanup(B)
        self.assertEqual(store.used(), baseline)

    def test_cleanup_refuses_unmarked_or_replaced_attempt(self):
        store = self.store()
        store.init()
        foreign = self.root / "jobs" / B
        foreign.mkdir()
        (foreign / "keep").write_bytes(b"foreign")
        with self.assertRaises(OSError):
            store.cleanup(B)
        self.assertEqual((foreign / "keep").read_bytes(), b"foreign")
        job = store.begin(A, 0)
        job.rmdir()
        job.mkdir()
        (job / "keep").write_bytes(b"replacement")
        with self.assertRaises(OSError):
            self.store().cleanup(A)
        self.assertEqual((job / "keep").read_bytes(), b"replacement")

    def test_cleanup_checks_all_entries_before_deleting_symlink_or_hardlink(self):
        for make_link in (lambda p, q: p.symlink_to(q), lambda p, q: os.link(q, p)):
            with self.subTest(make_link=make_link):
                store = self.store()
                if not self.root.exists():
                    store.init()
                job = store.begin(A, 0)
                (job / "ordinary").write_bytes(b"ours")
                outside = self.parent / "outside"
                outside.write_bytes(b"foreign")
                link = job / "hook"
                try:
                    make_link(link, outside)
                except OSError as exc:
                    if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                        store.cleanup(A)
                        continue
                    raise
                with self.assertRaises(OSError):
                    store.cleanup(A)
                self.assertEqual((job / "ordinary").read_bytes(), b"ours")
                self.assertEqual(outside.read_bytes(), b"foreign")
                with self.assertRaises(OSError):
                    store.budget()
                link.unlink()
                store.cleanup(A)

    def test_trim_keeps_result_cancel_log_and_description(self):
        store = self.store()
        store.init()
        job = store.begin(A, 0)
        work = job / "work"
        work.mkdir()
        (work / "output").write_bytes(b"ephemeral")
        names = ("result", "cancel", "log", "description")
        for name in names:
            (job / name).write_bytes(name.encode())
        store.trim(A)
        self.store().trim(A)
        self.assertFalse(work.exists())
        self.assertEqual(self.store().attempts(), [A])
        self.assertEqual(
            {p.name: p.read_bytes() for p in job.iterdir()}, {name: name.encode() for name in names}
        )

    def test_trim_refuses_non_directory_and_never_touches_siblings(self):
        store = self.store()
        store.init()
        job = store.begin(A, 0)
        (job / "work").write_bytes(b"not a directory")
        (job / "result").write_bytes(b"kept")
        with self.assertRaises(OSError):
            store.trim(A)
        self.assertEqual((job / "work").read_bytes(), b"not a directory")
        self.assertEqual((job / "result").read_bytes(), b"kept")

    def test_attempt_identifiers_are_literal(self):
        store = self.store()
        store.init()
        for value in ("../outside", "A" * 32, A + "\n", "0" * 64, None):
            with self.subTest(value=value):
                for call in (
                    lambda: store.begin(value, 0),
                    lambda: store.cleanup(value),
                    lambda: store.trim(value),
                ):
                    with self.assertRaises(ValueError):
                        call()
        self.assertEqual(list((self.root / "jobs").iterdir()), [])

    def test_begin_can_retry_if_budget_scan_aborts_before_receipt(self):
        store = self.store()
        store.init()
        with patch.object(Store, "_budget", side_effect=[None, PermissionError("scan interrupted")]):
            with self.assertRaises(PermissionError):
                store.begin(A, 0)
        self.assertEqual(self.store().attempts(), [])
        self.assertTrue(self.store().begin(A, 0).is_dir())

    def test_cleanup_refuses_unexpected_staged_contents(self):
        store = self.store()
        store.init()
        with patch.object(Path, "rename", side_effect=PermissionError("publication interrupted")):
            with self.assertRaises(PermissionError):
                store.begin(A, 0)
        keep = self.root / ".state" / (A + ".stage") / "keep"
        keep.write_bytes(b"foreign")
        with self.assertRaises(OSError):
            self.store().begin(A, 0)
        with self.assertRaises(OSError):
            self.store().cleanup(A)
        self.assertEqual(keep.read_bytes(), b"foreign")

    def test_interrupted_publish_can_retry_after_reopen(self):
        store = self.store()
        store.init()
        with patch.object(Path, "rename", side_effect=PermissionError("publication interrupted")):
            with self.assertRaises(PermissionError):
                store.begin(A, 0)
        self.assertFalse((self.root / "jobs" / A).exists())
        self.assertEqual(self.store().attempts(), [A])
        job = self.store().begin(A, 0)
        self.assertTrue(job.is_dir())
        self.store().cleanup(A)
        self.assertEqual(store.attempts(), [])

    def test_cleanup_retries_if_record_unlink_failed(self):
        store = self.store()
        store.init()
        job = store.begin(A, 0)
        with patch.object(Path, "unlink", side_effect=PermissionError("record busy")):
            with self.assertRaises(PermissionError):
                store.cleanup(A)
        self.assertFalse(job.exists())
        self.assertEqual(self.store().attempts(), [A])
        self.store().cleanup(A)
        self.assertEqual(store.attempts(), [])

    @unittest.skipUnless(sys.platform == "linux", "Linux directory descriptor test")
    def test_budget_does_not_follow_directory_replaced_after_inspection(self):
        from hermes_compute.worker.storage import _entry

        store = self.store()
        store.init()
        job = store.begin(A, 0)
        item = job / "changeable"
        item.mkdir()
        outside = self.parent / "outside"
        outside.mkdir()
        (outside / "keep").write_bytes(b"foreign")

        def swap_after_inspection(path, *args, **kwargs):
            info = _entry(path, *args, **kwargs)
            if path == item and not item.is_symlink():
                item.rmdir()
                item.symlink_to(outside, target_is_directory=True)
            if path == item / "keep":
                self.fail("followed a directory swapped during the budget scan")
            return info

        with patch("hermes_compute.worker.storage._entry", side_effect=swap_after_inspection), self.assertRaises(OSError):
            store.budget()
        self.assertEqual((outside / "keep").read_bytes(), b"foreign")

    @unittest.skipUnless(sys.platform == "win32", "requires a real Windows junction")
    def test_trim_refuses_windows_junction_without_touching_target(self):
        store = self.store()
        store.init()
        job = store.begin(A, 0)
        outside = self.parent / "outside"
        outside.mkdir()
        keep = outside / "keep"
        keep.write_bytes(b"foreign")
        work = job / "work"
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(work), str(outside)],
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        try:
            with self.assertRaises(OSError):
                store.trim(A)
            self.assertTrue(work.is_junction())
            self.assertEqual(keep.read_bytes(), b"foreign")
        finally:
            work.rmdir()

    @unittest.skipUnless(sys.platform == "linux", "mount ID check is on Linux")
    def test_trim_refuses_same_device_bind_without_descending(self):
        from hermes_compute.worker.storage import _entry

        store = self.store()
        store.init()
        job = store.begin(A, 0)
        work = job / "work"
        work.mkdir()
        mount = work / "same-device-mount"
        mount.mkdir()
        (mount / "keep").write_bytes(b"foreign")

        def mount_entry(path, *args, **kwargs):
            if path.parent == mount:
                self.fail("inspected contents of a bind mount")
            info = _entry(path, *args, **kwargs)
            if path == mount:
                return info._replace(mount=info.mount + 1)
            return info

        with patch("hermes_compute.worker.storage._entry", side_effect=mount_entry), self.assertRaises(OSError):
            store.trim(A)
        self.assertEqual((mount / "keep").read_bytes(), b"foreign")

    def test_cache_disabled_rejects_all_operations(self):
        store = self.store()
        store.init()
        digest = hashlib.sha256(b"item").hexdigest()
        for call in (
            lambda: store.have([digest]),
            lambda: store.get(digest),
            lambda: store.put(digest, b"item"),
        ):
            with self.assertRaises(OSError):
                call()
        self.assertEqual(list((self.root / "cache").iterdir()), [])

    def test_cache_only_returns_verified_hashes(self):
        store = self.store(cache_bytes=20)
        store.init()
        first = hashlib.sha256(b"first").hexdigest()
        other = hashlib.sha256(b"other").hexdigest()
        self.assertEqual(store.have([first]), [])
        with self.assertRaises(KeyError):
            store.get(first)
        with self.assertRaises(ValueError):
            store.put(first, b"other")
        with self.assertRaises(ValueError):
            store.have([first, other.upper()])
        self.assertTrue(store.put(first, b"first"))
        self.assertTrue(store.put(other, b"other"))
        self.assertTrue(store.put(first, b"first"))
        self.assertEqual(store.have([other, first]), [other, first])
        self.assertEqual(store.get(first), b"first")
        (self.root / "cache" / first).write_bytes(b"bad")
        self.assertEqual(store.have([other, first]), [other])
        with self.assertRaises(KeyError):
            store.get(first)

    def test_cache_respects_own_and_shared_byte_limits(self):
        store = self.store(cache_bytes=5)
        store.init()
        payload = b"12345"
        digest = hashlib.sha256(payload).hexdigest()
        other = hashlib.sha256(b"x").hexdigest()
        job = store.begin(A, 0)
        (job / "data").write_bytes(b"1" * 40)
        baseline = store.used()
        self.assertFalse(self.store(cache_bytes=5, limit=baseline + 4).put(digest, payload))
        self.assertFalse(self.store(cache_bytes=4).put(digest, payload))
        self.assertTrue(self.store(cache_bytes=5, limit=baseline + 5).put(digest, payload))
        self.assertEqual(store.used(), baseline + 5)
        self.assertFalse(store.put(other, b"x"))
        with self.assertRaises(OSError):
            self.store(cache_bytes=5, limit=baseline + 4).budget()

    def test_cache_expiry_is_read_only_until_put_prunes(self):
        store = self.store(cache_bytes=4)
        store.init()
        old = hashlib.sha256(b"old!").hexdigest()
        new = hashlib.sha256(b"new!").hexdigest()
        self.assertTrue(store.put(old, b"old!"))
        old_path = self.root / "cache" / old
        age = old_path.stat().st_mtime_ns
        with patch("hermes_compute.worker.storage.time.time_ns", return_value=age + 20_000_000_000):
            self.assertEqual(store.have([old]), [])
            with self.assertRaises(KeyError):
                store.get(old)
            self.assertTrue(old_path.exists())
            self.assertTrue(store.put(new, b"new!"))
        self.assertFalse(old_path.exists())
        self.assertEqual(store.get(new), b"new!")

    def test_cache_rejects_hardlinks_before_read_or_write(self):
        store = self.store(cache_bytes=20)
        store.init()
        payload = b"kept"
        digest = hashlib.sha256(payload).hexdigest()
        keeper = self.parent / "keep"
        keeper.write_bytes(payload)
        cache_target = self.root / "cache" / digest
        os.link(keeper, cache_target)
        for call in (
            lambda: store.have([digest]),
            lambda: store.get(digest),
            lambda: store.put(digest, payload),
        ):
            with self.assertRaises(OSError):
                call()
        self.assertEqual(keeper.read_bytes(), payload)
        self.assertEqual(keeper.stat().st_nlink, 2)

    def test_cache_retries_after_interrupted_publish(self):
        store = self.store(cache_bytes=4)
        store.init()
        payload = b"item"
        digest = hashlib.sha256(payload).hexdigest()
        with patch.object(Path, "rename", side_effect=PermissionError("publication interrupted")):
            with self.assertRaises(PermissionError):
                store.put(digest, payload)
        self.assertEqual(self.store(cache_bytes=4).have([digest]), [])
        self.assertEqual(self.store().attempts(), [])
        self.assertTrue(self.store(cache_bytes=4).put(digest, payload))
        self.assertEqual(store.get(digest), payload)


if __name__ == "__main__":
    unittest.main()
