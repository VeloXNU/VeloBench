"""Unit tests for Plugbench FPS extraction, Service backfill, and USB touch protocol."""
from __future__ import annotations

import json
import os
import pty
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import judge  # noqa: E402
from core.service import Service  # noqa: E402
from devices.qvanise import fps as qfps  # noqa: E402
from devices.qvanise import usb_capture as qusb  # noqa: E402
from devices.qvanise import usb_touch as qtouch  # noqa: E402
from tests.mock_adapter import MockAdapter  # noqa: E402


def _make_reply(session: int, seq: int, verb: str, status: str, extra: str = "") -> bytes:
    mid = f"SXNU1R {session:016X} {seq:08X} {verb} {status}"
    if extra:
        mid = f"{mid} {extra}"
    crc = qtouch.frame_crc32(mid.encode("ascii"))
    return f"{mid} {crc:08X}\n".encode("ascii")


class FpsAndUsbTouchTest(unittest.TestCase):
    def test_parse_phase_fps_and_dedup(self):
        # Include duplicated CDC ACM lines and mid-line timestamps just like real hardware logs.
        sample = """
[ 115.000000]: NT01_GPU_LIVE b=1 t=60.0s sw=100/100/100/100 vsync=5000 fsr=0x0 err=0 to=0
NT01_GPU_LIVE b=1 t=60.0s sw=100/100/100/100 vsync=5000 fsr=0x0 err=0 to=0
[ 125.000000]: NT01_GPU_LIVE b=2 t=70.0s sw=500/498/495/495 vsync=6440 fsr=0x0 err=0 to=0
[ 145.000000]: NT01_PHASE_FPS phase=SWIPE_LEFT dur_ms=19200 sw_sub=650 sw_ret=648 fps=33.7 vsync=2760 fsr=0x0
NT01_PHASE_FPS phase=SWIPE_LEFT dur_ms=19200 sw_sub=650 sw_ret=648 fps=33.7 vsync=2760 fsr=0x0
[ 165.000000]: NT01_PHASE_FPS phase=SWIPE_RIGHT dur_ms=19000 sw_sub=952 sw_ret=950 fps=50.0 vsync=2736 fsr=0x0
[ 235.000000]: NT01_BENCH_2M_DONE total_ms=38200 sw_ret=1598 avg_fps=41.8 phases=2 fsr=0x0
"""
        parsed = qfps.parse_fps_text(sample)
        summary = parsed["fps"]
        phases = parsed["fps_phases"]
        self.assertTrue(summary["has_data"])
        self.assertEqual(len(phases), 2)
        self.assertEqual([p["phase"] for p in phases], ["SWIPE_LEFT", "SWIPE_RIGHT"])
        self.assertAlmostEqual(summary["avg_fps"], 41.8, places=1)
        self.assertAlmostEqual(summary["peak_phase_fps"], 50.0, places=1)
        self.assertEqual(summary["sw_retire"], 495)
        self.assertEqual(summary["fsr_fault_beats"], 0)
        self.assertEqual(len(summary["live_intervals"]), 2)
        self.assertAlmostEqual(summary["live_intervals"][1]["fps"], 39.5, places=1)

    def test_parse_gpu_live_only_and_smmu_fault(self):
        sample = """
[  60.000000]: NT01_GPU_LIVE b=1 t=60.0s sw=10/10/10/10 vsync=100 fsr=0x0 err=0 to=0
[  70.000000]: NT01_GPU_LIVE b=2 t=70.0s sw=610/610/610/610 vsync=1540 fsr=0x0 err=0 to=0
[  80.000000]: NT01_GPU_LIVE b=3 t=80.0s sw=610/610/610/610 vsync=2980 fsr=0xc0000000 err=1 to=0
"""
        parsed = qfps.parse_fps_text(sample)
        summary = parsed["fps"]
        self.assertTrue(summary["has_data"])
        self.assertEqual(parsed["fps_phases"], [])
        self.assertAlmostEqual(summary["peak_interval_fps"], 60.0, places=1)
        self.assertAlmostEqual(summary["active_fps"], 60.0, places=1)
        self.assertAlmostEqual(summary["overall_fps"], 30.0, places=1)
        self.assertEqual(summary["fsr_fault_beats"], 1)
        self.assertEqual(summary["err_total"], 1)

    def test_parse_phase_low1_frame_times_and_drops(self):
        sample = """
[  49.055376]: NT01_PHASE_FPS phase=BOOT_UNLOCK dur_ms=1798 sw_sub=178 sw_ret=176 fps=97.8 afps=99.1 p50=8336 p99=49485 fsr=0x400
[  49.055446]: NT01_PHASE_LOW1 phase=BOOT_UNLOCK n=175 min_us=8221 max_us=83331 avg_us=10095 drop=10/37 lp50=8332 lp95=16683 lp99=50122 low1_us=83331 low1_fps=12.0 h16=12 h33=6 h50=2
NT01_PHASE_LOW1 phase=BOOT_UNLOCK n=175 min_us=8221 max_us=83331 avg_us=10095 drop=10/37 lp50=8332 lp95=16683 lp99=50122 low1_us=83331 low1_fps=12.0 h16=12 h33=6 h50=2
[  60.914678]: NT01_PHASE_FPS phase=NOTIF_DRAG dur_ms=3459 sw_sub=364 sw_ret=364 fps=105.2 afps=104.9 p50=8382 p99=31602 fsr=0x400
[  60.914794]: NT01_PHASE_LOW1 phase=NOTIF_DRAG n=363 min_us=8248 max_us=50041 avg_us=9527 drop=47/52 lp50=8337 lp95=16688 lp99=33350 low1_us=38928 low1_fps=25.6
"""
        parsed = qfps.parse_fps_text(sample)
        summary = parsed["fps"]
        phases = parsed["fps_phases"]
        self.assertEqual(len(phases), 2)
        self.assertEqual(phases[0]["min_us"], 8221)
        self.assertEqual(phases[0]["max_us"], 83331)
        self.assertEqual(phases[0]["avg_us"], 10095)
        self.assertEqual(phases[0]["drop_act"], 10)
        self.assertEqual(phases[0]["drop_tot"], 37)
        self.assertEqual(summary["min_frame_us"], 8221)
        self.assertEqual(summary["max_frame_us"], 83331)
        self.assertEqual(summary["drop_frames"], 57)
        self.assertEqual(summary["drop_frames_total"], 89)
        self.assertAlmostEqual(summary["low1_fps"], 12.0, places=1)
        compact = qfps.compact_fps_summary(summary, phases)
        self.assertEqual(compact["drop_frames"], 57)
        self.assertEqual(compact["phases"][1]["drop_act"], 47)

    def test_service_backfills_fps_for_legacy_evidence_and_usb_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "devices" / "qvanise"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.yaml").write_text("device:\n  id: qvanise\n  kind: qvanise\n")
            run_dir = root / "artifacts" / "qvanise" / "0x6babc495"
            run_dir.mkdir(parents=True)
            (run_dir / "evidence.json").write_text(json.dumps({
                "verdict": "PASS",
                "reason": "all markers matched",
                "markers": {"matched": ["A.guard_nt01"], "missing": []},
            }))
            (run_dir / "usb-kernel.log").write_text(
                "[  60.000000]: NT01_GPU_LIVE b=1 t=60.0s sw=100/100/100/100 vsync=5000 fsr=0x0 err=0 to=0\n"
                "[  70.000000]: NT01_GPU_LIVE b=2 t=70.0s sw=450/450/450/450 vsync=6440 fsr=0x0 err=0 to=0\n"
            )
            svc = Service(root, {"qvanise": MockAdapter("qvanise", "SERIAL-Q", "1:1")})
            svc.state_store("qvanise").write("fastboot", event="test-setup")
            svc.tags.record(
                "qvanise",
                "0x6babc495",
                job={
                    "id": "job-1",
                    "run_tag": "0x6babc495",
                    "status": "done",
                    "verdict": "PASS",
                    "reason": "all markers matched",
                },
                artifacts=[{"kind": "usb_log", "path": str(run_dir / "usb-kernel.log")}],
                evidence={
                    "verdict": "PASS",
                    "reason": "all markers matched",
                    "markers": {"matched": ["A.guard_nt01"], "missing": []},
                },
            )
            wrapped = root / "wrapped"
            wrapped.mkdir(parents=True, exist_ok=True)
            (wrapped / "guard-manifest.json").write_text(
                json.dumps({"constants": {"WDT_BARK_MS": 30000, "WDT_BITE_MS": 45000}})
            )
            img1 = wrapped / "old.img"
            img1.write_bytes(b"IMG")
            img2 = wrapped / "bench-human-2m.img"
            img2.write_bytes(b"IMG")
            q = svc.queue("qvanise")
            hist = q.enqueue({"image": str(img1), "goal": "legacy", "run_tag": "0x6babc495"})
            hist_claimed, _ = q.claim(hist["id"], "executor")
            q.result(hist_claimed["id"], "executor", "done", {"verdict": "PASS", "reason": "all markers matched"})

            run = svc.run_entry("0x6babc495", "qvanise")
            self.assertIsNotNone(run)
            self.assertTrue(run["fps"]["has_data"])
            self.assertAlmostEqual(run["fps"]["active_fps"], 35.0, places=1)

            view = svc.device_view("qvanise", compact=True)
            self.assertEqual(view["queue"]["jobs"][0]["fps"]["total_swaps"], 450)

            # Verify active() detects usb_script for bench-human-2m
            job = q.enqueue({
                "image": str(img2),
                "run_tag": "0x6bac3f3e",
                "goal": "2m gesture",
                "expected": {"markers": ["log:*NT01_BENCH_2M_DONE*"]},
            })
            claimed, _ = q.claim(job["id"], "executor")
            self.assertEqual(claimed["id"], job["id"])
            act = svc.active("qvanise")
            self.assertEqual(act["usb_script"], "human_2m.txt")

    def test_human_2m_script_validates(self):
        path = qtouch.resolve_script_path("human_2m.txt")
        cmds = qtouch.parse_touch_script(path.read_text(encoding="utf-8"))
        phases = [c["name"] for c in cmds if c["op"] == "phase" and c["name"] not in ("END", "DONE")]
        self.assertEqual(
            phases,
            ["SWIPE_LEFT", "SWIPE_RIGHT", "SWIPE_DOWN", "SWIPE_UP", "OPEN_APP", "CLOSE_APP"],
        )
        est = qtouch.estimate_script_seconds(cmds)
        self.assertGreaterEqual(est, 75.0)
        self.assertLessEqual(est, 95.0)
        self.assertLess(est, 130.0)
        with self.assertRaises(ValueError):
            qtouch.parse_touch_script("swipe 99999 0 0 0 10\n")

    def test_usb_touch_script_over_pty_with_busy_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "tiny.txt"
            script.write_text(
                "# smoke script\n"
                "phase SWIPE_LEFT\n"
                "swipe 24000 10000 6000 10000 5\n"
                "sleep 10\n"
                "tap 25807 19537 2\n"
                "end_phase\n",
                encoding="utf-8",
            )
            log_path = Path(tmp) / "usb.log"
            master_fd, slave_fd = pty.openpty()
            slave_name = os.ttyname(slave_fd)
            cap = qusb.UsbLogCapture(slave_name, log_path)
            observed_verbs: list[tuple[int, str]] = []
            stop_sim = threading.Event()

            def _sim_device():
                session = 0x1122334455667788
                os.write(
                    master_fd,
                    b"QCOM XNU USB CDC ACM v1\nNT01_SWIPE: unlocked\nNT01_USB_TOUCH: ready\n",
                )
                buf = b""
                touch_count = 0
                while not stop_sim.is_set():
                    try:
                        chunk = os.read(master_fd, 1024)
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line_b, buf = buf.split(b"\n", 1)
                        line = line_b.decode("ascii", errors="ignore").strip("\r")
                        if not line.startswith("SXNU1 "):
                            continue
                        parts = line.split(" ")
                        seq = int(parts[2], 16)
                        verb = parts[3]
                        observed_verbs.append((seq, verb))
                        if verb == "HELLO":
                            os.write(master_fd, _make_reply(session, seq, "HELLO", "OK", f"session={session:016X} last_seq=00000000 control=1"))
                        elif verb.startswith("TOUCH:"):
                            touch_count += 1
                            if touch_count == 1:
                                # Simulate one busy response on the first touch to verify seq retry.
                                os.write(master_fd, _make_reply(session, seq, "TOUCH", "ERR", "state=busy"))
                            else:
                                os.write(master_fd, _make_reply(session, seq, "TOUCH", "OK", "state=queued"))
                        elif verb.startswith("PHASE:"):
                            os.write(master_fd, _make_reply(session, seq, "PHASE", "OK", "state=queued"))
                            if verb == "PHASE:DONE":
                                return

            sim_t = threading.Thread(target=_sim_device, daemon=True)
            sim_t.start()
            cap.start()
            try:
                res = qtouch.run_touch_script(cap, script, ready_timeout_s=3.0)
                self.assertTrue(res["ok"], msg=f"run_touch_script failed: {res}")
                self.assertEqual(res["phases"], ["SWIPE_LEFT"])
                self.assertEqual(res["touches"], 2)
                verbs_only = [v for _, v in observed_verbs]
                self.assertEqual(verbs_only[0], "HELLO")
                self.assertEqual(verbs_only[1], "PHASE:SWIPE_LEFT")
                self.assertTrue(verbs_only[2].startswith("TOUCH:"))
                self.assertEqual(verbs_only[2], verbs_only[3])  # retried exact touch with bumped seq
                self.assertEqual(observed_verbs[2][0] + 1, observed_verbs[3][0])
                self.assertEqual(verbs_only[-2:], ["PHASE:END", "PHASE:DONE"])
            finally:
                stop_sim.set()
                cap.stop()
                for fd in (master_fd, slave_fd):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                sim_t.join(timeout=1.0)

    def test_run_touch_script_aborts_on_timeout_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "tiny.txt"
            script.write_text("phase SWIPE_LEFT\nsleep 10\n", encoding="utf-8")
            log_path = Path(tmp) / "usb.log"
            master_fd, slave_fd = pty.openpty()
            cap = qusb.UsbLogCapture(os.ttyname(slave_fd), log_path)
            cap.start()
            try:
                os.write(master_fd, b"NT01_SWIPE: timeout xfer=0 ret=0 sink=1\n")
                res = qtouch.run_touch_script(cap, script, ready_timeout_s=3.0)
                self.assertFalse(res["ok"])
                self.assertEqual(res["reason"], "aborted:NT01_SWIPE: timeout")
            finally:
                cap.stop()
                for fd in (master_fd, slave_fd):
                    try:
                        os.close(fd)
                    except OSError:
                        pass


if __name__ == "__main__":
    unittest.main()
