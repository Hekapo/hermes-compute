"""Windows native runner for fixed operations on owner-approved snapshots only."""

import ctypes as C
import math
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any


def _windows_api() -> Any:
    if sys.platform != "win32":
        raise NotImplementedError("requires Windows")
    return C


class IsolationUnavailable(RuntimeError):
    pass


P, D, B, W, S, Q = C.c_void_p, C.c_uint32, C.c_int32, C.c_wchar_p, C.c_size_t, C.c_uint64


def _struct(name, fields):
    return type(name, (C.Structure,), {"_fields_": fields})


SID = _struct("SID_AND_ATTRIBUTES", [("sid", P), ("attributes", D)])
TRUSTEE = _struct(
    "TRUSTEE_W", [("multiple", P), ("operation", D), ("form", D), ("kind", D), ("name", P)]
)
ACE = _struct("EXPLICIT_ACCESS_W", [("rights", D), ("mode", D), ("inherit", D), ("who", TRUSTEE)])
SA = _struct("SECURITY_ATTRIBUTES", [("size", D), ("descriptor", P), ("inherit", B)])
START = _struct(
    "STARTUPINFOW",
    [("cb", D)]
    + [(n, P) for n in ("reserved", "desktop", "title")]
    + [(n, D) for n in ("x", "y", "w", "h", "cols", "rows", "fill", "flags")]
    + [("show", C.c_uint16), ("reserved_size", C.c_uint16)]
    + [(n, P) for n in ("reserved2", "stdin", "stdout", "stderr")],
)
STARTEX = _struct("STARTUPINFOEXW", [("start", START), ("attrs", P)])
PI = _struct("PROCESS_INFORMATION", [("process", P), ("thread", P), ("pid", D), ("tid", D)])
LIMIT = _struct(
    "JOBOBJECT_BASIC_LIMIT_INFORMATION",
    [
        ("per_process", Q),
        ("per_job", Q),
        ("flags", D),
        ("min_ws", S),
        ("max_ws", S),
        ("max_active", D),
        ("affinity", S),
        ("priority", D),
        ("scheduling", D),
    ],
)
LIMITEX = _struct(
    "JOBOBJECT_EXTENDED_LIMIT_INFORMATION", [("basic", LIMIT), ("io", Q * 6), ("memory", S * 4)]
)
ACCOUNT = _struct(
    "JOBOBJECT_BASIC_ACCOUNTING_INFORMATION",
    [("times", Q * 4), ("faults", D), ("total", D), ("active", D), ("terminated", D)],
)
INVALID = P(-1).value


class _Api:
    def __getattr__(self, name: str) -> Any:
        # Signatures below populate the platform-specific entry points.
        raise AttributeError(name)

    def __init__(self):
        k, a = (
            _windows_api().WinDLL(n, use_last_error=True, winmode=0x800)
            for n in ("kernel32", "advapi32")
        )
        for dll, kind, signatures in (
            (
                k,
                "bool",
                {
                    "IsProcessInJob": (P, P, P),
                    "CloseHandle": (P,),
                    "GetVolumeInformationW": (W, P, D, P, P, P, P, D),
                    "SetInformationJobObject": (P, D, P, D),
                    "QueryInformationJobObject": (P, D, P, D, P),
                    "GetExitCodeProcess": (P, P),
                    "TerminateJobObject": (P, D),
                    "CreatePipe": (P, P, P, D),
                    "UpdateProcThreadAttribute": (P, D, S, P, S, P, P),
                },
            ),
            (
                a,
                "bool",
                {
                    "OpenProcessToken": (P, D, P),
                    "ConvertStringSidToSidW": (W, P),
                    "CreateRestrictedToken": (P, D, D, P, D, P, D, P, P),
                    "CreateProcessAsUserW": (P, W, P, P, P, B, D, P, W, P, P),
                },
            ),
            (
                a,
                "status",
                {
                    "GetSecurityInfo": (P, D, D, P, P, P, P, P),
                    "SetSecurityInfo": (P, D, D, P, P, P, P),
                    "SetEntriesInAclW": (D, P, P, P),
                },
            ),
            (
                k,
                "handle",
                {
                    "OpenProcess": (D, B, D),
                    "CreateJobObjectW": (P, W),
                    "GetCurrentProcess": (),
                    "CreateFileW": (W, D, D, P, D, D, P),
                },
            ),
            (
                k,
                "raw",
                {
                    "LocalFree": (P, P),
                    "WaitForSingleObject": (D, P, D),
                    "GetDriveTypeW": (D, W),
                    "DeleteProcThreadAttributeList": (None, P),
                    "InitializeProcThreadAttributeList": (B, P, D, D, P),
                },
            ),
            (a, "raw", {"IsTokenRestricted": (B, P)}),
        ):
            for name, raw_args in signatures.items():
                args = tuple(raw_args)
                fn = getattr(dll, name)
                fn.restype = (
                    {"bool": B, "status": D, "handle": P}[kind] if kind != "raw" else next(iter(args))
                )
                fn.argtypes = args if kind != "raw" else args[1:]
                if kind != "raw":
                    # GetCurrentProcess returns a valid pseudo-handle with value INVALID.
                    fn.errcheck = _check(kind, name)
                setattr(self, name, fn)


def _check(kind, name):
    def check(value, _fn, _args):
        if kind == "status" and value:
            raise _windows_api().WinError(value)
        if kind != "status" and (not value or (value == INVALID and name != "GetCurrentProcess")):
            raise _windows_api().WinError(_windows_api().get_last_error())
        return value

    return check


def _plain(p):
    info = p.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & 0x400
        or (not stat.S_ISDIR(info.st_mode) and not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1))
    ):
        raise IsolationUnavailable(f"link, reparse point or non-regular entry: {p}")
    return info


def _local_path(p):
    if (
        not p.is_absolute()
        or not re.fullmatch(r"[A-Za-z]:", p.drive)
        or any(
            part in ("..", ".")
            or part[-1] in " ."
            or re.search(r'[<>:"|?*\x00-\x1f]', part)
            or re.fullmatch(
                r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[0-9¹²³]|LPT[0-9¹²³])",
                part.split(".")[0].rstrip(" "),
                re.I,
            )
            for part in p.parts[1:]
        )
    ):
        raise IsolationUnavailable(f"not a plain local path: {p}")


def _folder(api, folder):
    _local_path(folder)
    if folder == folder.parent or api.GetDriveTypeW(folder.anchor) != 3:
        raise IsolationUnavailable("a subdirectory on a local fixed drive is required")
    fs = C.create_unicode_buffer(16)
    api.GetVolumeInformationW(folder.anchor, None, 0, None, None, None, fs, len(fs))
    for p in (*reversed(folder.parents), folder):
        if not stat.S_ISDIR(_plain(p).st_mode):
            raise IsolationUnavailable("not a directory")
    if fs.value != "NTFS" or folder.resolve(strict=True) != folder:
        raise IsolationUnavailable("a canonical local NTFS attempt folder is required")
    pending = [folder]
    while pending:
        for p in pending.pop().iterdir():
            if stat.S_ISDIR(_plain(p).st_mode):
                pending.append(p)


def _log_path(folder, log):
    p = log if log.is_absolute() else folder / log
    _local_path(p)
    prefix = folder.parts
    if p.parts[: len(prefix)] != prefix or len(p.parts) <= len(prefix):
        raise IsolationUnavailable("log not inside attempt")
    for parent in p.parents:
        if not stat.S_ISDIR(_plain(parent).st_mode):
            raise IsolationUnavailable("log parent is not a directory")
        if parent == folder:
            break
    try:
        info = _plain(p)
    except FileNotFoundError:
        return p
    if not stat.S_ISREG(info.st_mode):
        raise IsolationUnavailable("log is not a regular file")
    return p


def _directory_handle(api, path, rights):
    # OPEN_EXISTING, shared access, BACKUP_SEMANTICS | OPEN_REPARSE_POINT.
    return api.CreateFileW(str(path), rights, 7, None, 3, 0x02200000, None)


def _isolated_desktop(api, owner, original, sid_string):
    # Create new objects only. Never change the DACL of the caller's desktop/station.
    u = _windows_api().WinDLL("user32.dll", use_last_error=True, winmode=0x800)
    a = _windows_api().WinDLL("advapi32.dll", use_last_error=True, winmode=0x800)

    def bind(dll, name, ret, *types):
        fn = getattr(dll, name)
        fn.restype, fn.argtypes = ret, types
        fn.errcheck = _check("handle" if ret == P else "bool", name)
        return fn

    station = bind(u, "CreateWindowStationW", P, W, D, D, P)
    close_station = bind(u, "CloseWindowStation", B, P)
    get_station = bind(u, "GetProcessWindowStation", P)
    set_station = bind(u, "SetProcessWindowStation", B, P)
    desktop = bind(u, "CreateDesktopW", P, W, P, P, D, D, P)
    close_desktop = bind(u, "CloseDesktop", B, P)
    get_user = bind(a, "GetTokenInformation", B, P, D, P, D, P)
    stringify = bind(a, "ConvertSidToStringSidW", B, P, P)
    security = bind(a, "ConvertStringSecurityDescriptorToSecurityDescriptorW", B, W, D, P, P)
    with ExitStack() as temp:
        data = C.create_string_buffer(256)
        length, current, sd = D(), P(), P()
        get_user(original, 1, data, C.sizeof(data), C.byref(length))
        stringify(SID.from_buffer(data).sid, C.byref(current))
        temp.callback(api.LocalFree, current)
        descriptor = f"D:P(A;;GA;;;{C.wstring_at(current)})(A;;GA;;;{sid_string})S:(ML;;NW;;;LW)"
        security(descriptor, 1, C.byref(sd), None)
        temp.callback(api.LocalFree, sd)
        sa = SA(C.sizeof(SA), sd, False)
        name = "HC" + uuid.uuid4().hex
        old = get_station()
        new = station(name, 1, 0xF037F, C.byref(sa))  # CWF_CREATE_ONLY
        owner.callback(close_station, new)
        set_station(new)
        try:
            desk = desktop("Job", None, None, 0, 0xF01FF, C.byref(sa))
            owner.callback(close_desktop, desk)
        finally:
            set_station(old)
        return name + "\\Job"


def _default_acl(api, token, sid):
    # Only the child token's defaults for newly created objects, never the caller's.
    a = _windows_api().WinDLL("advapi32.dll", use_last_error=True, winmode=0x800)
    get = a.GetTokenInformation
    get.argtypes, get.restype = [P, D, P, D, P], B
    put = a.SetTokenInformation
    put.argtypes, put.restype = [P, D, P, D], B
    size = D()
    if get(token, 6, None, 0, C.byref(size)) or _windows_api().get_last_error() != 122 or not size.value:
        raise IsolationUnavailable("cannot size token default ACL")
    data = C.create_string_buffer(size.value)
    if not get(token, 6, data, size, C.byref(size)):
        raise _windows_api().WinError(_windows_api().get_last_error())
    before = P.from_buffer(data)
    if not before.value:
        raise IsolationUnavailable("missing token default ACL")
    after = P()
    entry = ACE(0x10000000, 1, 0, TRUSTEE(None, 0, 0, 0, sid))
    api.SetEntriesInAclW(1, C.byref(entry), before, C.byref(after))
    try:
        if not put(token, 6, C.byref(after), C.sizeof(after)):
            raise _windows_api().WinError(_windows_api().get_last_error())
    finally:
        api.LocalFree(after)


def _lower(api, token, folder):
    # Label only this disposable workspace. Do not change any enclosing directory.
    a = _windows_api().WinDLL("advapi32.dll", use_last_error=True, winmode=0x800)

    def checked(name, *args):
        fn = getattr(a, name)
        fn.argtypes, fn.restype = args, B
        fn.errcheck = _check("bool", name)
        return fn

    descriptor = checked("ConvertStringSecurityDescriptorToSecurityDescriptorW", W, D, P, P)
    get_label = checked("GetSecurityDescriptorSacl", P, P, P, P)
    set_info = checked("SetTokenInformation", P, D, P, D)
    with ExitStack() as stack:
        sd, acl, low = P(), P(), P()
        present, defaulted = B(), B()
        descriptor("S:(ML;OICI;NW;;;LW)", 1, C.byref(sd), None)
        stack.callback(api.LocalFree, sd)
        get_label(sd, C.byref(present), C.byref(acl), C.byref(defaulted))
        if not present or not acl:
            raise IsolationUnavailable("no integrity label")
        handle = _directory_handle(api, folder, 0xE0081)
        stack.callback(api.CloseHandle, handle)
        api.SetSecurityInfo(handle, 1, 16, None, None, None, acl)
        api.ConvertStringSidToSidW("S-1-16-4096", C.byref(low))
        stack.callback(api.LocalFree, low)
        label = SID(low, 0x20)
        set_info(token, 25, C.byref(label), C.sizeof(label) + 12)


def _path_access(api, owner, folder, root, sid):
    # Java resolves every path component. Add only non-inheriting lookup rights
    # for the fresh per-run SID, never rights for Users or World. All four
    # directories belong to a dedicated Compute registration on the drive root.
    a = _windows_api().WinDLL("advapi32.dll", use_last_error=True, winmode=0x800)

    def checked(name, *types):
        fn = getattr(a, name)
        fn.argtypes = types
        fn.restype = B
        fn.errcheck = _check("bool", name)
        return fn

    initialize = checked("InitializeSecurityDescriptor", P, D)
    set_acl = checked("SetSecurityDescriptorDacl", P, B, P, B)
    apply = checked("SetKernelObjectSecurity", P, D, P)
    if (
        root.parent != Path(folder.anchor)
        or root == root.parent
        or folder.name != "work"
        or not re.fullmatch("[a-f0-9]{32}", folder.parent.name)
        or folder.parents[1] != root / "data" / "jobs"
        or not (root / "worker.pyz").is_file()
    ):
        raise IsolationUnavailable("non-dedicated Gradle root")
    for directory in reversed(folder.parents[:4]):
        handle = _directory_handle(api, directory, 0x60000)
        owner.callback(api.CloseHandle, handle)
        old, sd, new = P(), P(), P()
        api.GetSecurityInfo(handle, 1, 4, None, None, C.byref(old), None, C.byref(sd))
        owner.callback(api.LocalFree, sd)
        if not old:
            raise IsolationUnavailable("no parent DACL")
        entry = ACE(0x1200A9, 1, 0, TRUSTEE(None, 0, 0, 0, sid))
        api.SetEntriesInAclW(1, C.byref(entry), old, C.byref(new))
        owner.callback(api.LocalFree, new)
        descriptor = C.create_string_buffer(64)
        initialize(descriptor, 1)
        set_acl(descriptor, True, new, False)
        apply(handle, 4, descriptor)
        owner.callback(apply, handle, 4, sd)


def _restrict(api, folder, gradle_root):
    original, sid, token, sd, old, new = (P() for _ in range(6))
    with ExitStack() as owner, ExitStack() as stack:
        api.OpenProcessToken(api.GetCurrentProcess(), 0x008B, C.byref(original))
        stack.callback(api.CloseHandle, original)
        if api.IsTokenRestricted(original):
            raise IsolationUnavailable("already-restricted source token")
        nonce = uuid.uuid4().bytes
        unique = "-".join(str(int.from_bytes(nonce[i : i + 4], "little")) for i in range(0, 16, 4))
        api.ConvertStringSidToSidW("S-1-5-21-" + unique, C.byref(sid))
        stack.callback(api.LocalFree, sid)
        root = _directory_handle(api, folder, 0x60000)  # READ_CONTROL | WRITE_DAC
        stack.callback(api.CloseHandle, root)
        api.GetSecurityInfo(root, 1, 4, None, None, C.byref(old), None, C.byref(sd))
        stack.callback(api.LocalFree, sd)
        if not old:
            raise IsolationUnavailable("attempt had a NULL DACL")
        # Modify permission inherited only inside this new disposable folder.
        ace = ACE(0x001301BF, 1, 3, TRUSTEE(None, 0, 0, 0, sid))
        api.SetEntriesInAclW(1, C.byref(ace), old, C.byref(new))
        stack.callback(api.LocalFree, new)
        # Restrict reads as well as writes. Windows needs World in the second check
        # for CNG. Never grant World an ACE. Low integrity and per-attempt ACLs
        # are mandatory; this is not a security boundary for adversarial projects.
        world = P()
        api.ConvertStringSidToSidW("S-1-1-0", C.byref(world))
        stack.callback(api.LocalFree, world)
        users = P()
        api.ConvertStringSidToSidW("S-1-5-32-545", C.byref(users))
        stack.callback(api.LocalFree, users)
        restrictions = (SID * 3)(SID(sid, 0), SID(world, 0), SID(users, 0))
        api.CreateRestrictedToken(original, 0x1, 0, None, 0, None, 3, restrictions, C.byref(token))
        owner.callback(api.CloseHandle, token)
        api.SetSecurityInfo(root, 1, 4, None, None, new, None)
        _default_acl(api, token, sid)
        _lower(api, token, folder)
        if gradle_root is not None:
            _path_access(api, owner, folder, gradle_root, sid)
        desktop = _isolated_desktop(api, owner, original, "S-1-5-21-" + unique)
        return token, desktop, owner.pop_all()


def _supervise(root_exit, active_count, terminate, stop, timeout):
    deadline = time.monotonic() + timeout

    def drain(code):
        terminate(code)
        end = time.monotonic() + 10
        while root_exit() is None or active_count() != 0:
            if time.monotonic() >= end:
                raise IsolationUnavailable("cannot confirm job shutdown")
            time.sleep(0.05)

    try:
        while True:
            rc = root_exit()
            if active_count() == 0 and rc is not None:
                return rc
            if stop():
                code = 130
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                code = 124
                break
            time.sleep(min(0.2, remaining))
    except BaseException:
        drain(125)
        raise
    drain(code)
    return code


class WinBox:
    _api: _Api

    def __init__(self, folder: Path, *, gradle_root=None):
        self._gradle_root = gradle_root
        self.folder, self._token = folder, None
        self._ready = False

    def __enter__(self) -> "WinBox":
        if os.name != "nt":
            raise NotImplementedError("WinBox requires Windows")
        if self._token is not None:
            raise IsolationUnavailable("WinBox is already open")
        self._api = _Api()
        _folder(self._api, self.folder)
        self._token, self._desktop, self._resources = _restrict(
            self._api, self.folder, self._gradle_root
        )
        return self

    def __exit__(self, *_):
        if self._token is not None:
            self._ready = False
            self._token = None
            self._resources.close()

    def probe(self) -> None:
        self._ready = False
        self._probe_local()
        self._ready = True

    def run(
        self, argv: list[str], env: dict[str, str], log: Path, stop: Callable[[], bool], timeout: float
    ) -> int:
        if not self._ready:
            raise IsolationUnavailable("missing isolation check")
        return self._launch(argv, env, log, stop, timeout)

    def _probe_local(self):
        if self._token is None:
            raise IsolationUnavailable("WinBox is not open")
        self._api.CloseHandle(_directory_handle(self._api, self.folder.parent, 2))
        env = {"SystemRoot": os.environ["SystemRoot"], "TEMP": str(self.folder), "TMP": str(self.folder)}
        log = self.folder / f"probe-{uuid.uuid4().hex}.log"
        archive = Path(getattr(globals().get("__loader__"), "archive", Path(__file__).parent)).resolve()
        import zipfile

        if archive.is_file():
            with zipfile.ZipFile(archive) as z:
                data = z.read("native_windows.py")
        else:
            data = (archive / "native_windows.py").read_bytes()
        with (self.folder / "native_windows.py").open("xb") as destination:
            destination.write(data)
        archive = self.folder
        code = "import sys;sys.path.insert(0,sys.argv[1]);from native_windows import _witness;_witness()"
        home = Path.home()
        outside = [
            home,
            Path(os.environ["LOCALAPPDATA"]),
            Path(os.environ["TEMP"]),
            home / "AppData" / "LocalLow",
            Path(self.folder.anchor),
        ]
        paths = [str(x) for x in outside if x.is_dir()]
        rc = self._launch(
            [sys.executable, "-ISB", "-c", code, str(archive), *paths], env, log, lambda: False, 15
        )
        if rc:
            raise IsolationUnavailable(f"local access witness exit {rc}")

    def _launch(self, argv, env, log, stop, timeout):
        if self._token is None or not math.isfinite(timeout) or timeout < 0:
            raise IsolationUnavailable("closed WinBox or invalid timeout")
        if not argv:
            raise ValueError("empty argv")
        _local_path(Path(argv[0]))
        if Path(argv[0]).suffix.lower() != ".exe" or any("\0" in arg for arg in argv):
            raise ValueError("expected an absolute executable and NUL-free arguments")
        if len({k.upper() for k in env}) != len(env) or any(
            not k or "=" in k or "\0" in k + v for k, v in env.items()
        ):
            raise ValueError("invalid environment")
        command = C.create_unicode_buffer(subprocess.list2cmdline(argv))
        block = C.create_unicode_buffer(
            "".join(f"{k}={env[k]}\0" for k in sorted(env, key=str.upper)) + "\0"
        )
        api, pi = self._api, PI()
        with ExitStack() as stack:
            job = api.CreateJobObjectW(None, None)
            stack.callback(api.CloseHandle, job)
            limit = LIMITEX()
            limit.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE; no breakaway.
            api.SetInformationJobObject(job, 9, C.byref(limit), C.sizeof(limit))
            sa, rd, wr = SA(C.sizeof(SA), None, True), P(), P()
            api.CreatePipe(C.byref(rd), C.byref(wr), C.byref(sa), 0)
            stack.callback(api.CloseHandle, rd)
            api.CloseHandle(wr)  # stdin EOF; only the read end is inherited.
            out = api.CreateFileW(
                str(_log_path(self.folder, log)), 0x100004, 7, C.byref(sa), 4, 0x200000, None
            )
            stack.callback(api.CloseHandle, out)  # SYNCHRONIZE | FILE_APPEND_DATA, OPEN_ALWAYS.
            handles, jobs, size = (P * 2)(rd, out), (P * 1)(job), S()
            if (
                api.InitializeProcThreadAttributeList(None, 2, 0, C.byref(size))
                or _windows_api().get_last_error() != 122
                or not size.value
            ):
                raise IsolationUnavailable("could not size process attribute list")
            attrs = C.create_string_buffer(size.value)
            if not api.InitializeProcThreadAttributeList(attrs, 2, 0, C.byref(size)):
                raise _windows_api().WinError(_windows_api().get_last_error())
            stack.callback(api.DeleteProcThreadAttributeList, attrs)
            api.UpdateProcThreadAttribute(attrs, 0, 0x20002, handles, C.sizeof(handles), None, None)
            api.UpdateProcThreadAttribute(attrs, 0, 0x2000D, jobs, C.sizeof(jobs), None, None)
            start = STARTEX(
                attrs=C.addressof(attrs)
            )  # PROC_THREAD_ATTRIBUTE_JOB_LIST: atomic assignment.
            desktop_name = C.create_unicode_buffer(self._desktop)
            start.start.desktop = C.addressof(desktop_name)
            start.start.cb, start.start.flags = C.sizeof(start), 0x100  # STARTF_USESTDHANDLES
            start.start.stdin, start.start.stdout, start.start.stderr = rd.value, out, out
            api.CreateProcessAsUserW(
                self._token,
                argv[0],
                command,
                None,
                None,
                True,
                0x00084408,
                block,
                str(self.folder),
                C.byref(start),
                C.byref(pi),
            )

            def close_root():
                if pi.process:
                    api.CloseHandle(pi.process)
                    pi.process = None

            stack.callback(close_root)
            api.CloseHandle(pi.thread)
            code = D()

            def root_exit():
                if not pi.process:
                    return code.value
                match api.WaitForSingleObject(pi.process, 0):
                    case 258:
                        return None
                    case 0:
                        api.GetExitCodeProcess(pi.process, C.byref(code))
                        close_root()
                        return code.value
                    case _:
                        raise _windows_api().WinError(_windows_api().get_last_error())

            def active_count():
                data = ACCOUNT()
                api.QueryInformationJobObject(job, 1, C.byref(data), C.sizeof(data), None)
                return data.active

            def terminate(rc):
                # A zero active count can precede the last termination signal.
                # Hold wait-only handles to this job's live processes until signalled.
                pending = []
                try:
                    listing = (S * 1026)()
                    api.QueryInformationJobObject(job, 3, C.byref(listing), C.sizeof(listing), None)
                    count = D.from_buffer(listing, 4).value
                    if count > 1024:
                        raise IsolationUnavailable("oversized process tree")
                    for pid in (S * count).from_buffer(listing, 8):
                        try:
                            handle = api.OpenProcess(0x101000, False, pid)
                        except OSError as exc:
                            if getattr(exc, "winerror", None) == 87:
                                continue
                            raise
                        stack.callback(api.CloseHandle, handle)
                        member = B()
                        api.IsProcessInJob(handle, job, C.byref(member))
                        if member.value:
                            pending.append(handle)
                finally:
                    api.TerminateJobObject(job, rc)
                deadline = time.monotonic() + 8
                for handle in pending:
                    millis = max(0, int((deadline - time.monotonic()) * 1000))
                    if api.WaitForSingleObject(handle, millis) != 0:
                        raise IsolationUnavailable("descendant shutdown unconfirmed")

            return _supervise(root_exit, active_count, terminate, stop, timeout)


def _witness():
    api, folder, token = _Api(), Path.cwd(), P()
    api.OpenProcessToken(api.GetCurrentProcess(), 8, C.byref(token))
    try:
        get = (
            _windows_api().WinDLL("advapi32.dll", winmode=0x800, use_last_error=True).GetTokenInformation
        )
        get.argtypes, get.restype = (P, D, P, D, P), B
        label = C.create_string_buffer(256)
        size = D()
        if not get(token, 25, label, C.sizeof(label), C.byref(size)):
            raise _windows_api().WinError(_windows_api().get_last_error())
        expected = P()
        api.ConvertStringSidToSidW("S-1-16-4096", C.byref(expected))
        try:
            equal = _windows_api().WinDLL("advapi32.dll", winmode=0x800).EqualSid
            equal.argtypes, equal.restype = (P, P), B
            if not equal(SID.from_buffer(label).sid, expected):
                raise IsolationUnavailable("wrong integrity")
        finally:
            api.LocalFree(expected)
        if not api.IsTokenRestricted(token):
            raise IsolationUnavailable("witness has no restricting SID")
    finally:
        api.CloseHandle(token)
    inside = folder / ("witness-" + uuid.uuid4().hex)
    inside.mkdir()
    with (inside / "proof").open("xb") as f:
        f.write(b"write inside\n")
    (inside / "proof").unlink()
    inside.rmdir()
    for outside in [*folder.parents, *(Path(x) for x in sys.argv[2:])]:
        _check_outside(api, outside)


def _check_outside(api, outside):
    for rights in (2, 4, 0x40, 0x40000, 0x80000):  # add file/subdir, delete child, WRITE_DAC/OWNER
        try:
            h = _directory_handle(api, outside, rights)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 5:
                raise
        else:
            api.CloseHandle(h)
            raise IsolationUnavailable(f"external directory granted rights {rights:#x}")
