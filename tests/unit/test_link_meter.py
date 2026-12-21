"""Exercise the explicit link meter without contacting any real device."""

import json
import subprocess as sp
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE / "src"))
from hermes_compute.controller import compute
from hermes_compute.network.routes import PROTOCOL, devices
from hermes_compute.common.wire import digest, packet, send

SIZE = 1 << 20
NONCE = "b" * 32


class RecordedUpload(BytesIO):
    def close(self):
        if not self.closed:
            self.written = self.getvalue()
        super().close()


class LinkMeter(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=BASE)))
        archive = root / "worker.pyz"
        compute.bundle(archive)
        self.worker = [sys.executable, "-ISB", str(archive)]
        result = sp.run([*self.worker, "init"], check=True, capture_output=True, timeout=5)
        registered = json.loads(result.stdout)["device"]
        registered.update(
            profile=dict(mode="monitor"),
            control=dict(state="active", revision="a" * 32),
            routes=[dict(name="overlay", alias="test-a"), dict(name="lan", alias="test-b")],
        )
        self.dev = devices(dict(devices=[registered]))[registered["id"]]
        self.root = root
        self.enterContext(patch("socket.gethostname", return_value=self.dev["host"] + "-client"))
        self.command = self.enterContext(patch.object(compute, "command", return_value=self.worker))

    def measure(self, route="lan", deadline=None):
        if deadline is None:
            deadline = time.monotonic() + 5
        meter = getattr(compute, "measure_link", None)
        self.assertTrue(callable(meter), "compute has no explicit link meter")
        return meter(self.dev, route, deadline=deadline)

    @contextmanager
    def simulated(self, *, ready=None, ack=None, payload=None, on_frame=None):
        """Script frames independently of the link implementation."""
        class Frames(BytesIO):
            def readline(self, *args):
                line = super().readline(*args)
                if on_frame is not None and line:
                    on_frame(json.loads(line)["kind"])
                return line

        frames = Frames()
        writer = RecordedUpload()
        if ready is None:
            ready = dict(kind="link-ready", version=1, size=SIZE)
        send(frames, **ready)
        if ack is not None:
            send(frames, kind="link-pong", nonce=NONCE)
            send(frames, **ack)
        if payload is not None:
            send(frames, kind="link-download", size=SIZE, sha256=digest(b"d" * SIZE))
            frames.write(payload)
        frames.seek(0)
        link = dict(route="lan", connect_ms=1234)

        @contextmanager
        def connect(_device, _route, _deadline):
            try:
                yield writer, frames, link
            finally:
                writer.close()

        with patch.object(compute, "connect", side_effect=connect) as opened, \
             patch("secrets.token_hex", return_value=NONCE), \
             patch("os.urandom", return_value=b"u" * SIZE):
            yield writer
        opened.assert_called_once()

    def test_active_monitor_measures_selected_route_without_writing(self):
        def state():
            return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None
                    for p in self.root.rglob("*")}

        before = state()
        result = self.measure()
        self.command.assert_called_once_with(self.dev, "lan")
        self.assertEqual(set(result), {"route", "connect_ms", "rtt_ms", "upload_mbps", "download_mbps", "bytes_each"})
        self.assertEqual(result["route"], "lan")
        for name in set(result) - {"route"}:
            self.assertIs(type(result[name]), int)
            self.assertGreaterEqual(result[name], 0)
        for name in ("upload_mbps", "download_mbps", "bytes_each"):
            self.assertGreater(result[name], 0)
        self.assertLessEqual(result["bytes_each"], 2 << 20)
        self.assertEqual(result["bytes_each"], SIZE)
        self.assertEqual(state(), before)

    def test_refuses_ineligible_device_or_route_before_contact(self):
        original = self.dev
        for change, route, reason in (
            (dict(control=dict(original["control"], state="paused")), "lan", "not active"),
            (dict(control=dict(original["control"], state="pending")), "lan", "not active"),
            (dict(routes=[dict(name="lan", local=True)]), "lan", "local device"),
            (dict(host=original["host"] + "-client"), "lan", "local device"),
            (dict(owner=None), "lan", "registered worker"),
            ({}, "unknown", "route not registered"),
            ({}, None, "route not registered"),
        ):
            with self.subTest(change=change, route=route):
                self.dev = dict(original, **change)
                with self.assertRaisesRegex(ValueError, reason):
                    self.measure(route)
        self.command.assert_not_called()

    def test_expired_deadline_does_not_contact(self):
        with self.assertRaises(TimeoutError):
            self.measure(deadline=time.monotonic() - 1)
        self.command.assert_not_called()

    def test_deadline_after_pong_prevents_upload(self):
        now = 1.0

        def clock():
            return now

        def on_frame(kind):
            nonlocal now
            if kind == "link-pong":
                now = 3.0

        with self.simulated(ack=dict(kind="irrelevant"), on_frame=on_frame) as upload, \
             patch("time.monotonic", side_effect=clock):
            with self.assertRaises(TimeoutError):
                self.measure(deadline=2)
        stream = BytesIO(upload.written)
        self.assertEqual(packet(stream)["op"], "link-test")
        self.assertEqual(packet(stream)["kind"], "link-ping")
        self.assertEqual(stream.read(), b"")

    def test_worker_refuses_during_an_exclusive_operation(self):
        with sp.Popen(self.worker, stdin=sp.PIPE, stdout=sp.PIPE) as other:
            packet(other.stdout)
            send(other.stdin, op="link-test", owner=self.dev["owner"], version=1)
            self.assertEqual(packet(other.stdout)["kind"], "link-ready")
            try:
                with self.assertRaisesRegex(ValueError, "worker busy"):
                    self.measure()
                self.command.assert_called_once_with(self.dev, "lan")
            finally:
                other.stdin.close()
                other.wait(timeout=3)

    def test_worker_watchdog_releases_lock_if_client_never_finishes(self):
        with sp.Popen(self.worker, stdin=sp.PIPE, stdout=sp.PIPE) as stalled:
            try:
                send(stalled.stdin, op="link-test", owner=self.dev["owner"], version=1)
                self.assertEqual(stalled.wait(timeout=13), 2)
                self.assertEqual(packet(stalled.stdout)["kind"], "hello")
                self.assertEqual(packet(stalled.stdout)["kind"], "link-ready")
                self.assertEqual(stalled.stdout.read(), b"")
            finally:
                if stalled.poll() is None:
                    stalled.kill()
        self.assertEqual(self.measure()["bytes_each"], SIZE)

    def test_existing_handshake_rejects_wrong_worker_before_link_op(self):
        self.dev = dict(self.dev, owner="c" * 32)
        with self.assertRaisesRegex(ValueError, "unexpected peer: owner"):
            self.measure()
        self.command.assert_called_once()

    def test_plain_probe_has_unchanged_hello_and_probe_frames(self):
        request = BytesIO()
        send(request, op="probe", owner=self.dev["owner"])
        response = sp.run(self.worker, input=request.getvalue(), capture_output=True, check=True, timeout=5)
        stream = BytesIO(response.stdout)
        hello = packet(stream)
        self.assertEqual(set(hello), {"kind", "protocol", "owner", "pid", "started", "operations", "blocked",
                                     "windows_snapshot", "source_scopes", "fixed_operations", "host", "user", "os"})
        self.assertEqual(hello["protocol"], PROTOCOL)
        probe = packet(stream)
        self.assertEqual(set(probe), {"kind", "worker_time", "resources", "reasons", "attempts", "used",
                                     "operations", "limit", "reserve", "cache_limit"})
        self.assertEqual(probe["kind"], "probe")
        self.assertEqual(stream.read(), b"")

    def test_inventory_is_only_requested_by_monitor_or_model_probe(self):
        rows, errors = compute.probe_workers({'builder': self.dev}, monitor=True)
        self.assertFalse(errors)
        self.assertIs(type(rows['builder']['hermes_detected']), bool)
        dev = dict(self.dev, profile=dict(mode='compute'))
        rows, errors = compute.probe_workers({'builder': dev})
        self.assertFalse(errors)
        self.assertNotIn('hermes_detected', rows['builder'])
        rows, errors = compute.probe_workers({'builder': dev}, inventory=True)
        self.assertFalse(errors)
        self.assertIs(type(rows['builder']['hermes_detected']), bool)

    def test_old_worker_refuses_before_synthetic_bytes(self):
        with self.simulated(ready=dict(kind="error", reason="ValueError")) as upload:
            with self.assertRaisesRegex(ValueError, "incompatible worker link test"):
                self.measure()
        stream = BytesIO(upload.written)
        self.assertEqual(packet(stream)["op"], "link-test")
        self.assertEqual(stream.read(), b"")

    def test_receipt_must_match_size_hash_and_valid_receive_time(self):
        ack = dict(kind="link-uploaded", size=SIZE, sha256=digest(b"u" * SIZE), elapsed_ns=100_000_000)
        for key, wrong in (("size", SIZE + 1), ("sha256", "0" * 64), ("elapsed_ns", 0), ("elapsed_ns", True)):
            with self.subTest(key=key, wrong=wrong), self.simulated(ack=dict(ack, **{key: wrong})):
                with self.assertRaisesRegex(ValueError, "invalid link upload receipt"):
                    self.measure()

    def test_size_and_checksum_in_download_must_match_actual_bytes(self):
        ack = dict(kind="link-uploaded", size=SIZE, sha256=digest(b"u" * SIZE), elapsed_ns=100_000_000)
        for payload, error in ((b"d" * (SIZE - 1), EOFError), (b"e" * SIZE, ValueError),
                               (b"d" * SIZE + b"!", ValueError)):
            with self.subTest(length=len(payload), error=error), self.simulated(ack=ack, payload=payload):
                with self.assertRaises(error):
                    self.measure()

    def test_worker_rejects_bad_upload_before_sending_download(self):
        good = b"u" * SIZE
        for size, payload in ((2 * SIZE, b""), (SIZE, good[:-1]), (SIZE, b"e" * SIZE), (SIZE, good + b"!")):
            with self.subTest(declared=size, actual=len(payload)):
                frames = BytesIO()
                send(frames, op="link-test", owner=self.dev["owner"], version=1)
                send(frames, kind="link-ping", nonce=NONCE)
                send(frames, kind="link-upload", size=size, sha256=digest(good))
                frames.write(payload)
                result = sp.run(self.worker, input=frames.getvalue(), capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 2)
                response = BytesIO(result.stdout)
                self.assertEqual([packet(response)["kind"] for _ in range(4)],
                                 ["hello", "link-ready", "link-pong", "error"])
                self.assertEqual(response.read(), b"")

    def test_rates_use_each_receiver_duration_and_not_connect_or_ping(self):
        ack = dict(kind="link-uploaded", size=SIZE, sha256=digest(b"u" * SIZE), elapsed_ns=100_000_000)
        with self.simulated(ack=ack, payload=b"d" * SIZE) as upload, \
             patch("time.monotonic_ns", side_effect=[100_000_000, 125_000_000, 800_000_000, 1_000_000_000]):
            result = self.measure()
        stream = BytesIO(upload.written)
        self.assertEqual(packet(stream), dict(op="link-test", version=1, owner=self.dev["owner"]))
        self.assertEqual(packet(stream), dict(kind="link-ping", nonce=NONCE))
        header = packet(stream)
        sent = stream.read()
        self.assertEqual(header, dict(kind="link-upload", size=SIZE, sha256=digest(sent)))
        self.assertEqual(sent, b"u" * SIZE)
        self.assertEqual(result, dict(route="lan", connect_ms=1234, rtt_ms=25, upload_mbps=84,
                                      download_mbps=42, bytes_each=SIZE))

    def test_stalled_worker_is_aborted_with_no_retry(self):
        hello = dict(kind="hello", protocol=PROTOCOL, pid=1, started=1, operations=[], blocked=[],
                     **{field: self.dev[field] for field in ("owner", "host", "user", "os")})
        script = "import sys, time; print(sys.argv[1], flush=True); sys.stdin.readline(); time.sleep(20)"
        self.command.return_value = [sys.executable, "-ISB", "-c", script, json.dumps(hello)]
        t0 = time.monotonic()
        with self.assertRaises(TimeoutError):
            self.measure(deadline=t0 + 0.4)
        self.assertLess(time.monotonic() - t0, 3)
        self.command.assert_called_once()


if __name__ == "__main__":
    unittest.main()
