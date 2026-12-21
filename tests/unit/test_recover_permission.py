"""RED with the Stage B PermissionError frame; no compilation or live SSH."""

import argparse
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE / "src"))
from hermes_compute.controller import dispatch  # noqa: E402
from hermes_compute.controller import compute  # noqa: E402
from hermes_compute.common.wire import send  # noqa: E402


class _Claim:
    def __init__(self):
        self.renewed = 0

    def heartbeat(self, claim):
        assert claim["attempt"] == "a" * 32
        self.renewed += 1


class _Clock:
    def __init__(self):
        self.waits = []

    def wait(self, delay):
        self.waits.append(delay)
        return False


class RecoverBusyWindows(unittest.TestCase):
    def drive(self, reason, repeats=1):
        attempt = "a" * 32
        snapshot = "b" * 64
        owner = "c" * 32
        device = dict(
            id="pc",
            owner=owner,
            os="windows",
            host="TEST-WORKER",
            user="TestUser",
            python="C:/Python314/python.exe",
            root="C:/HCB-fixture",
            routes=[dict(name="lan", alias="pc")],
        )
        results = []
        proof = dict(
            attempt=attempt,
            snapshot=snapshot,
            operation="java",
            exit=0,
            status="done",
            size=3,
            sha256=compute.digest(b"jar"),
            log_size=0,
            log_sha256=compute.digest(b""),
            sent_bytes=42,
        )

        @contextmanager
        def connect(_device, route, _deadline):
            self.assertEqual((_device, route), (device, "lan"))
            out = io.BytesIO()
            inbound = io.BytesIO()
            if len(results) < repeats:
                send(inbound, kind="error", reason=reason)
            else:
                send(inbound, kind="result", receipt=proof)
                inbound.write(b"jar")
                send(inbound, kind="clean", attempt=attempt, clean=True)
            inbound.seek(0)
            try:
                yield out, inbound, dict(route=route)
            finally:
                results.append([json.loads(line) for line in out.getvalue().splitlines()])

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / attempt).mkdir()
            (path / attempt / "request.json").write_text(
                json.dumps(
                    dict(
                        device="pc",
                        owner=owner,
                        attempt=attempt,
                        snapshot=snapshot,
                        operation="java",
                        sent_bytes=42,
                        route="lan",
                        route_identity=compute.route_identity(device, "lan"),
                    )
                )
            )
            (path / attempt / "active.json").write_text(json.dumps(dict(attempt=attempt)))
            args = argparse.Namespace(output=path, operation="java", expected_snapshot=snapshot)
            board, lost = _Claim(), _Clock()
            with patch.object(compute, "connect", connect):
                try:
                    response = dispatch._recover(args, device, dict(attempt=attempt), board, lost)
                except (ValueError, RuntimeError) as exc:
                    return exc, results, lost.waits, board.renewed, None
            return (
                response,
                results,
                lost.waits,
                board.renewed,
                (path / attempt / "result.jar").read_bytes(),
            )

    def test_permission_error_recovers_same_windows_attempt(self):
        response, frames, waits, renewed, jar = self.drive("PermissionError")
        self.assertIsInstance(response, dict, str(response))
        self.assertEqual((response["attempt"], response["clean"], jar), ("a" * 32, True, b"jar"))
        self.assertEqual(waits, [1, 3])
        self.assertEqual(renewed, 2)
        self.assertEqual([[r["op"] for r in f] for f in frames], [["recover"], ["recover", "ack"]])
        self.assertTrue(all(r["attempt"] == "a" * 32 for f in frames for r in f))

    def test_windows_permission_error_does_not_repeat_run_when_budget_expires(self):
        response, frames, waits, renewed, jar = self.drive("PermissionError", repeats=3)
        self.assertIsInstance(response, RuntimeError)
        self.assertEqual(str(response), "delivery unknown")
        self.assertEqual((waits, renewed, jar), ([1, 3, 7], 3, None))
        self.assertEqual([[r["op"] for r in f] for f in frames], [["recover"]] * 3)

    def test_different_refusal_is_not_retried(self):
        response, frames, waits, renewed, jar = self.drive("ValueError")
        self.assertIsInstance(response, ValueError)
        self.assertEqual(str(response), "worker error: ValueError")
        self.assertEqual((waits, renewed, jar), ([1], 1, None))
        self.assertEqual([[r["op"] for r in f] for f in frames], [["recover"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
