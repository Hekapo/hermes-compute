import importlib.util
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from hermes_compute.common.wire import digest
from hermes_compute.repository import source_tree


class LocalGit(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('hermes_compute.repository.source_git'),'no local git staging')
        from hermes_compute.repository import source_git as sg
        self.sg=sg
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for n in ('Workspaces','Cache','System','Projects','Results'):(self.root/n).mkdir()
        self.exe=Path(shutil.which('git')).resolve()
        self.cfg=dict(git=str(self.exe),git_sha=digest(self.exe.read_bytes()),reserve=0)
        self.files={'src/a.py':b'code\r\n','src/a b.lua':'тест'.encode(), 'README.md': '🌟'.encode()}

    def run_copy(self, expected,token='b'):
        h={n:digest(raw)for n,raw in self.files.items()}
        with self.sg.Mirror(self.root,self.cfg,'sample',token*32,h,'a'*64) as m:
            self.assertEqual(sorted(m.need),sorted(expected))
            for n in m.need:m.put(n,self.files[n])
            result=m.finish()
            self.assertEqual(result['branch'],'compute/'+token*32)
            self.assertEqual(m.git('symbolic-ref','--short','HEAD').decode().strip(),result['branch'])
            self.assertEqual(m.git('diff','--name-only'),b'')
            self.assertEqual(m.git('remote'),b'')
            for n,raw in self.files.items():self.assertEqual((m.work/n).read_bytes(),raw)
            (m.work/'src/a.py').write_bytes(b'test edit')
            self.assertIn(b'src/a.py',m.git('diff','--name-only'))
        self.assertFalse(any((self.root/'Workspaces').iterdir()))

    def test_real_git_cold_warm_edit_deletion(self):
        self.run_copy(self.files)
        self.run_copy([], 'c')
        del self.files['README.md']
        self.files['src/a.py']=b'other'
        self.run_copy(['src/a.py'],'d')
        self.assertEqual(len(list((self.root/'Cache').iterdir())),1)

    def test_corrupt_delivery_does_not_replace_cache(self):
        self.run_copy(self.files)
        cache,=(self.root/'Cache').iterdir();before=cache.read_bytes()
        with self.assertRaises(ValueError):
            with self.sg.Mirror(self.root,self.cfg,'sample','5'*32,{'src/x.py':digest(b'ok')},'a'*64) as m:
                m.put('src/x.py',b'wrong')
        self.assertEqual(cache.read_bytes(),before)
        self.assertFalse(any((self.root/'Workspaces').iterdir()))

    def test_warm_workspace_needs_no_second_cache_reservation(self):
        import io
        from hermes_compute.repository import source_channel
        from hermes_compute.repository import repo_policy
        from hermes_compute.common.wire import packet
        scope = dict(policy=dict(roots=['@root','src'], extensions=['py','lua','md'],exclude=[]),
                     reference=['README.md'])
        self.cfg.update(projects={'sample':['src/a.py']},source_trees={'sample':scope})
        self.files['src/a.py'] = b'print(42)\n' * 100000
        hashes = {n:digest(raw) for n,raw in self.files.items()}
        size = sum(map(len,self.files.values()))
        req = dict(op='source-agent', owner='test',attempt='f'*32,project='sample',model='test',
                   snapshot=source_tree.signature(hashes),scope=source_tree.signature(scope),
                   count=len(hashes),size=size,workspace='local')
        self.cfg['storage'] = dict(quota=repo_policy.OVERHEAD + size*5//2)
        def admission():
            stream = io.BytesIO()
            try:
                source_channel.run_worker(io.BytesIO(),stream,req,self.cfg,dict(model='test'),self.root,lambda:None)
            except EOFError:
                pass  # The controller deliberately stops after the admission reply.
            stream.seek(0)
            return packet(stream)['kind']
        self.assertEqual(admission(),'source-denied')
        with self.sg.Mirror(self.root,self.cfg,'sample','c'*32,hashes,req['scope']) as m:
            for name in m.need:
                m.put(name,self.files[name])
            m.finish()
        self.assertEqual(admission(),'source-ready')
        req['snapshot']='e'*64
        self.assertEqual(admission(),'source-ready')
        self.cfg['storage']['quota']=repo_policy.OVERHEAD + size
        self.assertEqual(admission(),'source-denied')

    def test_pins_and_expiry(self):
        self.run_copy(self.files)
        self.cfg['git_sha']='a'*64
        with self.assertRaises(ValueError):self.run_copy([])
        self.assertFalse(any((self.root/'Workspaces').iterdir()))
        self.assertEqual(self.sg.expire(self.root,['sample'],3600),[])
        self.assertEqual(self.sg.expire(self.root,['sample'],3600,now=10**11),['sample'])
        self.assertFalse(any((self.root/'Cache').iterdir()))
