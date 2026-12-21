#!/usr/bin/env python3
"""Локальная установка и проверка Hermes Compute worker.pyz по хешу владельца."""

import argparse
import hashlib
import io
import json
import os
import re
import secrets
import signal
import stat
import struct
import subprocess
import sys
import zipfile
from contextlib import contextmanager
from functools import cache
from pathlib import Path

ARCHIVE = "worker.pyz"
LOCK = "worker.lock"
RECEIPT = ".install-receipt.json"
DIRECTORIES = (".", "data", "data/jobs", "data/.state", "data/cache")
FILES = ("policy.json", LOCK, "data/.owner")
ROOT_NAMES = {ARCHIVE, "policy.json", LOCK, "data"}
OPERATIONS = {"pycheck", "py-test", "java", "android-release"}
MAX_ARCHIVE = 64 << 20
MAX_JSON = 32 << 10


class Refused(Exception):
    """Only fixed, non-sensitive descriptions may be included in CLI errors."""


def require(condition, message):
    if not condition:
        raise Refused(message)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Отказ: неверные или отсутствующие аргументы; см. --help.\n")


def sha256_arg(value):
    require(re.fullmatch(r"[0-9a-f]{64}", value), "нужен SHA-256 владельца (64 строчных hex-символа)")
    return value


def windows_private_acl(sddl, sid, only_user):
    match = re.fullmatch(r"D:(?:P|AI|AR)*((?:\([^()]+\))+)", sddl)
    if not match:
        return False  # Absent, null or unfamiliar DACL.
    trusted = {sid}
    if not only_user:
        # Privileged Windows principals or placeholders bound to the verified owner.
        trusted.update(("BA", "SY", "OW", "CO", "S-1-5-32-544", "S-1-5-18", "S-1-3-4", "S-1-3-0"))
    aces = [ace.split(";") for ace in re.findall(r"\(([^()]+)\)", match[1])]
    return all(len(ace) == 6 and ace[0] == "A" and ace[-1] in trusted for ace in aces)


def _new_windows_owner(owner, sid, acl, store_entry):
    # Only for new objects under a directory we just created with a user-only ACL.
    require(owner in (sid, "S-1-5-32-544"), "чужой владелец нового объекта")
    require(windows_private_acl(acl, sid, not store_entry), "неверные права нового объекта")
    return owner != sid


@cache
def windows_security():
    """Use native security descriptors; Windows chmod cannot protect a credential."""
    if sys.platform != "win32":
        raise Refused("требуется Windows")
    import ctypes as c
    from ctypes import wintypes as w

    kernel = c.WinDLL("kernel32.dll", winmode=0x800, use_last_error=True)
    advapi = c.WinDLL("advapi32.dll", winmode=0x800, use_last_error=True)
    ptr, dword, boolean = c.c_void_p, w.DWORD, w.BOOL

    def api(lib, name, result, *arguments):
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, arguments
        return fn

    class Attributes(c.Structure):
        _fields_ = [("length", dword), ("descriptor", ptr), ("inherit", boolean)]

    def checked(ok):
        if not ok:
            raise c.WinError(c.get_last_error())

    local_free = api(kernel, "LocalFree", ptr, ptr)
    close = api(kernel, "CloseHandle", boolean, w.HANDLE)
    current = api(kernel, "GetCurrentProcess", w.HANDLE)
    open_token = api(advapi, "OpenProcessToken", boolean, w.HANDLE, dword, c.POINTER(w.HANDLE))
    token_info = api(
        advapi,
        "GetTokenInformation",
        boolean,
        w.HANDLE,
        dword,
        ptr,
        dword,
        c.POINTER(dword),
    )
    sid_string = api(advapi, "ConvertSidToStringSidW", boolean, ptr, c.POINTER(w.LPWSTR))
    from_sddl = api(
        advapi,
        "ConvertStringSecurityDescriptorToSecurityDescriptorW",
        boolean,
        w.LPCWSTR,
        dword,
        c.POINTER(ptr),
        c.POINTER(dword),
    )
    to_sddl = api(
        advapi,
        "ConvertSecurityDescriptorToStringSecurityDescriptorW",
        boolean,
        ptr,
        dword,
        dword,
        c.POINTER(w.LPWSTR),
        c.POINTER(dword),
    )
    named_security = api(
        advapi,
        "GetNamedSecurityInfoW",
        dword,
        w.LPCWSTR,
        dword,
        dword,
        c.POINTER(ptr),
        c.POINTER(ptr),
        c.POINTER(ptr),
        c.POINTER(ptr),
        c.POINTER(ptr),
    )
    create_directory = api(kernel, "CreateDirectoryW", boolean, w.LPCWSTR, c.POINTER(Attributes))
    drive_type = api(kernel, "GetDriveTypeW", w.UINT, w.LPCWSTR)
    volume_info = api(
        kernel,
        "GetVolumeInformationW",
        boolean,
        w.LPCWSTR,
        w.LPWSTR,
        dword,
        c.POINTER(dword),
        c.POINTER(dword),
        c.POINTER(dword),
        w.LPWSTR,
        dword,
    )

    def sid_text(sid):
        text = w.LPWSTR()
        checked(sid_string(sid, c.byref(text)))
        try:
            return text.value
        finally:
            local_free(c.cast(text, ptr))

    token, size = w.HANDLE(), dword()
    checked(open_token(current(), 8, c.byref(token)))  # TOKEN_QUERY
    try:
        token_info(token, 1, None, 0, c.byref(size))  # TokenUser
        require(0 < size.value <= 4096, "не удалось определить Windows SID")
        buf = c.create_string_buffer(size.value)
        checked(token_info(token, 1, buf, size.value, c.byref(size)))
        sid = sid_text(ptr.from_buffer(buf))  # TOKEN_USER begins with a PSID.
    finally:
        close(token)

    def make(path):
        descriptor = ptr()
        checked(from_sddl(f"O:{sid}D:P(A;OICI;FA;;;{sid})", 1, c.byref(descriptor), None))
        try:
            attributes = Attributes(c.sizeof(Attributes), descriptor, False)
            checked(create_directory(str(path), c.byref(attributes)))
        finally:
            local_free(descriptor)

    def check(path, only_user=False):
        owner, descriptor, sddl = ptr(), ptr(), w.LPWSTR()
        error = named_security(str(path), 1, 5, c.byref(owner), None, None, None, c.byref(descriptor))
        if error:
            raise c.WinError(error)
        try:
            require(owner and sid_text(owner) == sid, "неподтверждённый владелец Windows")
            checked(to_sddl(descriptor, 1, 4, c.byref(sddl), None))  # DACL only.
            require(windows_private_acl(sddl.value or "", sid, only_user), "Windows DACL не приватен")
        finally:
            if sddl:
                local_free(c.cast(sddl, ptr))
            local_free(descriptor)

    def check_volume(anchor):
        filesystem = c.create_unicode_buffer(32)
        require(drive_type(anchor) == 3, "нужен локальный фиксированный диск NTFS")
        checked(volume_info(anchor, None, 0, None, None, None, filesystem, len(filesystem)))
        require(filesystem.value == "NTFS", "нужен локальный фиксированный диск NTFS")

    open_path = api(kernel, "CreateFileW", w.HANDLE, w.LPCWSTR, dword, dword, ptr, dword, dword, ptr)
    get_info = api(
        advapi,
        "GetSecurityInfo",
        dword,
        w.HANDLE,
        dword,
        dword,
        c.POINTER(ptr),
        ptr,
        ptr,
        ptr,
        c.POINTER(ptr),
    )
    set_info = api(advapi, "SetSecurityInfo", dword, w.HANDLE, dword, dword, ptr, ptr, ptr, ptr)

    def own_new(path, directory=False, *, store_marker=False):
        store_entry = directory or store_marker
        # An admin-group default owner is common on Windows SSH sessions. Never adopt
        # old installations. Hold the object against replacement, do not edit the DACL.
        original = file_stat(path, directory)
        handle = open_path(str(path), 0xA0000, 3, None, 3, 0x02200000, None)
        checked(handle and handle != ptr(-1).value)
        owner, descriptor, acl = ptr(), ptr(), w.LPWSTR()
        try:
            require(os.path.samestat(original, file_stat(path, directory)), "подмена объекта")
            error = get_info(handle, 1, 5, c.byref(owner), None, None, None, c.byref(descriptor))
            if error:
                raise c.WinError(error)
            checked(to_sddl(descriptor, 1, 4, c.byref(acl), None))
            if _new_windows_owner(sid_text(owner), sid, acl.value or "", store_entry):
                error = set_info(handle, 1, 1, ptr.from_buffer(buf), None, None, None)
                if error:
                    raise c.WinError(error)
            check(path, only_user=not store_entry)
        finally:
            if acl:
                local_free(c.cast(acl, ptr))
            if descriptor:
                local_free(descriptor)
            close(handle)

    return make, check, check_volume, own_new


def file_stat(path, directory=False):
    info = path.lstat()
    require(not getattr(info, "st_file_attributes", 0) & 0x400, "точки повторной обработки запрещены")
    if directory:
        require(stat.S_ISDIR(info.st_mode), "ожидается обычный каталог без ссылок")
    else:
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "ожидается обычный файл без ссылок")
    return info


def existing_parent(path, *, trusted=False):
    require(
        path.is_absolute() and path != path.parent and ".." not in path.parts,
        "нужен абсолютный путь",
    )
    if os.name == "nt":
        require(re.fullmatch(r"[A-Za-z]:", path.drive), "нужен локальный путь с буквой диска")
        require(not os.path.isreserved(path), "неканонический путь")
        _, check, check_volume, _ = windows_security()
        check_volume(path.anchor)
    shielded = False
    for parent in reversed(path.parents):
        info = file_stat(parent, directory=True)
        if trusted and os.name != "nt":
            require(
                info.st_uid in (0, os.geteuid())
                and (shielded or not info.st_mode & 0o022 or info.st_mode & stat.S_ISVTX),
                "родительский каталог допускает подмену",
            )
            # A private trusted ancestor prevents traversal by other local users.
            shielded |= not info.st_mode & 0o077
    require(path.parent.resolve(strict=True) == path.parent, "неканонический родительский путь")
    if os.name == "nt" and trusted and path.parent != Path(path.anchor):
        check(path.parent)
    return path


def absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise Refused("путь назначения уже занят")


def private_directory(path, *, only_user=False):
    info = file_stat(path, directory=True)
    if os.name == "nt":
        windows_security()[1](path, only_user)
    else:
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "каталог не приватен")
    return info


def make_private_directory(path):
    if os.name == "nt":
        windows_security()[0](path)
    else:
        path.mkdir(mode=0o700)
    private_directory(path, only_user=True)


def check_private_file(path, info, only_user=False):
    if os.name == "nt":
        windows_security()[1](path, only_user)
    else:
        require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600, "файл не приватен")


def read_file(path, maximum, *, private=False, only_user=False):
    before = file_stat(path)
    if private:
        check_private_file(path, before, only_user)
    require(before.st_size <= maximum, "файл превышает лимит")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        require(os.path.samestat(before, opened) and opened.st_nlink == 1, "файл изменился")
        data = stream.read(maximum + 1)
    require(len(data) <= maximum, "файл превышает лимит")
    return data


def write_new(path, data):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if os.name == "nt":
        windows_security()[3](path)


@contextmanager
def staged_file(parent, prefix, name, payload):
    directory = parent / (prefix + secrets.token_hex(12))
    make_private_directory(directory)
    path = directory / name
    try:
        write_new(path, payload)
        yield path
    finally:
        path.unlink(missing_ok=True)
        directory.rmdir()


def checked_archive(path, sha256):
    payload = read_file(existing_parent(path), MAX_ARCHIVE)
    require(fingerprint(payload) == sha256, "SHA-256 архива не совпадает с заданным")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        infos = archive.infolist()
        names = {info.filename for info in infos}
        require(
            "__main__.py" in names
            and 1 <= len(infos) == len(names) <= 1024
            and sum(info.file_size for info in infos) <= MAX_ARCHIVE
            and all(info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for info in infos)
            and archive.testzip() is None,
            "неподдерживаемая структура worker.pyz",
        )
    return payload


def fingerprint(data):
    return hashlib.sha256(data).hexdigest()


@cache
def linux_statx():
    import ctypes as c

    statx = getattr(c.CDLL(None, use_errno=True), "statx", None)
    if statx is None:
        raise Refused("файловая система должна поддерживать statx")
    statx.argtypes = [c.c_int, c.c_char_p, c.c_int, c.c_uint, c.c_void_p]
    return c, statx


def entry(path, info):
    require(info.st_ino != 0, "файловая система не сообщает идентичность объекта")
    if sys.platform != "linux":
        return [info.st_dev, info.st_ino, info.st_birthtime_ns], info.st_dev
    c, statx = linux_statx()
    data = c.create_string_buffer(256)  # Fixed Linux UAPI struct statx layout.
    mask = 0x1900  # INO, BTIME, MNT_ID
    require(not statx(-100, os.fsencode(path), 0x900, mask, data), "не удалось проверить statx")
    require(struct.unpack_from("=I", data)[0] & mask == mask, "нет времени создания или ID монтирования")
    (inode,) = struct.unpack_from("=Q", data, 0x20)
    seconds, nanos = struct.unpack_from("=qI", data, 0x50)
    major, minor, mount = struct.unpack_from("=IIQ", data, 0x88)
    require((inode, os.makedev(major, minor)) == (info.st_ino, info.st_dev), "объект подменён")
    return [info.st_dev, inode, seconds * 1_000_000_000 + nanos], mount


def layout(root, locked_stream, *, initialized):
    _, parent_mount = entry(root.parent, file_stat(root.parent, directory=True))

    def local_identity(path, info):
        identity, mount = entry(path, info)
        require(mount == parent_mount, "смешаны файловые системы")
        return identity

    directories = {
        name: local_identity(root / name, private_directory(root / name)) for name in DIRECTORIES
    }
    require(
        {p.name for p in root.iterdir()} == ROOT_NAMES | ({RECEIPT} if initialized else set())
        and {p.name for p in (root / "data").iterdir()} == {".owner", ".state", "jobs", "cache"},
        "неизвестные или отсутствующие файлы установки",
    )
    require(
        not any(next((root / name).iterdir(), None) is not None for name in DIRECTORIES[2:]),
        "есть незавершённые попытки, кэш или посторонние данные",
    )
    records = {}
    for name in (*FILES, ARCHIVE, *((RECEIPT,) if initialized else ())):
        path = root / name
        file = file_stat(path)
        identity = local_identity(path, file)
        if name not in FILES:
            continue  # These two files are checked against the owner pin and the observed layout.
        if name == LOCK:
            require(os.path.samestat(file, os.fstat(locked_stream.fileno())), "блокировка подменена")
            locked_stream.seek(0)
            contents = locked_stream.read(2)  # Windows requires the handle that owns the byte lock.
        else:
            contents = read_file(path, MAX_JSON, private=True)
        records[name] = [identity, fingerprint(contents)]
    policy = decode(read_file(root / "policy.json", MAX_JSON, private=True))
    # Only owner-managed grants and the protected-process list may change after install.
    constant = {key: value for key, value in policy.items() if key not in ("protect", "source_grants")}
    return {
        "fixed_policy": fingerprint(
            json.dumps(constant, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        ),
        "format": 1,
        "root": str(root),
        "files": records,
        "directories": directories,
    }


@contextmanager
def locked(root):
    private_directory(root, only_user=True)
    lock = root / LOCK
    before = file_stat(lock)
    check_private_file(lock, before)
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(lock, flags), "r+b") as stream:
        require(os.path.samestat(before, os.fstat(stream.fileno())), "блокировка подменена")
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refused("исполнитель или другой установщик занят") from None
        require(os.path.samestat(before, file_stat(lock)), "блокировка подменена")
        require(stream.read(2) == b"0", "неверный файл блокировки")
        yield stream


def verify_state(root, sha256, locked_stream):
    observed = layout(root, locked_stream, initialized=True)
    manifest = decode(read_file(root / RECEIPT, MAX_JSON, private=True))
    require(manifest == observed, "файлы не совпадают с квитанцией")
    require(
        fingerprint(read_file(root / ARCHIVE, MAX_ARCHIVE, private=True)) == sha256,
        "SHA-256 установленного архива не совпадает с заданным",
    )


def accept_policy(args):
    require(args.confirm, "подтвердите изменение политики")
    root = existing_parent(args.root, trusted=True)
    pin = sha256_arg(args.sha256)
    policy_pin = sha256_arg(args.policy_sha256)
    with locked(root) as handle:
        observed = layout(root, handle, initialized=True)
        receipt = root / RECEIPT
        previous = read_file(receipt, MAX_JSON, private=True)
        original = decode(previous)
        require(
            isinstance(original, dict)
            and isinstance(original.get("files"), dict)
            and "policy.json" in original["files"],
            "отсутствует исходная квитанция",
        )
        require(observed["files"]["policy.json"][1] == policy_pin, "изменение не подтверждено")
        original["files"]["policy.json"] = observed["files"]["policy.json"]
        require(original == observed, "изменения вне списка программ и разрешений проектов")
        require(
            fingerprint(read_file(root / ARCHIVE, MAX_ARCHIVE, private=True)) == pin, "архив изменился"
        )
        data = json.dumps(observed, separators=(",", ":")).encode("ascii")
        with staged_file(root.parent, ".compute-accept-", RECEIPT, data) as stage:
            require(
                layout(root, handle, initialized=True) == observed
                and read_file(receipt, MAX_JSON, private=True) == previous
                and read_file(stage, MAX_JSON, private=True, only_user=True) == data,
                "состав изменился",
            )
            os.replace(stage, receipt)
            sync_directories(root, stage.parent)
        verify_state(root, pin, handle)
    print("Владелец подтвердил изменение настроек исполнителя.")


def verify(args):
    root = existing_parent(args.root, trusted=True)
    pin = sha256_arg(args.sha256)
    with locked(root) as handle:
        verify_state(root, pin, handle)
    print("Установка проверена.")


def sync_directories(*directories):
    if sys.platform == "linux":
        for directory in directories:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def update(args):
    root = existing_parent(args.root, trusted=True)
    archive = existing_parent(args.archive)
    require(not archive.is_relative_to(root), "новый архив должен находиться за пределами установки")
    old_pin, new_pin = sha256_arg(args.sha256), sha256_arg(args.new_sha256)
    with locked(root) as handle:
        verify_state(root, old_pin, handle)
        payload = checked_archive(archive, new_pin)
        with staged_file(root.parent, ".compute-update-", ARCHIVE, payload) as staged:
            require(
                fingerprint(read_file(staged, MAX_ARCHIVE, private=True, only_user=True)) == new_pin,
                "SHA-256 подготовленного архива не совпадает с заданным",
            )
            os.replace(staged, root / ARCHIVE)
            sync_directories(root, staged.parent)
            verify_state(root, new_pin, handle)
    print("Архив заменён и проверен. Политика и регистрация не изменены.")


@contextmanager
def defer_interrupts():
    pending = []
    old = {}
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            old[sig] = signal.signal(sig, lambda number, _frame: pending.append(number))
        yield pending
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def interrupt(_number, _frame):
    raise KeyboardInterrupt


def uninstall(args):
    require(args.confirm, "для удаления требуется явный --confirm")
    root = existing_parent(args.root, trusted=True)
    pin = sha256_arg(args.sha256)
    lock = root / LOCK
    with locked(root) as handle:
        verify_state(root, pin, handle)
        lock_id = entry(lock, file_stat(lock))
        with defer_interrupts() as pending:
            # Disable new launches first. No recursive deletion, even below data/.
            for name in (ARCHIVE, "policy.json", "data/.owner"):
                (root / name).unlink()
            for name in reversed(DIRECTORIES[1:]):
                (root / name).rmdir()
            (root / RECEIPT).unlink()
            if os.name == "nt":  # No delete sharing on the lock's open CRT handle.
                handle.close()
                require(entry(lock, file_stat(lock)) == lock_id, "блокировка подменена")
            lock.unlink()
            root.rmdir()
            sync_directories(root.parent)
            absent(root)
    if pending:
        print("Прерывание отложено до завершения удаления.")
    print("Проверенная установка удалена. Регистрация вне каталога оставлена без изменений.")


def decode(raw):
    def unique(pairs):
        fields = dict(pairs)
        require(len(fields) == len(pairs), "повтор поля JSON")
        return fields

    def invalid(_value):
        raise Refused("недопустимое значение JSON")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid)


def init_arguments(args):
    operations = args.operations.split(",")
    require(
        set(operations) <= OPERATIONS and len(set(operations)) == len(operations),
        "нужен явный список операций без повторов",
    )
    switches = ["--operations", args.operations]
    for name in (
        "limit_mib",
        "reserve_mib",
        "cache_mib",
        "ttl",
        "timeout",
        "jdk",
        "windows_snapshot",
        "android_config",
    ):
        value = getattr(args, name)
        if value is not None:
            switches.extend(("--" + name.replace("_", "-"), str(value)))
    if args.require_ac:
        switches.append("--require-ac")
    return operations, switches


def initialize(root, operations, switches):
    worker = root / ARCHIVE
    with subprocess.Popen(
        [sys.executable, "-ISB", str(worker), "init", *switches],
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            raw, _ = process.communicate(timeout=60)
        except BaseException:
            process.kill()
            process.wait()
            raise
    require(process.returncode == 0 and len(raw) <= MAX_JSON, "локальный init не завершён")
    frame = decode(raw)
    require(type(frame) is dict and set(frame) == {"device"}, "неверный ответ init")
    device = frame["device"]
    policy = decode(read_file(root / "policy.json", MAX_JSON))
    require(
        type(device) is dict
        and set(device) == {"id", "os", "host", "user", "owner", "root", "python", "routes"}
        and all(type(device[k]) is str and device[k] for k in set(device) - {"routes"})
        and re.fullmatch(r"[0-9a-f]{32}", device["owner"])
        and device["root"] == str(root)
        and device["python"] == sys.executable
        and device["os"] == ("windows" if os.name == "nt" else "linux")
        and device["id"] == "builder"
        and device["routes"] == [{"name": "local", "local": True}]
        and type(policy) is dict
        and all(device[k] == policy.get(k) for k in ("os", "host", "user", "owner"))
        and policy.get("operations") == operations
        and "source_grants" not in policy,
        "ответ init не соответствует пути, политике или исполнителю",
    )
    return raw


def publish_registration(path, data):
    # The temporary file is born in a private directory on the destination volume.
    # A same-volume hard link publishes those bytes and permissions without overwriting.
    with staged_file(path.parent, ".compute-private-", "registration.json", data) as source:
        require(read_file(source, MAX_JSON, private=True, only_user=True) == data, "неверный вывод init")
        os.link(source, path)
    require(
        read_file(path, MAX_JSON, private=True, only_user=True) == data,
        "проверка сохранённой регистрации не прошла",
    )


def registry_path(path):
    require(
        path.is_absolute()
        and len(str(path)) <= 480
        and all(
            re.fullmatch(r"[\w .+@-]+", p) and p.strip() == p and not p.endswith(".")
            for p in path.parts[1:]
        ),
        "путь установки или Python не соответствует формату регистрации",
    )


def install(args):
    root = existing_parent(args.root, trusted=True)
    registration = existing_parent(args.registration_out, trusted=True)
    if os.name == "nt":
        require(registration.parent != Path(registration.anchor), "нужен приватный каталог регистрации")
    registry_path(root)
    python = Path(sys.executable)
    registry_path(python)
    require(
        re.fullmatch(r"python(?:3(?:\.\d+)?)?(?:\.exe)?", python.name, re.I),
        "требуется имя исполняемого Python, которое поддерживает реестр",
    )
    require(not registration.is_relative_to(root), "регистрация должна быть за пределами установки")
    absent(root)
    absent(registration)
    operations, switches = init_arguments(args)
    payload = checked_archive(args.archive, sha256_arg(args.sha256))
    make_private_directory(root)
    worker = root / ARCHIVE
    write_new(worker, payload)
    checked_archive(worker, args.sha256)
    data = initialize(root, operations, switches)
    if os.name == "nt":
        # The verified init just populated the previously empty private root.
        own_new = windows_security()[3]
        for name in DIRECTORIES[1:]:
            own_new(root / name, True)
        for name in FILES:
            own_new(root / name, store_marker=name == "data/.owner")
    with locked(root) as handle:
        manifest = layout(root, handle, initialized=False)
        publish_registration(registration, data)
        write_new(root / RECEIPT, json.dumps(manifest, separators=(",", ":")).encode("ascii"))
        sync_directories(root / "data", root, root.parent, registration.parent)
        verify_state(root, args.sha256, handle)
    print("Установка проверена. Регистрация сохранена отдельно.")


def valid_host_key(value):
    import base64

    if not isinstance(value, str) or not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{68}", value):
        return False
    blob = base64.b64decode(value.split()[1], validate=True)
    return blob.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0 ")


def local_address(address):
    import ipaddress

    try:
        ip = ipaddress.IPv4Address(address)
    except ValueError:
        return False
    return str(ip) == address and any(ip in ipaddress.ip_network(cidr) for cidr in (
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10"))


def connection_card(device, address, public):
    require(local_address(address), "выберите адрес доверенной сети")
    parts = public.split()
    require(len(parts) >= 2 and valid_host_key(" ".join(parts[:2])),
            "нужен открытый ключ сервера OpenSSH Ed25519")
    return dict(format="hc-connect-1", address=address, host_key=" ".join(parts[:2]),
                installation=fingerprint(device["owner"].encode("ascii")),
                computer={key: device[key] for key in ("os", "host", "user", "root", "python")})


def export_card(args):
    root = existing_parent(args.root, trusted=True)
    destination = existing_parent(args.out, trusted=True)
    require(destination.suffix == ".hc-connect" and not destination.is_relative_to(root)
            and (os.name == "nt" or not destination.is_relative_to(root.parent)),
            "сохраните приглашение вне установки")
    absent(destination)
    pub_dir = Path(os.environ["ProgramData"]) / "ssh" if os.name == "nt" else Path("/etc/ssh")
    public = read_file(pub_dir / "ssh_host_ed25519_key.pub", 8192).decode("utf-8").splitlines()
    require(len(public) == 1, "неверный открытый ключ сервера")
    with locked(root) as handle:
        verify_state(root, sha256_arg(args.sha256), handle)
        policy = decode(read_file(root / "policy.json", MAX_JSON, private=True))
        device = dict(policy, root=str(root), python=sys.executable)
        if os.name == "nt":
            record = read_file(root.parent / "setup-state.txt", 256, private=True).decode("utf-8").splitlines()
            require(len(record) == 2 and record[0] == args.sha256 and re.fullmatch(
                r"registration-[0-9a-f]{32}\.json", record[1]), "проверьте установку")
            registration = decode(read_file(root.parent / record[1], MAX_JSON, private=True))["device"]
            require(all(registration[k] == device[k] for k in ("os", "host", "user", "owner"))
                    and Path(registration["root"]) == root and Path(registration["python"]) == Path(sys.executable),
                    "выберите исходный Python установки")
        card = connection_card(device, args.address, public[0])
        payload = json.dumps(card, sort_keys=True, ensure_ascii=True).encode("ascii")
        write_new(destination, payload)
        require(read_file(destination, MAX_JSON, private=True) == payload, "не удалось проверить приглашение")
    return fingerprint(payload)[:20]


def export_cli(args):
    require(args.confirm, "подтвердите создание приглашения")
    print(export_card(args))


def cli():
    for channel in (sys.stdout, sys.stderr):
        configure = getattr(channel, "reconfigure", None)
        if callable(configure):
            configure(encoding="utf-8")
    parser = Parser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="action", required=True)
    ins = sub.add_parser("install", help="установить с приватной регистрацией", allow_abbrev=False)
    ins.add_argument("--archive", type=Path, required=True)
    ins.add_argument("--registration-out", type=Path, required=True)
    ins.add_argument("--operations", required=True)
    for name in ("limit-mib", "reserve-mib", "cache-mib", "ttl", "timeout"):
        ins.add_argument("--" + name, type=int)
    for name in ("jdk", "windows-snapshot", "android-config"):
        ins.add_argument("--" + name)
    ins.add_argument("--require-ac", action="store_true")
    check = sub.add_parser("verify", help="проверить файлы без исполнения pyz", allow_abbrev=False)
    upgrade = sub.add_parser("update", help="заменить архив без повторного init", allow_abbrev=False)
    upgrade.add_argument("--archive", type=Path, required=True)
    upgrade.add_argument("--new-sha256", required=True, help="SHA-256 нового архива от владельца")
    remove = sub.add_parser("uninstall", help="удалить только проверенную установку", allow_abbrev=False)
    remove.add_argument("--confirm", action="store_true", help="явно подтвердить удаление")
    approve = sub.add_parser(
        "accept-policy",
        help="обновить квитанцию после осознанного изменения разрешений или защиты",
        allow_abbrev=False,
    )
    approve.add_argument("--policy-sha256", required=True)
    approve.add_argument("--confirm", action="store_true")
    approve.set_defaults(run=accept_policy)
    card = sub.add_parser("invite", help="подготовить карточку подключения", allow_abbrev=False)
    card.add_argument("--address", required=True)
    card.add_argument("--out", type=Path, required=True)
    card.add_argument("--confirm", action="store_true")
    card.set_defaults(run=export_cli)
    for operation in (ins, check, upgrade, remove, approve, card):
        operation.add_argument("--root", type=Path, required=True)
        operation.add_argument("--sha256", required=True, help="SHA-256 независимо получен от владельца")
    ins.set_defaults(run=install)
    check.set_defaults(run=verify)
    upgrade.set_defaults(run=update)
    remove.set_defaults(run=uninstall)
    args = parser.parse_args()
    previous_term = signal.signal(signal.SIGTERM, interrupt)
    try:
        require(sys.platform in ("linux", "win32"), "поддерживаются Linux и Windows")
        minimum = (3, 13) if os.name == "nt" else (3, 12)
        require(sys.version_info >= minimum, "неподдерживаемая версия Python")
        if os.name != "nt":
            os.umask(0o077)
        args.run(args)
    except KeyboardInterrupt:
        print("Прервано. Не используйте установку, пока не проверите её.", file=sys.stderr)
        return 130
    except Refused as exc:
        print(f"Отказ: {exc}.", file=sys.stderr)
        return 2
    except Exception:
        # Never pass child output, registration fields, filenames or input values to the console.
        print("Отказ: операция не завершена; проверьте пути, права и состояние файлов.", file=sys.stderr)
        return 2
    finally:
        signal.signal(signal.SIGTERM, previous_term)
    return 0


if __name__ == "__main__":
    sys.exit(cli())
