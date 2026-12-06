#!/usr/bin/env python3
import tempfile
import unittest
from pathlib import Path

from core.tags import TagStore


class TagStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = TagStore(self.root)
        self.raw = self.root / "runtime" / "RAW.BIN"
        self.raw.parent.mkdir(parents=True, exist_ok=True)
        self.raw.write_bytes(b"x" * 32)
        self.job = dict(id="q-1", phases=[dict(phase="enqueued", at="t0")])

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_index_and_files(self):
        entry = self.store.record("devA", "0xdeadbe01", self.job,
                                  artifacts=[dict(path=str(self.raw), name="RAMCON.BIN",
                                                  kind="ramcon")],
                                  evidence={"markers": {"m": True}})
        self.assertEqual(entry["device_id"], "devA")
        self.assertEqual(entry["job_id"], "q-1")
        tag_dir = self.root / "artifacts" / "devA" / "0xdeadbe01"
        self.assertTrue((tag_dir / "RAMCON.BIN").is_file())
        self.assertTrue((tag_dir / "dump.bin").is_file())
        self.assertTrue((tag_dir / "evidence.json").is_file())
        self.assertTrue((tag_dir / "phase.log").is_file())
        names = {a["name"] for a in entry["artifacts"]}
        self.assertIn("dump.bin", names)
        self.assertIn("evidence.json", names)
        self.assertEqual(self.store.get("0xdeadbe01")["device_id"], "devA")
        self.assertIsNone(self.store.get("0xdeadbe01", "devB"))
        self.assertEqual(len(self.store.list(tag="0xdeadbe01")), 1)
        self.store.update("0xdeadbe01", verdict="PASS")
        self.assertEqual(self.store.get("0xdeadbe01")["verdict"], "PASS")

    def test_persisted_across_instances(self):
        self.store.record("devA", "0xdeadbe02", self.job)
        other = TagStore(self.root)
        self.assertIsNotNone(other.get("0xdeadbe02"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
