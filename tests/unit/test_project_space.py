import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    from hermes_compute.projects import project_space as ps
except ModuleNotFoundError as exc:
    if exc.name != 'project_space':
        raise
    ps = None  # The first RED checks the public surface before the module exists.


class ProjectSpaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp) / 'source'
        self.root.mkdir()
        self.base = Path(self.tmp) / 'worker'
        self.base.mkdir()

    def write(self, name, data, root=None):
        path = (self.root if root is None else root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_explicit_capture_preserves_nested_utf8_bytes_and_hashes(self):
        data = 'привет\r\n'.encode()
        self.write('docs/notes.md', data)
        self.write('other.txt', b'not approved')
        self.assertIsNotNone(ps, 'project_space does not yet expose capture')
        files = ps.capture(self.root, ['docs/notes.md'])
        self.assertEqual(files, {'docs/notes.md': data})
        self.assertEqual(ps.manifest(files), {'docs/notes.md': hashlib.sha256(data).hexdigest()})

    def test_capture_rejects_forbidden_paths_and_bad_contents(self):
        self.assertIsNotNone(ps)
        for name, data in [('.env', b'A=1'), ('a/.git/x.txt', b'hi'), ('proc/x.txt', b'hi'),
                           ('secrets.txt', b'hi'), ('x.dat', b'hi'), ('md', b'hi'),
                           ('win/COM\N{SUPERSCRIPT ONE}.txt', b'hi'),
                           ('win/aux .txt', b'hi'), ('x.txt', b'\xff'), ('x.txt', b'\x00'),
                           ('x.txt', b'dbPassword: only-a-dummy!'),
                           ('x.txt', b'-----BEGIN ' b'OPENSSH PRIVATE KEY-----'),
                           ('x.txt', b'API_KEY = "' + b'test-value' * 3 + b'"')]:
            with self.subTest(name=name):
                if not name.startswith('win/') or os.name != 'nt':
                    self.write(name, data)
                with self.assertRaises(ValueError):
                    ps.capture(self.root, [name])

    def test_assignment_scanner_keeps_literals_and_skips_type_plumbing(self):
        self.assertIsNotNone(ps)
        clean = [b'password: String,', b'val password = connectionPassword.value',
                 b'session_token: String', b'token: String?', b'password: String!',
                 b'fun connect(password: String, scope: X)']
        secret = [b'password = "hunter2"', b"api_key = " + repr('SK-12345').encode(), b'token = aB3dE5fG',
                  b'DB_PASSWORD = p@ss!word']
        for index, line in enumerate(clean + secret):
            self.write(f'file{index}.txt', line + b'\n')
        clean_names = [f'file{index}.txt' for index in range(len(clean))]
        self.assertEqual(set(ps.capture(self.root, clean_names)), set(clean_names))
        for index in range(len(clean), len(clean) + len(secret)):
            with self.subTest(line=index):
                with self.assertRaises(ValueError):
                    ps.capture(self.root, [f'file{index}.txt'])

    def test_capture_refuses_aliases_and_limits(self):
        self.assertIsNotNone(ps)
        for paths in (['Code/a.py', 'code/b.py'], ['a.txt', 'a.txt/b.py'], ['a.py', 'a.py'],
                      ['a/../a.py'], [r'a\b.py'], ['x.py:stream.txt'],
                      [f'{i}.txt' for i in range(129)]):
            with self.subTest(paths=paths[:2]), self.assertRaises(ValueError):
                ps.capture(self.root, paths)
        self.write('one.txt', b'x' * (2 * 1024 * 1024))
        self.write('two.txt', b'x')
        self.assertEqual(len(ps.capture(self.root, ['one.txt'])['one.txt']), 2 * 1024 * 1024)
        with self.assertRaises(ValueError):
            ps.capture(self.root, ['one.txt', 'two.txt'])

    @unittest.skipUnless(os.name == 'posix', 'local link fixtures')
    def test_capture_rejects_linked_leaf_parent_root_and_hardlink(self):
        self.assertIsNotNone(ps)
        outside = self.write('other.txt', b'outside', self.base)
        (self.root / 'file.txt').symlink_to(outside)
        (self.root / 'nested').symlink_to(self.base, target_is_directory=True)
        (self.root / 'alias').symlink_to(self.base, target_is_directory=True)
        os.link(outside, self.root / 'hard.txt')
        for root, name in [(self.root, 'file.txt'), (self.root, 'nested/other.txt'),
                           (self.root / 'alias', 'other.txt'), (self.root, 'hard.txt')]:
            with self.subTest(name=name), self.assertRaises((ValueError, OSError)):
                ps.capture(root, [name])

    @unittest.skipUnless(os.name == 'posix', 'descriptor-based capture')
    def test_capture_aborts_on_root_replacement_mid_read(self):
        self.assertIsNotNone(ps)
        self.write('source.txt', b'approved')
        original = os.read
        swapped = False

        def swap(fd, size):
            nonlocal swapped
            if not swapped:
                self.root.rename(self.root.with_name('old'))
                self.root.mkdir()
                self.write('source.txt', b'unapproved')
                swapped = True
            return original(fd, size)

        with patch.object(os, 'read', side_effect=swap), self.assertRaisesRegex(ValueError, 'directory replaced'):
            ps.capture(self.root, ['source.txt'])

    def test_snapshot_identity_is_canonical_and_path_bound(self):
        self.assertIsNotNone(ps)
        hashes = ps.manifest({'b.txt': b'b', 'a.txt': b'a'})
        self.assertEqual(ps.snapshot_id(hashes), ps.snapshot_id(dict(reversed(list(hashes.items())))))
        self.assertNotEqual(ps.snapshot_id(hashes), ps.snapshot_id({'c.txt': hashes['a.txt'], 'b.txt': hashes['b.txt']}))
        with self.assertRaises(ValueError):
            ps.snapshot_id({'a.txt': '0' * 63})

    def test_worker_updates_only_delta_and_owned_stale_files(self):
        before = {'lib/a.py': b'a', 'lib/b.py': b'b', 'obsolete.txt': b'old'}
        newer = {'lib/a.py': b'a', 'lib/b.py': b'B', 'another.lua': b'new'}
        first, second = map(ps.manifest, (before, newer))
        self.assertTrue(hasattr(ps, 'missing'), 'worker API not implemented')
        self.assertEqual(ps.missing(self.base, 'proj', first), sorted(before))
        self.assertEqual(list(self.base.iterdir()), [])
        project = self.base / 'Projects' / 'proj'
        with ps.workspace(self.base, 'proj', first, before, 'attempt-1') as work1:
            self.assertEqual(work1, self.base / 'Workspaces' / 'attempt-1')
            self.assertEqual(ps.capture(work1, list(before)), before)
            self.write('foreign.txt', b'foreign', project)
            kept = (project / 'lib/a.py').stat()
            self.assertEqual(ps.missing(self.base, 'proj', second), ['another.lua', 'lib/b.py'])
            with ps.workspace(self.base, 'proj', second, {'lib/b.py': b'B', 'another.lua': b'new'}, 'attempt-2') as work2:
                self.assertEqual(ps.capture(work2, list(newer)), newer)
                self.assertEqual(sorted(p.relative_to(work2).as_posix() for p in work2.rglob('*') if p.is_file()), sorted(newer))
                self.assertEqual((work2 / 'lib/a.py').stat().st_nlink, 1)
                self.write('lib/a.py', b'independent', work2)
                self.assertEqual((project / 'lib/a.py').read_bytes(), b'a')
                self.assertEqual((work1 / 'lib/a.py').read_bytes(), b'a')
                self.assertEqual((work1 / 'lib/b.py').read_bytes(), b'b')
            self.assertFalse(work2.exists())
        self.assertFalse(work1.exists())
        self.assertEqual(ps.missing(self.base, 'proj', second), [])
        self.assertFalse((project / 'obsolete.txt').exists())
        self.assertEqual((project / 'foreign.txt').read_bytes(), b'foreign')
        after = (project / 'lib/a.py').stat()
        self.assertEqual((kept.st_ino, kept.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
        for folder in ('Cache', 'Results', 'System'):
            self.assertTrue((self.base / folder).is_dir())

    def test_worker_does_not_claim_foreign_or_delete_modified_stale(self):
        project = self.base / 'Projects' / 'proj'
        self.write('foreign.txt', b'mine', project)
        with self.assertRaises((ValueError, FileExistsError)):
            with ps.workspace(self.base, 'proj', ps.manifest({'foreign.txt': b'mine'}), {'foreign.txt': b'mine'}, 'x'):
                self.fail('unowned file accepted')
        first = {'owned.txt': b'old'}
        with ps.workspace(self.base, 'proj', ps.manifest(first), first, 'x'):
            pass
        self.write('owned.txt', b'local edit', project)
        with ps.workspace(self.base, 'proj', {}, {}, 'y') as work:
            self.assertEqual(list(work.iterdir()), [])
        self.assertEqual((project / 'owned.txt').read_bytes(), b'local edit')
        self.assertEqual((project / 'foreign.txt').read_bytes(), b'mine')

    def test_bad_delta_and_quota_do_not_publish_project_files(self):
        files = {'a.txt': b'a', 'b.txt': b'b'}
        hashes = ps.manifest(files)
        for delta in ({'a.txt': b'a'}, {'a.txt': b'wrong', 'b.txt': b'b'}, dict(files, **{'extra.txt': b'x'})):
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                with ps.workspace(self.base, 'p1', hashes, delta, 'x'):
                    self.fail('invalid delta accepted')
        with patch.object(ps, 'QUOTA_BYTES', 2), self.assertRaises(ValueError):
            with ps.workspace(self.base, 'p1', hashes, files, 'x'):
                self.fail('quota exceeded')
        self.assertFalse((self.base / 'Projects/p1/a.txt').exists())
        self.assertFalse((self.base / 'Workspaces/x').exists())

    def test_busy_attempt_is_untouched_and_body_failure_cleans_owned_attempt(self):
        hashes = ps.manifest({'a.txt': b'a'})
        self.write('Workspaces/busy/sentinel.txt', b'foreign', self.base)
        with self.assertRaises(FileExistsError):
            with ps.workspace(self.base, 'proj', hashes, {'a.txt': b'a'}, 'busy'):
                self.fail('occupied attempt accepted')
        self.assertEqual((self.base / 'Workspaces/busy/sentinel.txt').read_bytes(), b'foreign')
        with self.assertRaisesRegex(RuntimeError, 'from body'):
            with ps.workspace(self.base, 'proj', hashes, {'a.txt': b'a'}, 'mine') as work:
                self.write('output.txt', b'temporary', work)
                raise RuntimeError('from body')
        self.assertFalse((self.base / 'Workspaces/mine').exists())

    @unittest.skipUnless(os.name == 'posix', 'local link fixtures')
    def test_worker_rejects_linked_system_directory(self):
        (self.base / 'System').symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            with ps.workspace(self.base, 'proj', {}, {}, 'x'):
                self.fail('linked System accepted')
        self.assertEqual(list(self.root.iterdir()), [])

    def test_worker_quota_accounts_for_existing_results(self):
        old = self.write('Results/job/out.txt', b'x' * 1024, self.base)
        with patch.object(ps, 'QUOTA_BYTES', 1024), self.assertRaisesRegex(ValueError, 'quota'):
            with ps.workspace(self.base, 'proj', {}, {}, 'x'):
                self.fail('existing results were not included in quota')
        self.assertEqual(old.read_bytes(), b'x' * 1024)

    def test_windows_reparse_attributes_are_rejected_even_without_symlink_mode(self):
        import stat

        for mode, directory in ((stat.S_IFDIR, True), (stat.S_IFREG, False)):
            fake = SimpleNamespace(st_mode=mode, st_file_attributes=0x400, st_ino=10, st_nlink=1)
            with self.assertRaises(ValueError):
                ps._plain(fake, directory=directory)

    @unittest.skipUnless(sys.platform == 'linux', 'local no-replace cleanup')
    def test_attempt_cleanup_preserves_a_replacement_at_the_original_name(self):
        with self.assertRaisesRegex(ValueError, 'replaced directory'):
            with ps.workspace(self.base, 'proj', {}, {}, 'x') as work:
                parked = work.with_name('moved-by-owner')
                work.rename(parked)
                self.write('owner.txt', b'foreign', work)
        self.assertEqual((work / 'owner.txt').read_bytes(), b'foreign')
        self.assertTrue(parked.is_dir())

    def test_changes_is_limited_to_existing_approved_paths(self):
        hashes = ps.manifest({'keep.md': b'keep', 'a/b.py': b'old', 'deleted.txt': b'gone'})
        self.write('keep.md', b'keep')
        self.write('a/b.py', b'new')
        self.write('extra.txt', b'unapproved')
        self.assertTrue(hasattr(ps, 'changes'), 'changes not implemented')
        self.assertEqual(ps.changes(self.root, hashes), {'a/b.py': b'new'})

    @unittest.skipUnless(sys.platform == 'linux', 'Linux initiator')
    def test_apply_edits_only_approved_existing_files(self):
        a = self.write('src/a.py', b'a')
        self.write('b.py', b'b')
        self.write('outside.txt', b'untouched')
        a.chmod(0o751)
        hashes = ps.manifest({'src/a.py': b'a', 'b.py': b'b'})
        self.assertTrue(hasattr(ps, 'apply'), 'apply not implemented')
        with self.assertRaises(ValueError):
            ps.apply(self.root, hashes, {'outside.txt': b'changed'})
        ps.apply(self.root, hashes, {'src/a.py': b'A'})
        self.assertEqual(a.read_bytes(), b'A')
        self.assertEqual(a.stat().st_mode & 0o777, 0o751)
        self.assertEqual((self.root / 'b.py').read_bytes(), b'b')
        self.assertEqual((self.root / 'outside.txt').read_bytes(), b'untouched')
        self.assertEqual(list(self.root.glob('.project-txn-*')), [])

    @unittest.skipUnless(sys.platform == 'linux', 'Linux initiator')
    def test_apply_preflights_every_edit_before_changing_any_file(self):
        a = self.write('a.py', b'a')
        b = self.write('b.py', b'owner edit')
        hashes = ps.manifest({'a.py': b'a', 'b.py': b'b'})
        with self.assertRaises(ValueError):
            ps.apply(self.root, hashes, {'a.py': b'A', 'b.py': b'B'})
        self.assertEqual(a.read_bytes(), b'a')
        self.assertEqual(b.read_bytes(), b'owner edit')

    @unittest.skipUnless(sys.platform == 'linux', 'Linux initiator')
    def test_apply_rolls_back_after_second_install_fails(self):
        a = self.write('a.py', b'a')
        b = self.write('b.py', b'b')
        original_move = ps._move
        before = (a.stat().st_ino, b.stat().st_ino)

        def fail(src, old, dst, new):
            if old == 'new-1':
                self.assertEqual(a.read_bytes(), b'A')
                raise OSError('injected install error')
            return original_move(src, old, dst, new)

        with patch.object(ps, '_move', side_effect=fail), self.assertRaisesRegex(OSError, 'injected'):
            ps.apply(self.root, ps.manifest({'a.py': b'a', 'b.py': b'b'}), {'a.py': b'A', 'b.py': b'B'})
        self.assertEqual((a.read_bytes(), b.read_bytes()), (b'a', b'b'))
        self.assertEqual((a.stat().st_ino, b.stat().st_ino), before)
        self.assertEqual(list(self.root.glob('.project-txn-*')), [])

    @unittest.skipUnless(sys.platform == 'linux', 'Linux initiator')
    def test_apply_never_overwrites_a_file_created_during_commit(self):
        a = self.write('a.py', b'a')
        original_move = ps._move

        def compete(src, old, dst, new):
            if old == 'new-0':
                with a.open('xb') as stream:
                    stream.write(b'concurrent owner work')
            return original_move(src, old, dst, new)

        with patch.object(ps, '_move', side_effect=compete), self.assertRaisesRegex(RuntimeError, 'recovery files kept'):
            ps.apply(self.root, ps.manifest({'a.py': b'a'}), {'a.py': b'A'})
        self.assertEqual(a.read_bytes(), b'concurrent owner work')
        self.assertEqual([p.read_bytes() for p in self.root.glob('.project-txn-*/old-0')], [b'a'])

    @unittest.skipUnless(os.name == 'posix', 'local link fixtures')
    def test_changes_refuses_hardlinks_at_approved_paths(self):
        outside = self.write('outside.txt', b'shared', self.base)
        os.link(outside, self.root / 'a.txt')
        with self.assertRaises(ValueError):
            ps.changes(self.root, ps.manifest({'a.txt': b'a'}))
