import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.controller import compute
from hermes_compute.common.wire import digest, send


class Results(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.request = dict(attempt="a" * 32, snapshot="b" * 64, operation="pycheck", sent_bytes=8)
        self.receipt = dict(
            **self.request,
            status="done",
            exit=0,
            size=3,
            sha256=digest(b"zip"),
            log_size=0,
            log_sha256=digest(b""),
        )
        self.writer = io.BytesIO()

    def reply(self, override=None, clean=True):
        stream = io.BytesIO()
        send(stream, kind="result", receipt={**self.receipt, **(override or {})})
        stream.write(b"zip")
        if clean:
            send(stream, kind="clean", attempt=self.request["attempt"], clean=True)
        stream.seek(0)
        return compute.confirm(stream, self.writer, self.folder, self.request)

    def test_bad_output_never_acknowledged(self):
        for fields in [
            dict(attempt="c" * 32),
            dict(snapshot="c" * 64),
            dict(operation="java"),
            dict(status="done", exit=1),
            dict(sha256=digest(b"bad")),
            dict(sent_bytes=3),
            dict(log_sha256="0" * 64),
        ]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.reply(fields)
            self.assertEqual(self.writer.getvalue(), b"")
            self.assertEqual(list(self.folder.iterdir()), [])

    def test_refuse_external_link_before_read_or_ack(self):
        outside = self.folder / "control.txt"
        outside.write_bytes(b"zip")
        (self.folder / "result.zip").hardlink_to(outside)
        with self.assertRaises(ValueError):
            self.reply()
        self.assertEqual(self.writer.getvalue(), b"")

    def test_receipt_survives_lost_cleanup_response(self):
        with self.assertRaises(EOFError):
            self.reply(clean=False)
        self.assertEqual(json.loads((self.folder / "receipt.json").read_bytes()), self.receipt)
        self.assertEqual(json.loads(self.writer.getvalue())["op"], "ack")
        self.assertFalse((self.folder / "cleanup.json").exists())
        self.assertTrue(self.reply()["clean"])

    def test_recover_after_partial_write(self):
        stale = self.folder / "result.zip.part"
        stale.write_bytes(b"z")
        self.assertTrue(self.reply()["clean"])
        self.assertEqual(stale.read_bytes(), b"z")
        self.assertEqual((self.folder / "result.zip").read_bytes(), b"zip")


if __name__ == "__main__":
    unittest.main()
