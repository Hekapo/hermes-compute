"""Fixed recipes only. No shell, flags or install hooks supplied by a task."""

import json
import os
import re
import sys
import time
from pathlib import Path

from hermes_compute.platform import android
from hermes_compute.network.routes import SHA, require
from hermes_compute.common.wire import digest

# Syntax checking compiles source but never imports the project. py-test runs trusted
# project code, is Linux-only and requires explicit opt-in on the worker.
OPERATIONS = ("pycheck", "py-test", "java", android.OP)
CHECK = """from pathlib import Path
import py_compile, zipfile
root=Path('src')
with zipfile.ZipFile('result.zip','x',compression=zipfile.ZIP_DEFLATED) as out:
    for src in sorted(root.rglob('*.py')):
        name=src.relative_to(root).as_posix()
        path=py_compile.compile(str(src),cfile='one.pyc',dfile=name,doraise=True,
                                invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
        out.write(path,name+'c')
        Path(path).unlink()
"""


def source_scope(name, paths):
    """Owner-granted set. Its identity ignores contents, never names or operation."""
    from hermes_compute.projects import snapshot

    require(type(name) is str and re.fullmatch("[a-z][a-z0-9_-]{0,47}", name), "bad project name")
    require(
        type(paths) is list
        and paths
        and all(type(p) is str for p in paths)
        and len(paths) == len(set(paths)),
        "explicit sources required",
    )
    snapshot.validate(dict.fromkeys(paths, "0" * 64))
    for path in paths:
        require(
            not set(path.casefold().split("/"))
            & {
                "scripts",
                "gradle",
                "buildsrc",
                "hooks",
                "setup.py",
                "build.py",
                "conftest.py",
                "noxfile.py",
                "fabfile.py",
                "sitecustomize.py",
                "usercustomize.py",
            },
            "build inputs require a pin",
        )
    if all(p.endswith(".py") for p in paths):
        op = "pycheck"
    elif all(p.endswith(".java") for p in paths):
        op = "java"
    else:
        raise ValueError("only one source language per recipe")
    scope = digest(
        json.dumps(["compute-source-v1", name, op, sorted(paths)], separators=(",", ":")).encode()
    )
    return op, scope


def source_allowed(scopes, name, operation, paths):
    inferred, scope = source_scope(name, paths)
    return inferred == operation and isinstance(scopes, dict) and scopes.get(name) == scope


def windows_allowed(operation, pin, fingerprint):
    return (
        operation in ("java", "pycheck", android.OP)
        and isinstance(pin, str)
        and SHA.fullmatch(pin) is not None
        and pin == fingerprint
    )


def runtime(operation, work, policy, *, source_name=None, paths=None):
    if sys.platform == "win32":
        from hermes_compute.platform.native_windows import WinBox

        pin = policy.get("windows_snapshot")
        if source_name is None:
            require(windows_allowed(operation, pin, pin), "Windows operation not approved")
        else:
            require(
                source_allowed(policy.get("source_scopes", {}), source_name, operation, paths),
                "unapproved source",
            )
        box = WinBox(work, gradle_root=work.parents[3] if operation == android.OP else None)
        cwd = work
        python = sys.executable
        env = {
            k: os.environ[k]
            for k in ("SystemRoot", "SystemDrive", "WINDIR", "OS", "PROCESSOR_ARCHITECTURE")
            if k in os.environ
        }
        env["PATH"] = str(Path(env["SystemRoot"]) / "System32")
    else:
        require(sys.platform == "linux", "isolation unavailable")
        from hermes_compute.platform.linuxbox import LinuxBox

        box = LinuxBox(work)
        cwd = Path("/work")
        python = "/usr/bin/python3"
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    env.update({k: str(cwd / "tmp") for k in ("TMP", "TEMP", "TMPDIR")})
    env.update(
        {
            k: str(cwd / "home")
            for k in (
                "HOME",
                "USERPROFILE",
                "APPDATA",
                "LOCALAPPDATA",
                "XDG_CACHE_HOME",
                "GRADLE_USER_HOME",
            )
        }
    )
    if operation == android.OP:
        require(sys.platform == "win32", "Windows required")
        return box, env, []
    if operation == "pycheck":
        commands = [[python, "-ISB", "-c", CHECK]]
    elif operation == "py-test":
        require(sys.platform == "linux", "test isolation not supported")
        commands = [[python, "-ISB", "-m", "unittest", "discover", "-v", "-s", "src"]]
    elif operation == "java":
        jdk = Path(policy["jdk"])
        require(
            jdk.is_absolute()
            and (
                jdk.resolve().is_relative_to("/usr") if sys.platform == "linux" else jdk.resolve() == jdk
            ),
            "invalid JDK",
        )
        javac, jar = (
            str(
                (jdk / "bin" / (name + (".exe" if sys.platform == "win32" else ""))).resolve(strict=True)
            )
            for name in ("javac", "jar")
        )
        target = ["--release", "17"]
        if sys.platform == "win32":
            # JDK 17 already targets this runtime. Avoid opening ct.sym under a
            # restricted profile; newer toolchains must not silently change APIs.
            release = (jdk / "release").read_text(encoding="utf-8").splitlines()
            require(
                any(s.startswith('JAVA_VERSION="17.') or s == 'JAVA_VERSION="17"' for s in release),
                "JDK 17 required",
            )
            target = ["-source", "17", "-target", "17"]
        flags = [
            "-J-XX:ActiveProcessorCount=2",
            "-J-Xmx256m",
            "-J-XX:-UsePerfData",
            "-J-Duser.home=" + str(cwd / "home"),
            "-J-Djava.io.tmpdir=" + str(cwd / "tmp"),
        ]
        commands = [
            [
                javac,
                *flags,
                "-proc:none",
                *target,
                "-encoding",
                "UTF-8",
                "-d",
                "classes",
                "@files.lst",
            ],
            [jar, *flags, "--create", "--file", "result.zip", "-C", "classes", "."],
        ]
    else:
        raise ValueError("unknown operation")
    return box, env, commands


def execute(box, env, commands, work, operation, manifest, stop, timeout):
    if operation == "java":
        (work / "classes").mkdir()
        sources = sorted(k for k in manifest if k.endswith(".java"))
        require(
            sources and all(not any(ch in k for ch in '\r\n\x00"\\') for k in sources),
            "bad java filenames",
        )
        (work / "files.lst").write_text("".join(f'"src/{name}"\n' for name in sources), encoding="utf-8")
    else:
        require(any(k.endswith(".py") for k in manifest), "no Python source")
    end = time.monotonic() + timeout
    for command in commands:
        if stop():
            return 130
        remaining = end - time.monotonic()
        if remaining <= 0:
            return 124
        rc = box.run(command, env, work / "job.log", stop, remaining)
        if rc != 0:
            return rc
    return 0
