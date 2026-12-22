"""Run only the local Compute Kanban tests, inside an offline mount namespace."""

import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = Path(os.environ["COMPUTE_HERMES_SRC"]).resolve(strict=True)
VENV = Path(os.environ["COMPUTE_HERMES_VENV"]).resolve(strict=True)
PY = VENV / "bin/python"


def main():
    if not (sys.flags.isolated and sys.flags.dont_write_bytecode and __debug__):
        raise SystemExit("Run with python3 -IB")
    for leaf in (".hermes", ".git"):
        if not (SRC / leaf).is_dir():
            raise SystemExit(
                f"COMPUTE_HERMES_SRC must be a full Hermes checkout containing a {leaf} "
                "directory (a linked git worktree, where .git is a file, will not work)"
            )
    os.umask(0o077)
    files = [
        Path(__file__).resolve(),
        ROOT / "tests/e2e/kanban_live.py",
        ROOT / "src/hermes_compute/controller/compute_kanban.py",
        ROOT / "src/hermes_compute/controller/dispatch.py",
        *(
            SRC / "hermes_cli" / x
            for x in ("kanban_db.py", "kanban_db_connect.py", "kanban_db_dispatch.py")
        ),
    ]

    def fingerprints():
        return [
            (p.name, hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "absent")
            for p in files
        ]

    review = sys.argv[1:] == ["--review"]
    if review:
        files.extend([ROOT / "tests/e2e/review_live.py", ROOT / "plugins/hermes-compute/__init__.py", ROOT / "src/hermes_compute/agents/agent_runs.py"])
    panel = sys.argv[1:] == ["--panel"]
    if panel:
        files.extend(
            [ROOT / "tests/e2e/panel_live.py", ROOT / "plugins/hermes-compute/dashboard/plugin_api.py", ROOT / "src/hermes_compute/controller/fleet.py"]
        )
    before = fingerprints()
    test_cmd = [str(PY), "-IB", "/code/tests/e2e/kanban_live.py", "-v", *sys.argv[1:]]
    with tempfile.TemporaryDirectory(prefix="compute-kanban-") as temp:
        work = Path(temp)
        for leaf in ("home", "profile", "kanban-home", "tmp", "cache", "runtime"):
            (work / leaf).mkdir(mode=0o700)
        cmd = [
            "/usr/bin/bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--ro-bind",
            str(SRC),
            "/src",
            "--tmpfs",
            "/src/.hermes",
            "--remount-ro",
            "/src/.hermes",
            "--tmpfs",
            "/src/.git",
            "--remount-ro",
            "/src/.git",
            "--ro-bind",
            str(ROOT),
            "/code",
            "--bind",
            temp,
            "/qa",
            "--chdir",
            "/qa",
        ]
        for p in (
            "/usr",
            "/bin",
            "/lib",
            "/lib64",
            "/etc/passwd",
            "/etc/group",
            str(VENV),
            str(PY.resolve(strict=True).parents[1]),
        ):
            cmd += ["--ro-bind", p, p]
        if panel or review:
            suite = "review_live.py" if review else "panel_live.py"
            test_cmd = [str(PY), "-IB", "/code/tests/e2e/" + suite]
            # Even an attempted probe must never launch a real SSH client in this suite.
            cmd += ["--ro-bind", "/usr/bin/false", "/usr/bin/ssh"]
            # Hermes production editable install looks up packages at this path.
            if (VENV.parent / "workspace/hermes_cli").is_dir():
                cmd += ["--ro-bind", str(SRC), str(VENV.parent / "workspace")]
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/qa/home",
            "HERMES_HOME": "/qa/profile",
            "HERMES_KANBAN_HOME": "/qa/kanban-home",
            "HERMES_RUNTIME_DIR": "/qa/runtime",
            "TMPDIR": "/qa/tmp",
            "XDG_CACHE_HOME": "/qa/cache",
            "XDG_CONFIG_HOME": "/qa/home",
            "XDG_DATA_HOME": "/qa/home",
            "XDG_STATE_HOME": "/qa/home",
            "HERMES_KANBAN_BUSY_TIMEOUT_MS": "150",
            "LANG": "C.UTF-8",
            "TZ": "UTC",
            "COMPUTE_QA_OUTER_NETNS": os.readlink("/proc/self/ns/net"),
            "COMPUTE_QA_OUTER_PROFILE": str(Path.home() / ".hermes"),
        }
        for k, v in env.items():
            cmd += ["--setenv", k, v]
        cmd += ["--remount-ro", "/", "--", *test_cmd]
        core = min(os.sched_getaffinity(0))
        try:
            res = subprocess.run(
                ["/usr/bin/taskset", "-c", str(core), "/usr/bin/nice", "-n", "19", *cmd],
                env={"PATH": "/usr/bin:/bin"},
                capture_output=True,
                timeout=18,
            )
            status, out = res.returncode, res.stderr + res.stdout
        except subprocess.TimeoutExpired as exc:
            status, out = 124, (exc.stderr or b"") + (exc.stdout or b"") + b"\nTest timeout\n"
        default_db_absent = not any(work.rglob("kanban.db"))
    preserved = before == fingerprints()
    cleaned = not work.exists()
    if not (default_db_absent and preserved and cleaned) and status == 0:
        status = 1
    print(out.decode("utf-8", errors="replace").rstrip())
    print(
        f"cleanup={cleaned}; inputs_unchanged={preserved}; default_db_absent={default_db_absent}; exit={status}"
    )
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(main())
