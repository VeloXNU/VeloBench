"""Tests for QcomXnuUsbDebug (1209:316d) identification and CDC ACM capture."""
from __future__ import annotations

import json
import os
import pty
import sys
import tempfile
import time
import unittest
from pathlib import Path

PLUGBENCH_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGBENCH_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGBENCH_ROOT))

from devices.qvanise.adapter import QvaniseAdapter, load_config
from devices.qvanise.usb_capture import UsbLogCapture
from devices.qvanise.worker import StateWorker


def _write_usb_node(sysfs_root: Path, node: str, vid: str, pid: str,
                    serial: str | None, tty_name: str | None = None) -> None:
    ndir = sysfs_root / node
    ndir.mkdir(parents=True, exist_ok=True)
    (ndir / "idVendor").write_text(vid + "\n")
    (ndir / "idProduct").write_text(pid + "\n")
    (ndir / "busnum").write_text("4\n")
    (ndir / "devnum").write_text("12\n")
    if serial is not None:
        (ndir / "serial").write_text(serial + "\n")
    if tty_name is not None:
        (ndir / f"{node}:1.1" / "tty" / tty_name).mkdir(parents=True, exist_ok=True)


class UsbCaptureTest(unittest.TestCase):
    def test_adapter_identifies_usb_debug_on_companion_usb2_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / "sysfs"
            _write_usb_node(sysfs, "3-1", "1209", "316d", "QcomXnuUsbDebug", tty_name="ttyACM0")
            cfg = load_config()
            adapter = QvaniseAdapter(cfg, sysfs_root=sysfs, dry_run=True)
            ident = adapter.identify()
            self.assertEqual(ident["state"], "usb_debug")
            self.assertEqual(ident["vidpid"], "1209:316d")
            self.assertEqual(ident["tty"], "/dev/ttyACM0")
            self.assertEqual(ident["node"], "3-1")

    def test_adapter_identifies_usb_debug_on_allowed_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / "sysfs"
            _write_usb_node(sysfs, "4-1", "1209", "316d", "QcomXnuUsbDebug", tty_name="ttyACM0")
            cfg = load_config()
            adapter = QvaniseAdapter(cfg, sysfs_root=sysfs, dry_run=True)
            ident = adapter.identify()
            self.assertEqual(ident["state"], "usb_debug")
            self.assertEqual(ident["vidpid"], "1209:316d")
            self.assertEqual(ident["tty"], "/dev/ttyACM0")
            self.assertEqual(ident["serial_hint"], "QcomXnuUsbDebug")

    def test_adapter_ignores_usb_debug_on_wrong_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / "sysfs"
            _write_usb_node(sysfs, "1-2", "1209", "316d", "QcomXnuUsbDebug", tty_name="ttyACM0")
            cfg = load_config()
            adapter = QvaniseAdapter(cfg, sysfs_root=sysfs, dry_run=True)
            ident = adapter.identify()
            self.assertEqual(ident["state"], "absent")

    def test_usb_log_capture_reads_pty_stream(self):
        master, slave = pty.openpty()
        slave_path = os.ttyname(slave)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                out_path = Path(tmp) / "usb-kernel.log"
                os.write(master, b"QCOM XNU USB CDC ACM v1\n")
                cap = UsbLogCapture(slave_path, out_path)
                cap.start()
                os.write(master, b"kprintf initialized\nQCOM WORKER active\n")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if out_path.is_file() and b"QCOM WORKER active" in out_path.read_bytes():
                        break
                    time.sleep(0.02)
                stats = cap.stop()
                self.assertTrue(stats["banner_seen"])
                self.assertGreaterEqual(stats["lines"], 3)
                self.assertFalse(stats["active"])
        finally:
            for fd in (master, slave):
                try:
                    os.close(fd)
                except OSError:
                    pass

    def test_worker_stores_usb_log_and_marker(self):
        master, slave = pty.openpty()
        slave_path = os.ttyname(slave)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                sysfs = root / "sysfs"
                artifacts = root / "artifacts"
                workdir = root / "workdir"
                dump_path = workdir / "RAMCON.BIN"
                dump_path.parent.mkdir(parents=True, exist_ok=True)
                dump_path.write_bytes(b"\x00" * (2 * 1024 * 1024))

                cfg = load_config()
                adapter = QvaniseAdapter(cfg, sysfs_root=sysfs, workdir=workdir, dry_run=True)
                _write_usb_node(sysfs, "4-1", "1209", "316d", "QcomXnuUsbDebug")
                adapter._find_tty_for_node = lambda node: slave_path

                worker = StateWorker(
                    adapter, service=None, workdir=workdir,
                    artifacts_root=artifacts, fastboot_reset=False,
                )
                worker.tick()
                self.assertEqual(worker.state, "booting")
                self.assertIsNotNone(worker._usb_capture)

                os.write(master, b"QCOM XNU USB CDC ACM v1\nbash-like XNU line\n")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if worker._usb_staging_path.is_file() and b"XNU line" in worker._usb_staging_path.read_bytes():
                        break
                    time.sleep(0.02)

                # Switch sysfs to EDL; stub collect/parse/reset minimally to verify store_artifacts
                for child in list((sysfs / "4-1").iterdir()):
                    if child.is_file():
                        child.unlink()
                _write_usb_node(sysfs, "4-1", "19d2", "0112", "QUSB_BULK_1234")
                adapter.collect = lambda ch: [dict(name="RAMCON.BIN", path=str(dump_path), kind="ramcon", size=dump_path.stat().st_size, sha256="deadbeef")]
                adapter.parse = lambda arts, **kw: {"run_tag": "0x12345678", "markers": {"A.guard_nt01": True}}
                adapter.discover_run_tag = lambda p, t=None: {"run_tag": "0x12345678", "source": "job"}
                worker._wait_reenum = lambda t: "android"
                adapter.ensure_android_once = lambda **kw: {"ok": True, "state": "android", "attempts": []}

                worker.tick()
                tag_dir = artifacts / "qvanise" / "0x12345678"
                usb_log = tag_dir / "usb-kernel.log"
                ev = json.loads((tag_dir / "evidence.json").read_text())
                self.assertTrue(usb_log.is_file())
                self.assertIn(b"QCOM XNU USB CDC ACM v1", usb_log.read_bytes())
                self.assertIn("A.usb_log_captured", ev["markers"])
                self.assertTrue((tag_dir / "usb-capture.json").is_file())

                # Also verify screenshots/*.png saved during the run are indexed in evidence & artifacts.
                shot_dir2 = artifacts / "qvanise" / "0x12345679" / "screenshots"
                shot_dir2.mkdir(parents=True, exist_ok=True)
                (shot_dir2 / "home_half.png").write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
                res2 = worker.store_artifacts(
                    {"run_tag": "0x12345679", "source": "job"}, dump_path,
                    {"run_tag": "0x12345679", "markers": {"A.guard_nt01": True}},
                )
                ev2 = json.loads((artifacts / "qvanise" / "0x12345679" / "evidence.json").read_text())
                self.assertEqual(ev2["screenshots"][0]["file"], "home_half.png")
                self.assertTrue(any(a["kind"] == "screenshot" and a["name"] == "screenshots/home_half.png" for a in res2["artifacts"]))
        finally:
            for fd in (master, slave):
                try:
                    os.close(fd)
                except OSError:
                    pass

    def test_sxnu1s_frames_isolated_from_usb_kernel_log(self):
        master, slave = pty.openpty()
        slave_path = os.ttyname(slave)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                log_path = Path(tmp) / "usb-kernel.log"
                cap = UsbLogCapture(slave_path, log_path)
                cap.start()
                os.write(master, b"QCOM XNU USB CDC ACM v1\n")
                os.write(master, b"SXNU1S H sid=1 w=4 h=2 enc=raw total=24 crc=12345678\n")
                os.write(master, b"pre-log-no-nl")
                time.sleep(0.05)
                os.write(master, b"SXNU1S D seq=1 off=0 raw=24 crc=abcdef01 data=AAAA\n")
                os.write(master, b"normal trailing kernel line\n")
                os.write(master, b"SXNU1S E seq=1 status=OK bytes=24 crc=12345678\n")
                deadline = time.monotonic() + 2.0
                frames = []
                while time.monotonic() < deadline:
                    frames.extend(cap.drain_snap_frames())
                    if len(frames) >= 3 and log_path.is_file() and b"normal trailing kernel line\n" in log_path.read_bytes():
                        break
                    time.sleep(0.02)
                stats = cap.stop()
                log_text = log_path.read_text(encoding="utf-8", errors="replace")
                self.assertEqual(len(frames), 3)
                self.assertTrue(frames[0].startswith(b"SXNU1S H "))
                self.assertTrue(frames[1].startswith(b"SXNU1S D "))
                self.assertTrue(frames[2].startswith(b"SXNU1S E "))
                self.assertNotIn("SXNU1S", log_text)
                self.assertIn("QCOM XNU USB CDC ACM v1", log_text)
                self.assertIn("pre-log-no-nl", log_text)
                self.assertIn("normal trailing kernel line", log_text)
                self.assertEqual(stats.get("snap_frames"), 3)
        finally:
            for fd in (master, slave):
                try:
                    os.close(fd)
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
