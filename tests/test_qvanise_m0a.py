"""Offline unit tests for M0-A plugbench fixes (TD-P1-01, TD-P1-02, TagStore, worker)."""
from __future__ import annotations

import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import judge  # noqa: E402
from core.service import Service  # noqa: E402
from core.tags import TagStore  # noqa: E402
from devices.qvanise import adapter as qadapter  # noqa: E402
from devices.qvanise import parser as qparser  # noqa: E402
from devices.qvanise import worker as qworker  # noqa: E402
from tools import hw_telemetry  # noqa: E402


def _make_ramcon(tag: int = 0x6BA10001, *, a_line: bool = True, b_line: bool = False) -> bytearray:
    buf = bytearray(qparser.RAMCON_SIZE)
    if a_line:
        struct.pack_into("<I", buf, 0x180000, 0x4E543031)  # "NT01"
        struct.pack_into("<I", buf, 0x1801F0, tag)
        struct.pack_into("<I", buf, 0x180240, 0x4E5430D1)  # BootArgs from unixnu.toml
        # UEFI timing marks
        for i in range(5):
            struct.pack_into("<4Q", buf, 0x1B0000 + i * 32, 0x4E5430F1 + i, 1000 + i, 0, 24000000)
        # PID1 stages 1, 6, 9, 10
        inv = tag ^ 0xFFFFFFFF
        struct.pack_into("<4Q", buf, 0x180B00 + 0 * 32, ((0x50310001) << 32) | tag, (1 << 32) | inv, 42, 0)
        struct.pack_into("<4Q", buf, 0x180B00 + 5 * 32, ((0x50310006) << 32) | tag, (0 << 32) | inv, 42, 1)
        struct.pack_into("<4Q", buf, 0x180B00 + 8 * 32, ((0x50310009) << 32) | tag, (0 << 32) | inv, 42, 0x100001000)
        struct.pack_into("<4Q", buf, 0x180B00 + 9 * 32, ((0x5031000A) << 32) | tag, (0 << 32) | inv, 42, 0x100001004)
        # EXS5
        struct.pack_into("<7I", buf, 0x180C40, 0x45585335, tag, inv, 13, (1 << 12), 42, 0)
        # A5GP UFS mounted (stage 10, volume_result=0)
        ufs_words = [0] * 32
        ufs_words[0], ufs_words[1], ufs_words[2], ufs_words[3] = 0x41354750, tag, inv, 10
        ufs_words[17], ufs_words[18] = 0, 128
        struct.pack_into("<32I", buf, 0x180F80, *ufs_words)
        # GST1 GPU TCM=9 + HFI=4
        gst_words = [0] * 68
        gst_words[0], gst_words[1], gst_words[2], gst_words[3] = 0x47535431, tag, inv, 1
        gst_words[36] = 9
        gst_words[36 + 22] = 4
        gst_words[36 + 23] = 0x60029000
        struct.pack_into("<68I", buf, 0x1B2E00, *gst_words)
        # GMUSEG text
        msg = b"GMUSEG2 where=3 size=77824 bits=32 pa=887067000 span=49152 off=0 limit=100000000\n"
        buf[0x1FE000:0x1FE000 + len(msg)] = msg
    if b_line:
        struct.pack_into("<Q", buf, qparser.N01BOOT6 + 5 * 16 + 8, 1)
        struct.pack_into("<Q", buf, qparser.N01BOOT6 + 6 * 16 + 8, 1)
    return buf


class HwTelemetryTest(unittest.TestCase):
    def test_adb_uses_default_serial_and_fixes_ternary_args(self):
        fake_proc = mock.Mock(returncode=0, stdout="level: 85\n")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ADB_SERIAL", None)
            with mock.patch.object(hw_telemetry.subprocess, "run", return_value=fake_proc) as run_mock:
                out = hw_telemetry.adb(["shell", "dumpsys battery"])
        self.assertEqual(out, "level: 85")
        cmd = run_mock.call_args[0][0]
        self.assertEqual(cmd, ["adb", "-s", "YOUR_DEVICE_SERIAL", "shell", "dumpsys battery"])

    def test_adb_respects_env_serial_and_nonzero_rc(self):
        fake_proc = mock.Mock(returncode=1, stdout="error: device not found")
        with mock.patch.dict(os.environ, {"ADB_SERIAL": "CUSTOM123"}):
            with mock.patch.object(hw_telemetry.subprocess, "run", return_value=fake_proc) as run_mock:
                out = hw_telemetry.adb(["shell", "echo hi"])
        self.assertEqual(out, "")
        self.assertEqual(run_mock.call_args[0][0], ["adb", "-s", "CUSTOM123", "shell", "echo hi"])

    def test_snapshot_skips_adb_when_not_android(self):
        with mock.patch.object(hw_telemetry, "device_state", return_value="edl"):
            with mock.patch.object(hw_telemetry, "adb") as adb_mock:
                snap = hw_telemetry.snapshot()
        self.assertEqual(snap["state"], "edl")
        self.assertEqual(snap["battery"], {})
        adb_mock.assert_not_called()


class AdapterUsbPortAndVidPidTest(unittest.TestCase):
    def _write_usb_node(self, root: Path, name: str, vid: str, pid: str, serial: str | None):
        node = root / name
        node.mkdir(parents=True, exist_ok=True)
        (node / "idVendor").write_text(vid)
        (node / "idProduct").write_text(pid)
        (node / "busnum").write_text("4")
        (node / "devnum").write_text("10")
        if serial is not None:
            (node / "serial").write_text(serial)

    def test_19d2_0306_android_loaded_from_config_yaml(self):
        cfg = qadapter.load_config()
        self.assertIn("19d2:0306", cfg["vidpid"]["android"])
        self.assertEqual(cfg["usb_ports"], ["4-1", "3-1"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_usb_node(root, "4-1", "19d2", "0306", "YOUR_DEVICE_SERIAL")
            dev = qadapter.QvaniseAdapter(cfg, sysfs_root=root, dry_run=True)
            ident = dev.identify()
            self.assertEqual(ident["state"], "android")
            self.assertEqual(ident["vidpid"], "19d2:0306")

    def test_edl_filters_by_usb_port_path(self):
        cfg = qadapter.load_config()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Rogue phone in stock QDL on port 3-2.4.3 must be ignored
            self._write_usb_node(root, "3-2.4.3", "05c6", "9008", None)
            dev = qadapter.QvaniseAdapter(cfg, sysfs_root=root, dry_run=True)
            self.assertEqual(dev.identify()["state"], "absent")

            # NT01 in crash-EDL on port 4-1 must be matched
            self._write_usb_node(root, "4-1", "19d2", "0112", None)
            ident = dev.identify()
            self.assertEqual(ident["state"], "edl")
            self.assertEqual(ident["node"], "4-1")


class UnifiedParserAndWorkerTest(unittest.TestCase):
    def test_parse_aline_and_judge_pass(self):
        buf = _make_ramcon(tag=0x6BA12345, a_line=True, b_line=False)
        ev = qparser.parse_bytes(bytes(buf))
        self.assertEqual(ev["line"], "A")
        self.assertEqual(ev["run_tag"], "0x6ba12345")
        self.assertFalse(ev["panic"])
        self.assertTrue(ev["markers"]["A.guard_nt01"])
        self.assertTrue(ev["markers"]["A.bootargs_from_toml"])
        self.assertTrue(ev["markers"]["A.uefi_handoff"])
        self.assertTrue(ev["markers"]["A.ufs_mounted"])
        self.assertTrue(ev["markers"]["A.pid1_el0"])
        self.assertTrue(ev["markers"]["A.pid1_svc"])
        self.assertTrue(ev["markers"]["A.gpu_tcm_loaded"])
        self.assertTrue(ev["markers"]["A.gpu_hfi_table"])
        self.assertTrue(ev["markers"]["A.gmuseg_rejected"])

        job = dict(line="A", parser="/tmp/parser.py",
                   expected=dict(markers=["A.ufs_mounted", "A.pid1_el0", "A.gpu_tcm_loaded"]))
        res = judge.judge(job, ev, post_state="android")
        self.assertEqual(res["verdict"], "PASS", res)

    def test_parse_aline_pnt5_panic_fails_j8(self):
        tag = 0x6BA99999
        buf = _make_ramcon(tag=tag, a_line=True)
        inv = tag ^ 0xFFFFFFFF
        msg = b"AMFI: No PMGR?"
        fmt = b"AMFI: %s"
        struct.pack_into("<8I", buf, 0x1B2200, 0x504E5435, tag, inv, 0x1234, 0xFFFFFFF0, len(msg), len(fmt), 0)
        buf[0x1B2220:0x1B2220 + len(fmt)] = fmt
        buf[0x1B2220 + 96:0x1B2220 + 96 + len(msg)] = msg

        ev = qparser.parse_bytes(bytes(buf))
        self.assertTrue(ev["panic"])
        self.assertTrue(ev["a_panic"])
        self.assertFalse(ev["meta_panic"])
        self.assertEqual(ev["a_line"]["panic"]["rendered"], "AMFI: No PMGR?")

        job = dict(line="A", parser="/tmp/parser.py", expected=dict(markers=["A.guard_nt01"]))
        res = judge.judge(job, ev, post_state="android")
        self.assertEqual(res["verdict"], "FAIL")
        self.assertEqual(res["rule"], "J8")

    def test_custom_parser_invoked_by_adapter_and_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dump = root / "RAMCON.BIN"
            dump.write_bytes(bytes(_make_ramcon(tag=0x6BA11111, a_line=True)))
            custom = root / "custom.py"
            custom.write_text(
                "import json, sys\n"
                "# --tag supported\n"
                "print(json.dumps({'custom_ok': True, 'argv': sys.argv[1:]}))\n"
            )
            dev = qadapter.QvaniseAdapter(sysfs_root=root / "sysfs", dry_run=True, workdir=root)
            ev = dev.parse([dict(name="RAMCON.BIN", kind="ramcon", path=str(dump))],
                           parser_path=str(custom), run_tag="0x6ba11111")
            self.assertTrue(ev["markers"]["A.pid1_el0"])
            self.assertTrue(ev["custom_parser"]["custom_ok"])
            self.assertIn("--tag", ev["custom_parser"]["argv"])

    def test_service_active_exposes_parser_and_tagstore_preserves_phase_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = Service(root, adapters={"qvanise": qadapter.QvaniseAdapter(dry_run=True, workdir=root / "wd")})
            parser_file = root / "p.py"
            parser_file.write_text("# p")
            img = root / "img.bin"
            img.write_bytes(b"img")
            (root / "guard-manifest.json").write_text(json.dumps(dict(constants=dict(WDT_BARK_MS=30000, WDT_BITE_MS=45000))))
            job = svc.queue("qvanise").enqueue(dict(
                line="A", agent="test", run_tag="0x6ba77777",
                image=str(img), parser=str(parser_file),
                expected=dict(markers=["A.guard_nt01"]),
            ))
            svc.queue("qvanise").claim(job["id"], "exec-1")
            active = svc.active("qvanise")
            self.assertEqual(active["parser"], str(parser_file))
            self.assertEqual(active["line"], "A")

            store = TagStore(root)
            tdir = store.tag_dir("qvanise", "0x6ba77777")
            tdir.mkdir(parents=True, exist_ok=True)
            (tdir / "phase.log").write_text("worker-recovery-json\n")
            store.record("qvanise", "0x6ba77777", job, artifacts=[], evidence={"markers": {"A.guard_nt01": True}})
            self.assertEqual((tdir / "phase.log").read_text(), "worker-recovery-json\n")
            self.assertTrue((tdir / "job_phases.log").is_file())

    def test_parse_uiw1_from_0x6bac0adc_dump(self):
        dump_env = os.environ.get("VELOBENCH_FIXTURE_DUMP", "").strip()
        dump = Path(dump_env) if dump_env else None
        if dump is None or not dump.is_file():
            self.skipTest("0x6bac0adc dump not present")
        ev = qparser.parse_bytes(dump.read_bytes(), run_tag="0x6bac0adc")
        self.assertFalse(ev["panic"])
        self.assertTrue(ev["markers"]["A.display_route"])
        self.assertTrue(ev["markers"]["A.sde_observed"])
        self.assertTrue(ev["markers"]["A.backboardd_uiw1"])
        self.assertTrue(ev["markers"]["A.springboard_uiw1"])
        self.assertEqual(ev["a_line"]["uiw1"]["backboardd"]["pid"], 64)
        self.assertEqual(ev["a_line"]["uiw1"]["SpringBoard"]["pid"], 29)


if __name__ == "__main__":
    unittest.main(verbosity=2)
