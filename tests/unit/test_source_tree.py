import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from hermes_compute.projects import project_space as space
from hermes_compute.repository import repo_view
from hermes_compute.repository import repo_client
from hermes_compute.common.wire import digest


def policy():
    return dict(roots=['src','windows','@root'],extensions=['py','lua','md'],exclude=['src/no*','src/drafts/*'])


class Tree(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('hermes_compute.repository.source_tree'),'no source index')
        from hermes_compute.repository import source_tree as st
        self.s = st
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.rule=dict(root=str(self.root),repository=str(self.root),include=['src/a.py'],reference=['README.md'],source_tree=policy())
        self.names=['src/a.py','README.md','windows/tool.py']+['src/unit/%04d.lua'%i for i in range(165)]
        for name in self.names+['src/no.py','src/drafts/a.py','src/build/a.py','src/untracked.py','src/data/a.py']:
            p=self.root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('needle\n'+'s'*15000)
        self.entries=self.names+['src/no.py','src/drafts/a.py','src/build/a.py','src/data/a.py']
        self.enterContext(patch('hermes_compute.repository.repo_view.head',return_value='a'*40))
        self.enterContext(patch('hermes_compute.repository.repo_view.git',side_effect=lambda *a:b''.join(('100644 blob '+ 'b'*40+'\t'+n+'\x00').encode()for n in self.entries)))

    def test_entire_project_not_old_snapshot(self):
        index=self.s.Index(self.rule)
        self.assertEqual(set(index.hashes),set(self.names));self.assertGreater(index.size,2<<20)
        self.assertNotIn('README.md',index.editable)
        self.assertIn('windows/tool.py',index.editable)
        self.assertNotIn('src/untracked.py',index.editable)
        self.assertNotIn('src/build/a.py',index.editable)
        (self.root/'src/a.py').write_bytes(b'changed')
        with self.assertRaises(ValueError):index.get('src/a.py')
        self.assertNotEqual(index.snapshot,self.s.Index(self.rule).snapshot)

    def test_browse_and_complete_search(self):
        index=self.s.Index(self.rule)
        b=self.s.Browser(self.root,index.hashes,index.editable)
        for op,params in [('tree',{}),('search',{'query':'needle'})]:
            offset=0;found=[]
            while offset is not None:
                resp=b.lookup(op,dict(params,offset=offset));found.extend(x['path'] for x in resp['items']);offset=resp['next_offset']
            self.assertEqual(set(found),set(self.names));self.assertEqual(len(found),len(self.names))
        with self.assertRaises(ValueError):b.lookup('tree',{'offset':-1})

    def test_skip_restricted_bytes_and_no_scope_escape(self):
        p=self.root/self.names[-1];p.write_bytes(b'abc\0x')
        self.assertNotIn(self.names[-1],self.s.Index(self.rule).hashes)
        for n in ('src/../../a.py','src/.git/config.py','src/.env','src/secret.py','outside/path.py','src/data/a.py','src/ARCHIVE/file.py'):
            self.assertFalse(self.s.allowed(self.rule['source_tree'],n))
        p.unlink();p.symlink_to(self.root/'README.md');self.assertNotIn(self.names[-1],self.s.Index(self.rule).hashes)
        (self.root/'src/a.py').write_bytes(b'abc\x00')
        with self.assertRaises(ValueError):self.s.Index(self.rule)
    def test_isolated_edits_and_recheck(self):
        idx=self.s.Index(self.rule)
        plan={'windows/tool.py':[['needle','verified']]}
        proposed=self.s.replay(idx,plan)
        self.assertTrue(proposed['windows/tool.py'].startswith(b'verified'))
        with self.assertRaises(ValueError):self.s.replay(idx,{'README.md':[['needle','x']]})
        with self.assertRaises(ValueError):self.s.replay(idx,{'secret.py':[['needle','x']]})
        (self.root/'src/a.py').write_bytes(b'changed')
        with self.assertRaises(ValueError):self.s.apply(self.rule,dict(snapshot=idx.snapshot,base_commit=idx.revision),plan)
        self.assertTrue((self.root/'windows/tool.py').read_bytes().startswith(b'needle'))
        idx=self.s.Index(self.rule)
        self.s.apply(self.rule,dict(snapshot=idx.snapshot,base_commit=idx.revision),plan)
        self.assertTrue((self.root/'windows/tool.py').read_bytes().startswith(b'verified'))

    def test_controller_captures_version_not_file_map(self):
        from hermes_compute.projects import project_dispatch as pd
        self.rule.update(identity=[self.root.stat().st_dev,self.root.stat().st_ino],devices={'pc':'b'},model='m')
        with patch.object(pd,'policy',return_value={'sample':self.rule}), patch('hermes_compute.controller.model_task.permitted',return_value=({'id':'pc'},'m')),patch('hermes_compute.controller.dispatch.devices'),patch('hermes_compute.controller.dispatch.load'),patch('hermes_compute.controller.model_task.binding',return_value='b'):
            record=pd.prepare(self.root,'o','sample',focus=[self.names[-1]])
            self.assertEqual(record['source_count'],len(self.names))
            self.assertLess(len(json.dumps(record)),1500)
            with self.assertRaises(ValueError):pd.prepare(self.root,'o','sample',focus=['src/untracked.py'])

    def test_both_modes_transfer_and_verify(self):
        import socket,concurrent.futures,contextlib
        self.assertIsNotNone(importlib.util.find_spec('hermes_compute.repository.source_channel'))
        from hermes_compute.repository import source_channel as sc
        from hermes_compute.projects import project_wire as wire
        from hermes_compute.agents import project_agent
        from hermes_compute.common.wire import packet,send
        idx=self.s.Index(self.rule);self.rule.update(docs=['README.md'])
        store=self.root/'cache';store.mkdir()
        for name in ('Projects','Workspaces','Cache','System','Results'):(store/name).mkdir()
        exe=Path(shutil.which('git')).resolve()
        settings=dict(git=str(exe),git_sha=digest(exe.read_bytes()),reserve=0,projects={'sample':['src/a.py']},source_trees={'sample':dict(policy=policy(),reference=['README.md'])})
        for i,mode in enumerate(('server','local','local')):
            a,b=socket.socketpair();a.settimeout(8);b.settimeout(8)
            stamp=dict(attempt=str(i+1)*32,snapshot=idx.snapshot)
            job=dict(base_commit=idx.revision,task='Read and replace',project='sample',grant=['pc','v','test'],workspace=mode,**stamp)
            def fake(s,base,work,paths,token,task,endpoint,*,repository):
                brief,allowed,reader,writer=repository
                self.assertEqual(len(paths),len(idx.hashes)if mode=='local' else 0)
                self.assertNotIn('README.md',allowed)
                arg={'path':'src/a.py'}
                if mode=='server':
                    for seq,(act,args) in enumerate([('read',arg),('edit',dict(arg,old='needle',new='demo'))]):
                        send(writer,kind='project-query',attempt=token,operation=act,args=args,seq=seq)
                        self.assertTrue(packet(reader)['ok'])
                else:
                    p=work/'src/a.py';p.write_bytes(p.read_bytes().replace(b'needle',b'demo'))
                return dict(answer='ok',model='test',calls=1,events=[['read','src/a.py'],['edit','src/a.py']],operations={'src/a.py':[['needle','demo']]},attempt=token)
            def serve():
                with b.makefile('rwb')as io:
                    req=packet(io);wire.serve(io,io,req,settings,dict(model='test'),lambda:None)
            view=store/('view'+str(i));view.mkdir()
            for name,data in idx.items():
                path=view/name;path.parent.mkdir(exist_ok=True,parents=True);path.write_bytes(data)
            with contextlib.ExitStack()as stack:
                stack.callback(a.close);stack.callback(b.close)
                stack.enter_context(patch('hermes_compute.projects.project_wire.settings_root',return_value=store))
                stack.enter_context(patch('hermes_compute.agents.project_agent.run',side_effect=fake))
                pool=stack.enter_context(concurrent.futures.ThreadPoolExecutor(1));fut=pool.submit(serve)
                with a.makefile('rwb')as io:
                    receipt,names,extra=sc.controller(io,io,lambda:None,view,self.rule,job,idx,{'owner':'test'},stamp)
                    send(io,kind='saved',digest=receipt['digest'],**stamp);self.assertEqual(packet(io)['kind'],'clean')
                fut.result();self.assertEqual(extra['mode'],mode);self.assertEqual(len(names),len(idx.hashes)if i==1 else 0)
                self.assertTrue((view/'src/a.py').read_bytes().startswith(b'demo'))
                self.assertTrue(idx.get('src/a.py').startswith(b'needle'))
    def test_owner_extra_source_only_and_large_edit(self):
        target=self.root/'src/untracked.py'
        target.write_bytes(b'old\n'+b'# note\n'*320000)
        self.rule['extra_sources']=['src/untracked.py','src/no.py']
        idx=self.s.Index(self.rule)
        self.assertIn('src/untracked.py',idx.hashes)
        self.assertNotIn('src/no.py',idx.hashes)
        self.s.apply(self.rule,dict(snapshot=idx.snapshot,base_commit=idx.revision),{'src/untracked.py':[['old','new']]})
        self.assertTrue(target.read_bytes().startswith(b'new'))

    def test_source_mode_selection(self):
        from hermes_compute.repository import source_channel as sc
        self.assertEqual(sc.requested({'task':'Только чтение исходного кода'}),'server')
        self.assertEqual(sc.requested({'task':'Explain this', 'workspace':'local'}),'local')
        self.assertEqual(sc.requested({'task':'Измени модули'}),'auto')

    def test_no_lost_hits_and_all_reads_require_authorization(self):
        from hermes_compute.repository import repo_context
        index=self.s.Index(self.rule)
        self.rule['include']=sorted(index.editable)
        rpc=repo_context.Context(self.root,self.rule,dict(references={'README.md':index.hashes['README.md']}),[])
        rpc.browser=self.s.Browser(self.root,index.hashes,index.editable)
        self.assertGreater(len(rpc.call('read',dict(path=self.names[-1]))),10000)
        with self.assertRaises(ValueError):rpc.call('read',dict(path='src/no.py'))
        with self.assertRaises(ValueError):rpc.call('edit',dict(path='README.md',old='needle',new='demo'))
        with self.assertRaises(ValueError):rpc.call('edit',dict(path=self.names[4],old='needle',new='demo'))
