import importlib.util
import os
import secrets
import subprocess as sp
import tempfile
import unittest
from pathlib import Path

from hermes_compute.projects import project_space as space


class GitAttempt(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('hermes_compute.repository.repo_view'), 'missing isolated repository view')
        from hermes_compute.repository import repo_view
        self.rv = repo_view
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.tmp / 'repo'
        self.jobs = self.tmp / 'private'
        self.jobs.mkdir(mode=0o700)
        origin = Path(__file__).resolve().parents[2]
        if not (origin / '.git').exists():
            self.skipTest('needs local source repository')
        sp.run(['git', '-c', 'core.hooksPath=/dev/null', 'clone', '--local', '--shared', '--no-checkout', '-q', str(origin), str(self.repo)], check=True)
        self.code = self.repo
        self.rule = dict(identity=[self.code.stat().st_dev,self.code.stat().st_ino], root=str(self.code), repository=str(self.repo), include=['README.md', 'new.py'])
        self.git('read-tree', 'HEAD')
        (self.code / 'README.md').write_bytes(b'staged')
        self.git('add', '--', 'README.md')
        (self.code / 'README.md').write_bytes(b'current')
        (self.code / 'new.py').write_bytes(b'def demo(): return True')
        (self.code / 'foreign.txt').write_bytes(b'not in scope')
        self.files = space.capture(self.code, self.rule['include'])
        self.head = self.git('rev-parse', 'HEAD').decode().strip()

    def git(self, *args):
        return sp.check_output(['git', '--no-optional-locks', '-C', str(self.repo), *args])

    def test_isolated_branch_actual_bytes_sparse_cleanup(self):
        before = self.git('worktree', 'list', '--porcelain'), self.git('show-ref'), self.git('ls-files', '-s')
        attempt = secrets.token_hex(16)
        with self.assertRaisesRegex(RuntimeError, 'after edit'):
            with self.rv.attempt(self.jobs, self.rule, attempt, self.files, self.head) as view:
                self.assertEqual(self.git('-C', str(view), 'branch', '--show-current').strip(), b'compute/'+attempt.encode())
                self.assertEqual(space.capture(view, self.rule['include']), self.files)
                self.assertEqual({p.name for p in view.iterdir()}, set(self.rule['include']) | {'.git'})
                self.assertEqual(self.git('show', ':README.md'), b'staged')
                self.assertFalse((view / 'LICENSE').exists())
                (view/'new.py').write_bytes(b'edit')
                raise RuntimeError('after edit')
        self.assertEqual(before, (self.git('worktree', 'list', '--porcelain'), self.git('show-ref'), self.git('ls-files', '-s')))
        self.assertEqual(self.files, space.capture(self.code, self.rule['include']))
        self.assertFalse(view.exists())

    def test_changed_head_or_unscoped_blob_refused(self):
        for files, head in [(self.files, 'a'*40), ({**self.files,'foreign.txt': b'test'}, self.head)]:
            with self.assertRaises(ValueError):
                with self.rv.attempt(self.jobs, self.rule, secrets.token_hex(16), files, head):
                    self.fail('accepted')
        self.assertNotIn(b'compute/', self.git('branch', '--list', 'compute/*'))
    def test_virtual_context_authorization_and_history(self):
        self.assertIsNotNone(importlib.util.find_spec('hermes_compute.repository.repo_context'), 'missing scoped queries')
        from hermes_compute.repository.repo_context import Context, describe
        self.rule.update(reference=['foreign.txt'], docs=[], brief='Small system')
        config = describe(self.rule)
        task = dict(task='explain', context='do not edit', **config)
        with self.rv.attempt(self.jobs, self.rule, secrets.token_hex(16), self.files, self.head) as view:
            rpc = Context(view, self.rule, task, [])
            self.assertIn('demo', rpc.call('read', dict(path='new.py')))
            self.assertIn('foreign.txt', rpc.call('tree', {})['reference'])
            self.assertEqual('not in scope', rpc.call('read', dict(path='foreign.txt')))
            self.assertEqual('new.py', rpc.call('symbols', dict(query='demo'))[0]['path'])
            self.assertTrue(rpc.call('search', dict(query='not in scope')))
            # A fresh repository may have only LICENSE committed before the initial import.
            tracked = self.git('ls-tree', '--name-only', 'HEAD', '--', 'README.md')
            self.assertEqual(bool(rpc.call('history',dict(path='README.md'))), bool(tracked))
            self.assertTrue(self.rv.history(dict(self.rule, reference=['LICENSE']), self.head, 'LICENSE'))
            self.assertEqual('Small system',rpc.call('context',{})['project'])
            for path in ['foreign.txt', '../README.md', '.git/config']:
                with self.assertRaises(ValueError):
                    rpc.call('edit',dict(path=path, old='old', new='new'))
            rpc.call('edit',dict(path='new.py', old='True', new='False'))
            self.assertIn('False',rpc.call('read',dict(path='new.py')))
            self.assertIn(b'True',(self.code/'new.py').read_bytes())
            (self.code / 'foreign.txt').write_bytes(b'different')
            with self.assertRaises(ValueError):
                rpc.call('read', dict(path='foreign.txt'))
    def test_controller_merges_virtual_and_local_edits_only_on_its_worktree(self):
        from hermes_compute.projects import project_dispatch as pd
        from hermes_compute.repository import repo_context
        from hermes_compute.projects import project_wire as wire
        import socket, threading
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        from hermes_compute.common.wire import packet, send, digest
        self.assertTrue(hasattr(pd, 'exchange'), 'no repository exchange')
        job = dict(task='edit new.py', project='demo', grant=['dev', 'r', 'm'], hashes=space.manifest(self.files),
                   **repo_context.describe(self.rule))
        job['snapshot'] = space.snapshot_id(job['hashes'])
        attempt = secrets.token_hex(16)
        stamp = dict(attempt=attempt, snapshot=job['snapshot'])
        a, b = socket.socketpair()
        for s in a,b:
            self.addCleanup(s.close)
            s.settimeout(4)
        def peer():
            with b.makefile('rwb',buffering=0) as remote:
                request=packet(remote)
                self.assertEqual(request['op'],'repo-agent')
                send(remote,kind='need',names=sorted(self.files),storage=dict(stored=0, free=1<<34, reserve=1<<30, quota=64<<20),**stamp)
                payload=packet(remote)
                self.assertEqual(payload['mode'],'hybrid')
                self.assertEqual(list(payload['delta']),['new.py'])
                for i,(operation,args) in enumerate([('read',dict(path='README.md')), ('edit',dict(path='README.md',old='current',new='next'))]):
                    send(remote,kind='project-query',attempt=attempt,seq=i,operation=operation,args=args)
                    self.assertTrue(packet(remote)['ok'])
                report=dict(mode='hybrid',paths=['new.py'],answer='changed',events=[['read','README.md'],['edit','README.md'],['read','new.py'],['edit','new.py']],calls=5,model='m',edits=wire.pack({'new.py':b'code'}),task=digest(job['task'].encode()),**stamp)
                send(remote,kind='project-result',digest=wire.signature(report),report=report)
        with self.rv.attempt(self.jobs, self.rule, attempt, self.files, self.head) as view:
            with ThreadPoolExecutor(1) as pool, a.makefile('rwb',buffering=0) as client:
                future=pool.submit(peer)
                receipt, names, details = pd.exchange(client, client, lambda: None, view, self.rule, job, self.files,
                                                      dict(owner='test'), stamp, None)
                future.result()
            self.assertEqual(details['mode'],'hybrid')
            self.assertEqual(names,['new.py'])
            self.assertEqual((view/'README.md').read_bytes(),b'next')
            self.assertEqual((view/'new.py').read_bytes(),b'code')
            self.assertEqual(self.files,space.capture(self.code,self.rule['include']))
    def test_isolated_whole_source_worktree(self):
        from hermes_compute.repository import source_tree
        rule=dict(self.rule,source_tree=dict(roots=['@root'],extensions=['md','py'],exclude=[]))
        index=source_tree.Index(rule)
        with self.rv.attempt(self.jobs,dict(rule,include=sorted(index.keys())),secrets.token_hex(16),index,self.head) as view:
            self.assertEqual(source_tree.read(view,'README.md'),b'current')
            self.assertEqual(source_tree.read(view,'new.py'),self.files['new.py'])
            self.assertFalse((view/'foreign.txt').exists())
        self.assertFalse(view.exists())
