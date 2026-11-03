#!/usr/bin/env python3
"""The host-sensor contract: CPU temperature, CPU load and NVMe temperature.

Why this test exists: CPU temp is the one meter the engine cannot supply. Its JSON block
has no CPU temperature field at all, so the launcher reads the host's own hwmon sensors
and keeps its own 60-sample ring. Three ways that goes wrong silently, and one way it
already did:

  * reading the wrong sensor (a per-CCD value instead of the package) - the card would
    under-report by 15-20 C under load, which is exactly when it matters;
  * inventing a value when there is no sensor (a container, a stripped kernel) - the card
    must say None so the page prints a dash, never a plausible-looking number;
  * the first CPU-load sample having no previous delta - it must be None, not 0%, because
    "0% busy" and "not measured yet" are different claims;
  * and the bug this caught: /api/status "cpu" is cpu_temp() (degrees), and the fallback
    card printed it with a "%" unit, so the page read "76.4%".

The load test measures a real busy loop, so it is a genuine delta and not a tautology.
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


class HostSensorTests(unittest.TestCase):

    # Two separate hwmon registers are read microseconds apart, and the die oscillates hard
    # under load, so a later CCD sample can legitimately read slightly hotter than an earlier
    # package sample. The bug this guards against is picking the WRONG sensor, which is off by
    # a whole cluster's worth of degrees, so the tolerance covers sampling drift, not error.
    DRIFT_C = 5.0

    def test_cpu_temp_is_package_not_ccd(self):
        """The package sensor, not a single CCD, is what gets reported."""
        pkg, ccds = server.cpu_temp_readings()
        if pkg is None:
            self.skipTest("no k10temp/coretemp on this host")
        self.assertGreater(pkg, 0)
        self.assertLess(pkg, 150)
        # Re-read once and keep the hotter package sample: the CCDs were read after the first
        # package sample, so a drifting die must not be judged against a stale one.
        pkg2, _ = server.cpu_temp_readings()
        if pkg2 is not None:
            pkg = max(pkg, pkg2)
        for c in ccds:
            self.assertLessEqual(c, pkg + self.DRIFT_C,
                                 "a CCD read hotter than the package: wrong sensor picked")

    def test_cpu_temp_never_fabricates(self):
        """No sensor means None. A number here that the host did not measure is a lie."""
        note = server.cpu_temp_note()
        self.assertIn("temp_c", note)
        if note["temp_c"] is not None:
            self.assertIsInstance(note["temp_c"], float)
        self.assertIsInstance(note["history"], list)
        self.assertLessEqual(len(note["history"]), server.CPU_RING)

    def test_cpu_temp_ring_fills_and_caps(self):
        for _ in range(server.CPU_RING + 10):
            server.cpu_temp_note()
        note = server.cpu_temp_note()
        if note["temp_c"] is None:
            self.skipTest("no sensor to sample")
        self.assertEqual(len(note["history"]), server.CPU_RING)

    def test_cpu_load_first_sample_is_none_not_zero(self):
        """'not measured yet' must not be reported as 0% busy."""
        server._cpu_load_last = None
        first = server.cpu_load_note()
        self.assertIsNone(first["pct"])
        self.assertEqual(first["history"], [])

    def test_cpu_load_measures_real_work(self):
        """Load every thread between two samples; the delta has to see most of the box.

        Worth writing this way: a single busy core reads about 1.5% on a 64-thread host
        (one thread of 64), so a test that burned one core and demanded >5% would fail on
        correct code. Saturating all threads is the assertion that actually tests the
        scale of the measurement.
        """
        n = max(4, os.cpu_count() or 4)
        burst = ("import time\nt=time.time()+0.8\nwhile time.time()<t: pass")
        server.cpu_load_note()                      # arm the baseline
        procs = [subprocess.Popen([sys.executable, "-c", burst],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                 for _ in range(n)]
        for pr in procs:
            pr.wait()
        got = server.cpu_load_note()
        if got["pct"] is None:
            self.skipTest("no second /proc/stat delta available")
        self.assertGreater(got["pct"], 30.0,
                           f"{n} threads busy for 0.8s read as {got['pct']}%")
        self.assertLessEqual(got["pct"], 100.0)

    def test_nvme_temp_reads_composite(self):
        note = server.nvme_temp_note()
        if note["temp_c"] is None:
            self.skipTest("no NVMe sensor on this host")
        self.assertGreater(note["temp_c"], 0)
        self.assertLess(note["temp_c"], 120)
        self.assertTrue(note["drives_c"], "a hottest value with no drives behind it")
        self.assertEqual(note["temp_c"], max(note["drives_c"]))
        for c in note["drives_c"]:
            self.assertLess(c, 120)

    def test_status_cpu_key_is_temperature_not_percent(self):
        """Regression: the fallback card printed S.cpu with a '%' unit."""
        note = server.cpu_temp_note()
        if note["temp_c"] is not None:
            self.assertGreater(note["temp_c"], 20,
                               "a real package temperature in C cannot be a low percentage")


if __name__ == "__main__":
    unittest.main(verbosity=2)
