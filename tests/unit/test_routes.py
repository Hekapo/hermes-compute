import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE / "src"))


def machine():
    return {
        "id": "builder",
        "owner": "a" * 32,
        "host": "pc",
        "user": "me",
        "os": "windows",
        "root": "C:/Compute",
        "python": "C:/Python314/python.exe",
        "routes": [{"alias": "wired", "name": "lan"}, {"alias": "wireless", "name": "wifi"}],
    }


class Routes(unittest.TestCase):
    def test_explicit_config_only(self):
        self.assertTrue((BASE / "src/hermes_compute/controller/compute.py").is_file(), "no controller yet")
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / "devices.json"
            file.write_text(json.dumps({"devices": [machine()]}))
            p = subprocess.run(
                [sys.executable, "-IB", BASE / "src/hermes_compute/controller/compute.py", "--config", file, "list"],
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(
                json.loads(p.stdout), [{"id": "builder", "os": "windows", "routes": ["lan", "wifi"]}]
            )
            self.assertEqual(list(Path(d).iterdir()), [file])

    def test_strict_identity(self):
        self.assertTrue((BASE / "src/hermes_compute/network/routes.py").is_file(), "no registry yet")
        from hermes_compute.network.routes import devices, validate_peer

        dev = devices({"devices": [machine()]})["builder"]
        peer = dict(
            host="pc", user="me", os="windows", owner="a" * 32, pid=100, started=3000, protocol=1
        )
        validate_peer(dev, peer)
        for k, bad in [
            ("owner", "b" * 32),
            ("user", "other"),
            ("host", "other"),
            ("os", "linux"),
            ("pid", False),
            ("started", 0),
            ("protocol", True),
        ]:
            with self.subTest(k=k), self.assertRaises(ValueError):
                validate_peer(dev, dict(peer, **{k: bad}))

    def test_untrusted_config(self):
        self.assertTrue((BASE / "src/hermes_compute/network/routes.py").is_file(), "no registry yet")
        from hermes_compute.network.routes import devices

        for key, bad in [
            ("root", "C:/"),
            ("root", "C:/tmp/../other"),
            ("root", "C:/%TMP%/x"),
            ("root", "C:/tmp&x"),
            ("python", "python -c whoami"),
            ("routes", []),
            ("id", "../a"),
            ("owner", ""),
            ("password", "fake"),
            ("routes", [{"alias": "-o", "name": "x"}]),
            ("routes", [{"alias": "a b", "name": "x"}]),
        ]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                devices({"devices": [dict(machine(), **{key: bad})]})
        with self.assertRaises(ValueError):
            devices({"devices": [machine(), dict(machine(), id="clone")]})

    def test_ssh_scope(self):
        self.assertTrue((BASE / "src/hermes_compute/network/routes.py").is_file(), "no registry yet")
        from hermes_compute.network.routes import command, devices

        dev = devices({"devices": [machine()]})["builder"]
        cmd = command(dev, "wifi")
        self.assertIn("StrictHostKeyChecking=yes", cmd)
        self.assertIn("BatchMode=yes", cmd)
        self.assertIn("ForwardAgent=no", cmd)
        self.assertIn("ControlPath=none", cmd)
        self.assertEqual(cmd[-2], "wireless")
        self.assertTrue(cmd[-1].endswith('worker.pyz"'))
        with self.assertRaises(ValueError):
            command(dev, "other")
        dev = devices(
            {"devices": [dict(machine(), os="linux", python="/usr/bin/python3", root="/srv/my build")]}
        )["builder"]
        self.assertIn("'/srv/my build/worker.pyz'", command(dev, "lan")[-1])

    def test_local_is_explicit(self):
        self.assertTrue((BASE / "src/hermes_compute/network/routes.py").is_file(), "no registry yet")
        from hermes_compute.network.routes import command, devices

        sample = dict(
            machine(),
            os="linux",
            python="/usr/bin/python3",
            root="/var/tmp/compute",
            routes=[dict(name="test", local=True)],
        )
        self.assertEqual(
            command(devices({"devices": [sample]})["builder"], "test")[0], "/usr/bin/python3"
        )
        sample["routes"] = [dict(name="test", local=True), dict(name="remote", alias="other")]
        with self.assertRaises(ValueError):
            devices({"devices": [sample]})


if __name__ == "__main__":
    unittest.main()
