"""Local acceptance with two real Linux workers. Not a multi-host scheduling test.

Use python3 -IB tests/e2e/workers_live.py on an idle Linux test host. The direct
local transport below is intentionally not an automatic dispatcher candidate.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE / "src"))
from hermes_compute.controller import compute  # noqa: E402
from hermes_compute.controller import dispatch as d  # noqa: E402
from hermes_compute.platform import meters  # noqa: E402
from hermes_compute.projects import projects  # noqa: E402
from hermes_compute.projects import snapshot  # noqa: E402
from hermes_compute.network.routes import devices  # noqa: E402


def main():
    if not (
        sys.platform == "linux" and sys.flags.isolated and sys.flags.dont_write_bytecode and __debug__
    ):
        raise RuntimeError("use python3 -IB on Linux")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="hc-workers-") as tmp:
        base = Path(tmp)
        root = base / "ctl"
        project = base / "src"
        store = base / "snapshots"
        for directory in (root, project, store):
            directory.mkdir(mode=0o700)
        assert not meters.reasons(meters.sample(root)), "host not idle or metrics unavailable"
        (root / "recipes.json").write_text("{}")
        archive = base / "worker.pyz"
        pin = compute.bundle(archive)["sha256"]
        names = ("one", "two")

        def installer(name, action, *args):
            cmd = [
                sys.executable,
                "-ISB",
                BASE / "src/hermes_compute/worker/install_worker.py",
                action,
                "--root",
                base / name,
                "--sha256",
                pin,
                *args,
            ]
            result = subprocess.run(cmd, capture_output=True, timeout=10)
            assert result.returncode == 0, (action, result.returncode)

        rows = []
        for name in names:
            registration = base / (name + ".json")
            installer(
                name,
                "install",
                "--archive",
                archive,
                "--registration-out",
                registration,
                "--operations",
                "py-test,pycheck",
            )
            device = json.loads(registration.read_bytes())["device"]
            device["id"] = name
            rows.append(device)
        config = dict(devices=rows)
        (root / "devices.json").write_text(json.dumps(config))
        registry = devices(config)
        assert registry["one"]["host"] == registry["two"]["host"]
        assert compute.select_worker(registry, "pycheck", "a" * 64)["selected"] is None
        (project / "demo.py").write_text("answer = 42\n")
        options = SimpleNamespace(
            name="version1",
            device=["one"],
            include=["demo.py"],
            operation="pycheck",
            root=root,
            project=project,
            store=store,
            base=None,
        )
        plan = projects.plan(options)
        options.confirm = plan["confirmation"]
        projects.publish(options)
        rule, _ = d.recipe(root, "version1")
        (project / "demo.py").write_text("invalid code!\n")
        request = SimpleNamespace(
            action="run",
            route=None,
            operation="pycheck",
            include=rule["include"],
            expected_snapshot=rule["snapshot"],
            project=Path(rule["project"]),
            output=base / "version",
        )
        result = compute.request(request, registry["one"])
        assert result["status"] == "done" and result["clean"]
        with zipfile.ZipFile(request.output / result["attempt"] / "result.zip") as z:
            assert z.namelist() == ["demo.pyc"] and z.testzip() is None
        print("approved version compiled after original source changed", flush=True)

        def execute(name):
            source = project / ("test_" + name + ".py")
            source.write_text(
                'import time, unittest\nclass Run(unittest.TestCase):\n def test_execution(self):\n  begin=time.monotonic_ns()\n  time.sleep(1.5)\n  print("WITNESS '
                + name
                + '",begin,time.monotonic_ns())\n'
            )
            files = [source.name]
            digest = snapshot.key(snapshot.collect(project, files)[0])
            args = SimpleNamespace(
                action="run",
                route=None,
                operation="py-test",
                project=project,
                output=base / "out" / name,
                include=files,
                expected_snapshot=digest,
            )
            row = compute.request(args, registry[name])
            assert row["status"] == "done" and row["clean"]
            path = args.output / row["attempt"]
            report = (path / "test-report.txt").read_bytes()
            assert hashlib.sha256(report).hexdigest() == row["sha256"]
            assert json.loads((path / "request.json").read_bytes())["device"] == name
            matches = re.findall(rb"WITNESS " + name.encode() + rb" (\d+) (\d+)", report)
            assert len(matches) == 1
            return tuple(map(int, matches[0]))

        with ThreadPoolExecutor(max_workers=2) as pool:
            times = list(pool.map(execute, names))
        overlap = min(t[1] for t in times) - max(t[0] for t in times)
        assert overlap > 0
        for name in names:
            assert not list((base / name / "data/jobs").iterdir())
            installer(name, "verify")
            installer(name, "uninstall", "--confirm")
            assert not (base / name).exists()
    assert not base.exists()
    print("PASS: two local workers, overlap_ms", overlap // 1000000, "verified, clean and uninstalled")


if __name__ == "__main__":
    main()
