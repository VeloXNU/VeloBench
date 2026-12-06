#!/usr/bin/env python3
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from core.queue import DeviceQueue, QueueError, priority_band


def make_image(root: Path, name="wrapped.img") -> Path:
    wrapped = root / "evidence" / "wrapped"
    wrapped.mkdir(parents=True, exist_ok=True)
    image = wrapped / name
    image.write_bytes(b"image")
    (wrapped / "guard-manifest.json").write_text(json.dumps(
        dict(constants=dict(WDT_BARK_MS=30000, WDT_BITE_MS=45000))))
    return image


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.image = make_image(self.root)
        self.sha = hashlib.sha256(self.image.read_bytes()).hexdigest()
        self.q = DeviceQueue(self.root, "devA", ttl_s=2)

    def tearDown(self):
        self.tmp.cleanup()

    def enq(self, tag, priority=20, **kw):
        payload = dict(line="B", agent="t", image=str(self.image), run_tag=tag,
                       priority=priority, identity=dict(device_id="devA", serial="S-A",
                                                        vidpid="1:2"), **kw)
        return self.q.enqueue(payload)

    def test_priority_bands(self):
        for value, band in ((0, "urgent"), (9, "urgent"), (10, "A"),
                            (20, "B"), (50, "normal")):
            self.assertEqual(priority_band(value), band)
        with self.assertRaises(QueueError):
            self.enq("0xdeadbe10", 100)

    def test_priority_insert_only_pending(self):
        running = self.enq("0xdeadbe11", 20)
        self.q.claim(running["id"], "worker")
        urgent = self.enq("0xdeadbe12", 1)
        self.assertEqual(self.q.get(running["id"])["status"], "running")
        self.assertEqual(self.q.next_job()["id"], urgent["id"])
        jobs = self.q.list()["jobs"]
        self.assertEqual(jobs[0]["id"], running["id"])

    def test_fifo_same_priority(self):
        self.q.pause("test")
        a = self.enq("0xdeadbe13", 20)
        b = self.enq("0xdeadbe14", 20)
        self.q._state["jobs"][a["id"]]["created_at"] = "2026-01-01T00:00:01+0800"
        self.q._state["jobs"][b["id"]]["created_at"] = "2026-01-01T00:00:02+0800"
        self.q.unpause()
        self.assertEqual(self.q.next_job()["id"], a["id"])

    def test_no_preempt(self):
        self.enq("0xdeadbe15")
        with self.assertRaises(QueueError) as ctx:
            self.q.enqueue(dict(line="B", agent="t", image=str(self.image),
                                run_tag="0xdeadbe16", preempt=True))
        self.assertEqual(ctx.exception.code, 400)

    def test_state_machine_and_lock_release(self):
        job = self.enq("0xdeadbe17", parser=None)
        self.q.claim(job["id"], "w")
        with self.assertRaises(QueueError):
            self.q.result(job["id"], "w", "cancelled", {})
        done = self.q.result(job["id"], "w", "done", dict(
            evidence=dict(markers={"N01BOOT6.id5": False}, boot6_id5=1, thread_continue=True,
                          dump=dict(ok=True, size=2 * 1024 * 1024)),
            dump=dict(ok=True, size=2 * 1024 * 1024), parser_ok=False, post_state="fastboot"))
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["verdict"], "INCONCLUSIVE")
        self.assertIsNone(self.q.lock_info())

    def test_device_stuck_pauses(self):
        job = self.enq("0xdeadbe18")
        self.q.claim(job["id"], "w")
        out = self.q.result(job["id"], "w", "device_stuck", {"summary": "android"})
        self.assertEqual(out["status"], "device_stuck")
        self.assertTrue(self.q._state["paused"])

    def test_post_state_bad_pauses(self):
        job = self.enq("0xdeadbe19")
        self.q.claim(job["id"], "w")
        out = self.q.result(job["id"], "w", "done", dict(
            evidence=dict(markers={"N01BOOT6.id5": True, "thread_continue": True},
                          boot6_id5=1, thread_continue=True,
                          dump=dict(ok=True, size=2 * 1024 * 1024)),
            dump=dict(ok=True, size=2 * 1024 * 1024), post_state="edl"))
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["verdict"], "ERROR")
        self.assertTrue(self.q._state["paused"])

    def test_identity_mismatch(self):
        job = self.enq("0xdeadbe1a")
        with self.assertRaises(QueueError) as ctx:
            self.q.claim(job["id"], "w", identity=dict(device_id="devA", serial="WRONG",
                                                       vidpid="1:2"))
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(ctx.exception.__class__.__name__, "QueueError")

    def test_ttl_reclaim(self):
        job = self.enq("0xdeadbe1b")
        self.q.claim(job["id"], "dead")
        lock = self.q.lock_info()
        lock["heartbeat_ts"] = 0
        self.q._write_lock_locked(lock)
        self.q.reclaim_stale()
        self.assertIsNone(self.q.lock_info())
        self.assertEqual(self.q.get(job["id"])["status"], "pending")

    def test_two_devices_isolated(self):
        q2 = DeviceQueue(self.root, "devB", ttl_s=2)
        a = self.enq("0xdeadbe1c")
        self.assertEqual(q2.list()["jobs"], [])
        self.assertIsNone(q2.get(a["id"]))
        b = q2.enqueue(dict(line="B", agent="t", image=str(self.image),
                            run_tag="0xdeadbe1d", identity=dict(device_id="devB")))
        self.assertIsNone(self.q.get(b["id"]))
        self.assertTrue((self.root / "runtime" / "devices" / "devA").is_dir())
        self.assertTrue((self.root / "runtime" / "devices" / "devB").is_dir())


if __name__ == "__main__":
    unittest.main(verbosity=2)
