"""Owner-defined source directories. Git defines membership, never a chat or a disk walk."""
from fnmatch import fnmatchcase
from pathlib import Path
import re

from hermes_compute.projects import project_space as space
from hermes_compute.network.routes import require


CODE = frozenset('py pyi lua js jsx ts tsx mjs cjs rs go c h cpp hpp cc cs java kt kts rb swift'.split())
OMIT = frozenset('assets archive archived archives backup backups bin cache caches coverage data exports generated '
                 'logs log media obj out output outputs packages release releases report reports results snapshots '
                 'temp tmp third_party artifacts __pycache__'.split())
PRIVATE = re.compile(r'(?:^|[._-])(?:auth|secret|secrets|keys?|passwd|passwords?|credentials?|tokens?|localsettings)(?:[._-]|$)')


def validate(policy):
    require(type(policy) is dict and set(policy) == {'roots', 'extensions', 'exclude'}, 'directory policy')
    roots, suffixes, exclude = (policy[k] for k in ('roots','extensions','exclude'))
    for items, minimum, limit in ((roots,1,16), (suffixes,1,32), (exclude,0,64)):
        require(type(items) is list and minimum <= len(items) <= limit
                and all(type(s) is str and 0 < len(s) <= 256 for s in items)
                and len(set(items)) == len(items), 'directory policy bounds')
    require(set(suffixes) <= CODE, 'not a code extension')
    for root in roots:
        require(all(p.casefold() not in OMIT and not PRIVATE.search(p.casefold()) for p in root.split('/')),
                'excluded directory')
        space._paths([root+'/probe.py'])
    for mask in exclude:
        require(not mask.startswith('/') and '\\' not in mask and '..' not in mask.split('/')
                and not any(ord(c) < 32 for c in mask), 'invalid exclusion')
    return policy


def matches(policy, name):
    if not any(name.startswith(prefix + '/') for prefix in policy['roots']):
        return False
    folded = name.casefold()
    if folded.rsplit('.',1)[-1] not in policy['extensions'] or any(
            part in OMIT or PRIVATE.search(part) for part in folded.split('/')):
        return False
    if any(fnmatchcase(folded, mask.casefold()) for mask in policy['exclude']):
        return False
    try:
        space._paths([name])
    except (ValueError, UnicodeError):
        return False
    return True


def expand(rule):
    if 'source_tree' in rule:
        require('repository' in rule and 'directories' not in rule, 'ambiguous source policy')
        return rule
    if 'directories' not in rule:
        return rule
    from hermes_compute.repository import repo_view
    policy = validate(rule['directories'])
    base = Path(rule['root'])
    revision = repo_view.head(rule)
    raw = repo_view.git(base, 'ls-tree', '-rz', revision, '--', *policy['roots'])
    names = set(rule['include'])
    refs = set(rule.get('reference', []))
    require(not names.intersection(refs), 'read-only overlap')
    for row in raw.split(b'\0'):
        if not row:
            continue
        meta, path = row.split(b'\t', 1)
        if meta.split()[:2] not in ([b'100644', b'blob'], [b'100755', b'blob']):
            continue
        name = path.decode('utf-8')
        if name not in refs and matches(policy, name):
            names.add(name)
            require(len(names) <= space.MAX_FILES, 'narrow source directory scope')
    require(names and repo_view.head(rule) == revision, 'empty or changed source tree')
    space._paths(sorted(names))
    return dict(rule, include=sorted(names))


def authorize(settings, name, files):
    mandatory = settings['projects'].get(name)
    require(type(mandatory) is list and set(mandatory) <= files.keys(), 'unapproved manifest')
    extra = files.keys() - set(mandatory)
    if name not in settings.get('directories', {}):
        require(not extra, 'unapproved manifest')
        return
    policy = validate(settings['directories'][name])
    require(all(matches(policy, f) for f in extra), 'outside permitted directories')
    space._paths(files)
