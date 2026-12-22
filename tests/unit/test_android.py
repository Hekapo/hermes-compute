import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.worker import tasks


class OfflineAndroid(unittest.TestCase):
    def test_no_arbitrary_gradle_and_explicit_pin(self):
        self.assertIn("android-release", tasks.OPERATIONS)
        self.assertNotIn("gradle", tasks.OPERATIONS)
        self.assertTrue(tasks.windows_allowed("android-release", "a" * 64, "a" * 64))
        self.assertFalse(tasks.windows_allowed("android-release", "a" * 64, "b" * 64))

    def test_no_extra_options_or_relative_paths(self):
        self.assertTrue(hasattr(tasks, "android"))
        for bad in [{}, {"args": ["publish"]}, {"jdk": ".."}]:
            with self.assertRaises(ValueError):
                tasks.android.config(bad)

    def test_refuse_link_and_space_shortage_before_copy(self):
        self.assertTrue(hasattr(tasks, "android"))
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            src = root / "lib"
            src.mkdir()
            (src / "one").write_bytes(b"12345")
            (src / "two").symlink_to(src / "one")
            with self.assertRaises((ValueError, OSError)):
                tasks.android.inventory(src, 100)
            (src / "two").unlink()
            with self.assertRaises((ValueError, OSError)):
                tasks.android.inventory(src, 4)
            self.assertEqual(tasks.android.inventory(src, 5), 5)
            (src / ".env").touch()
            with self.assertRaises((ValueError, OSError)):
                tasks.android.inventory(src, 100)

    def test_corrupt_apk_never_accepted(self):
        self.assertTrue(hasattr(tasks, "android"))
        with self.assertRaises(ValueError):
            tasks.android.verify(b"not an unsigned archive", "a" * 64)

    def test_reference_mode_accepts_null_hash(self):
        import io
        import zipfile
        from hermes_compute.common.wire import digest

        android = tasks.android
        with tempfile.TemporaryDirectory() as d:
            cfg = {}
            for key in ("jdk17", "jdk21", "gradle", "sdk", "modules"):
                folder = Path(d) / key
                folder.mkdir()
                cfg[key] = str(folder)
            good = io.BytesIO()
            with zipfile.ZipFile(good, "w") as z:
                z.writestr("AndroidManifest.xml", b"m")
                z.writestr("classes.dex", b"d")
            data = good.getvalue()
            for approved in (None, digest(data)):
                self.assertEqual(android.verify(data, approved), None)
            with self.assertRaises(ValueError):
                android.verify(data, "a" * 64)
            android.config(dict(cfg, apk_sha256=None))
            android.config(dict(cfg, apk_sha256=digest(data)))
            for bad in ("a" * 63, 7, False):
                with self.assertRaises(ValueError):
                    android.config(dict(cfg, apk_sha256=bad))


if __name__ == "__main__":
    unittest.main()
