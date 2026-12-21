"""Ephemeral sparse worktree, built from owner-approved live bytes rather than the index."""
import os
import re
import shutil
import subprocess as sp
from contextlib import contextmanager
from pathlib import Path

from hermes_compute.projects import project_space as space
from hermes_compute.network.routes import ID, require


def git(base, *args, data=b''):
    env = dict(PATH='/usr/bin:/bin', LANG='C', HOME='/nonexistent', GIT_CONFIG_NOSYSTEM='1',
               GIT_CONFIG_GLOBAL='/dev/null', GIT_LITERAL_PATHSPECS='1', GIT_NO_LAZY_FETCH='1',
               GIT_ALLOW_PROTOCOL='', GIT_TERMINAL_PROMPT='0', GIT_NO_REPLACE_OBJECTS='1')
    p = sp.run(['/usr/bin/git', '--no-optional-locks', '--no-pager', '-c', 'core.hooksPath=/dev/null',
                '-c', 'core.fsmonitor=false', '-c', 'gc.auto=0', '-c', 'maintenance.auto=false',
                '-c', 'submodule.recurse=false', '-C', str(base), *args], env=env, input=data,
               capture_output=True, timeout=12)
    require(not p.returncode and len(p.stdout) <= 16 << 20, 'git operation refused')
    return p.stdout


def head(rule):
    base, repo = Path(rule['root']), Path(rule['repository'])
    require(repo.is_absolute() and repo.resolve(strict=True) == repo and base.is_relative_to(repo)
            and base.resolve(strict=True) == base and (repo / '.git').resolve(strict=True) == repo / '.git'
            and Path(os.fsdecode(git(base, 'rev-parse', '--show-toplevel').strip())) == repo, 'wrong repository')
    commit = git(repo, 'rev-parse', '--verify', 'HEAD^{commit}').strip().decode()
    require(re.fullmatch('[a-f0-9]{40}|[a-f0-9]{64}', commit), 'invalid head')
    return commit


def history(rule, commit, path):
    require((path in rule['include'] or path in rule.get('reference', ())) and head(rule) == commit, 'outside scope')
    repo = Path(rule['repository'])
    relative = (Path(rule['root']) / path).relative_to(repo)
    # Do not export arbitrary messages, authors or historical blobs.
    raw = git(repo, 'log', '--no-show-signature', '-n', '8', '--format=%H %cs', commit, '--', str(relative))
    return [dict(commit=rev, date=date) for rev, date in (line.split() for line in raw.decode().splitlines())]


def _check_location(target, identity, branch, revision):
    info = target.lstat()
    require((info.st_dev, info.st_ino) == identity and target.resolve(strict=True) == target
            and git(target, 'symbolic-ref', 'HEAD').strip().decode() == 'refs/heads/' + branch
            and git(target, 'rev-parse', 'HEAD').strip().decode() == revision, 'worktree ownership changed')


@contextmanager
def attempt(root, rule, token, files, revision):
    require(ID.fullmatch(token) and files.keys() == set(rule['include']) and head(rule) == revision,
            'different snapshot')
    repo = Path(rule['repository'])
    relative = Path(rule['root']).relative_to(repo)
    whole = 'source_tree' in rule
    hashes = files.hashes if whole else space.manifest(files)
    store = root / 'git-workspaces'
    store.mkdir(mode=0o700, exist_ok=True)
    require(store.resolve(strict=True) == store and store.stat().st_uid == os.getuid()
            and not store.stat().st_mode & 0o077 and not store.is_relative_to(repo)
            and shutil.disk_usage(store).free >= rule.get('server_reserve', 1 << 30) + (64 << 20) + (files.size if whole else 0), 'unsafe worktree root')
    branch = 'compute/' + token
    target = store / token
    require(not os.path.lexists(target) and not git(repo, 'branch', '--list', branch), 'attempt exists')
    git(repo, 'worktree', 'add', '--no-checkout', '-b', branch, str(target), revision)
    info = target.lstat()
    identity = info.st_dev, info.st_ino
    try:
        _check_location(target, identity, branch, revision)
        git(target, 'read-tree', revision)
        indexed = git(target, 'ls-files', '-z').split(b'\0')
        selected = {os.fsencode(relative / path) for path in files.keys()}
        hidden = b''.join(p + b'\0' for p in indexed if p and p not in selected)
        if hidden:
            git(target, 'update-index', '--skip-worktree', '-z', '--stdin', data=hidden)
        view = target / relative
        for name, content in files.items():
            dst = view / name
            dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            require(dst.parent.resolve(strict=True) == dst.parent, 'unsafe view')
            with dst.open('xb') as f:
                f.write(content)
        if whole:
            from hermes_compute.repository.source_tree import read
            from hermes_compute.common.wire import digest
            require(all(digest(read(view,n))==value for n,value in hashes.items()), 'changed source worktree')
        else:
            require(space.manifest(space.capture(view, sorted(files))) == hashes, 'changed worktree')
        require(head(rule) == revision, 'changed worktree revision')
        yield view
    finally:
        _check_location(target, identity, branch, revision)
        git(repo, 'worktree', 'remove', '--force', str(target))
        git(repo, 'update-ref', '-d', 'refs/heads/' + branch, revision)
        require(not os.path.lexists(target) and not git(repo, 'branch', '--list', branch), 'cleanup not confirmed')
