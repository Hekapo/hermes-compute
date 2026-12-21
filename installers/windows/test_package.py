#!/usr/bin/env python3
"""Check the actual distributable, not source text or a placeholder EXE."""
import argparse
import hashlib
from pathlib import Path
import struct
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser()
parser.add_argument("exe", type=Path)
parser.add_argument("worker", type=Path)
parser.add_argument("sha256")
parser.add_argument("python_zip", type=Path)
ARGS = parser.parse_args()


class Distributable(unittest.TestCase):
    def package(self):
        self.assertTrue(ARGS.exe.is_file(), "The Windows installer has not been built")
        return ARGS.exe.read_bytes()

    def test_invite_is_a_separate_local_action(self):
        exe = self.package()
        self.assertTrue(b"ExportInvitation" in exe, "missing local invitation handler")
        for label in ("Создать приглашение", "--address", "--out", "invite", "--confirm"):
            self.assertTrue(label.encode("utf-16le") in exe, label)

    def test_local_network_announcement_is_explicit_and_scoped(self):
        exe = self.package()
        for label in ("Показать в сети", "--lan-offer", "._hermes-cmp._tcp.local"):
            self.assertTrue(label.encode("utf-16le") in exe, label)
        self.assertIn(b"DnsServiceRegister", exe)
        self.assertIn(b"DnsServiceDeRegister", exe)

    def test_confirmation_is_packaged_with_local_window(self):
        exe = self.package()
        for label in ("Запрос подключения", "pairing.txt", "Только наблюдение"):
            self.assertTrue(label.encode("utf-16le") in exe, label)
        for method in (b"PendingRequest", b"AnswerRequest"):
            self.assertIn(method, exe)

    def test_registration_lookup_is_available_after_reopen(self):
        exe = self.package()
        self.assertTrue(b"CurrentRegistration" in exe, "missing lookup on repeated launch")
        self.assertTrue("/select,".encode("utf-16le") in exe)

    def test_is_windows_gui_without_console(self):
        exe = self.package()
        self.assertEqual(exe[:2], b"MZ")
        at = struct.unpack_from("<I", exe, 60)[0]
        self.assertEqual(exe[at:at+4], b"PE\0\0")
        self.assertEqual(struct.unpack_from("<H", exe, at + 24 + 68)[0], 2)
        self.assertIn(b'level="asInvoker"', exe)
        self.assertNotIn(b'level="requireAdministrator"', exe)

    def test_pins_each_portable_python_file_by_official_zip(self):
        exe = self.package()
        self.assertEqual(hashlib.sha256(ARGS.python_zip.read_bytes()).hexdigest(),
                         "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964")
        with zipfile.ZipFile(ARGS.python_zip) as z:
            self.assertIsNone(z.testzip())
            lines = [f"{hashlib.sha256(z.read(name)).hexdigest()} {name}\n"
                     for name in sorted(z.namelist())]
        self.assertIn("".join(lines).encode("ascii"), exe)
        self.assertIn("python.exe", [line.split()[1] for line in lines])

    def test_embeds_pinned_original_payloads(self):
        exe = self.package()
        worker = ARGS.worker.read_bytes()
        self.assertEqual(hashlib.sha256(worker).hexdigest(), ARGS.sha256)
        with zipfile.ZipFile(ARGS.worker) as z:
            self.assertIsNone(z.testzip())
            self.assertIn("__main__.py", z.namelist())
        self.assertIn(worker, exe)
        self.assertIn((ROOT / "src/hermes_compute/worker/install_worker.py").read_bytes(), exe)
        self.assertIn(ARGS.sha256.encode("ascii"), exe)


if __name__ == "__main__":
    unittest.main(argv=[__file__], verbosity=2)
