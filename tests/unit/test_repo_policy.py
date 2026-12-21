import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from hermes_compute.projects import project_space as space


class Placement(unittest.TestCase):
    def test_select_subset_reserve_and_fallback(self):
        self.assertIsNotNone(importlib.util.find_spec('hermes_compute.repository.repo_policy'), 'no repository placement')
        from hermes_compute.repository import repo_policy as rp
        sizes = {'core.lua': 70000, 'ui.lua': 80000}
        sample = dict(free=100<<30, stored=512, quota=64<<20, reserve=1<<30, ttl=86400)
        self.assertEqual(rp.choose(sizes, sample, 'Edit ui.lua')['paths'], ['ui.lua'])
        self.assertEqual(rp.choose(sizes, sample, 'Объясни архитектуру')['mode'], 'server')
        self.assertEqual(rp.choose(sizes, sample, 'Проверь все файлы')['mode'], 'local')
        self.assertEqual(rp.choose(sizes, dict(sample, quota=rp.OVERHEAD+600), 'edit ui.lua')['mode'], 'server')
        with self.assertRaises(ValueError):
            rp.choose(sizes, dict(sample, free=1<<30), 'x')
        with self.assertRaises(ValueError):
            rp.choose(sizes, sample, 'x', focus=['x.py'])
        self.assertEqual(rp.choose(sizes, sample, 'Update', focus=['core.lua'])['mode'], 'hybrid')
        self.assertEqual(rp.choose(sizes, sample, 'Inspect', cached=['core.lua', 'ui.lua'])['mode'], 'local')

    def test_scope_and_expiry(self):
        self.assertTrue(hasattr(space, 'expire'), 'no disk cleanup')
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            files = {'a.py': b'old'}
            with space.workspace(base, 'demo', space.manifest(files), files, 'a'*32) as work:
                self.assertEqual(space.expire(base, ['demo'], 3600, now=10**11), [])
            folder = base/'Projects/demo'
            (folder/'foreign.txt').write_bytes(b'other')
            self.assertEqual(space.expire(base, ['demo'], 3600), [])
            (folder/'a.py').write_bytes(b'unrelated')
            self.assertEqual(space.expire(base, ['demo'], 3600, now=10**11), [])
            self.assertEqual((folder/'a.py').read_bytes(), b'unrelated')
            (folder/'a.py').write_bytes(b'old')
            self.assertEqual(space.expire(base, ['demo'], 3600, now=10**11), ['demo'])
            self.assertFalse((folder/'a.py').exists())
            self.assertEqual((folder/'foreign.txt').read_bytes(), b'other')
            self.assertEqual(space.missing(base, 'demo', space.manifest(files)), ['a.py'])

    def test_explicit_worker_quota(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            self.assertTrue(hasattr(space, 'usage'), 'missing quota probe')
            files = {'a.lua':b'code'}
            with self.assertRaises(ValueError):
                with space.workspace(base, 'demo', space.manifest(files), files, '1'*32, quota=3):
                    self.fail('accepted')
            self.assertFalse((base/'Projects/demo/a.lua').exists())
    def test_exact_cache_hit_without_utime_support(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            files = {'wire.py': b'cache'}
            with space.workspace(base, 'demo', space.manifest(files), files, 'f'*32, quota=1<<20):
                pass
            inode = (base/'Projects/demo/wire.py').stat().st_ino
            with patch('os.utime', side_effect=NotImplementedError('not available')):
                with space.workspace(base, 'demo', space.manifest(files), {}, 'e'*32, quota=1<<20) as work:
                    self.assertEqual((work/'wire.py').read_bytes(), b'cache')
            self.assertEqual(inode, (base/'Projects/demo/wire.py').stat().st_ino)
