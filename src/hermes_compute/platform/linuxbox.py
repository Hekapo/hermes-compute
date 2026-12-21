"""Private mount, network and PID namespaces; one writable host directory."""

import os
import signal
import subprocess as sp
import sys
import time
from pathlib import Path


class LinuxBox:
    def __init__(self, folder):
        self.folder = folder

    def __enter__(self):
        if (
            sys.platform != "linux"
            or not self.folder.is_absolute()
            or self.folder.resolve(strict=True) != self.folder
            or not self.folder.is_dir()
        ):
            raise ValueError("bad Linux workspace")
        return self

    def __exit__(self, *exc):
        return False

    def _cmd(self, argv, env):
        cmd = [
            "/usr/bin/bwrap",
            "--unshare-all",
            "--unshare-user",
            "--disable-userns",
            "--new-session",
            "--die-with-parent",
            "--clearenv",
            "--cap-drop",
            "ALL",
            "--ro-bind",
            "/usr",
            "/usr",
            "--symlink",
            "usr/bin",
            "/bin",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--remount-ro",
            "/dev",
            "--bind",
            str(self.folder),
            "/work",
            "--chdir",
            "/work",
        ]
        for d in Path("/etc").glob("java-*-openjdk"):
            if d.is_dir() and d.resolve() == d:
                cmd += ["--ro-bind", str(d), str(d)]
        for key, value in env.items():
            cmd += ["--setenv", key, value]
        return [*cmd, "--remount-ro", "/", "--", *argv]

    def probe(self):
        code = (
            "import os,socket;assert {n for i,n in socket.if_nameindex()}=={'lo'};"
            "assert os.getcwd()=='/work';assert os.getpid()<10;"
            "assert all(os.statvfs(p).f_flag & os.ST_RDONLY for p in ('/','/usr','/dev'));"
            "f=open('.probe','xb');f.write(b'probe');f.close();os.unlink('.probe')"
        )
        rc = self.run(
            ["/usr/bin/python3", "-ISB", "-c", code], {}, self.folder / ".probe-log", lambda: False, 8
        )
        if rc != 0:
            raise RuntimeError("Linux isolation unavailable")

    def run(self, argv, env, log, stop, timeout):
        if log.parent != self.folder or log.is_symlink():
            raise ValueError("invalid log location")
        deadline = time.monotonic() + timeout
        with log.open("ab") as stream:
            proc = sp.Popen(
                self._cmd(argv, env),
                stdin=sp.DEVNULL,
                stdout=stream,
                stderr=sp.STDOUT,
                start_new_session=True,
                env={"PATH": "/usr/bin:/bin", "LANG": "C"},
            )
            try:
                while proc.poll() is None:
                    if stop():
                        return 130
                    if time.monotonic() >= deadline:
                        return 124
                    try:
                        proc.wait(timeout=0.15)
                    except sp.TimeoutExpired:
                        pass
            finally:
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait(timeout=5)
        return proc.returncode
