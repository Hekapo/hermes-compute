import json
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

CODE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CODE / "src"))
from hermes_compute.controller import dispatch  # noqa: E402
from hermes_compute.projects import snapshot  # noqa: E402
from hermes_compute.worker.tasks import windows_allowed  # noqa: E402


class ProjectRelease(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=CODE)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root, self.store, self.src = (self.base / name for name in ("root", "store", "src"))
        for path in (self.root, self.store, self.src):
            path.mkdir(mode=0o700)
        self.catalog = self.root / "recipes.json"
        self.registry = self.root / "devices.json"
        self.old = dict(
            operation="java",
            snapshot="a" * 64,
            project=str(self.src),
            include=["Hello.java"],
            devices=["pc"],
        )
        self.catalog.write_text(json.dumps({"existing": self.old}))
        self.device = dict(
            id="pc",
            os="windows",
            host="test",
            user="owner",
            owner="a" * 32,
            root="C:/Compute",
            python="C:/Python/python.exe",
            routes=[dict(name="lan", alias="test-pc")],
        )
        self.registry.write_text(json.dumps(dict(devices=[self.device])))
        self.registry.chmod(0o600)
        self.files = {
            "settings.gradle.kts": b'include(":androidApp")\n',
            "androidApp/build.gradle.kts": b"// baseline\n",
            "androidApp/src/main/Old.kt": b"// moved\n",
            "androidApp/src/main/Gone.kt": b"// removed\n",
            "androidApp/src/main/logo.png": b"\x89PNG\r\n\x1a\n\0fixture",
        }
        for name, data in self.files.items():
            self.write(name, data)
        self.write("androidApp/src/main/Unlisted.kt", b"// not approved\n")
        self.assertEqual(dispatch.recipe(self.root, "existing")[0], self.old)

    def write(self, name, data):
        path = self.src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def cli(self, action, name, files, *extra, ok=True, operation="android-release", device="pc"):
        command = [
            sys.executable,
            "-IB",
            str(CODE / "src/hermes_compute/projects/projects.py"),
            "--root",
            str(self.root),
            "--store",
            str(self.store),
            action,
            name,
            "--project",
            str(self.src),
            "--operation",
            operation,
            "--device",
            device,
            *extra,
        ]
        for path in files:
            command.extend(("--include", path))
        p = subprocess.run(command, capture_output=True, text=True, timeout=5, cwd=CODE)
        if ok:
            self.assertEqual(p.returncode, 0, p.stderr)
            return json.loads(p.stdout)
        self.assertEqual(p.returncode, 2, p.stderr)
        return p.stderr

    def test_unconfirmed_or_monitor_only_device_cannot_receive_a_new_version(self):
        for extra in [
            dict(profile={"mode": "monitor"}),
            dict(profile={"mode": "inference"}),
            dict(control={"state": "pending", "revision": "f" * 32}),
        ]:
            with self.subTest(extra=extra):
                self.registry.write_text(json.dumps({"devices": [dict(self.device, **extra)]}))
                self.cli("plan", "app-v1", self.files, ok=False)
        self.assertEqual(list(self.store.iterdir()), [])

    def test_dual_mode_accepts_build_unless_computation_is_held(self):
        profile = dict(mode="compute-agent", peer=dict(
            address="100.111.222.33", port=51021, recipes={"review": "f" * 64}
        ))
        for holds, allowed in (([], True), (["agent"], True), (["compute"], False)):
            with self.subTest(holds=holds):
                current = profile | ({"holds": holds} if holds else {})
                self.registry.write_text(json.dumps({"devices": [dict(self.device, profile=current)]}))
                self.cli("plan", "app-v1", self.files, ok=allowed)

    def test_exact_android_versions_loaded_by_dispatch(self):
        registration = self.registry.read_bytes()
        plan = self.cli("plan", "app-v1", self.files)
        self.assertEqual(plan["manifest"], snapshot.collect(self.src, list(self.files))[0])
        self.assertEqual(list(self.store.iterdir()), [])
        published = self.cli("publish", "app-v1", self.files, "--confirm", plan["confirmation"])
        entry, key = dispatch.recipe(self.root, "app-v1")
        self.assertEqual(published["recipe_key"], key)
        self.assertEqual(entry["snapshot"], snapshot.key(plan["manifest"]))
        self.assertEqual(entry["operation"], "android-release")
        v1 = Path(entry["project"])
        self.assertEqual(
            {p.relative_to(v1).as_posix() for p in v1.rglob("*") if p.is_file()}, set(self.files)
        )

        old, gone = ("androidApp/src/main/" + name + ".kt" for name in ("Old", "Gone"))
        new, added = ("androidApp/src/main/" + name + ".kt" for name in ("Moved", "Added"))
        current = dict(self.files)
        (self.src / old).rename(self.src / new)
        (self.src / gone).unlink()
        current[new] = current.pop(old)
        del current[gone]
        current[added] = b"// newly selected\n"
        changed = "androidApp/build.gradle.kts"
        current[changed] = b"// changed build file\n"
        for path in (added, changed):
            self.write(path, current[path])
        plan2 = self.cli("plan", "app-v2", current, "--base", "app-v1")
        self.assertEqual(
            plan2["changes"],
            dict(added=[added], removed=[gone], renamed=[dict(old=old, new=new)], edited=[changed]),
        )
        self.cli("publish", "app-v2", current, "--base", "app-v1", "--confirm", plan2["confirmation"])
        entry2, key2 = dispatch.recipe(self.root, "app-v2")
        self.assertNotEqual(key2, key)
        self.assertFalse(windows_allowed("android-release", entry["snapshot"], entry2["snapshot"]))
        self.assertTrue(windows_allowed("android-release", entry2["snapshot"], entry2["snapshot"]))
        self.assertEqual(
            snapshot.key(snapshot.collect(Path(entry2["project"]), entry2["include"])[0]),
            entry2["snapshot"],
        )
        self.assertEqual(dispatch.recipe(self.root, "app-v1"), (entry, key))
        self.assertEqual((v1 / changed).read_bytes(), self.files[changed])
        self.assertEqual(dispatch.recipe(self.root, "existing")[0], self.old)
        self.assertEqual(self.registry.read_bytes(), registration)

    def assert_no_release(self, name="app-v1"):
        self.assertEqual(dispatch.registered(self.root), {"existing": self.old})
        self.assertFalse((self.store / name).exists())

    def test_explicit_composition_rejects_wrappers_hooks_and_service_files(self):
        for path in (
            "gradlew",
            "gradle/wrapper/gradle-wrapper.jar",
            "buildSrc/build.gradle.kts",
            "androidApp/init.gradle.kts",
            "androidApp/src/main/action.ps1",
            "androidApp/src/main/DEVICES.JSON",
            "androidApp/src/main/policy.json",
            "androidApp/src/main/recipes.json",
            "androidApp/src/main/local.properties",
        ):
            with self.subTest(path=path):
                self.write(path, b"not approved\n")
                error = self.cli("plan", "app-v1", [*self.files, path], ok=False)
                self.assertIn("forbidden", error)
        self.assert_no_release()

    def test_paths_do_not_overlap_and_linked_output_is_never_used(self):
        self.src, store = self.root, self.store
        for name, data in self.files.items():
            self.write(name, data)
        self.assertIn("overlap", self.cli("plan", "app-v1", self.files, ok=False))
        self.src = self.base / "src"
        self.store = self.base / "linked-store"
        self.store.symlink_to(store, target_is_directory=True)
        self.assertIn("private", self.cli("plan", "app-v1", self.files, ok=False))
        self.store = store
        (self.store / "app-v1").symlink_to(self.base / "missing")
        self.assertIn("exists", self.cli("plan", "app-v1", self.files, ok=False))

    def test_refuses_stale_review_on_changes_to_bytes_membership_or_registered_device(self):
        plan = self.cli("plan", "app-v1", self.files)
        confirm = ("--confirm", plan["confirmation"])
        self.write("androidApp/build.gradle.kts", b"different script")
        error = self.cli("publish", "app-v1", self.files, *confirm, ok=False)
        self.assertIn("confirmation mismatch", error)
        self.assert_no_release()
        self.write("androidApp/build.gradle.kts", self.files["androidApp/build.gradle.kts"])
        error = self.cli(
            "publish", "app-v1", [*self.files, "androidApp/src/main/Unlisted.kt"], *confirm, ok=False
        )
        self.assertIn("confirmation mismatch", error)
        self.assert_no_release()
        self.device["owner"] = "b" * 32
        self.registry.write_text(json.dumps(dict(devices=[self.device])))
        error = self.cli("publish", "app-v1", self.files, *confirm, ok=False)
        self.assertIn("confirmation mismatch", error)
        self.assert_no_release()

    def test_java_and_python_are_exact_without_permitting_test_scripts(self):
        for operation, name, payload in [
            ("java", "Main.java", b"class Main {}"),
            ("pycheck", "check.py", b"x = 1"),
        ]:
            with self.subTest(operation=operation):
                self.write(name, payload)
                plan = self.cli("plan", operation, [name], operation=operation)
                self.cli(
                    "publish", operation, [name], "--confirm", plan["confirmation"], operation=operation
                )
                rule, _ = dispatch.recipe(self.root, operation)
                self.assertEqual(rule["operation"], operation)
                self.assertEqual((Path(rule["project"]) / name).read_bytes(), payload)
        self.assertIn(
            "invalid choice", self.cli("plan", "tests", ["check.py"], ok=False, operation="py-test")
        )
        self.write("setup.py", b"x = 1")
        self.assertIn(
            "build inputs", self.cli("plan", "hook", ["setup.py"], ok=False, operation="pycheck")
        )

    def publish_with_change(self, callback):
        from hermes_compute.projects import projects

        name = "app-v1"
        plan = self.cli("plan", name, self.files)
        args = Namespace(
            root=self.root,
            store=self.store,
            name=name,
            project=self.src,
            base=None,
            operation="android-release",
            include=list(self.files),
            device=["pc"],
            confirm=plan["confirmation"],
        )
        original = snapshot.materialize

        def intervene(*args, **kwargs):
            original(*args, **kwargs)
            callback()

        with patch.object(snapshot, "materialize", intervene):
            return projects.publish(args)

    def test_device_policy_change_during_copy_refuses_publication(self):
        def change_device():
            self.device["owner"] = "b" * 32
            self.registry.write_text(json.dumps(dict(devices=[self.device])))

        with self.assertRaisesRegex(ValueError, "changed during publication"):
            self.publish_with_change(change_device)
        self.assert_no_release()
        self.assertEqual(list(self.store.iterdir()), [])

    def test_catalogue_change_during_copy_cannot_replace_another_version(self):
        intended = {"existing": self.old, "app-v1": self.old}
        with self.assertRaisesRegex(ValueError, "changed during publication"):
            self.publish_with_change(lambda: self.catalog.write_text(json.dumps(intended)))
        self.assertEqual(dispatch.registered(self.root), intended)
        self.assertEqual(list(self.store.iterdir()), [])

    def test_failure_after_writing_snapshot_does_not_leave_partial_version(self):
        def fail():
            raise OSError("fixture: initial copy failed")

        with self.assertRaisesRegex(OSError, "initial copy failed"):
            self.publish_with_change(fail)
        self.assert_no_release()
        self.assertEqual(list(self.store.iterdir()), [])

    def test_store_replacement_between_plan_and_publish_invalidates_confirmation(self):
        plan = self.cli("plan", "app-v1", self.files)
        self.store.rename(self.base / "former-store")
        self.store.mkdir(mode=0o700)
        self.assertIn(
            "confirmation mismatch",
            self.cli("publish", "app-v1", self.files, "--confirm", plan["confirmation"], ok=False),
        )
        self.assert_no_release()

    def test_store_replacement_during_copy_never_publishes_dead_path(self):
        moved = self.base / "former-store"

        def replace_store():
            self.store.rename(moved)
            self.store.mkdir(mode=0o700)

        with self.assertRaisesRegex(ValueError, "changed during publication"):
            self.publish_with_change(replace_store)
        self.assert_no_release()
        self.assertEqual(list(moved.iterdir()), [])

    def test_selected_links_are_rejected_without_writing(self):
        name = "androidApp/src/main/Old.kt"
        external = self.base / "external.kt"
        external.write_bytes(b"outside")
        (self.src / name).unlink()
        (self.src / name).symlink_to(external)
        self.assertIn("single-link regular file", self.cli("plan", "app-v1", self.files, ok=False))
        (self.src / name).unlink()
        (self.src / name).hardlink_to(external)
        self.assertIn("single-link regular file", self.cli("plan", "app-v1", self.files, ok=False))
        self.assert_no_release()

    def test_interruption_after_catalogue_swap_preserves_published_snapshot(self):
        from hermes_compute.projects import projects

        original = projects.os.replace

        def interrupted(*args, **kwargs):
            original(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(projects.os, "replace", interrupted), self.assertRaises(KeyboardInterrupt):
            self.publish_with_change(lambda: None)
        rule, _ = dispatch.recipe(self.root, "app-v1")
        self.assertEqual(
            snapshot.key(snapshot.collect(Path(rule["project"]), rule["include"])[0]), rule["snapshot"]
        )

    def test_failed_catalogue_swap_removes_only_the_unpublished_version(self):
        from hermes_compute.projects import projects

        with patch.object(projects.os, "replace", side_effect=OSError("fixture: replace failed")):
            with self.assertRaisesRegex(OSError, "replace failed"):
                self.publish_with_change(lambda: None)
        self.assert_no_release()
        self.assertEqual(list(self.root.glob(".recipes-*.part")), [])


if __name__ == "__main__":
    unittest.main()
