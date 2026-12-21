"""Versioned source namespace. Keep the index separate from transfer and prompt budgets."""
from contextlib import ExitStack
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re

from hermes_compute.projects import project_space as space
from hermes_compute.repository import repo_scope
from hermes_compute.network.routes import require
from hermes_compute.common.wire import digest

FILE_BYTES = 16 << 20
SUFFIXES = repo_scope.CODE | {'md','rst','sh','ps1','toml','gradle','css','html','sql'}
OMIT = repo_scope.OMIT | {'out','generated','packages','captures','images','sprites','audio','sounds','textures',
                          'screenshots','inventory','dist','vendor','decomp-work','bundles','binary','node_modules'}


def validate(policy):
    require(type(policy) is dict and set(policy) == {'roots','extensions','exclude'}, 'source policy')
    for key in policy:
        items = policy[key]
        require(type(items) is list and len(items) <= 256 and all(type(n) is str and 0 < len(n) <= 256 for n in items)
                and len(set(items)) == len(items), 'source list')
    require(policy['roots'] and policy['extensions'] and set(policy['extensions']) <= SUFFIXES, 'source types')
    for root in policy['roots']:
        if root != '@root':
            space._paths([root+'/probe.py'], source_tree=True)
            require(not root.startswith('-') and not any(p.casefold() in OMIT for p in root.split('/')), 'excluded root')
    for mask in policy['exclude']:
        require(not mask.startswith('/') and '..' not in mask.split('/') and '\\' not in mask, 'bad exclusion')
    return policy


def allowed(policy, name):
    if type(name) is not str or not any(('/' not in name if r == '@root' else name.startswith(r+'/'))
                                         for r in policy['roots']):
        return False
    try:
        space._paths([name], source_tree=True)
    except (ValueError, UnicodeError):
        return False
    folded = name.casefold()
    return (folded.rsplit('.',1)[-1] in policy['extensions']
            and not any(p in OMIT or repo_scope.PRIVATE.search(p) for p in folded.split('/'))
            and not any(fnmatchcase(folded, mask.casefold()) for mask in policy['exclude']))


def read(root, name):
    parts = space._paths([name], source_tree=True)[name]
    with space._directory(root, source=True) as base, ExitStack() as stack:
        parent, leaf = space._parent(base, stack, parts)
        raw, _ = space._read(parent, leaf, FILE_BYTES)
    space._text(raw)
    return raw


def signature(hashes):
    return digest(json.dumps(hashes, sort_keys=True, separators=(',',':')).encode())


def candidates(rule):
    from hermes_compute.repository import repo_view
    policy = validate(rule['source_tree'])
    revision = repo_view.head(rule)
    roots = [] if '@root' in policy['roots'] else policy['roots']
    rows = repo_view.git(Path(rule['root']), 'ls-tree', '-rz', revision, '--', *roots)
    mandatory = set(rule['include']) | set(rule.get('reference', []))
    require(all(allowed(policy, n) for n in mandatory), 'invalid mandatory source path')
    extras=rule.get('extra_sources',[])
    require(type(extras) is list, 'extra sources')
    names = mandatory | {n for n in extras if allowed(policy,n)}
    for row in rows.split(b'\0'):
        if not row:
            continue
        meta, raw = row.split(b'\t', 1)
        if meta.split()[:2] not in ([b'100644', b'blob'], [b'100755', b'blob']):
            continue
        name = raw.decode('utf-8','surrogateescape')
        if allowed(policy, name):
            names.add(name)
    space._paths(sorted(names), source_tree=True)
    return revision, sorted(names), mandatory


class Index:
    def __init__(self, rule):
        from hermes_compute.repository import repo_view
        self.root = Path(rule['root'])
        self.revision, names, required = candidates(rule)
        self.hashes, self.sizes, self.excluded = {}, {}, []
        for name in names:
            try:
                raw = read(self.root, name)
            except (ValueError, FileNotFoundError, NotADirectoryError):
                if name in required:
                    raise
                self.excluded.append(name)
                continue
            self.hashes[name] = digest(raw)
            self.sizes[name] = len(raw)
        self.refs = set(rule.get('reference', []))
        self.editable = self.hashes.keys() - self.refs
        require(self.editable and not self.refs.intersection(rule['include']) and repo_view.head(rule) == self.revision,
                'changed source revision')
        self.size = sum(self.sizes.values())
        self.snapshot = signature(self.hashes)

    def get(self, name):
        require(name in self.hashes, 'not a source input')
        raw = read(self.root, name)
        require(digest(raw) == self.hashes[name], 'source changed')
        return raw

    def items(self):
        for name in self.hashes:
            yield name, self.get(name)

    def keys(self):
        return self.hashes.keys()

    def verify(self, job):
        require(self.revision == job['base_commit'] and self.snapshot == job['snapshot'], 'source version conflict')


class Browser:
    """Return bounded pages and a cursor, never silently hide the remainder."""
    def __init__(self, root, hashes, editable):
        self.root = root
        self.names = sorted(hashes)
        self.editable = set(editable)

    def lookup(self, action, args):
        offset = args.get('offset',0)
        require(type(offset) is int and offset >= 0, 'bad cursor')
        query = args.get('query','')
        require(type(query) is str and len(query) <= 512, 'bad search')
        if action == 'tree':
            require(args.keys() <= {'offset','query'}, 'bad listing')
            found = (dict(path=p,editable=p in self.editable) for p in self.names if p.startswith(query))
        else:
            require(action in ('search','symbols') and query.strip() and args.keys() <= {'offset','query'}, 'bad lookup')
            found = self.search(query.casefold(),action == 'symbols')
        page, size = [], 0
        for i, row in enumerate(found):
            if i < offset:
                continue
            size += len(json.dumps(row,ensure_ascii=False).encode())
            if len(page) == 100 or size > 24576:
                return dict(items=page,next_offset=i)
            page.append(row)
        return dict(items=page,next_offset=None)

    def search(self, query, symbols):
        for name in self.names:
            for i, line in enumerate(read(self.root,name).decode().splitlines(),1):
                pos = line.casefold().find(query)
                if pos < 0 or (symbols and not re.search(r'\b(def|class|function|struct|enum|interface|fn|let|const|local)\b',line)):
                    continue
                yield dict(path=name,line=i,text=line[max(0,pos-80):pos+300])

def replay(index, operations):
    require(type(operations) is dict and operations.keys() <= index.editable
            and len(json.dumps(operations,ensure_ascii=False).encode())<=98304, 'invalid change set')
    result = {}
    for name, changes in operations.items():
        require(type(changes) is list and changes, 'missing replacements')
        text = index.get(name).decode()
        for item in changes:
            require(type(item) is list and len(item)==2 and all(type(x) is str for x in item), 'replacement format')
            old,new = item
            require(old and old != new and text.count(old)==1, 'ambiguous replacement')
            text = text.replace(old,new,1)
            require(len(text.encode()) <= FILE_BYTES, 'source size')
        raw = text.encode()
        space._text(raw)
        if digest(raw)!=index.hashes[name]:
            result[name] = raw
    return result


def apply(rule, job, operations):
    index = Index(rule)
    index.verify(job)
    edits = replay(index,operations)
    require(edits, 'no verified edits')
    paths = space._paths(edits,source_tree=True)
    for name,raw in edits.items():
        if name.endswith('.py'):
            compile(raw,name,'exec')
    with space._directory(index.root,source=True) as root, space._batch(root,root) as batch:
        for name,raw in sorted(edits.items()):
            old = space._existing(root,paths[name],FILE_BYTES)
            require(old and digest(old[0])==index.hashes[name], 'changed before write')
            batch.update(paths[name],old,raw)
        for number,(name,raw) in enumerate(sorted(edits.items())):
            current=space._existing(root,paths[name],FILE_BYTES)
            require(current and current[0]==raw and current[1][:2]==batch.records[number][-1], 'changed during write')
