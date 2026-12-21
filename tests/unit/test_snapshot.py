import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from hermes_compute.projects import snapshot as s

REFERENCE = Path(os.environ.get("COMPUTE_REFERENCE_MANIFEST", ""))


def H(data):
    return hashlib.sha256(data).hexdigest()


EMPTY = H(b"")


class ManifestTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("COMPUTE_REFERENCE_MANIFEST"), "optional reference manifest")
    def test_reference_names(self):
        names = list(json.loads(REFERENCE.read_bytes()))
        self.assertEqual(len(names), 169)
        self.assertTrue(callable(getattr(s, "validate", None)))
        self.assertIsNone(s.validate(dict.fromkeys(names, EMPTY)))

    def test_invalid_paths(self):
        for path in (
            "",
            ".",
            "..",
            "/x",
            "../x",
            "a//x",
            "a/./x",
            "a/../x",
            "a/",
            r"a\x",
            "C:x",
            "a:stream",
            "X\x00",
            "a?/x",
            "a*/x",
            "a[0]/x",
            "a/x\n",
            "x\ud800",
            "a./x",
            "a /x",
            "aux.txt",
            "NUL .txt",
            "com¹.txt",
            "a/Lpt³/file",
            "CONIN$",
            "LONGNA~1.py",
            "x" * 256,
            ".env",
            "a/.ENV.dev",
            "a/.config/token",
            "a/release.jks",
            "signing.properties",
            "a/id_rsa",
            "a/private_key.json",
            "a/contacts.csv",
            "personal-data/file.json",
            "my.sqlite3-wal",
            "a/cache/out.txt",
            "a/build/output.jar",
            "db/x",
            "a/__pycache__/x",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                s.validate({path: EMPTY})

    def test_collisions(self):
        for paths in [
            ("a", "a/x"),
            ("a/x", "A"),
            ("A/x", "a/y"),
            ("Кот", "кот"),
            ("I/x", "ı/y"),
            ("é/x", "e\u0301/y"),
        ]:
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                s.validate(dict.fromkeys(paths, EMPTY))

    def test_manifest_shape_and_limit(self):
        self.assertEqual(s.MAX_FILES, 5000)
        self.assertEqual(s.MAX_BYTES, 64 * 1024 * 1024)
        s.validate({f"{i}.py": EMPTY for i in range(s.MAX_FILES)})
        for manifest in (
            {},
            [],
            {1: EMPTY},
            {"a": b"a" * 64},
            {"a": EMPTY.upper()},
            {"a": EMPTY + "\n"},
            {f"{i}.py": EMPTY for i in range(5001)},
        ):
            with self.assertRaises(ValueError):
                s.validate(cast(Any, manifest))

    def test_key_and_missing(self):
        m = {"ё.java": H(b"hi"), "b.kt": EMPTY, "a.py": EMPTY, "z.txt": H(b"z")}
        want = H(json.dumps(m, sort_keys=True, separators=(",", ":")).encode())
        self.assertEqual(s.key(m), want)
        self.assertEqual(s.key(dict(reversed(m.items()))), want)
        self.assertEqual(s.missing(m, [EMPTY, EMPTY, H(b"other")]), sorted({m["ё.java"], m["z.txt"]}))
        self.assertEqual(s.missing(m, list(m.values())), [])
        for have in (["A" * 64], [None], EMPTY, (EMPTY,)):
            with self.assertRaises(ValueError):
                s.missing(m, cast(Any, have))


class TreeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"])
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "source"
        self.root.mkdir()

    def write(self, name, data):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p


class CollectTests(TreeTests):
    def test_explicit_working_bytes(self):
        p = self.write("проект/A B.java", b"old")
        p.write_bytes(b"current\r\n")
        self.write("a.py", b"current\r\n")
        self.write("ignored.txt", b"not selected")
        self.assertTrue(callable(getattr(s, "collect", None)))
        manifest, blobs = s.collect(self.root, ["проект/A B.java", "a.py"])
        digest = H(b"current\r\n")
        self.assertEqual(manifest, {"a.py": digest, "проект/A B.java": digest})
        self.assertEqual(blobs, {digest: b"current\r\n"})

    def test_refuses_link_components_and_special_files(self):
        outside = self.base / "outside"
        outside.mkdir()
        original = outside / "x.txt"
        original.write_bytes(b"outside")
        (self.root / "file.txt").symlink_to(original)
        (self.root / "dir").symlink_to(outside, target_is_directory=True)
        (self.base / "linked-root").symlink_to(self.root, target_is_directory=True)
        os.link(original, self.root / "hard.txt")
        os.mkfifo(self.root / "pipe")
        for root, name in [
            (self.root, n) for n in ("file.txt", "dir/x.txt", "hard.txt", "pipe", "dir")
        ] + [(self.base / "linked-root", "file.txt"), (self.root / "dir", "x.txt")]:
            with self.subTest(root=root, name=name), self.assertRaises((ValueError, OSError)):
                s.collect(root, [name])

    def test_refuses_replacement_with_symlink_between_stat_and_open(self):
        p = self.write("a.py", b"allowed")
        outside = self.base / "outside.py"
        outside.write_bytes(b"outside")
        native = os.open
        reads = []

        def swap(path, flags, *args, **kwargs):
            if path == "a.py":
                reads.append(path)
                p.unlink()
                p.symlink_to(outside)
            return native(path, flags, *args, **kwargs)

        with patch.object(os, "open", swap), self.assertRaises((ValueError, OSError)):
            s.collect(self.root, ["a.py"])
        self.assertTrue(reads)
        self.assertEqual(outside.read_bytes(), b"outside")

    def test_refuses_same_length_edit_during_snapshot(self):
        p = self.write("a.py", b"old")
        self.write("b.py", b"stable")
        native = os.open
        edits = []

        def edit(path, flags, *args, **kwargs):
            if path == "b.py" and not edits:
                before = p.stat()
                p.write_bytes(b"new")
                os.utime(p, ns=(before.st_atime_ns, before.st_mtime_ns))
                edits.append(path)
            return native(path, flags, *args, **kwargs)

        with patch.object(os, "open", edit), self.assertRaises((ValueError, OSError)):
            s.collect(self.root, ["a.py", "b.py"])
        self.assertEqual(edits, ["b.py"])
        self.assertEqual(p.read_bytes(), b"new")

    def test_refuses_ordinary_file_replacement_even_with_same_bytes(self):
        p = self.write("a.py", b"same")
        replacement = self.base / "replacement"
        replacement.write_bytes(b"same")
        self.assertNotEqual(p.stat().st_ino, replacement.stat().st_ino)
        native = os.open

        def swap(path, flags, *args, **kwargs):
            if path == "a.py":
                replacement.replace(p)
            return native(path, flags, *args, **kwargs)

        with patch.object(os, "open", swap), self.assertRaises(ValueError):
            s.collect(self.root, ["a.py"])
        self.assertFalse(replacement.exists())

    def test_limits_count_paths_not_unique_bytes(self):
        self.write("a", b"123")
        self.write("b", b"123")
        with patch.object(s, "MAX_BYTES", 6):
            self.assertEqual(len(s.collect(self.root, ["a", "b"])[1]), 1)
        with patch.object(s, "MAX_BYTES", 5), self.assertRaises(ValueError):
            s.collect(self.root, ["a", "b"])
        with self.assertRaises(ValueError):
            s.collect(self.root, ["a", "a"])
        with self.assertRaises(ValueError):
            s.collect(self.root, [])

    def test_refuses_sensitive_content_with_allowed_name(self):
        self.write("source.txt", b"-----BEGIN " b"PRIVATE KEY-----\nfixture\n")
        with self.assertRaises(ValueError):
            s.collect(self.root, ["source.txt"])


class MaterializeTests(TreeTests):
    @unittest.skipUnless(os.environ.get("COMPUTE_REFERENCE_MANIFEST"), "optional reference manifest")
    def test_reference_layout_with_synthetic_bytes(self):
        names = list(json.loads(REFERENCE.read_bytes()))
        self.assertEqual(len(names), 169)
        folder = self.base / "result"
        s.materialize(folder, dict.fromkeys(names, EMPTY), {EMPTY: b""}, {}.__getitem__)
        self.assertEqual(
            {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}, set(names)
        )
        self.assertEqual(s.collect(folder, names), (dict.fromkeys(names, EMPTY), {EMPTY: b""}))

    def test_roundtrip_delta_with_deduplicated_cache(self):
        first = ["keep.txt", "x/b.kt", "old.txt"]
        self.write(first[0], b"keep")
        self.write(first[1], b"keep")
        self.write(first[2], b"old")
        _, cache = s.collect(self.root, first)
        self.write("проект/c d.json", b'{"new":true}\n')
        names = first[:2] + ["проект/c d.json"]
        m, current = s.collect(self.root, names)
        delta = {d: current[d] for d in s.missing(m, list(cache))}
        self.assertEqual(list(delta), [m[names[-1]]])
        calls = []

        def cached(digest):
            calls.append(digest)
            return cache[digest]

        folder = self.base / "result"
        self.assertTrue(callable(getattr(s, "materialize", None)))
        self.assertIsNone(s.materialize(folder, m, delta, cached))
        self.assertEqual(calls, [m[first[0]]])
        self.assertEqual(
            {p.relative_to(folder).as_posix() for p in folder.rglob("*")}, {*names, "x", "проект"}
        )
        self.assertEqual(s.collect(folder, names), (m, current))

    def test_rejects_bad_blob_or_cache_before_creating_folder(self):
        folder = self.base / "result"
        digest = H(b"good")
        m = {"a": digest}
        for blob, cache, error in [
            ({digest: b"wrong"}, {}, ValueError),
            ({digest: bytearray(b"good")}, {}, ValueError),
            ({"oops": b"good"}, {}, ValueError),
            ({digest: b"good", EMPTY: b""}, {}, ValueError),
            ({}, {digest: b"wrong"}, ValueError),
            ({}, {digest: "good"}, ValueError),
            ({}, {}, KeyError),
        ]:
            with self.subTest(blob=blob, cache=cache):
                with self.assertRaises(error):
                    s.materialize(folder, m, cast(Any, blob), cast(Any, cache.__getitem__))
                self.assertFalse(folder.exists())

    def test_rejects_oversize_with_repeated_digest_before_writing(self):
        folder = self.base / "result"
        digest = H(b"123")
        m, cache = dict.fromkeys(("a", "b"), digest), {digest: b"123"}
        for blobs in ({}, cache):
            with patch.object(s, "MAX_BYTES", 5), self.assertRaises(ValueError):
                s.materialize(folder, m, blobs, cache.__getitem__)
            self.assertFalse(folder.exists())

    def test_refuses_existing_destination_and_symlink_parent(self):
        outside = self.base / "outside"
        outside.mkdir()
        sentinel = outside / "a"
        sentinel.write_bytes(b"protected")
        alias = self.base / "alias"
        alias.symlink_to(outside, target_is_directory=True)
        dangling = self.base / "dangling"
        dangling.symlink_to(self.base / "missing")
        digest = H(b"new")
        for folder in (outside, alias, alias / "child", dangling):
            with self.subTest(folder=folder), self.assertRaises((ValueError, OSError)):
                s.materialize(folder, {"a": digest}, {digest: b"new"}, {}.__getitem__)
        self.assertEqual(sentinel.read_bytes(), b"protected")
        self.assertEqual(list(outside.iterdir()), [sentinel])
        self.assertTrue(dangling.is_symlink())

    def test_refuses_output_replaced_by_symlink_during_cache_lookup(self):
        folder = self.base / "result"
        outside = self.base / "outside"
        outside.mkdir()

        def cached(_):
            folder.symlink_to(outside, target_is_directory=True)
            return b"new"

        with self.assertRaises((ValueError, OSError)):
            s.materialize(folder, {"a": H(b"new")}, {}, cached)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertTrue(folder.is_symlink())

    def test_refuses_late_file_link_without_touching_target(self):
        folder = self.base / "result"
        outside = self.base / "outside"
        outside.write_bytes(b"protected")
        native = os.open

        def swap(path, flags, *args, **kwargs):
            if path == "a":
                (folder / "a").symlink_to(outside)
            return native(path, flags, *args, **kwargs)

        with patch.object(os, "open", swap), self.assertRaises(FileExistsError):
            s.materialize(folder, {"a": EMPTY}, {EMPTY: b""}, {}.__getitem__)
        self.assertTrue((folder / "a").is_symlink())
        self.assertEqual(outside.read_bytes(), b"protected")

    def test_rejects_sensitive_cache_content(self):
        folder = self.base / "result"
        data = b"SQLite format 3\x00fixture"
        digest = H(data)
        with self.assertRaises(ValueError):
            s.materialize(folder, {"a.txt": digest}, {}, {digest: data}.__getitem__)
        self.assertFalse(folder.exists())
