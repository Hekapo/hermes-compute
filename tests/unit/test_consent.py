import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.worker import worker_main as worker


class LocalConsent(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name).resolve() / "Hermes Compute Worker"
        root = folder / "worker"
        root.mkdir(parents=True)
        (root / "worker.lock").write_bytes(b"0")
        self.enterContext(patch.object(worker, "ROOT", root))
        self.clock = self.enterContext(patch.object(worker.time, "time", return_value=1800000000))
        self.path = folder / "pairing.txt"
        self.request = dict(server="lab", route="cable", binding="b" * 32)
        self.policy = dict(owner="a" * 32, host="test")
        self.assertTrue(hasattr(worker, "local_consent"), "worker cannot request local approval")

    def check(self, **change):
        return worker.local_consent(dict(self.request, **change), self.policy)

    def answer(self, status):
        data = self.path.read_bytes()
        self.assertTrue(data.startswith(b"W\n"))
        self.path.write_bytes(status + data[1:])

    def test_wait_approve_consume_once(self):
        first = self.check()
        self.assertEqual(first["state"], "waiting")
        self.assertEqual(self.check(), first)
        self.assertNotIn(self.policy["owner"], self.path.read_text())
        ticket = first["ticket"]
        with self.assertRaises(ValueError):
            self.check(consume=ticket)
        self.answer(b"A")
        self.assertEqual(self.check(), dict(state="approved", ticket=ticket))
        with self.assertRaises(ValueError):
            self.check(consume="2" * 32)
        self.assertEqual(self.check(consume=ticket), dict(state="consumed", ticket=ticket))
        self.assertFalse(self.path.exists())
        with self.assertRaises(ValueError):
            self.check(consume=ticket)
        self.assertFalse(self.path.exists())

    def test_activation_cannot_create_or_replace_a_request(self):
        first = self.check()
        self.answer(b"A")
        self.assertEqual(self.check(peek="only"), dict(first, state="approved"))
        self.clock.return_value += 300
        with self.assertRaises(ValueError):
            self.check(peek="only")
        self.assertEqual(self.path.read_bytes()[:1], b"A")
        self.path.unlink()
        with self.assertRaises(ValueError):
            self.check(peek="only")
        self.assertFalse(self.path.exists())

    def test_denial_and_expiry_are_not_approvals(self):
        ticket = self.check()["ticket"]
        self.answer(b"D")
        self.assertEqual(self.check()["state"], "denied")
        self.assertFalse(self.path.exists())
        other = self.check()["ticket"]
        self.assertNotEqual(other, ticket)
        self.answer(b"A")
        self.clock.return_value += 300
        with self.assertRaises(ValueError):
            self.check(consume=other)
        self.assertEqual(self.check()["state"], "waiting")

    def test_change_never_inherits_a_decision(self):
        for change in (dict(server="other"), dict(binding="c" * 32), dict(route="radio"), {}):
            first = self.check()
            self.answer(b"A")
            if not change:
                self.policy["owner"] = "9" * 32
            with self.assertRaises(ValueError):
                self.check(consume=first["ticket"], **change)
            self.assertEqual(self.check(**change)["state"], "waiting")

    def test_refuse_arbitrary_fields_paths_and_links(self):
        for bad in (dict(path="file"), dict(route="bad\nname"), dict(binding="00"), dict(consume=None)):
            with self.assertRaises(ValueError):
                self.check(**bad)
        self.assertFalse(self.path.exists())
        self.path.write_bytes(b"not a request")
        with self.assertRaises(ValueError):
            self.check()
        self.assertEqual(self.path.read_bytes(), b"not a request")
        self.path.unlink()
        other = self.path.with_name("other")
        other.write_bytes(b"protected")
        self.path.hardlink_to(other)
        with self.assertRaises(ValueError):
            self.check()
        self.assertEqual(other.read_bytes(), b"protected")
