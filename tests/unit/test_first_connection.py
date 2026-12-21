"""Owner-verified connection cards: no SSH configuration or network in this suite."""
import base64
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.controller import compute
from hermes_compute.controller import fleet
from hermes_compute.worker import install_worker as installer
from hermes_compute.network import routes


class FirstConnection(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        compute.save(self.root / "devices.json", {"devices": []})
        compute.save(self.root / "recipes.json", {})
        self.invite = self.root / "laptop.hc-connect"
        self.catalog = self.root / "trusted-workers.json"
        self.raw = dict(host="WORK-LAPTOP", os="windows", user="Tester", python="D:/Kit/runtime/python.exe",
                        root="D:/App/Hermes Compute Worker/worker")
        self.device = dict(self.raw, id="builder", routes=[dict(name="local", local=True)], owner="e" * 32)
        public = b"\0\0\0\x0bssh-ed25519\0\0\0 " + bytes(range(32))
        self.key = "ssh-ed25519 " + base64.b64encode(public).decode()
        self.card = dict(format="hc-connect-1", computer=self.raw, address="192.168.10.8", host_key=self.key,
                         installation=hashlib.sha256(self.device["owner"].encode()).hexdigest())

    def test_export_excludes_private_registration_and_ssh_comments(self):
        self.assertTrue(hasattr(installer, "connection_card"), "installer cannot export a public card")
        card = installer.connection_card(self.device, self.card["address"], self.key + " account@station")
        self.assertEqual(card, self.card)
        self.assertNotIn(self.device["owner"], json.dumps(card))
        for address in ("127.0.0.1", "0.0.0.0", "8.8.8.8", "host", "224.0.0.1"):
            with self.assertRaises(installer.Refused):
                installer.connection_card(self.device, address, self.key)

    def prepare(self):
        compute.save(self.invite, self.card)
        proof = hashlib.sha256(self.invite.read_bytes()).hexdigest()[:20]
        ask = Mock(side_effect=[str(self.invite), proof, ""])
        with patch.object(fleet.subprocess, "run", side_effect=AssertionError("offline only")):
            result = fleet.ssh_wizard(self.root, ask)
        self.assertNotIn(proof, str(ask.call_args_list))
        self.assertIn(self.raw["host"], str(ask.call_args))
        self.assertIn(self.card["address"], str(ask.call_args))
        return result

    def test_new_computer_no_alias_and_no_credential_copy(self):
        self.assertTrue(hasattr(fleet, "prepare_card"), "wizard still requires a private JSON and SSH alias")
        result = self.prepare()
        self.assertEqual(result["mode"], "monitor")
        self.assertEqual(json.loads((self.root / "devices.json").read_bytes())["devices"], [])
        [entry] = fleet.panel_options(self.root)["enrollments"]
        for item in (self.card["address"], self.key, self.device["owner"], self.card["installation"], self.raw["root"]):
            self.assertNotIn(item, json.dumps([result, entry]))
        with patch.object(compute, "identify", return_value="b" * 32), self.assertRaises(ValueError):
            fleet.import_staged(self.root, result["id"], entry["revision"])
        self.assertEqual(json.loads((self.root / "devices.json").read_bytes())["devices"], [])
        with patch.object(compute, "identify", return_value=self.device["owner"]):
            pending = fleet.import_staged(self.root, result["id"], entry["revision"])
        self.assertEqual(pending["state"], "pending")
        [dev] = json.loads((self.root / "devices.json").read_bytes())["devices"]
        self.assertEqual(dev["profile"], {"mode": "monitor", "protect_game": False, "protect_model": False})
        self.assertFalse(fleet.permitted(dev, "build", None))
        with self.assertRaises(ValueError):
            routes.command(dev, "lan")
        with compute.connection_command(dev, "lan") as cmd:
            self.assertIn("StrictHostKeyChecking=yes", cmd)
            self.assertIn("HostKeyAlgorithms=ssh-ed25519", cmd)
            self.assertIn("BatchMode=yes", cmd)
            self.assertIn("-F", cmd)
            self.assertEqual(cmd[-2], self.card["address"])
            [pin] = [Path(s.split("=", 1)[1]) for s in cmd if s.startswith("UserKnownHostsFile=")]
            self.assertEqual(pin.read_text(), self.card["address"] + " " + self.key + "\n")
            self.assertEqual(pin.stat().st_mode & 0o777, 0o600)
            config = subprocess.run([cmd[0], "-G", *cmd[1:-1]], capture_output=True, timeout=3, check=True)
            self.assertIn(b"hostname 192.168.10.8", config.stdout)
            self.assertIn(b"user Tester", config.stdout)
        self.assertFalse(pin.exists())

    def test_explicit_existing_profile_must_match_address_and_login(self):
        compute.save(self.invite, self.card)
        pin = hashlib.sha256(self.invite.read_bytes()).hexdigest()[:20]
        def prepare():
            ask = Mock(side_effect=[str(self.invite), "trusted-office", pin, ""])
            return fleet.ssh_wizard(self.root, ask, choose_profile=True)
        with patch.object(fleet.subprocess, "run", side_effect=AssertionError("no contact")):
            info = prepare()
        [entry] = fleet.panel_options(self.root)["enrollments"]
        with patch.object(compute, "identify", return_value=self.device["owner"]):
            fleet.import_staged(self.root, info["id"], entry["revision"])
        [dev] = json.loads((self.root / "devices.json").read_bytes())["devices"]
        with patch.object(compute.sp, "run") as config:
            for change in ("hostname 10.1.1.2", "user other", "port 2300"):
                rows = [r for r in ("hostname 192.168.10.8", "user Tester", "port 22") if r.split()[0] != change.split()[0]]
                config.return_value.stdout = ("\n".join([*rows, change])).encode()
                with self.assertRaises(ValueError), compute.connection_command(dev, "lan"):
                    self.fail("unexpected connection")
            config.return_value.stdout = b"hostname 192.168.10.8\nuser Tester\nport 22\n"
            with compute.connection_command(dev, "lan") as cmd:
                self.assertEqual(cmd[-2], "trusted-office")
                self.assertIn("StrictHostKeyChecking=yes", cmd)
                self.assertNotIn("-F", cmd)
                self.assertFalse(any(arg.startswith("UserKnownHostsFile=") for arg in cmd))
                self.assertEqual(config.call_args.args[0], ["ssh", "-G", "--", "trusted-office"])

    def test_unconfirmed_changed_or_invalid_card_never_publishes(self):
        self.assertTrue(hasattr(fleet, "prepare_card"), "public card not supported")
        compute.save(self.invite, self.card)
        proof = hashlib.sha256(self.invite.read_bytes()).hexdigest()[:20]
        for answers in ([None], [proof, None]):
            self.assertIsNone(fleet.ssh_wizard(self.root, Mock(side_effect=[str(self.invite), *answers])))
        with self.assertRaises(ValueError):
            fleet.ssh_wizard(self.root, Mock(side_effect=[str(self.invite), "f" * 20]))
        def change(*args):
            self.invite.write_bytes(b"{}")
            return ""
        replies = iter([str(self.invite), proof])
        with self.assertRaises(ValueError):
            fleet.ssh_wizard(self.root, lambda *args: change() if args[0] == "--question" else next(replies))
        for bad in (dict(address="8.8.8.8"), dict(address="localhost"), dict(owner="unexpected"),
                    dict(host_key=self.key + "\nother"), dict(host_key="ssh-ed25519 AAAA"),
                    dict(computer=dict(self.raw, user="-oFoo")), dict(computer=dict(self.raw, root="C:/Else")),
                    dict(computer=dict(self.raw, python="D:/App/other.exe")), dict(installation="short")):
            self.invite.unlink()
            self.invite.write_text(json.dumps(dict(self.card, **bad)))
            with self.assertRaises(ValueError):
                fleet.ssh_wizard(self.root, Mock(side_effect=[str(self.invite), hashlib.sha256(self.invite.read_bytes()).hexdigest()[:20], ""]))
        self.assertFalse(self.catalog.exists())
