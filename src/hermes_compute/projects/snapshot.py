"""Explicit Compute inputs and a content-addressed transfer manifest."""

import hashlib
import json
import os
import re
import stat
import unicodedata
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from pathlib import Path

MAX_FILES = 5000
MAX_BYTES = 64 * 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")
_RESERVED = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])")
_BLOCKED = set(
    """build builds dist out output target bin obj generated cache caches
    __pycache__ node_modules venv db database databases secrets credentials private
    personal-data personal_data userdata user-data user_data backups""".split()
)
_SENSITIVE = re.compile(
    r"(?:^|[._ -])(?:secrets?|credentials?|passwords?|tokens?|private[._ -]?keys?"
    r"|signing|keystore|id_(?:rsa|dsa|ecdsa|ed25519)|contacts|address[._ -]?book"
    r"|personal[._ -]?data|local[._ -]?properties)(?:[._ -]|$)"
)
_EXT = re.compile(r"\.(?:jks|keystore|pkcs12|pfx|p12|p8|pem|key|kdbx|db|sqlite3?|mdb|ldb)(?:[.-]|$)")


def _digest(value):
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def _parts(path):
    if type(path) is not str or len(path) > 1024:
        raise ValueError("invalid path")
    parts = path.split("/")
    if len(parts) > 32:
        raise ValueError("path too deep")
    for part in parts:
        folded = part.casefold()
        if (
            not part
            or part.startswith((".", " "))
            or part.endswith((".", " "))
            or any(c in '<>:"\\|?*[]~' or unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in part)
            or len(part.encode()) > 255
            or _RESERVED.fullmatch(folded.split(".")[0].rstrip(" "))
            or folded in _BLOCKED
            or _SENSITIVE.search(folded)
            or _EXT.search(folded)
        ):
            raise ValueError(f"forbidden path: {path!r}")
    return parts


def validate(manifest: dict) -> None:
    if type(manifest) is not dict or not 1 <= len(manifest) <= MAX_FILES:
        raise ValueError("invalid manifest count or type")
    tree = {}
    for path, digest in manifest.items():
        if not _digest(digest):
            raise ValueError("invalid digest")
        parts = _parts(path)
        node = tree
        for i, part in enumerate(parts):
            alias = unicodedata.normalize("NFC", part.casefold().upper())
            leaf = i == len(parts) - 1
            name, children = node.setdefault(alias, (part, None if leaf else {}))
            if name != part or leaf != (children is None):
                raise ValueError(f"path collision: {path!r}")
            node = children


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def key(manifest: dict) -> str:
    validate(manifest)
    return _sha(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode())


def missing(manifest: dict, have: list[str]) -> list[str]:
    validate(manifest)
    if type(have) is not list or not all(map(_digest, have)):
        raise ValueError("invalid cache inventory")
    return sorted(set(manifest.values()).difference(have))


_PRIVATE_KEY = re.compile(rb"-----BEGIN (?:[A-Z0-9]{1,20} ){0,5}PRIVATE KEY(?: BLOCK)?-----")


def _check_content(data):
    if data.startswith(
        (b"SQLite format 3\x00", b"\xfe\xed\xfe\xed", b"\xce\xce\xce\xce")
    ) or _PRIVATE_KEY.search(data):
        raise ValueError("forbidden input content")


def _open(stack, path, flags, parent=None):
    fd = os.open(path, flags | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, fd)
    return fd


@contextmanager
def open_directory(path: Path):
    """Hold an absolute POSIX directory without following any path component."""
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('invalid absolute directory')
    flags = os.O_RDONLY | os.O_DIRECTORY
    with ExitStack() as stack:
        fd = _open(stack, path.anchor, flags)
        for part in path.parts[1:]:
            fd = _open(stack, part, flags, fd)
        yield fd


def _signature(st):
    return (st.st_dev, st.st_ino, st.st_mode, st.st_nlink, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _read(root, parts, budget):
    dirs = [(root, _signature(os.fstat(root)))]
    device = dirs[0][1][0]
    with ExitStack() as stack:
        parent = root
        for part in parts[:-1]:
            parent = _open(stack, part, os.O_RDONLY | os.O_DIRECTORY, parent)
            sig = _signature(os.fstat(parent))
            if sig[0] != device:
                raise ValueError("input crosses a filesystem boundary")
            dirs.append((parent, sig))
        name = parts[-1]
        st = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_dev != device:
            raise ValueError("input is not a single-link regular file on the root filesystem")
        if not 0 <= st.st_size <= budget:
            raise ValueError("snapshot byte limit exceeded")
        sig = _signature(st)
        fd = _open(stack, name, os.O_RDONLY | os.O_NONBLOCK, parent)
        if _signature(os.fstat(fd)) != sig:
            raise ValueError("input replaced before read")
        with open(fd, "rb", closefd=False) as stream:
            data = stream.read(st.st_size + 1)
        if (
            len(data) != st.st_size
            or _signature(os.fstat(fd)) != sig
            or _signature(os.stat(name, dir_fd=parent, follow_symlinks=False)) != sig
            or any(_signature(os.fstat(d)) != seen for d, seen in dirs)
        ):
            raise ValueError("input changed during read")
        return data, (sig, tuple(seen for _, seen in dirs))


def collect(
    root: Path, include: list[str], *, source_identity=None, text_only=True
) -> tuple[dict[str, str], dict[str, bytes]]:
    """Optionally bind collection to a directory identity; that mode defaults to UTF-8 sources."""
    if (
        type(include) is not list
        or not 1 <= len(include) <= MAX_FILES
        or any(type(path) is not str for path in include)
    ):
        raise ValueError("invalid include list")
    paths = dict.fromkeys(include, "0" * 64)
    if len(paths) != len(include):
        raise ValueError("duplicate included path")
    validate(paths)
    paths = [(path, path.split("/")) for path in sorted(paths)]
    root = root.absolute()
    if ".." in root.parts:
        raise ValueError("root must not contain parent traversal")
    if os.name != "posix" or not all(
        hasattr(os, x) for x in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK")
    ):
        raise NotImplementedError("collection requires POSIX no-follow directory descriptors")
    manifest, blobs, signatures = {}, {}, {}
    for first in (True, False):
        remaining = MAX_BYTES
        with open_directory(root) as directory:
            if source_identity is not None:
                current = os.fstat(directory)
                if [current.st_dev, current.st_ino] != source_identity:
                    raise ValueError("project replaced")
            for path, parts in paths:
                data, sig = _read(directory, parts, remaining)
                remaining -= len(data)
                digest = _sha(data)
                if first:
                    _check_content(data)
                    if source_identity is not None and text_only:
                        if b"\0" in data:
                            raise ValueError("binary source")
                        data.decode("utf-8", errors="strict")
                    manifest[path], signatures[path] = digest, sig
                    blobs.setdefault(digest, data)
                elif sig != signatures[path] or digest != manifest[path]:
                    raise ValueError(f"input changed between reads: {path!r}")
    return manifest, blobs


def _assemble_at(parent, name, manifest, payload, *, durable=False):
    with ExitStack() as root_stack:
        os.mkdir(name, 0o700, dir_fd=parent)
        if durable:
            os.fsync(parent)
        root = _open(root_stack, name, os.O_RDONLY | os.O_DIRECTORY, parent)
        dirs = {}
        for path, digest in manifest.items():
            parts = path.split("/")
            with ExitStack() as stack:
                parent = root
                for i, part in enumerate(parts[:-1]):
                    prefix = tuple(parts[: i + 1])
                    if prefix not in dirs:
                        os.mkdir(part, 0o700, dir_fd=parent)
                        if durable:
                            os.fsync(parent)
                    parent = _open(stack, part, os.O_RDONLY | os.O_DIRECTORY, parent)
                    identity = _signature(os.fstat(parent))[:2]
                    if dirs.setdefault(prefix, identity) != identity:
                        raise ValueError("destination directory replaced")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                with open(os.open(parts[-1], flags, 0o600, dir_fd=parent), "wb") as stream:
                    stream.write(payload[digest])
                    if durable:
                        stream.flush()
                        os.fsync(stream.fileno())
                if durable:
                    os.fsync(parent)


def _assemble_posix(folder, manifest, payload):
    with open_directory(folder.parent) as parent:
        _assemble_at(parent, folder.name, manifest, payload)


def _plain_dir(path):
    st = path.lstat()
    if (
        not stat.S_ISDIR(st.st_mode)
        or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("destination ancestry contains a link or reparse point")


def _assemble_windows(folder, manifest, payload):
    # Caller must own the namespace exclusively (inherit a private ACL).
    for path in reversed(folder.parents):
        _plain_dir(path)
    folder.mkdir()  # Inherit the private attempt ACL and mandatory label.
    dirs = set()
    for path, digest in manifest.items():
        parts = path.split("/")
        parent = folder
        for i, part in enumerate(parts[:-1]):
            parent /= part
            prefix = tuple(parts[: i + 1])  # Exact spelling, not WindowsPath equality.
            if prefix not in dirs:
                parent.mkdir()
                dirs.add(prefix)
            _plain_dir(parent)
        with (parent / parts[-1]).open("xb") as stream:
            stream.write(payload[digest])


def materialize(
    folder: Path, manifest: dict, blobs: dict[str, bytes], cached: Callable[[str], bytes], *, parent_fd=None
) -> None:
    """With a trusted POSIX parent descriptor, require a basename and sync the written tree."""
    validate(manifest)
    manifest = dict(manifest)
    counts = Counter(manifest.values())
    if (
        type(blobs) is not dict
        or len(blobs) > len(counts)
        or any(not _digest(d) or d not in counts for d in blobs)
    ):
        raise ValueError("invalid or extra blob")
    if parent_fd is None:
        folder = folder.absolute()
    elif os.name != 'posix' or len(folder.parts) != 1 or folder.is_absolute():
        raise ValueError('an anchored destination must be a POSIX basename')
    if not folder.name or ".." in folder.parts:
        raise ValueError("invalid destination")
    payload, total, blobs = {}, 0, dict(blobs)
    for digest, count in counts.items():
        data = blobs[digest] if digest in blobs else cached(digest)
        if type(data) is not bytes:
            raise ValueError("blob must be bytes")
        total += len(data) * count
        if total > MAX_BYTES or _sha(data) != digest:
            raise ValueError("snapshot byte limit exceeded or digest mismatch")
        _check_content(data)
        payload[digest] = data
    if parent_fd is not None:
        _assemble_at(parent_fd, folder.name, manifest, payload, durable=True)
        return
    assembler = _assemble_windows if os.name == "nt" else _assemble_posix
    assembler(folder, manifest, payload)
