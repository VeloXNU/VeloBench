#!/usr/bin/env python3
import tempfile
import unittest
from pathlib import Path

from core.device_state import DeviceStateStore, StateError


class DeviceStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeviceStateStore(Path(self.tmp.name), "devA")

    def tearDown(self):
        self.tmp.cleanup()

    def test_initial_absent(self):
        snap = self.store.snapshot()
        self.assertEqual(snap["state"], "absent")
        self.assertEqual(snap["events"], [])

    def test_worker_event_fields(self):
        data = self.store.write("fastboot", event="usb_attached",
                                action="auto_reset_fastboot",
                                vidpid="18d1:d00d", serial="TESTDEV01",
                                at="2026-11-30T09:00:00+0800", source="worker")
        self.assertEqual(data["state"], "fastboot")
        self.assertEqual(data["vidpid"], "18d1:d00d")
        self.assertEqual(data["serial"], "TESTDEV01")
        self.assertEqual(data["last_action"], "auto_reset_fastboot")
        snap = self.store.snapshot()
        self.assertEqual(snap["state"], "fastboot")
        self.assertEqual(snap["at"], "2026-11-30T09:00:00+0800")
        self.assertEqual(snap["vidpid"], "18d1:d00d")
        self.assertEqual(len(snap["events"]), 1)
        event = snap["events"][0]
        for key in ("at", "from_state", "state", "event", "action", "source"):
            self.assertIn(key, event)

    def test_no_transition_constraint(self):
        # worker may report any known state; the service does not enforce a graph
        for state in ("edl", "fastboot", "booting", "edl_stuck", "android",
                      "needs_physical", "absent", "fastboot"):
            self.store.write(state, event="reported")
        snap = self.store.snapshot()
        self.assertEqual(snap["state"], "fastboot")
        self.assertGreaterEqual(len(snap["events"]), 8)

    def test_unknown_state_rejected(self):
        with self.assertRaises(StateError):
            self.store.write("flying")
        self.assertEqual(self.store.snapshot()["state"], "absent")

    def test_events_trimmed(self):
        for i in range(60):
            self.store.write("fastboot", event="e%d" % i)
        snap = self.store.snapshot()
        self.assertLessEqual(len(snap["events"]), 50)
        self.assertEqual(snap["events"][-1]["event"], "e59")

    def test_persistence_reload(self):
        self.store.write("fastboot", event="persist", vidpid="v:1")
        other = DeviceStateStore(Path(self.tmp.name), "devA")
        snap = other.snapshot()
        self.assertEqual(snap["state"], "fastboot")
        self.assertEqual(snap["vidpid"], "v:1")

    def test_needs_physical_flag(self):
        self.store.write("needs_physical", event="manual needed", action="notify")
        snap = self.store.snapshot()
        self.assertTrue(snap["needs_physical"])
        self.store.write("fastboot", event="physical reboot", needs_physical=False)
        self.assertFalse(self.store.snapshot()["needs_physical"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
