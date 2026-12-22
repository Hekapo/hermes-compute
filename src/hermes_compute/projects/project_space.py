"""Owner-approved text snapshots and private local Compute workspaces.

Paths and deltas are keyed by literal, slash-separated relative filenames.
The worker base must be writable only by the owner/worker, not by jobs; on
Windows this includes its ACL and mutable ancestry. This is not a job sandbox.
"""

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import unicodedata
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from functools import cache
from pathlib import Path

MAX_FILES = 128
MAX_BYTES = 2 * 1024 * 1024
QUOTA_BYTES = 64 * 1024 * 1024
QUOTA_ENTRIES = 16384

_EXTENSIONS = set('''md markdown rst txt py pyi lua js jsx mjs cjs ts tsx json
    toml yaml yml ini cfg conf css scss html htm xml csv tsv sql sh bash ps1 bat cmd
    c h cc cpp hpp rs go java kt kts cs rb php swift dart gradle'''.split())
_BLOCKED = set('''proc sys dev etc boot run system volume system-volume-information
    windows system32 syswow64 programdata appdata node_modules __pycache__ venv
    dist build target vendor secrets credentials private keychains backups'''.split())
_SYSTEM_ROOTS = set('bin sbin usr lib lib64 etc proc sys dev boot run windows'.split())
_SYSTEM_ROOTS.update({'program files', 'program files (x86)', 'programdata', 'system volume information'})
_RESERVED = re.compile(r'(?:con|prn|aux|nul|conin\$|conout\$|clock\$|(?:com|lpt)[0-9¹²³])')
_SENSITIVE_NAME = re.compile(
    r'(?:^|[ ._-])(?:env|secrets?|credentials?|passwords?|passwd|tokens?|api[._-]?keys?|'
    r'private[._-]?keys?|id_(?:rsa|dsa|ecdsa|ed25519)|keystore|keychain|shadow|'
    r'authorized_keys|known_hosts|netrc|local[._-]?(?:settings|properties))(?:[ ._-]|$)'
    r'|\.(?:pem|pfx|p12|p8|key|kdbx|jks|sqlite3?|db)(?:[.-]|$)'
)
_SECRET = re.compile(
    r'-----BEGIN (?:[A-Z0-9]+ ){0,5}PRIVATE KEY(?: BLOCK)?-----'
    r'|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bAIza[\w-]{35}\b'
    r'|\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[\w-]{12,}'
    r'|sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,})\b'
    r'|(?i:\bauthorization[\s\'\"]*:\s*[\'\"]?(?:basic|bearer)[ \t]+[A-Za-z0-9._+/=-]{8,})'
    r'|\beyJ[\w-]{6,256}\.eyJ[\w-]{6,8192}\.[\w-]{8,}\b'
    r'|\b[a-zA-Z][\w+.-]{0,31}://[^/\s:@]+:[^/\s@]+@'
)
_ASSIGNMENT = re.compile(
    r'''(?ix)\b(?:[a-z][a-z0-9]{0,40}[_-]){0,6}(?:database|client|access|refresh|auth|db)?
        (?:password|passwd|secret(?:[_-]key)?|token|api[_-]?key)
        ['"]?[ \t]*[:=][ \t]*
        (?: "[^"\r\n]+" | '[^'\r\n]+'
          | (?! String [?!]? [ \t]*(?:[,;#)\r\n]|$) )
            (?! [\w]+ (?: \. [\w]+)+ [ \t]*(?:[,;#}\r\n]|$) )
            [\w+./@!%*=:$?-]+ (?=[ \t]*(?:[,;#}\r\n]|$)) )'''
)
_DIGEST = re.compile(r'[0-9a-f]{64}')
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')
_TREE = ('Projects', 'Workspaces', 'Cache', 'Results', 'System')
_REPARSE = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _json(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':')).encode('ascii')


def _alias(name):
    return unicodedata.normalize('NFC', name.casefold().upper())


def _component(name):
    folded = name.casefold()
    if (not name or name.startswith(('.', ' ')) or name.endswith(('.', ' '))
            or any(c in '<>:"\\|?*~' or unicodedata.category(c) in {'Cc', 'Cf', 'Cs'} for c in name)
            or len(name.encode('utf-8')) > 255 or _RESERVED.fullmatch(folded.split('.')[0].rstrip(' '))
            or folded in _BLOCKED or folded in {'system volume information', '$recycle.bin'}
            or _SENSITIVE_NAME.search(folded)):
        raise ValueError(f'forbidden path component: {name!r}')


def _ident(name):
    if type(name) is not str or not _ID.fullmatch(name):
        raise ValueError('invalid project or attempt identifier')
    _component(name)
    return name


def _paths(names, *, source_tree=False):
    if not source_tree and len(names) > MAX_FILES:
        raise ValueError('snapshot file limit exceeded')
    result, seen = {}, {}
    for path in names:
        if type(path) is not str or len(path) > 1024 or path in result:
            raise ValueError('invalid or duplicate path')
        parts = path.split('/')
        stem, _, ext = parts[-1].rpartition('.')
        if len(parts) > 24 or not stem or ext.casefold() not in _EXTENSIONS:
            raise ValueError(f'unsupported text path: {path!r}')
        node = seen
        for i, part in enumerate(parts):
            # A repository-relative folder named windows is not an OS root.
            # Only the source-tree protocol pins both the base and its allowed roots.
            if not (source_tree and i == 0 and part == 'windows' and len(parts) > 1):
                _component(part)
            leaf = i == len(parts) - 1
            name, children = node.setdefault(_alias(part), (part, None if leaf else {}))
            if name != part or leaf != (children is None):
                raise ValueError(f'path collision: {path!r}')
            node = children
        result[path] = tuple(parts)
    return result


def _text(data):
    if type(data) is not bytes:
        raise ValueError('project content must be bytes')
    text = data.decode('utf-8')
    if '\0' in text or _SECRET.search(text) or _ASSIGNMENT.search(text):
        raise ValueError('binary content or possible secret in project file')


def _hashes(hashes):
    if type(hashes) is not dict:
        raise ValueError('expected a hash map')
    paths = _paths(hashes)
    if any(type(h) is not str or not _DIGEST.fullmatch(h) for h in hashes.values()):
        raise ValueError('invalid SHA-256 digest')
    return paths


def manifest(files: dict[str, bytes]) -> dict[str, str]:
    """Validate text payloads and hash exact bytes, without normalization."""
    if type(files) is not dict:
        raise ValueError('expected a file map')
    _paths(files)
    total, hashes = 0, {}
    for path, data in files.items():
        if type(data) is not bytes:
            raise ValueError('project content must be bytes')
        total += len(data)
        if total > MAX_BYTES:
            raise ValueError('snapshot byte limit exceeded')
        _text(data)
        hashes[path] = _sha(data)
    return hashes


def snapshot_id(hashes: dict[str, str]) -> str:
    """SHA-256 of compact, sorted, ASCII-escaped JSON of path-to-hash bindings."""
    _hashes(hashes)
    return _sha(_json(hashes))


def _id_of(st):
    return st.st_dev, st.st_ino


def _stamp(st):
    ctime = st.st_ctime_ns if os.name != 'nt' else None
    return (*_id_of(st), st.st_mode, st.st_nlink, st.st_size, st.st_mtime_ns, ctime)


def _is_link(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, 'st_file_attributes', 0) & _REPARSE)


def _plain(st, directory=False):
    if (_is_link(st) or not st.st_ino
            or (not stat.S_ISDIR(st.st_mode) if directory else
                not stat.S_ISREG(st.st_mode) or st.st_nlink != 1)):
        raise ValueError('path must be a plain directory or single-link regular file')
    return st


@cache
def _win_file_apis():
    import ctypes

    win = ctypes.WinDLL('kernel32', use_last_error=True)
    attrs = win.GetFileAttributesW
    attrs.argtypes, attrs.restype = [ctypes.c_wchar_p], ctypes.c_uint32
    handle_info = win.GetFileInformationByHandle
    handle_info.argtypes, handle_info.restype = [ctypes.c_void_p, ctypes.c_void_p], ctypes.c_int
    file_id = win.GetFileInformationByHandleEx
    file_id.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    file_id.restype = ctypes.c_int
    return attrs, handle_info, file_id


def _same_open_file(fd, pre):
    current = os.fstat(fd)
    if os.name != 'nt':
        return _stamp(current) == _stamp(pre)
    # Windows path stat and CRT fstat do not necessarily use the same file ID API.
    import ctypes
    import msvcrt

    _, get_info, get_id = _win_file_apis()
    handle = msvcrt.get_osfhandle(fd)
    info = (ctypes.c_uint32 * 13)()  # BY_HANDLE_FILE_INFORMATION, thirteen DWORDs.
    if (not get_info(handle, info) or info[0] & _REPARSE or info[10] != 1
            or not stat.S_ISREG(current.st_mode) or current.st_size != pre.st_size
            or current.st_mtime_ns != pre.st_mtime_ns):
        return False
    legacy = (info[7], (info[11] << 32) | info[12])
    identity = (ctypes.c_uint64 * 3)()  # FILE_ID_INFO: volume serial + 128-bit file ID.
    if get_id(handle, 18, identity, ctypes.sizeof(identity)):  # FileIdInfo
        full = (identity[0], (identity[2] << 64) | identity[1])
        return _id_of(pre) in (full, legacy)
    return _id_of(pre) == legacy


class _Dir:
    """Pinned POSIX directory or checked Windows path in a private namespace."""

    def __init__(self, path, parent, fd, seen):
        self.path, self.parent, self.fd, self.seen = path, parent, fd, seen

    def arg(self, name):
        return self.path / name if self.fd is None else name

    def stat(self, name):
        path = self.arg(name)
        if self.fd is None:
            # GetFileAttributesW sees non-name-surrogate reparse tags too.
            if os.name == 'nt':
                get_attrs, _, _ = _win_file_apis()
                absolute = str(path)
                if not absolute.startswith('\\\\?\\'):
                    absolute = ('\\\\?\\UNC\\' + absolute[2:] if absolute.startswith('\\\\')
                                else '\\\\?\\' + absolute)
                attrs = get_attrs(absolute)
                if attrs != 0xffffffff and attrs & _REPARSE:
                    raise ValueError('reparse point is not allowed')
            return os.lstat(path)
        return os.stat(path, dir_fd=self.fd, follow_symlinks=False)

    def check(self):
        if self.parent is None:
            st = os.lstat(self.path)
        else:
            self.parent.check()
            st = self.parent.stat(self.path.name)
        if _id_of(_plain(st, directory=True)) != self.seen:
            raise ValueError('directory replaced')

    def open(self, name, flags, mode=0o600):
        if self.fd is None:
            self.check()
            return os.open(self.arg(name), flags | os.O_BINARY, mode)
        return os.open(name, flags | os.O_NOFOLLOW, mode, dir_fd=self.fd)

    def mkdir(self, name):
        self.check()
        os.mkdir(self.arg(name), 0o700, dir_fd=self.fd)

    def unlink(self, name):
        os.unlink(self.arg(name), dir_fd=self.fd)

    def rmdir(self, name):
        os.rmdir(self.arg(name), dir_fd=self.fd)

    def child(self, stack, name, *, create=False, same_device=True):
        if create:
            try:
                self.mkdir(name)
            except FileExistsError:
                pass
        st = _plain(self.stat(name), directory=True)
        seen = _id_of(st)
        if same_device and seen[0] != self.seen[0]:
            raise ValueError('unexpected filesystem boundary')
        fd = None
        if self.fd is not None:
            fd = self.open(name, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, fd)
            if _id_of(os.fstat(fd)) != seen:
                raise ValueError('directory changed while opening')
        child = _Dir(self.path / name, self, fd, seen)
        child.check()
        return child


@contextmanager
def _directory(path, *, create=False, source=False):
    path = Path(path).absolute()
    if '..' in path.parts or path == Path(path.anchor):
        raise ValueError('invalid root directory')
    sensitive_roots = {'.ssh', '.gnupg', '.git', '.aws', '.azure', '.kube', 'secrets', 'credentials'}
    if source and (path.parts[1].casefold() in _SYSTEM_ROOTS or
                   any(p.casefold() in sensitive_roots for p in path.parts[1:])):
        raise ValueError('forbidden source root')
    anchor = Path(path.anchor)
    with ExitStack() as stack:
        seen = _id_of(_plain(os.lstat(anchor), directory=True))
        fd = None
        if os.name == 'posix':
            fd = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            if _id_of(os.fstat(fd)) != seen:
                raise ValueError('anchor changed while opening')
        elif os.name != 'nt':
            raise NotImplementedError('unsupported filesystem platform')
        directory = _Dir(anchor, None, fd, seen)
        for i, name in enumerate(path.parts[1:], 2):
            directory = directory.child(stack, name, create=create and i == len(path.parts), same_device=False)
        yield directory


def _parent(root, stack, parts, *, create=False):
    directory = root
    for part in parts[:-1]:
        directory = directory.child(stack, part, create=create)
    return directory, parts[-1]


def _read(parent, name, budget, *, anchored=False):
    if not anchored:
        parent.check()
    pre = _plain(parent.stat(name))
    if pre.st_dev != parent.seen[0] or not 0 <= pre.st_size <= budget:
        raise ValueError('file crosses filesystem or exceeds byte limit')
    sig = _stamp(pre)
    fd = parent.open(name, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0))
    try:
        if not _same_open_file(fd, pre):
            raise ValueError('file changed before read')
        data = bytearray()
        while len(data) <= pre.st_size:
            chunk = os.read(fd, min(65536, pre.st_size + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if (len(data) != pre.st_size or not _same_open_file(fd, pre)
                or _stamp(_plain(parent.stat(name))) != sig):
            raise ValueError('file changed during read')
        if not anchored:
            parent.check()
        return bytes(data), sig
    finally:
        os.close(fd)


def _read_paths(root, paths, *, skip_missing=False):
    files, observations, absent, remaining = {}, {}, [], MAX_BYTES
    for path, parts in sorted(paths.items()):
        try:
            with ExitStack() as stack:
                parent, name = _parent(root, stack, parts)
                data, sig = _read(parent, name, remaining)
                observations[path] = parent.seen, sig
        except FileNotFoundError:
            if not skip_missing:
                raise
            absent.append(path)
            continue
        _text(data)
        remaining -= len(data)
        files[path] = data
    for path, (identity, sig) in observations.items():
        with ExitStack() as stack:
            parent, name = _parent(root, stack, paths[path])
            parent.check()
            if parent.seen != identity or _stamp(_plain(parent.stat(name))) != sig:
                raise ValueError('file changed after read')
    for path in absent:
        with ExitStack() as stack:
            try:
                parent, name = _parent(root, stack, paths[path])
                parent.stat(name)
            except FileNotFoundError:
                continue
            raise ValueError('file appeared during read')
    root.check()
    return files


def capture(root: Path, include: list[str]) -> dict[str, bytes]:
    """Read only explicit safe paths; a rejected member aborts the whole capture."""
    if type(include) is not list:
        raise ValueError('expected an explicit list of paths')
    paths = _paths(include)
    with _directory(root, source=True) as directory:
        return _read_paths(directory, paths)


def _maybe_read(parent, name, budget=MAX_BYTES):
    try:
        return _read(parent, name, budget)
    except FileNotFoundError:
        return None


def _new_file(parent, name, data, mode=0o600):
    with os.fdopen(parent.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY), 'wb') as stream:
        if parent.fd is not None:
            os.fchmod(stream.fileno(), mode)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return _id_of(_plain(parent.stat(name)))


def _move(src, old, dst, new):
    """Atomic move without overwriting the destination, including rollback."""
    if src.fd is None:
        src.check()
        dst.check()
        os.rename(src.arg(old), dst.arg(new))  # On Windows rename never replaces.
        return
    if sys.platform != 'linux':
        raise NotImplementedError('replace-free project moves require Linux or Windows')
    import ctypes
    import errno

    rename = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    if rename is None:
        raise NotImplementedError('renameat2 is required for safe project moves')
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(src.fd, os.fsencode(old), dst.fd, os.fsencode(new), 1):  # RENAME_NOREPLACE
        err = ctypes.get_errno()
        if err in {errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP}:
            raise NotImplementedError('filesystem lacks replace-free rename')
        raise OSError(err, os.strerror(err), new)


def _rmtree_owned(parent, name, identity, *, anchored=False):
    if not anchored or parent.fd is None:
        parent.check()
    try:
        current = parent.stat(name)
    except FileNotFoundError:
        return
    if _id_of(_plain(current, directory=True)) != identity:
        raise ValueError('refusing to remove a replaced directory')
    # Attempt names are predictable. Move out of that namespace and verify what
    # was moved before recursively deleting it. Staging names are already private.
    if not anchored:
        parked = '.project-clean-' + uuid.uuid4().hex
        _move(parent, name, parent, parked)
        try:
            if _id_of(_plain(parent.stat(parked), directory=True)) != identity:
                raise ValueError('refusing to remove a replaced directory')
        except (OSError, ValueError):
            _move(parent, parked, parent, name)
            raise
        name = parked
    if parent.fd is None:
        shutil.rmtree(parent.arg(name))
    else:
        if not shutil.rmtree.avoids_symlink_attacks:
            raise NotImplementedError('safe attempt cleanup unavailable')
        shutil.rmtree(name, dir_fd=parent.fd)


class _Batch:
    """Stage writes and retain each original inode until commit or rollback."""

    def __init__(self, tree, stage, fds):
        self.tree, self.stage, self.fds = tree, stage, fds
        self.records = []
        self.keep = False

    def update(self, parts, old, new):
        with ExitStack() as stack:
            parent, name = _parent(self.tree, stack, parts, create=new is not None and old is None)
            if _maybe_read(parent, name, len(old[0]) if old else MAX_BYTES) != old:
                raise ValueError('project file changed before update')
            token = str(len(self.records))
            pending, backup = 'new-' + token, 'old-' + token
            identity = None
            if new is not None:
                mode = 0o600 if old is None else stat.S_IMODE(old[1][2]) & 0o777
                identity = _new_file(self.stage, pending, new, mode)
            pinned = parent
            if parent.fd is not None:
                fd = os.dup(parent.fd)
                self.fds.callback(os.close, fd)
                pinned = _Dir(parent.path, None, fd, parent.seen)
            record = [pinned, name, backup, False, False, new, identity]
            self.records.append(record)
            parent.check()
            self.stage.check()
            if old is not None:
                _move(parent, name, self.stage, backup)
                record[3] = True
                parked, stamp = _read(self.stage, backup, len(old[0]), anchored=True)
                # Rename itself can change ctime. Compare exact bytes and remaining metadata.
                if parked != old[0] or stamp[:-1] != old[1][:-1]:
                    raise ValueError('project file changed during update')
            if new is not None:
                _move(self.stage, pending, parent, name)
                record[4] = True
            parent.check()
            return identity

    def rollback(self):
        conflicts = []
        for i, (parent, name, backup, parked, installed, new, identity) in reversed(list(enumerate(self.records))):
            try:
                if installed:
                    taken = 'undo-' + str(i)
                    _move(parent, name, self.stage, taken)
                    try:
                        current, stamp = _read(self.stage, taken, len(new), anchored=True)
                        if current != new or stamp[:2] != identity:
                            raise ValueError('new value was changed by another writer')
                    except (OSError, ValueError):
                        _move(self.stage, taken, parent, name)
                        raise
                if parked:
                    _move(self.stage, backup, parent, name)
            except (OSError, ValueError, NotImplementedError):
                conflicts.append(str(parent.path / name))
        if conflicts:
            self.keep = True
            raise RuntimeError(f'rollback conflict; recovery files kept at {self.stage.path}: {conflicts!r}')


@contextmanager
def _batch(tree, staging):
    name = '.project-txn-' + uuid.uuid4().hex
    staging.mkdir(name)
    with ExitStack() as stack:
        stage = staging.child(stack, name)
        batch = _Batch(tree, stage, stack)
        try:
            yield batch
        except BaseException:
            batch.rollback()
            raise
        finally:
            if not batch.keep:
                _rmtree_owned(staging, name, stage.seen, anchored=True)


@contextmanager
def _worker_lock(system):
    name = 'project-space.lock'
    try:
        fd = system.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL)
    except FileExistsError:
        seen = _plain(system.stat(name))
        fd = system.open(name, os.O_RDWR | getattr(os, 'O_NONBLOCK', 0))
        try:
            if not _same_open_file(fd, seen):
                raise ValueError('worker lock replaced')
        except BaseException:
            os.close(fd)
            raise
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _ledger_name(project):
    return 'project-' + project.lower() + '.json'


def _ledger_bytes(project, folder, records):
    return _json({'project': project, 'root': list(folder.seen), 'files': records})


def _ledger(system, project, folder):
    saved = _maybe_read(system, _ledger_name(project), 1024 * 1024)
    if saved is None:
        return {}, None
    doc = json.loads(saved[0])
    if (type(doc) is not dict or set(doc) != {'project', 'root', 'files'} or doc['project'] != project
            or folder is None or doc['root'] != list(folder.seen) or type(doc['files']) is not dict):
        raise ValueError('project ownership record differs from local project')
    files = doc['files']
    _paths(files)
    if any(type(r) is not list or len(r) != 3 or type(r[0]) is not str or not _DIGEST.fullmatch(r[0])
           or any(type(i) is not int or i < 0 for i in r[1:]) for r in files.values()):
        raise ValueError('invalid project ownership record')
    return files, saved[1]


def _optional_child(root, stack, name):
    try:
        return root.child(stack, name)
    except FileNotFoundError:
        return None


def _existing(folder, parts, budget=MAX_BYTES):
    with ExitStack() as stack:
        try:
            parent, name = _parent(folder, stack, parts)
        except FileNotFoundError:
            return None
        return _maybe_read(parent, name, budget)


def _owned(record, value):
    return (record is not None and value is not None and list(value[1][:2]) == record[1:]
            and _sha(value[0]) == record[0])


def missing(base: Path, project: str, hashes: dict) -> list[str]:
    """Read-only inventory: sorted relative paths not available as owned exact bytes."""
    project, paths = _ident(project), _hashes(hashes)
    with ExitStack() as stack:
        try:
            base_dir = stack.enter_context(_directory(base))
        except FileNotFoundError:
            return sorted(paths)
        projects = _optional_child(base_dir, stack, 'Projects')
        system = _optional_child(base_dir, stack, 'System')
        if projects is None or system is None:
            return sorted(paths)
        folder = _optional_child(projects, stack, project)
        records, _ = _ledger(system, project, folder)
        needed, remaining = [], MAX_BYTES
        for path, parts in sorted(paths.items()):
            record = records.get(path)
            if record and record[0] == hashes[path]:
                value = _existing(folder, parts, remaining)
                if _owned(record, value):
                    _text(value[0])
                    remaining -= len(value[0])
                    continue
            needed.append(path)
        return needed


def _quota(base, stores, extra_bytes, extra_entries, *, quota=None, reserve=0):
    """Bound logical storage on admission; ongoing job writes need an OS quota."""
    limit = QUOTA_BYTES if quota is None else quota
    if type(limit) is not int or type(reserve) is not int or reserve < 0 or limit < 0:
        raise ValueError('invalid disk policy')
    stored_bytes, entries = extra_bytes, extra_entries

    def scan(directory, depth=0):
        nonlocal stored_bytes, entries
        if depth > 64:
            raise ValueError('worker quota scan depth exceeded')
        directory.check()
        arg = directory.path if directory.fd is None else directory.fd
        with os.scandir(arg) as iterator:
            for entry in iterator:
                try:
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                entries += 1
                if stat.S_ISREG(st.st_mode) and not _is_link(st):
                    stored_bytes += st.st_size
                if entries > QUOTA_ENTRIES or stored_bytes > limit:
                    raise ValueError('worker storage quota exceeded')
                if stat.S_ISDIR(st.st_mode) and not _is_link(st):
                    with ExitStack() as stack:
                        try:
                            child = directory.child(stack, entry.name)
                        except FileNotFoundError:
                            continue
                        scan(child, depth + 1)

    if extra_bytes > limit or extra_entries > QUOTA_ENTRIES or shutil.disk_usage(base.path).free < extra_bytes + reserve:
        raise ValueError('worker storage quota exceeded')
    for folder in stores.values():
        scan(folder)
    return stored_bytes


def usage(base):
    with _directory(base) as root:
        return _quota(root, {'base': root}, 0, 0, quota=1 << 60)


def expire(base, projects, ttl, *, now=None):
    """Forget only unchanged owned cache entries, never results, workspaces or foreign files."""
    import time
    if type(ttl) is not int or ttl < 3600:
        raise ValueError('invalid expiry')
    cutoff = (time.time() if now is None else now) - ttl
    expired = []
    with _directory(base) as root, ExitStack() as stack:
        stores = {name: root.child(stack, name) for name in _TREE}
        system = stores['System']
        with _worker_lock(system):
            if any(any(stores[name].path.iterdir()) for name in ('Results', 'Workspaces')):
                return []
            for name in projects:
                name = _ident(name)
                folder = _optional_child(stores['Projects'], stack, name)
                records, stamp = _ledger(system, name, folder)
                ledger = _ledger_name(name)
                if not records or folder is None or system.stat(ledger).st_mtime > cutoff:
                    continue
                paths = _paths(records)
                values = {k: _existing(folder, parts) for k, parts in paths.items()}
                if not all(_owned(records[k], v) for k, v in values.items()):
                    continue
                with _batch(folder, system) as batch:
                    for k, parts in paths.items():
                        batch.update(parts, values[k], None)
                    if _stamp(_plain(system.stat(ledger))) != stamp:
                        raise ValueError('cache changed')
                    _move(system, ledger, batch.stage, 'retired.json')
                expired.append(name)
    return expired


def _prepare(folder, records, hashes, paths, delta):
    payload, old, stale, remaining, old_remaining = {}, {}, {}, MAX_BYTES, MAX_BYTES
    for path, parts in sorted(paths.items()):
        value = _existing(folder, parts, old_remaining)
        record = records.get(path)
        if value is not None:
            if not _owned(record, value):
                raise ValueError(f'local project file is not owned or has changed: {path!r}')
            old_remaining -= len(value[0])
        if value is not None and record[0] == hashes[path]:
            data = value[0]
        elif path in delta:
            data = delta[path]
            old[path] = value
        else:
            raise ValueError(f'missing project delta: {path!r}')
        _text(data)
        remaining -= len(data)
        if remaining < 0:
            raise ValueError('snapshot byte limit exceeded')
        payload[path] = data
    for path in sorted(records.keys() - hashes.keys()):
        try:
            value = _existing(folder, tuple(path.split('/')), old_remaining)
        except (ValueError, NotADirectoryError):
            continue  # Excluded paths replaced by unsafe objects no longer belong to us.
        if _owned(records[path], value):
            stale[path] = value
            old_remaining -= len(value[0])
    return payload, old, stale


@contextmanager
def workspace(base: Path, project: str, hashes: dict, delta: dict[str, bytes], attempt: str,
              *, quota=None, reserve=0) -> Iterator[Path]:
    """Refresh an owned cache and yield a private byte-copy of exactly the manifest.

    Delta is path-to-bytes (a full valid payload is accepted as well). Foreign
    files are not reclaimed; stale files are deleted only with ownership proof.
    """
    project, attempt, paths = _ident(project), _ident(attempt), _hashes(hashes)
    hashes = dict(hashes)
    if any(hashes.get(path) != digest for path, digest in manifest(delta).items()):
        raise ValueError('unexpected or mismatched project delta')
    delta = dict(delta)
    with _directory(base, create=True) as base_dir, ExitStack() as stack:
        stores = {name: base_dir.child(stack, name, create=True) for name in _TREE}
        system, spaces = stores['System'], stores['Workspaces']
        owned_attempt = None
        try:
            with _worker_lock(system):
                folder = _optional_child(stores['Projects'], stack, project)
                records, ledger_stamp = _ledger(system, project, folder)
                if folder is None:
                    folder = stores['Projects'].child(stack, project, create=True)
                payload, old, stale = _prepare(folder, records, hashes, paths, delta)
                prospective = {p: [h, 2**64 - 1, 2**128 - 1] for p, h in hashes.items()}
                ledger_bound = len(_ledger_bytes(project, folder, prospective))
                entries = 4 + len(stale) + sum(len(parts) for parts in paths.values()) + sum(len(paths[p]) for p in old)
                _quota(base_dir, stores, sum(map(len, payload.values())) + sum(len(payload[p]) for p in old)
                       + ledger_bound, entries, quota=quota, reserve=reserve)
                spaces.mkdir(attempt)
                work = spaces.child(stack, attempt)
                owned_attempt = work.seen
                for path, data in payload.items():
                    with ExitStack() as local:
                        parent, name = _parent(work, local, paths[path], create=True)
                        _new_file(parent, name, data)
                # Refresh the verified ownership ledger, not the cached files. Windows cannot
                # timestamp a pathname with follow_symlinks=False. Never follow a substituted link.
                if quota is not None or old or stale or hashes.keys() != records.keys() or ledger_stamp is None:
                    with _batch(folder, system) as batch:
                        updated = {p: list(records[p]) for p in hashes if p not in old}
                        for path, value in stale.items():
                            batch.update(tuple(path.split('/')), value, None)
                        for path, value in old.items():
                            ident = batch.update(paths[path], value, payload[path])
                            updated[path] = [hashes[path], *ident]
                        _new_file(batch.stage, 'ledger.json', _ledger_bytes(project, folder, updated))
                        dst = _ledger_name(project)
                        if ledger_stamp is None:
                            _move(batch.stage, 'ledger.json', system, dst)
                        else:
                            if _stamp(_plain(system.stat(dst))) != ledger_stamp:
                                raise ValueError('project ownership record changed')
                            os.replace(batch.stage.arg('ledger.json'), system.arg(dst),
                                       src_dir_fd=batch.stage.fd, dst_dir_fd=system.fd)
                work.check()
            yield work.path
        finally:
            if owned_attempt is not None:
                _rmtree_owned(spaces, attempt, owned_attempt)


def changes(work: Path, hashes: dict) -> dict[str, bytes]:
    """Return changed bytes for still-present approved files, never additions/deletions."""
    paths = _hashes(hashes)
    hashes = dict(hashes)
    with _directory(work) as root:
        return {path: data for path, data in _read_paths(root, paths, skip_missing=True).items()
                if _sha(data) != hashes[path]}


def apply(root: Path, hashes: dict, edits: dict[str, bytes]) -> None:
    """Apply existing-file edits on Linux, only if each preimage still matches.

    A batch is not invisible to concurrent readers or crash-atomic. If a
    concurrent writer blocks rollback, keep the backup rather than clobbering
    its work and report the recovery directory. The Linux filesystem and libc
    must support renameat2(RENAME_NOREPLACE).
    """
    if sys.platform != 'linux':
        raise NotImplementedError('apply requires Linux')
    paths = _hashes(hashes)
    proposed = manifest(edits)
    hashes, edits = dict(hashes), dict(edits)
    if proposed.keys() - hashes.keys():
        raise ValueError('edits contain unapproved paths')
    if not edits:
        return
    with _directory(root, source=True) as tree:
        todo, remaining = {}, MAX_BYTES
        for path, digest in sorted(proposed.items()):
            value = _existing(tree, paths[path], remaining)
            if value is None or _sha(value[0]) != hashes[path]:
                raise ValueError(f'edit preimage conflict: {path!r}')
            _text(value[0])
            remaining -= len(value[0])
            if digest != hashes[path]:
                todo[path] = value
        if not todo:
            return
        with _batch(tree, tree) as batch:
            for path, value in todo.items():
                batch.update(paths[path], value, edits[path])
            for ix, (path, old) in enumerate(todo.items()):
                prior, prior_stamp = _read(batch.stage, 'old-' + str(ix), MAX_BYTES)
                current = _existing(tree, paths[path])
                if (prior != old[0] or prior_stamp[:-1] != old[1][:-1] or current is None
                        or current[0] != edits[path] or current[1][:2] != batch.records[ix][-1]):
                    raise ValueError(f'edit changed during commit: {path!r}')
            tree.check()
