"""One private Git index per task. Cache a filtered tree, never the owner's .git or history."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import stat
import subprocess as sp
import time
import uuid

from hermes_compute.projects import project_space as space
from hermes_compute.repository import repo_policy
from hermes_compute.repository import source_tree
from hermes_compute.network.routes import ID, SHA, require
from hermes_compute.common.wire import digest

MAGIC = b'hermes-source-pack-v1\n'


def executable(settings):
    p = Path(settings['git'])
    require(p.is_absolute() and p.resolve(strict=True) == p and p.is_file()
            and digest(p.read_bytes()) == settings['git_sha'], 'different Git installation')
    return p


def _cached(folder, project, limit):
    name = 'source-'+space._ident(project)+'.hcg'
    try:
        raw, stamp = space._read(folder, name, limit)
    except FileNotFoundError:
        return name, None, {}, b''
    require(raw.startswith(MAGIC), 'foreign cache')
    check, header, pack = raw[len(MAGIC):].split(b'\n',2)
    require(check == digest(header+b'\n'+pack).encode() and pack.startswith(b'PACK'), 'invalid source cache')
    meta = json.loads(header)
    require(meta['project'] == project and re.fullmatch('[a-f0-9]{40}',meta['tree']) and SHA.fullmatch(meta['scope']), 'wrong cache')
    return name, stamp, meta, pack


def expire(base, projects, ttl, *, now=None):
    cutoff = (time.time() if now is None else now)-ttl
    require(ttl >= 3600, 'bad expiry')
    removed = []
    with space._directory(base) as top, ExitStack() as stack:
        folder = top.child(stack,'Cache')
        if any(any((base/k).iterdir()) for k in ('Results','Workspaces')):
            return []
        with space._worker_lock(top.child(stack,'System')):
            for project in projects:
                name = 'source-'+space._ident(project)+'.hcg'
                try:
                    info = folder.stat(name)
                except FileNotFoundError:
                    continue
                if info.st_mtime >= cutoff:
                    continue
                _,stamp,_,_ = _cached(folder,project,info.st_size)
                require(space._stamp(space._plain(folder.stat(name))) == stamp, 'changed cache')
                folder.unlink(name)
                removed.append(project)
    return removed


class Mirror:
    def __init__(self, base, settings, project, attempt, hashes, scope):
        require(ID.fullmatch(attempt) and SHA.fullmatch(scope) and hashes, 'bad attempt')
        self.base, self.settings, self.project = base, settings, space._ident(project)
        self.attempt, self.hashes, self.scope = attempt, hashes, scope
        self.paths = space._paths(hashes,source_tree=True)
        self.stack = ExitStack()

    def git(self, *args, data=b''):
        self.anchor.check()
        env = {k:os.environ[k] for k in ('SystemRoot','SYSTEMROOT','WINDIR','COMSPEC') if k in os.environ}
        env.update(PATH=str(self.exe.parent), HOME=str(self.work), TEMP=str(self.work), TMP=str(self.work),
                   LANG='C', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM='1',
                   GIT_ALLOW_PROTOCOL='', GIT_LITERAL_PATHSPECS='1', GIT_TERMINAL_PROMPT='0', GIT_NO_LAZY_FETCH='1')
        cmd = [str(self.exe),'--no-pager','-c','core.hooksPath='+os.devnull,'-c','core.autocrlf=false',
               '-c','core.fsmonitor=false','-c','core.protectNTFS=true','-c','gc.auto=0','-c','maintenance.auto=false',
               '-c','pack.threads=1','-c','pack.window=0',*args]
        result = sp.run(cmd, input=data, capture_output=True, env=env, cwd=self.work, timeout=55)
        require(not result.returncode, 'local Git refused '+args[0]+' '+str(result.returncode))
        return result.stdout

    def _remove(self, parent):
        self.anchor.check()
        if os.name == 'nt':
            # Git marks object and pack files read-only. Only remove the flag in this attempt.
            for root, dirs, files in os.walk(self.work/'.git', followlinks=False):
                for name in dirs:
                    space._plain(os.lstat(Path(root)/name), directory=True)
                for name in files:
                    path = Path(root)/name
                    if not space._plain(path.lstat()).st_mode & stat.S_IWRITE:
                        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
        space._rmtree_owned(parent, self.attempt, self.anchor.seen)

    def __enter__(self):
        try:
            self.open()
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *exc):
        self.stack.close()

    def open(self):
        self.exe = executable(self.settings)
        top = self.stack.enter_context(space._directory(self.base))
        cache = self.cache = top.child(self.stack,'Cache')
        parent = top.child(self.stack,'Workspaces')
        self.stack.enter_context(space._worker_lock(top.child(self.stack,'System')))
        self.limit = repo_policy.budget(self.settings,self.base)['quota']
        self.name,self.stamp,meta,pack = _cached(cache,self.project,self.limit)
        parent.mkdir(self.attempt)
        self.anchor = parent.child(self.stack,self.attempt)
        self.work = self.anchor.path
        self.stack.callback(self._remove, parent)
        self.branch = 'compute/'+self.attempt
        self.git('init','--quiet','--template=','--object-format=sha1','--initial-branch='+self.branch,'.')
        self.need = set(self.hashes)
        self.transferred = 0
        self.previous = None
        if meta.get('scope') == self.scope:
            reuse = [n for n,h in self.hashes.items() if meta['hashes'].get(n)==h]
            if reuse:
                self.git('index-pack','--stdin',data=pack)
                self.git('read-tree',meta['tree'])
                self.git('checkout-index','-z','--stdin',data=b''.join(n.encode()+b'\0' for n in reuse))
                self.git('read-tree','--empty')
                self.need.difference_update(reuse)
                self.previous = meta
        self.need = sorted(self.need)
        self.pending = set(self.need)

    def put(self, name, raw):
        require(name in self.pending and len(raw)<=source_tree.FILE_BYTES and digest(raw)==self.hashes[name], 'bad input')
        space._text(raw)
        with ExitStack() as stack:
            folder, leaf = space._parent(self.anchor,stack,self.paths[name],create=True)
            space._new_file(folder,leaf,raw)
        self.transferred += len(raw)
        self.pending.remove(name)

    def finish(self):
        require(not self.pending, 'incomplete checkout')
        for n,h in self.hashes.items():
            require(digest(source_tree.read(self.work,n))==h, 'Git checkout differs')
        self.git('add','--force','--all','--','.')
        tree = self.git('write-tree').strip().decode()
        require(re.fullmatch('[a-f0-9]{40}',tree) and self.git('symbolic-ref','--short','HEAD').strip().decode()==self.branch
                and set(self.git('ls-files','-z').decode().split('\0')[:-1])==self.hashes.keys(), 'wrong Git index')
        if self.previous and self.previous['hashes']==self.hashes and self.previous['tree']==tree:
            require(space._stamp(space._plain(self.cache.stat(self.name)))==self.stamp, 'changed cache')
            # Only refresh our own file after validating the exact original object.
            pre=self.cache.stat(self.name)
            require(space._stamp(space._plain(pre))==self.stamp,'cache changed')
            fd=self.cache.open(self.name,os.O_WRONLY)
            with os.fdopen(fd,'wb') as f:
                require(space._same_open_file(f.fileno(),pre), 'cache changed')
                if os.utime in os.supports_fd:
                    os.utime(f.fileno())
                else:
                    f.seek(0); f.write(MAGIC); f.flush()
        else:
            pack = self.git('pack-objects','--stdout','--revs',data=(tree+'\n').encode())
            header = json.dumps(dict(project=self.project,scope=self.scope,hashes=self.hashes,tree=tree),
                                ensure_ascii=False,separators=(',',':')).encode()
            body = header+b'\n'+pack
            payload = MAGIC+digest(body).encode()+b'\n'+body
            require(len(payload)<=repo_policy.capacity(repo_policy.budget(self.settings,self.base)), 'cache budget')
            tmp = '.staging-'+uuid.uuid4().hex
            ident = space._new_file(self.cache,tmp,payload)
            try:
                if self.stamp is None:
                    space._move(self.cache,tmp,self.cache,self.name)
                else:
                    require(space._stamp(space._plain(self.cache.stat(self.name)))==self.stamp, 'cache changed')
                    os.replace(self.cache.arg(tmp),self.cache.arg(self.name),src_dir_fd=self.cache.fd,dst_dir_fd=self.cache.fd)
            finally:
                if os.path.lexists(self.cache.path/tmp) and space._id_of(self.cache.stat(tmp))==ident:
                    self.cache.unlink(tmp)
            require(_cached(self.cache,self.project,self.limit)[2]['tree']==tree, 'cache publication failed')
        return dict(branch=self.branch,tree=tree,files=len(self.hashes),changed=len(self.need),bytes=self.transferred)
