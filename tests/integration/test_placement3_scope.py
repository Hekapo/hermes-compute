import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes_compute.projects import project_space as space
from hermes_compute.projects import project_wire as wire
from hermes_compute.repository import repo_policy


POLICY = dict(roots=['src'], extensions=['py','lua'], exclude=['src/no/*','src/*skip*'])


class Directory(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('hermes_compute.repository.repo_scope'), 'no folder policy')
        from hermes_compute.repository import repo_scope
        self.s = repo_scope
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.rule=dict(root=str(self.root), repository=str(self.root),include=['note.md'],reference=['src/doc.py'],directories=POLICY)
        self.tree = ['src/allowed.py','src/child/c.lua','src/no/a.py','src/secret.py','src/skipme.py','src/build/t.py',
                     'src/a.png','src/.git/config.py','src/doc.py','src/cache/c.py','src/reports/a.py','src/secret.pem',
                     'src/a.json','src/keys.py','src/dependency/node_modules/a.py']
        for path in self.tree+['note.md','src/untracked.py']:
            p=self.root/path;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('text')
        self.enterContext(patch('hermes_compute.repository.repo_view.head',return_value='a'*40))
        self.enterContext(patch('hermes_compute.repository.repo_view.git',side_effect=lambda *a: b''.join(
            ('100644 blob '+ 'a'*40+'\t'+n+'\x00').encode()for n in self.tree)))

    def test_git_only_exclusions_and_content(self):
        scope=self.s.expand(self.rule)
        self.assertEqual(sorted(scope['include']),['note.md','src/allowed.py','src/child/c.lua'])
        self.assertEqual(self.rule['include'],['note.md'])
        self.assertEqual(self.s.expand(scope),scope)
        (self.root/'src/allowed.py').write_bytes(b'changed')
        self.assertEqual(space.capture(self.root,scope['include'])['src/allowed.py'],b'changed')
        (self.root/'src/allowed.py').write_bytes(b'binary\x00')
        with self.assertRaises(ValueError):space.capture(self.root,scope['include'])
        (self.root/'src/allowed.py').unlink()
        try:(self.root/'src/allowed.py').symlink_to(self.root/'note.md')
        except OSError:self.skipTest('no symlink support')
        with self.assertRaises(ValueError):space.capture(self.root,scope['include'])

    def test_worker_refuses_different_scope_and_escaping_paths(self):
        policy=dict(POLICY,exclude=POLICY['exclude']+['src/doc.py'])
        settings=dict(projects={'demo':['note.md']},directories={'demo':policy})
        def check(name):
            h={'note.md':'a'*64, name:'a'*64}
            wire.check_open(dict(op='repo-agent',owner='own',model='m',project='demo',hashes=h,
                                  snapshot=space.snapshot_id(h),attempt='b'*32),settings,'m')
        check('src/ok.py')
        for path in ('srcOther/ok.py','src/no/a.py','src/doc.py','src/../file.py','src/secret.py','src/.env','src/db.sqlite','src/archived/a.py','src/key.pem'):
            with self.subTest(path=path), self.assertRaises(ValueError):check(path)
        for bad in (['.'],[''],['/src'],['../src'],['src/*'],['src/node_modules']):
            with self.subTest(bad=bad), self.assertRaises(ValueError):self.s.expand(dict(self.rule,directories=dict(POLICY,roots=bad)))

    def test_expanded_scope_revalidates_current_membership(self):
        from hermes_compute.projects import project_dispatch as pd
        a=self.s.expand(self.rule)
        self.tree.append('src/new.py');(self.root/'src/new.py').write_text('fresh')
        b=self.s.expand(self.rule)
        self.assertNotEqual(wire.signature(a),wire.signature(b))
        self.assertIn('src/new.py',b['include'])
        with patch.object(pd,'policy',return_value={'demo':self.rule}):
            with self.assertRaisesRegex(ValueError,'changed project'):
                pd.permission(self.root,dict(project='demo',revision=wire.signature(a)))
        self.tree += ['src/f%s.py'%n for n in range(129)]
        with self.assertRaises(ValueError):self.s.expand(self.rule)

    def test_no_bulk_sync_or_implicit_download_for_directory(self):
        cap=dict(free=2<<30,stored=0,reserve=1<<30,quota=64<<20)
        sizes={'src/x.py':333,'src/y.py':100}
        self.assertEqual(repo_policy.choose(sizes,cap,'check code',directory=True)['mode'],'server')
        self.assertEqual(repo_policy.choose(sizes,cap,'check src/y.py',directory=True)['paths'],['src/y.py'])
