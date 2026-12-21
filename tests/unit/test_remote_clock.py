import argparse
import contextlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from hermes_compute.controller import compute
from hermes_compute.platform import meters


class ClockTests(unittest.TestCase):
    def probe(self, stamp, now):
        data = dict(kind="probe", resources=dict(sampled_at=stamp), worker_time=now)
        with (
            patch.object(compute, "connect", return_value=contextlib.nullcontext((None, None, {}))),
            patch.object(compute, "send"),
            patch.object(compute, "expect", return_value=data),
            patch.object(compute.time, "time", return_value=100),
            patch.object(compute.time, "monotonic", side_effect=[1.0, 2.0]),
        ):
            return compute.request(argparse.Namespace(action="probe", route=None), {"owner": "a" * 32})[
                "resources"
            ]["sampled_at"]

    def test_age_uses_dispatcher_clock_and_transit(self):
        for remote in (30, 170):
            self.assertEqual(self.probe(remote - 2, remote), 97)
            self.assertLess(self.probe(remote - 21, remote), 80)

    def test_does_not_make_invalid_reading_fresh(self):
        for stamp, now in [(101, 100), (None, 99), (1, True), (-1, 20), (1, float("nan"))]:
            with self.assertRaises(ValueError):
                self.probe(stamp, now)

    def test_cpu_fallback_when_formatted_counters_are_empty(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from pathlib import Path

        kernel = Mock()
        counter = iter([(40, 100, 25), (100, 180, 45)])

        def measure(*args):
            for ptr, value in zip(args, next(counter), strict=True):
                ptr._obj.value = value
            return 1

        kernel.GetSystemTimes.side_effect = measure
        out = {"cpu_pct": None}
        with (
            patch.object(meters, "_kernel32", return_value=kernel),
            patch.object(meters, "_system_dir", return_value=Path("C:/Windows/System32")),
            patch.object(
                meters.subprocess, "run", return_value=SimpleNamespace(stdout='{"cpu_pct":null}')
            ),
        ):
            meters._windows(out)
        self.assertEqual(out["cpu_pct"], 40)

    def test_windows_uses_native_counters_when_wmi_missing(self):
        self.assertIn("PerformanceCounterCategory", meters._PS)
        self.assertIn("Win32_Processor", meters._PS)


if __name__ == "__main__":
    unittest.main()
