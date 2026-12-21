"""Local Compute disk accounting. The caller owns locking and process isolation."""

import ctypes
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple


class UnsafeStore(OSError):
    """The path or ownership could not be established safely."""


class OverBudget(OSError):
    """The requested space would exceed a limit or the free-space reserve."""


class _Entry(NamedTuple):
    mode: int
    links: int
    size: int
    volume: int
    inode: int
    birth: int | None
    mount: int
    mtime: int

    def identity(self):
        if not self.inode or self.birth is None:
            raise UnsafeStore("filesystem has no persistent file identity")
        return [self.volume, self.inode, self.birth]


if sys.platform == "linux":
    _statx = getattr(ctypes.CDLL(None, use_errno=True), "statx", None)
    if _statx is not None:
        _statx.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.c_void_p]
elif os.name == "nt":
    from ctypes import wintypes as w

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _attributes = _kernel.GetFileAttributesW
    _attributes.argtypes, _attributes.restype = [w.LPCWSTR], w.DWORD
    _drive_type = _kernel.GetDriveTypeW
    _drive_type.argtypes, _drive_type.restype = [w.LPCWSTR], w.UINT
    _open_directory = _kernel.CreateFileW
    _open_directory.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    _open_directory.restype = w.HANDLE
    _close_handle = _kernel.CloseHandle
    _close_handle.argtypes, _close_handle.restype = [w.HANDLE], w.BOOL


def _entry(path, base=None, *, opened=False):
    if sys.platform == "linux" and _statx is not None:
        # Linux UAPI linux/stat.h: fixed 256-byte layout on all architectures.
        buf = ctypes.create_string_buffer(256)
        required = 0x1345  # type, nlink, mtime, ino, size, mount ID
        target = b"" if opened else os.fsencode(path if base is None else path.name)
        flags = 0x1900 if opened else 0x900  # EMPTY_PATH, NO_AUTOMOUNT, SYMLINK_NOFOLLOW
        if _statx(-100 if base is None else base, target, flags, required | 0x800, buf):
            errno = ctypes.get_errno()
            raise OSError(errno, os.strerror(errno), path)
        (mask,) = struct.unpack_from("=I", buf)
        if mask & required != required:
            raise UnsafeStore(f"filesystem does not expose mount identity: {path}")
        (links,) = struct.unpack_from("=I", buf, 0x10)
        (mode,) = struct.unpack_from("=H", buf, 0x1C)
        inode, size = struct.unpack_from("=QQ", buf, 0x20)
        major, minor, mount = struct.unpack_from("=IIQ", buf, 0x88)

        def timestamp(offset):
            seconds, nanos = struct.unpack_from("=qI", buf, offset)
            return seconds * 1_000_000_000 + nanos

        return _Entry(
            mode,
            links,
            size,
            os.makedev(major, minor),
            inode,
            timestamp(0x50) if mask & 0x800 else None,
            mount,
            timestamp(0x70),
        )
    if os.name == "nt":
        attrs = _attributes(str(path))
        if attrs == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error(), f"cannot inspect {path}")
        if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise UnsafeStore(f"reparse point: {path}")
        s = path.lstat()
        if s.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise UnsafeStore(f"reparse point: {path}")
        return _Entry(
            s.st_mode,
            s.st_nlink,
            s.st_size,
            s.st_dev,
            s.st_ino,
            s.st_birthtime_ns,
            s.st_dev,
            s.st_mtime_ns,
        )
    raise UnsafeStore("Linux statx or Windows file identity required")


def _inspect(path, mount=None, kind=None, *, base=None):
    entry = _entry(path, base)
    typ = stat.S_IFMT(entry.mode)
    if (
        (mount is not None and entry.mount != mount)
        or typ not in (stat.S_IFDIR, stat.S_IFREG)
        or (kind is not None and typ != kind)
        or (typ == stat.S_IFREG and entry.links != 1)
    ):
        raise UnsafeStore(f"unsafe entry: {path}")
    return entry


def _maybe(path, mount, kind):
    try:
        return _inspect(path, mount, kind)
    except FileNotFoundError:
        return None


@contextmanager
def _pin(path, base, expected):
    if sys.platform == "linux":
        fd = os.open(
            path if base is None else path.name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=base,
        )
        try:
            actual = _entry(path, fd, opened=True)
            if actual[3:7] != expected[3:7]:  # volume, inode, birth, mount
                raise UnsafeStore(f"directory changed during traversal: {path}")
            yield fd, os.listdir(fd)
        finally:
            os.close(fd)
    else:
        # Open the directory itself; deny write/delete sharing while enumerating it.
        handle = _open_directory(str(path), 0x81, 1, None, 3, 0x02200000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error(), f"cannot pin {path}")
        try:
            actual = _inspect(path, expected.mount, stat.S_IFDIR)
            if actual[3:7] != expected[3:7]:
                raise UnsafeStore(f"directory changed during traversal: {path}")
            yield None, os.listdir(path)
        finally:
            _close_handle(handle)


def _walk(path, mount, postorder=False):
    stack = [(None, iter((path,)), None, None)]
    try:
        while stack:
            base, paths, pin, tail = stack[-1]
            path = next(paths, None)
            if path is None:
                stack.pop()
                if pin is not None:
                    pin.__exit__(None, None, None)
                if tail is not None:
                    yield tail
                continue
            entry = _inspect(path, mount, base=base)
            directory = stat.S_ISDIR(entry.mode)
            if directory:
                pin = _pin(path, base, entry)
                fd, names = pin.__enter__()
                stack.append(
                    (fd, map(path.__truediv__, names), pin, (path, entry) if postorder else None)
                )
            if not postorder or not directory:
                yield path, entry
    finally:
        for _, _, pin, _ in reversed(stack):
            if pin is not None:
                pin.__exit__(None, None, None)


def _erase(path, mount):
    for _ in _walk(path, mount):  # Preflight the entire subtree before deleting anything.
        pass
    for child, entry in _walk(path, mount, postorder=True):
        if stat.S_ISDIR(entry.mode):
            child.rmdir()
        else:
            child.unlink()
    if _maybe(path, mount, stat.S_IFDIR) is not None:
        raise UnsafeStore(f"could not verify removal: {path}")


def _hex(value, size):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{%d}" % size, value) is None:
        raise ValueError(f"expected {size} lowercase hex characters")


def _uint(*values):
    if any(type(n) is not int or n < 0 for n in values):
        raise ValueError("expected nonnegative integers")


def _encode(value):
    return json.dumps(value, separators=(",", ":")).encode("ascii")


def _write(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _record(path, mount):
    info = _inspect(path, mount, stat.S_IFREG)
    if info.size > 4096:
        raise UnsafeStore(f"oversized record: {path}")
    try:
        with path.open("rb") as stream:
            return json.loads(stream.read(4097))
    except (ValueError, RecursionError) as exc:
        raise UnsafeStore(f"invalid record: {path}") from exc


class Store:
    def __init__(self, root: Path, owner: str, limit: int, reserve: int, ttl: int, cache_bytes: int = 0):
        _hex(owner, 32)
        _uint(limit, reserve, ttl, cache_bytes)
        self._public = root.absolute()
        if (
            not self._public.is_absolute()
            or ".." in self._public.parts
            or self._public == self._public.parent
        ):
            raise ValueError("expected a dedicated child directory")
        if os.name == "nt" and not re.fullmatch(r"[a-zA-Z]:", self._public.drive):
            raise ValueError("expected a local drive path")
        self._root = Path("\\\\?\\" + str(self._public)) if os.name == "nt" else self._public
        self._owner, self._limit, self._reserve = owner, limit, reserve
        self._ttl_ns, self._cache_bytes = ttl * 1_000_000_000, cache_bytes
        self._jobs, self._state, self._cache, self._marker = (
            self._root / name for name in ("jobs", ".state", "cache", ".owner")
        )

    def _parent_mount(self):
        if os.name == "nt" and _drive_type(self._public.anchor) not in (2, 3, 6):
            raise UnsafeStore("expected a local disk")
        mount = None
        for path in reversed(self._root.parents):
            mount = _inspect(path, kind=stat.S_IFDIR).mount
        return mount

    def _layout(self, mount, root):
        return [
            1,
            self._owner,
            root.identity(),
            *(
                _inspect(p, mount, stat.S_IFDIR).identity()
                for p in (self._jobs, self._state, self._cache)
            ),
        ]

    def init(self) -> None:
        mount = self._parent_mount()
        self._root.mkdir(mode=0o700)
        root = _inspect(self._root, mount, stat.S_IFDIR)
        for path in (self._jobs, self._state, self._cache):
            path.mkdir(mode=0o700)
        _write(self._marker, _encode(self._layout(mount, root)))

    def _checked(self):
        mount = self._parent_mount()
        root = _inspect(self._root, mount, stat.S_IFDIR)
        if _record(self._marker, mount) != self._layout(mount, root):
            raise UnsafeStore("owner or store identity mismatch")
        required = {"jobs", ".state", "cache", ".owner"}
        files = {"worker.pyz", "policy.json", "worker.lock"}
        names = {p.name for p in self._root.iterdir()}
        if names - required - files - {"runtime"}:
            raise UnsafeStore("unexpected contents at store root")
        for name in names & files:
            _inspect(self._root / name, mount, stat.S_IFREG)
        if "runtime" in names:
            _inspect(self._root / "runtime", mount, stat.S_IFDIR)
        return mount

    def check(self) -> None:
        self._checked()

    def _used(self, mount):
        return sum(e.size for _, e in _walk(self._root, mount) if stat.S_ISREG(e.mode))

    def used(self) -> int:
        return self._used(self._checked())

    def _budget(self, extra, mount):
        if (
            self._used(mount) + extra > self._limit
            or shutil.disk_usage(self._root).free - extra < self._reserve
        ):
            raise OverBudget("store quota or free-space reserve exceeded")

    def budget(self, extra: int = 0) -> None:
        _uint(extra)
        self._budget(extra, self._checked())

    def _paths(self, attempt):
        _hex(attempt, 32)
        return self._jobs / attempt, self._state / (attempt + ".stage"), self._state / attempt

    def _owned(self, attempt, mount):
        job, stage, receipt = self._paths(attempt)
        present = [(p, e) for p in (job, stage) if (e := _maybe(p, mount, stat.S_IFDIR)) is not None]
        if _maybe(receipt, mount, stat.S_IFREG) is None:
            if present:
                raise UnsafeStore(f"no ownership record: {attempt}")
            return None, None
        data = _record(receipt, mount)
        if (
            not isinstance(data, list)
            or len(data) != 2
            or data[0] != attempt
            or not isinstance(data[1], list)
            or len(data[1]) != 3
            or any(type(n) is not int for n in data[1])
            or len(present) > 1
        ):
            raise UnsafeStore(f"invalid ownership record: {attempt}")
        if not present:
            return None, receipt
        path, entry = present[0]
        if entry.identity() != data[1] or (path == stage and next(stage.iterdir(), None) is not None):
            raise UnsafeStore(f"attempt identity or staging mismatch: {attempt}")
        return path, receipt

    def begin(self, attempt: str, need: int) -> Path:
        job, stage, receipt = self._paths(attempt)
        _uint(need)
        mount = self._checked()
        current, record = self._owned(attempt, mount)
        if current == job or (current is None and record is not None):
            raise FileExistsError(attempt)
        self._budget(need, mount)
        if current is None:
            stage.mkdir(mode=0o700)
            try:
                data = _encode([attempt, _inspect(stage, mount, stat.S_IFDIR).identity()])
                self._budget(need + len(data), mount)
            except OSError:
                stage.rmdir()
                raise
            _write(receipt, data)
        stage.rename(job)
        if self._owned(attempt, mount) != (job, receipt):
            raise UnsafeStore(f"could not verify publication: {attempt}")
        return self._public / "jobs" / attempt

    def attempts(self) -> list[str]:
        mount = self._checked()
        ids = {p.name for p in self._jobs.iterdir()}
        ids.update(p.name.removesuffix(".stage") for p in self._state.iterdir())
        for attempt in ids:
            if re.fullmatch(r"[0-9a-f]{32}", attempt) is None:
                raise UnsafeStore(f"unrecognized attempt entry: {attempt}")
            self._owned(attempt, mount)
        return sorted(ids)

    def cleanup(self, attempt: str) -> None:
        _hex(attempt, 32)
        mount = self._checked()
        current, receipt = self._owned(attempt, mount)
        if current is not None:
            _erase(current, mount)
        if receipt is not None:
            if self._owned(attempt, mount) != (None, receipt):
                raise UnsafeStore(f"could not verify absence: {attempt}")
            receipt.unlink()
            if self._owned(attempt, mount) != (None, None):
                raise UnsafeStore(f"could not verify cleanup: {attempt}")

    def trim(self, attempt: str) -> None:
        job, _, _ = self._paths(attempt)
        mount = self._checked()
        current, _ = self._owned(attempt, mount)
        work = job / "work"
        if current == job and _maybe(work, mount, stat.S_IFDIR) is not None:
            if os.name == "nt" and "work" not in {p.name for p in job.iterdir()}:
                raise UnsafeStore("nonliteral Windows alias for work")
            _erase(work, mount)

    def _cache_mount(self):
        if not self._cache_bytes:
            raise PermissionError("cache is disabled")
        return self._checked()

    def _cache_data(self, path, mount, now, *, contents=False):
        entry = _inspect(path, mount, stat.S_IFREG)
        if entry.size > self._cache_bytes or not 0 <= now - entry.mtime < self._ttl_ns:
            return None
        with path.open("rb") as stream:
            if contents:
                data = stream.read(entry.size + 1)
                return data if hashlib.sha256(data).hexdigest() == path.name else None
            return True if hashlib.file_digest(stream, "sha256").hexdigest() == path.name else None

    def get(self, digest: str) -> bytes:
        _hex(digest, 64)
        mount = self._cache_mount()
        for path in self._cache.iterdir():
            if path.name == digest:
                data = self._cache_data(path, mount, time.time_ns(), contents=True)
                if data is not None:
                    return data
                break
        raise KeyError(digest)

    def have(self, digests: list[str]) -> list[str]:
        for digest in digests:
            _hex(digest, 64)
        mount = self._cache_mount()
        now = time.time_ns()
        paths = {p.name: p for p in self._cache.iterdir()}
        return [
            digest
            for digest in digests
            if digest in paths and self._cache_data(paths[digest], mount, now) is not None
        ]

    def put(self, digest: str, data: bytes) -> bool:
        _hex(digest, 64)
        mount = self._cache_mount()
        if not isinstance(data, bytes) or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("bytes do not match cache digest")
        entries = {p.name: (p, _inspect(p, mount, stat.S_IFREG)) for p in self._cache.iterdir()}
        pending = self._cache / ".pending"
        if any(name != pending.name and not re.fullmatch(r"[0-9a-f]{64}", name) for name in entries):
            raise UnsafeStore("unrecognized cache entry")
        if entries.pop(pending.name, None) is not None:
            pending.unlink()  # Private scratch, never a published entry.
        now = time.time_ns()
        for name, (path, entry) in list(entries.items()):
            if now - entry.mtime >= self._ttl_ns:
                with path.open("rb") as stream:
                    verified = hashlib.file_digest(stream, "sha256").hexdigest() == name
                if verified:
                    path.unlink()
                    del entries[name]
        if not self._ttl_ns:
            return False
        extra = 0 if digest in entries else len(data)
        if sum(e.size for _, e in entries.values()) + extra > self._cache_bytes:
            return False
        try:
            self._budget(extra, mount)
        except OverBudget:
            return False
        if digest in entries:
            return self._cache_data(entries[digest][0], mount, now) is not None
        _write(pending, data)
        pending.rename(self._cache / digest)
        return True
