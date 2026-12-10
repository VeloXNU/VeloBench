"""Integration tests for QcomUsbLink (QUL1 / QULR) in plugbench."""
from __future__ import annotations

import os
import pty
import struct
import subprocess
import sys
import tempfile
import termios
import time
import tty
import unittest
from pathlib import Path

PLUGBENCH_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGBENCH_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGBENCH_ROOT))

from devices.qvanise.adapter import QvaniseAdapter, load_config
from devices.qvanise.parser import RAMCON_SIZE, parse_bytes
from devices.qvanise.qul_codec import (
    CH_CTRL_REQ,
    CH_CTRL_RSP,
    CH_SNAP_DATA,
    CH_SNAP_META,
    CTRL_PHASE,
    CTRL_PING,
    CTRL_SNAP_REQ,
    CTRL_TOUCH_CMD,
    FLAG_EOF,
    PIX_RGB24,
    QUL_ARENA_MAGIC,
    QUL_ARENA_OFFSET,
    QUL_ARENA_VERSION,
    QUL_STREAM_MAGIC,
    SNAP_ENC_RAW,
    QulStreamDecoder,
    crc32c,
    encode_frame,
    parse_ramcon_qul_arena,
)
from devices.qvanise.usb_capture import UsbLogCapture
from devices.qvanise.usb_touch import UsbControlClient
from devices.qvanise.worker import StateWorker

QUL_SIM_BIN = Path(os.environ["VELO_QUL_SIM_BIN"]) if os.environ.get("VELO_QUL_SIM_BIN") else Path("/nonexistent/qul_sim_device")


def _build_qulr_ramcon(fw_msg: bytes, kern_msg: bytes, ios_msg: bytes) -> bytes:
    buf = bytearray(RAMCON_SIZE)
    struct.pack_into("<I", buf, 0x180000, 0x4E543031)  # NT01
    struct.pack_into("<I", buf, 0x1801F0, 0x6BA59438)

    fw_sz = 0x10000
    kern_sz = 0x60000
    ios_sz = 0x40000
    ah_sz = 72
    sh_sz = 72
    fw_off = ah_sz
    kern_off = fw_off + sh_sz + fw_sz
    ios_off = kern_off + sh_sz + kern_sz
    arena_bytes = ios_off + sh_sz + ios_sz

    base = QUL_ARENA_OFFSET
    struct.pack_into(
        "<IIQIIIIIIII",
        buf,
        base,
        QUL_ARENA_MAGIC,
        QUL_ARENA_VERSION,
        0x6BA59438,
        arena_bytes,
        0,
        fw_off,
        fw_sz,
        kern_off,
        kern_sz,
        ios_off,
        ios_sz,
    )

    for off, cap, msg in ((fw_off, fw_sz, fw_msg), (kern_off, kern_sz, kern_msg), (ios_off, ios_sz, ios_msg)):
        struct.pack_into("<IIQQQQII", buf, base + off, QUL_STREAM_MAGIC, cap, len(msg), 0, 0, 0, 0, 0)
        buf[base + off + sh_sz : base + off + sh_sz + len(msg)] = msg

    return bytes(buf)


class TestPlugbenchQulIntegration(unittest.TestCase):
    def test_adapter_recognizes_qul_vidpid_316e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp) / "sysfs"
            node = sysfs / "4-1"
            node.mkdir(parents=True)
            (node / "idVendor").write_text("1209\n")
            (node / "idProduct").write_text("316e\n")
            (node / "busnum").write_text("4\n")
            (node / "devnum").write_text("13\n")
            (node / "serial").write_text("VELOXNUQUL1\n")
            (node / "4-1:1.1" / "tty" / "ttyACM0").mkdir(parents=True)

            adapter = QvaniseAdapter(load_config(), sysfs_root=sysfs, dry_run=True)
            ident = adapter.identify()
            self.assertEqual(ident["state"], "usb_debug")
            self.assertEqual(ident["vidpid"], "1209:316e")
            self.assertEqual(ident["tty"], "/dev/ttyACM0")

    def test_parser_legacy_vs_qul_arena(self) -> None:
        legacy = bytearray(RAMCON_SIZE)
        struct.pack_into("<I", legacy, 0x180000, 0x4E543031)
        ev_legacy = parse_bytes(bytes(legacy))
        self.assertNotIn("A.qul_fw_log", ev_legacy["markers"])
        self.assertNotIn("qul_arena", ev_legacy["a_line"])

        ramcon = _build_qulr_ramcon(
            b"[FW +5ms] QulFwLog ok\n",
            b"[0.000100][c0] arm_init\n",
            b"[0.025000][SpringBoard:29][LOG] Home\n",
        )
        ev = parse_bytes(ramcon)
        self.assertTrue(ev["markers"]["A.qul_fw_log"])
        self.assertEqual(ev["a_line"]["qul_arena"]["streams"]["firmware"]["bytes"], 22)
        parsed = parse_ramcon_qul_arena(ramcon)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["streams"]["firmware"]["data"], b"[FW +5ms] QulFwLog ok\n")
        self.assertEqual(parsed["streams"]["kernel"]["data"], b"[0.000100][c0] arm_init\n")
        self.assertEqual(parsed["streams"]["ios"]["data"], b"[0.025000][SpringBoard:29][LOG] Home\n")

    @unittest.skipUnless(QUL_SIM_BIN.exists(), "qul_sim_device binary only built on Ubuntu host")
    def test_usb_capture_demuxes_qul1_pty_stream(self) -> None:
        self.assertTrue(QUL_SIM_BIN.exists(), f"Missing {QUL_SIM_BIN}")
        wire = subprocess.check_output([str(QUL_SIM_BIN)])

        master, slave = pty.openpty()
        tty.setraw(slave, termios.TCSANOW)
        slave_path = os.ttyname(slave)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                out_path = tmp_dir / "usb-capture-active.log"
                cap = UsbLogCapture(slave_path, out_path, vidpid="1209:316e")
                cap.start()
                view = memoryview(wire)
                sent = 0
                while sent < len(view):
                    sent += os.write(master, view[sent:])

                deadline = time.monotonic() + 3.0
                ios_file = tmp_dir / "ios.log"
                snap_file = tmp_dir / "screenshots" / "frame_0007.png"
                while time.monotonic() < deadline:
                    st = cap.stats()
                    if (ios_file.is_file() and b"Display active" in ios_file.read_bytes()
                            and snap_file.is_file() and st["handoff"] is not None):
                        break
                    time.sleep(0.02)

                stats = cap.stop()
                self.assertTrue(stats["qul_mode"])
                self.assertEqual(stats["handoff"], (3, 1, 0x05AC, 0x12AB))
                self.assertGreater(stats["fw_bytes"], 0)
                self.assertGreater(stats["kern_bytes"], 0)
                self.assertGreater(stats["ios_bytes"], 0)
                self.assertEqual(stats["snap_frames"], 1)

                fw_text = (tmp_dir / "firmware.log").read_text(encoding="utf-8")
                kern_text = (tmp_dir / "kernel.log").read_text(encoding="utf-8")
                ios_text = ios_file.read_text(encoding="utf-8")
                usb_kernel_text = out_path.read_text(encoding="utf-8")

                self.assertIn("UEFI Guard ok", fw_text)
                self.assertIn("QcomUsbLink online", kern_text)
                self.assertEqual(kern_text, usb_kernel_text)
                self.assertIn("[SpringBoard:29][LOG] Home visible", ios_text)
                self.assertTrue(snap_file.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        finally:
            for fd in (master, slave):
                try:
                    os.close(fd)
                except OSError:
                    pass

    def test_worker_extracts_qul_ramcon_logs_into_artifacts(self) -> None:
        ramcon = _build_qulr_ramcon(
            b"[FW +5ms] QulFwLog ok\n",
            b"[0.000100][c0] arm_init\n",
            b"[0.025000][SpringBoard:29][LOG] Home\n",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dump_path = root / "RAMCON.BIN"
            dump_path.write_bytes(ramcon)
            adapter = QvaniseAdapter(load_config(), sysfs_root=root / "sysfs", dry_run=True)
            worker = StateWorker(
                adapter,
                service=None,
                artifacts_root=root / "artifacts",
                workdir=root / "workdir",
            )
            ev = parse_bytes(ramcon)
            stored = worker.store_artifacts(
                {"run_tag": "0x6ba59438", "source": "dump"},
                dump_path,
                ev,
                job_id="job-1",
            )
            art_dir = Path(stored["dir"])
            self.assertEqual((art_dir / "firmware.log").read_bytes(), b"[FW +5ms] QulFwLog ok\n")
            self.assertEqual((art_dir / "kernel.log").read_bytes(), b"[0.000100][c0] arm_init\n")
            self.assertEqual((art_dir / "ios.log").read_bytes(), b"[0.025000][SpringBoard:29][LOG] Home\n")
            names = {item["name"] for item in stored["artifacts"]}
            self.assertIn("firmware.log", names)
            self.assertIn("kernel.log", names)
            self.assertIn("ios.log", names)

    def test_usb_control_client_qul1_screenshot_and_phase(self) -> None:
        master, slave = pty.openpty()
        tty.setraw(slave, termios.TCSANOW)
        slave_path = os.ttyname(slave)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                out_path = tmp_dir / "usb-capture-active.log"
                cap = UsbLogCapture(slave_path, out_path, vidpid="1209:316e")
                cap.start()

                import select
                import threading
                stop_ev = threading.Event()
                dec = QulStreamDecoder()
                raw_pixels = bytes([(i * 13) & 0xFF for i in range(4 * 2 * 3)])
                captured_ops = []

                def responder() -> None:
                    while not stop_ev.is_set():
                        try:
                            rlist, _, _ = select.select([master], [], [], 0.05)
                        except (OSError, ValueError):
                            break
                        if not rlist:
                            continue
                        try:
                            chunk = os.read(master, 4096)
                        except OSError:
                            break
                        if not chunk:
                            break
                        for fr in dec.feed(chunk):
                            if fr.channel == CH_CTRL_REQ and len(fr.payload) >= 12:
                                op, _st, seq, _arg1 = struct.unpack_from("<HHII", fr.payload, 0)
                                captured_ops.append((op, fr.payload[12:]))
                                val = 0x51554C31 if op == CTRL_PING else (42 if op == CTRL_SNAP_REQ else 1)
                                rsp = encode_frame(CH_CTRL_RSP, struct.pack("<HHII", op, 0, seq, val))
                                os.write(master, rsp)
                                if op == CTRL_SNAP_REQ:
                                    meta = struct.pack(
                                        "<IIIIIIBBH", 42, 4, 2, len(raw_pixels), len(raw_pixels),
                                        crc32c(raw_pixels), PIX_RGB24, SNAP_ENC_RAW, 0
                                    )
                                    os.write(master, encode_frame(CH_SNAP_META, meta))
                                    os.write(master, encode_frame(CH_SNAP_DATA, raw_pixels, flags=FLAG_EOF))

                t = threading.Thread(target=responder, daemon=True)
                t.start()
                try:
                    cli = UsbControlClient(cap)
                    self.assertEqual(cli.hello(timeout=2.0), 0x51554C31)
                    cli.phase("USB_HOME")
                    cli.touch(100, 200, 100, 200, frames=2)
                    shot_dest = tmp_dir / "shots" / "home.png"
                    info = cli.screenshot(shot_dest, scale=2, rotate=0, timeout=2.0)
                    self.assertTrue(shot_dest.is_file())
                    self.assertTrue(shot_dest.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
                    self.assertEqual(info["width"], 4)
                    self.assertEqual(info["height"], 2)
                    self.assertEqual(captured_ops[0][0], CTRL_PING)
                    self.assertEqual(captured_ops[1], (CTRL_PHASE, b"USB_HOME"))
                    self.assertEqual(captured_ops[2][0], CTRL_TOUCH_CMD)
                    self.assertEqual(captured_ops[3][0], CTRL_SNAP_REQ)
                finally:
                    stop_ev.set()
                    cap.stop()
                    t.join(timeout=1.0)
        finally:
            for fd in (master, slave):
                try:
                    os.close(fd)
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
