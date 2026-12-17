"""Mock tests for the qvanise adapter + parser (no real device, no USB access).

Run:  cd ~/ios-prj/plugbench && python3 -m unittest devices.qvanise.tests -v
"""
from __future__ import annotations

import json

import struct
import tempfile
import unittest
from pathlib import Path

from . import adapter as ad
from . import executor as X
from . import worker as W
from . import parser as qparser


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += float(seconds)


class FakeUsb:
    """A tiny writable /sys/bus/usb/devices analogue for one NT01."""

    def __init__(self, root: Path, serial="YOUR_DEVICE_SERIAL"):
        self.root = root
        self.serial = serial
        self.root.mkdir(parents=True, exist_ok=True)
        self.node = root / "4-1"
        self.node.mkdir(exist_ok=True)
        (self.node / "serial").write_text(serial)
        (self.node / "busnum").write_text("4")
        (self.node / "devnum").write_text("7")
        self.set_state("fastboot")

    def set_state(self, state):
        if state == "absent":
            for name in ("idVendor", "idProduct", "serial", "busnum", "devnum"):
                try:
                    (self.node / name).unlink()
                except OSError:
                    pass
            return
        mapping = {
            "fastboot": ("18d1", "d00d"),
            "edl": ("19d2", "0112"),
            "edl_qdl": ("05c6", "9008"),
            "android": ("18d1", "d001"),
            "other": ("1234", "5678"),
        }
        vid, pid = mapping[state]
        for name, value in (("idVendor", vid), ("idProduct", pid), ("serial", self.serial),
                            ("busnum", "4"), ("devnum", "7")):
            (self.node / name).write_text(value)

    def remove(self):
        import shutil
        shutil.rmtree(self.root, ignore_errors=True)


class FakeRunner:
    """Command runner: simulates fastboot/adb/EDL reset against FakeUsb."""

    def __init__(self, usb, clock, cold_edl=False, reset_works_after=None,
                 adb_authorized=False, dump_fails=False, boot_goes_absent=False,
                 dump_fail_times=0, dump_session_error=False):
        self.boot_goes_absent = boot_goes_absent
        self.dump_fail_times = dump_fail_times
        self.dump_session_error = dump_session_error
        self.usb = usb
        self.clock = clock
        self.cold_edl = cold_edl
        self.reset_works_after = reset_works_after   # None = always, int = after N resets
        self.adb_authorized = adb_authorized
        self.dump_fails = dump_fails
        self.boot_started = clock.t
        self.calls = []
        self.resets = 0
        self.boots = []
        self.dumps = 0
        self.reset_calls = []

    def __call__(self, argv, timeout=60, cwd=None, env=None):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        joined = " ".join(argv)
        if "fastboot" in argv and "devices" in argv:
            if self._state() == "fastboot":
                return 0, "YOUR_DEVICE_SERIAL\tfastboot\n"
            return 0, ""
        if "fastboot" in argv and "boot" in argv:
            self.boots.append(argv)
            self.boot_started = self.clock.t
            if self.boot_goes_absent:
                self.usb.set_state("absent")
            return 0, "Sending 'boot.img' OKAY\nBooting OKAY\n"
        if "fastboot" in argv and "getvar" in argv:
            return 0, "(bootloader) product: NT01\n"
        if "fastboot" in argv and "reboot" in argv:
            if self._state() != "fastboot":
                return 1, "error: no fastboot device\n"
            self.reboots = getattr(self, "reboots", 0) + 1
            self.usb.set_state("android")
            return 0, "Rebooting OKAY\n"
        if "adb" in argv and "get-state" in argv:
            return 0, ("device\n" if self.adb_authorized else "error: device unauthorized.\n")
        if "adb" in argv and "reboot" in argv and "bootloader" in argv:
            if not self.adb_authorized:
                return 1, "error: device unauthorized.\n"
            self.usb.set_state("fastboot")
            return 0, ""
        if "edl.py" in joined and "reset" in argv:
            self.resets += 1
            self.reset_calls.append(argv)
            if self.cold_edl:
                return 0, "Mode detected: error\n"
            if self.reset_works_after is not None and self.resets <= self.reset_works_after:
                return 0, "Mode detected: error\n"
            if any("--resetmode=reset" in a for a in argv):
                self.usb.set_state("android")
                return 0, "reset\n"
            self.usb.set_state("fastboot")
            return 0, "fastboot\n"
        if "sahara_dump_extra.py" in joined:
            self.dumps += 1
            if self.dump_session_error:
                return 0, "Device is in Sahara error state, please reboot the device.\n"
            if self.dump_fails or self.dumps <= self.dump_fail_times:
                return 0, "dump failed: device dropped\n"
            blob = bytearray(_synthetic_ramcon())
            tag = getattr(self, "embedded_tag", None)
            if tag:
                struct.pack_into("<I", blob, 0x1801F0, tag)
            memory = Path(cwd or ".") / "memory" / "RAMCON.BIN"
            memory.parent.mkdir(parents=True, exist_ok=True)
            memory.write_bytes(bytes(blob))
            # The real sahara dump tool sends the final reset while its debug
            # session is alive; mirror that: the device re-enumerates as fastboot.
            self.usb.set_state("fastboot")
            return 0, "dumped\n"
        return 0, ""

    def _state(self):
        try:
            vid = (self.usb.node / "idVendor").read_text().strip()
            pid = (self.usb.node / "idProduct").read_text().strip()
        except OSError:
            return "absent"
        return {"18d1:d00d": "fastboot", "19d2:0112": "edl",
                "18d1:d001": "android", "05c6:9008": "edl_qdl"}.get(vid + ":" + pid, "other")


def _synthetic_ramcon():
    blob = bytearray(2 * 1024 * 1024)
    # N01BOOT6: id5 payload = 1 (setrun matched init); id6 payload = kernel text ptr
    struct.pack_into("<Q", blob, 0x9D000 + 5 * 16, 0x4E54503600000005)
    struct.pack_into("<Q", blob, 0x9D000 + 5 * 16 + 8, 1)
    struct.pack_into("<Q", blob, 0x9D000 + 6 * 16, 0x4E54503600000006)
    struct.pack_into("<Q", blob, 0x9D000 + 6 * 16 + 8, 0xFFFFFFF00B123456)
    # panic META1: tag PANC + fmt/retaddr
    struct.pack_into("<I", blob, 0x198020, 0x50414E43)
    struct.pack_into("<Q", blob, 0x198028, 0xFFFFFFF0072DD96D)
    struct.pack_into("<Q", blob, 0x198030, 0xFFFFFFF00B6810CC)
    # CP122 set + native source storage marker
    for off, value in ((0x180710, 0x4E543122), (0x181898, 0x4E54DC12)):
        struct.pack_into("<I", blob, off, value)
    # N01UFS2 magic + manifest status
    blob[0x93000:0x93008] = b"N01UFS2".ljust(8, b"\x00")
    struct.pack_into("<I", blob, 0x9200C, 0)
    # guard ring event: keep the bytearray length identical!
    blob[0x100:0x120] = b"[UNX:RNX-ENTER]".ljust(0x20, b"\x00")
    return bytes(blob)


class AdapterTest(unittest.TestCase):
    def make(self, state="fastboot", cold_edl=False, reset_works_after=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "usb"
        usb = FakeUsb(root)
        usb.set_state(state)
        clock = FakeClock()
        runner = FakeRunner(usb, clock, cold_edl=cold_edl,
                            reset_works_after=reset_works_after)
        cfg = ad.load_config()
        cfg["preflight"]["fastboot_stable_s"] = 5
        cfg["preflight"]["fastboot_timeout_s"] = 10
        cfg["preflight"]["poll_s"] = 2
        cfg["reset"]["fastboot_wait_s"] = 5
        cfg["reset"]["gap_s"] = 1
        cfg["reset"]["attempts"] = 3
        workdir = Path(tmp.name) / "round"
        dev = ad.QvaniseAdapter(cfg, sysfs_root=root, run=runner, sleep=clock.sleep,
                                clock=clock, workdir=workdir)
        return dev, usb, runner, clock

    def test_identify_states(self):
        for state, expect in (("fastboot", "fastboot"), ("edl", "edl"),
                              ("android", "android"), ("edl_qdl", "edl_qdl")):
            dev, usb, runner, clock = self.make(state=state)
            ident = dev.identify()
            self.assertEqual(ident["state"], expect, state)
            self.assertEqual(ident["serial_hint"], "YOUR_DEVICE_SERIAL")
            if expect in ("fastboot", "android"):
                self.assertEqual(ident["serial"], "YOUR_DEVICE_SERIAL")
            else:
                self.assertIsNone(ident["serial"])   # EDL is matched by vidpid only
        dev, usb, runner, clock = self.make()
        usb.remove()
        self.assertEqual(dev.identify()["state"], "absent")

    def test_edl_by_vidpid_with_foreign_serial(self):
        """Crash-EDL exposes the QUSB bulk serial, not the device serial."""
        dev, usb, runner, clock = self.make(state="edl")
        (usb.node / "serial").write_text("QUSB_BULK_CID:0448_SN:AD99B40F")
        ident = dev.identify()
        self.assertEqual(ident["state"], "edl")
        self.assertIsNone(ident["serial"])
        self.assertEqual(ident["serial_hint"], "QUSB_BULK_CID:0448_SN:AD99B40F")
        self.assertEqual(ident["vidpid"], "19d2:0112")

    def test_prepare_fastboot_stable(self):
        dev, usb, runner, clock = self.make(state="fastboot")
        result = dev.prepare()
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "fastboot")
        self.assertFalse(result["needs_physical"])

    def test_prepare_edl_residue_resets(self):
        dev, usb, runner, clock = self.make(state="edl")
        result = dev.prepare()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state"], "fastboot")
        self.assertGreaterEqual(runner.resets, 1)

    def test_prepare_android_needs_physical(self):
        dev, usb, runner, clock = self.make(state="android")
        result = dev.prepare()
        self.assertFalse(result["ok"])
        self.assertTrue(result["needs_physical"])
        self.assertEqual(runner.boots, [])
        self.assertEqual(runner.resets, 0)

    def test_cold_edl_autoreset_window(self):
        dev, usb, runner, clock = self.make(state="edl", cold_edl=True)
        orig_identify = dev.identify
        calls = {"n": 0}

        def flaky_identify():
            calls["n"] += 1
            if runner.resets >= 3 and calls["n"] >= 20:   # guard autoreset window opens
                usb.set_state("fastboot")
            return orig_identify()

        dev.identify = flaky_identify
        result = dev.prepare()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result.get("recovery"), "cold_edl_autoreset")
        self.assertIn("autoreset_wait_s", result)

    def test_wait_trigger_records_delay(self):
        dev, usb, runner, clock = self.make(state="fastboot")
        runner.boot_started = clock.t
        orig_identify = dev.identify

        def identify_after_edl():
            if clock.t - runner.boot_started >= 190:
                usb.set_state("edl")
            return orig_identify()

        dev.identify = identify_after_edl
        result = dev.wait_trigger(deadline=260)
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(result["edl_delay_s"], 180)
        self.assertLessEqual(result["edl_delay_s"], 260)

    def test_wait_trigger_timeout(self):
        dev, usb, runner, clock = self.make(state="fastboot")
        result = dev.wait_trigger(deadline=20)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no EDL within 20.0s")

    def test_reset_requires_two_attempts(self):
        dev, usb, runner, clock = self.make(state="edl", reset_works_after=1)
        result = dev.reset("fastboot")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["attempts"], 2)
        self.assertGreaterEqual(runner.resets, 2)

    def test_reset_refuses_android(self):
        dev, usb, runner, clock = self.make(state="android")
        result = dev.reset("fastboot")
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "android")
        self.assertEqual(runner.resets, 0)

    def test_boot_only_whitelisted(self):
        dev, usb, runner, clock = self.make(state="fastboot")
        result = dev.boot("/tmp/wrapped.img")
        self.assertTrue(result["ok"])
        self.assertEqual(len(runner.boots), 1)
        argv = runner.boots[0]
        self.assertIn("boot", argv)
        self.assertNotIn("flash", argv)
        self.assertNotIn("erase", argv)

    def test_collect_ramcon_dry_run_artifact(self):
        dev, usb, runner, clock = self.make(state="edl")
        dev.dry_run = True
        artifacts = dev.collect(["edl_ramcon"])
        self.assertEqual(len(artifacts), 1)
        art = artifacts[0]
        from dataclasses import asdict, is_dataclass
        data = asdict(art) if is_dataclass(art) else dict(art)
        self.assertEqual(data["name"], "RAMCON.BIN")
        self.assertEqual(data["kind"], "ramcon")
        self.assertEqual(data["size"], 2 * 1024 * 1024)
        self.assertEqual(len(data["sha256"]), 64)

    def test_verify_post_fastboot(self):
        dev, usb, runner, clock = self.make(state="fastboot")
        result = dev.verify_post()
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "fastboot")


class ParserTest(unittest.TestCase):
    def test_parse_synthetic_bline(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "RAMCON.BIN"
        path.write_bytes(_synthetic_ramcon())
        evidence = qparser.parse(path)
        self.assertTrue(evidence["markers"]["N01BOOT6.id5"])
        self.assertTrue(evidence["markers"]["thread_continue"])
        self.assertTrue(evidence["panics"]["panic"])
        self.assertEqual(evidence["panics"]["meta_fmt"], "0xfffffff0072dd96d")
        self.assertEqual(evidence["state"]["boot6_id5"], 1)
        self.assertIn("0x180710", evidence["state"]["cp"])
        self.assertEqual(evidence["artifact"]["size"], 2 * 1024 * 1024)
        self.assertEqual(len(evidence["artifact"]["sha256"]), 64)
        # core/judge.py normalized contract (top level)
        self.assertTrue(evidence["panic"])
        self.assertEqual(evidence["boot6_id5"], 1)
        self.assertTrue(evidence["thread_continue"])
        self.assertTrue(evidence["dump"]["ok"])
        self.assertEqual(evidence["dump"]["size"], 2 * 1024 * 1024)

    def test_judge_bline_pass(self):
        from core import judge
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "RAMCON.BIN"
        path.write_bytes(_synthetic_ramcon())
        evidence = qparser.parse(path)
        job = dict(line="B", parser="parser.py", expected={"panic_ok": True})
        result = judge.judge(job, evidence, dump=evidence["dump"],
                             post_state="fastboot", parser_ok=True)
        self.assertEqual(result["verdict"], "PASS", result)

    def test_parse_rejects_short_file(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "RAMCON.BIN"
        path.write_bytes(b"\x00" * 1024)
        with self.assertRaises(ValueError):
            qparser.parse(path)




class FakeService:
    """In-process stand-in for the plugbench HTTP service (+ published device state)."""

    def __init__(self, jobs=None, state_script=None, usb=None):
        self.jobs = [dict(j) for j in (jobs or [])]
        self.claims = []
        self.results = []
        self.states = []
        self.job_states = []
        self.published_state = None
        self.state_script = list(state_script or [])
        self.usb = usb
        self.lock = None
        self.active_job = None
        self.active_owner = None
        self.active_tag = None
        self.intent = None

    # queue ---------------------------------------------------------
    def queue(self):
        # same shape as core.service GET /api/devices/<id>/queue
        return {"device_id": "qvanise", "jobs": [dict(j) for j in self.jobs],
                "lock": self.lock, "paused": False, "pause_reason": "", "alerts": []}

    def heartbeat(self, job_id, owner):
        self.heartbeats = getattr(self, "heartbeats", [])
        self.heartbeats.append((job_id, owner))
        return {}

    def claim(self, job_id, owner, ttl_s=600):
        job = next(j for j in self.jobs if j["id"] == job_id)
        job["status"] = "running"
        job["owner"] = owner
        self.claims.append(job_id)
        self.active_job = job_id
        self.active_owner = owner
        return {"job": job}

    def job_state(self, job_id, owner, **payload):
        self.job_states.append(dict(job_id=job_id, owner=owner, **payload))
        return {}

    def result(self, job_id, owner, status, result):
        self.results.append((job_id, owner, status, result))
        if getattr(self, "active_job", None) == job_id:
            self.active_job = None
        job = next((j for j in self.jobs if j["id"] == job_id), None)
        if job is not None:
            job["status"] = status
        return {}

    # published device state ----------------------------------------
    def device_state(self, state, ident=None, window_seconds=None, needs_physical=None,
                     action=None, intent=None):
        if intent is not None:
            self.intent = intent
        entry = dict(state=state, ident=ident, window_seconds=window_seconds,
                     needs_physical=needs_physical, action=action)
        self.states.append(entry)
        self.published_state = state
        return {}

    def device_state_get(self):
        if self.state_script:
            state = self.state_script.pop(0)
        else:
            state = self.published_state or "absent"
        if state == "edl" and self.usb is not None:
            self.usb.set_state("edl")
        if state == "fastboot" and self.usb is not None:
            self.usb.set_state("fastboot")
        return dict(state=state, serial="YOUR_DEVICE_SERIAL",
                    vidpid="18d1:d00d" if state == "fastboot" else "19d2:0112",
                    intent=self.intent)

    def set_intent(self, owner, action, job_id=None, ttl_s=120):
        self.intent = None if owner is None else dict(
            owner=owner, action=action, job_id=job_id, ttl_s=ttl_s)
        return {}

    def active(self):
        if getattr(self, "active_job", None) is None:
            return None
        return dict(job_id=self.active_job, lock_owner=self.active_owner,
                    fresh=True, waiting_for_dump=False,
                    run_tag=self.active_tag, state="edl")

    def has_running_job(self):
        return any(j.get("status") == "running" for j in self.jobs)


def _job(job_id="job-1", image="/tmp/wrapped.img", run_tag="0x6b0cb6c6", priority=20,
         status="pending", serial="YOUR_DEVICE_SERIAL"):
    return dict(id=job_id, line="B", status=status, priority=priority,
                image=image, run_tag=run_tag, parser="parser.py",
                identity=dict(device_id="qvanise", serial=serial, vidpid="18d1:d00d"))


class WorkerTest(unittest.TestCase):
    """Resident worker: USB state + EDL dump-once / reset-once-to-Android (no boot)."""

    def make(self, initial="fastboot", jobs=None, schedule=None, embedded_tag=0x6B0CB6C6):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "usb"
        usb = FakeUsb(root)
        usb.set_state(initial)
        clock = FakeClock()
        runner = FakeRunner(usb, clock)
        if embedded_tag is not None:
            runner.embedded_tag = embedded_tag
        cfg = ad.load_config()
        cfg["tools"]["edl_dir"] = str(Path(tmp.name) / "edl")
        cfg["reset"]["fastboot_wait_s"] = 2
        cfg["reset"]["gap_s"] = 0.2
        cfg["reset"]["attempts"] = 2
        workdir = Path(tmp.name) / "wd"
        dev = ad.QvaniseAdapter(cfg, sysfs_root=root, run=runner, sleep=clock.sleep,
                                clock=clock, workdir=workdir)
        if schedule:
            orig_identify = dev.identify

            def identify():
                state = schedule[0][1]
                for at, value in schedule:
                    if clock.t >= at:
                        state = value
                usb.set_state(state)
                return orig_identify()

            dev.identify = identify
        service = FakeService(jobs, usb=usb)
        worker = W.StateWorker(dev, service, device_id="qvanise", poll_s=0.2,
                               workdir=workdir, clock=clock,
                               artifacts_root=Path(tmp.name) / "artifacts")
        return worker, dev, usb, runner, clock, service, Path(tmp.name)

    def test_fastboot_publishes_state_without_boot_or_dump(self):
        worker, dev, usb, runner, clock, service, tmp = self.make(
            initial="fastboot", jobs=[_job()])
        worker.tick()
        self.assertEqual(service.published_state, "fastboot")
        self.assertEqual(runner.boots, [])
        self.assertEqual(runner.dumps, 0)
        self.assertEqual(runner.resets, 0)

    def test_fastboot_window_seconds_published_on_leave(self):
        worker, dev, usb, runner, clock, service, tmp = self.make(
            initial="fastboot", schedule=[(0, "fastboot"), (1, "absent")])
        worker.tick()
        clock.sleep(1.0)
        worker.tick()
        leave = [s for s in service.states if s["state"] == "absent"]
        self.assertTrue(leave)
        self.assertGreaterEqual(leave[-1]["window_seconds"], 1.0)
        self.assertEqual(runner.boots, [])
        self.assertEqual(runner.dumps, 0)

    def test_edl_orphan_dumps_once_and_resets_to_android(self):
        worker, dev, usb, runner, clock, service, tmp = self.make(initial="edl", jobs=[])
        worker.tick()
        self.assertEqual(runner.dumps, 1)          # exactly one 2 MiB dump
        self.assertEqual(runner.resets, 0)         # dump tool already reset; worker sends none
        tag_dir = tmp / "artifacts" / "qvanise" / "0x6b0cb6c6"
        self.assertTrue((tag_dir / "dump.bin").is_file())
        self.assertTrue((tag_dir / "evidence.json").is_file())
        self.assertTrue((tag_dir / "phase.log").is_file())
        self.assertTrue((tag_dir / "orphan-dump.marker").is_file())
        self.assertEqual(service.results, [])
        self.assertIn("orphan_dump", [a["action"] for a in worker.actions])

    def test_edl_active_job_publishes_result_with_lock_owner(self):
        worker, dev, usb, runner, clock, service, tmp = self.make(
            initial="edl", jobs=[_job(status="running")])
        service.active_job = "job-1"
        service.active_owner = "task-owner"
        service.active_tag = "0x6b0cb6c6"
        worker.tick()
        self.assertEqual(runner.dumps, 1)
        self.assertEqual(runner.resets, 0)
        self.assertTrue(service.results, worker.actions)
        job_id, owner, status, payload = service.results[0]
        self.assertEqual((job_id, owner, status), ("job-1", "task-owner", "done"))
        self.assertEqual(payload["run_tag"], "0x6b0cb6c6")
        self.assertEqual(payload["post_state"], "android")
        self.assertEqual(payload["dump"]["size"], 2 * 1024 * 1024)

    def test_worker_recovers_active_lookup_after_dump_by_device_tag(self):
        for tag, expected in (("0x6b0cb6c6", 1), ("0x12345678", 0)):
            with self.subTest(tag=tag):
                worker, _, _, runner, _, service, _ = self.make(initial="edl")
                responses = iter([None, None, dict(job_id="job-1", lock_owner="owner",
                                                  run_tag=tag, fresh=True)])
                service.active = lambda: next(responses)
                worker.tick()
                self.assertEqual(runner.dumps, 1)
                self.assertEqual(len(service.results), expected)
                if expected:
                    self.assertEqual(service.results[0][:3], ("job-1", "owner", "done"))

    def test_dump_failure_is_bounded_to_two_attempts(self):
        worker, dev, usb, runner, clock, service, tmp = self.make(initial="edl", jobs=[])
        runner.dump_fails = True
        worker.tick()
        self.assertEqual(runner.dumps, 2)          # bounded retry (<=2), not infinite
        self.assertEqual(runner.resets, 0)         # no reset commands from the worker
        self.assertTrue(worker.needs_physical)     # device never re-enumerated
        clock.sleep(0.2)
        worker.tick()
        self.assertEqual(runner.dumps, 2)

    def test_dump_success_does_not_issue_reset_and_device_is_healthy(self):
        worker, dev, usb, runner, clock, service, tmp = self.make(initial="edl", jobs=[])
        worker.tick()
        self.assertEqual(runner.dumps, 1)
        self.assertEqual(runner.resets, 0)         # dump tool owns the final reset
        self.assertFalse(worker.needs_physical)    # device re-enumerated as fastboot
        blob = json.loads((tmp / "artifacts" / "qvanise" / "0x6b0cb6c6" / "phase.log").read_text())
        self.assertEqual(blob.get("reset_target"), "android")

    def test_events_jsonl_written(self):
        worker, dev, usb, runner, clock, service, tmp = self.make(initial="absent")
        worker.tick()
        path = worker.workdir / "worker-events.jsonl"
        self.assertTrue(path.is_file())
        lines = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        self.assertTrue(lines)
        for key in ("at", "state", "vidpid", "serial", "action"):
            self.assertIn(key, lines[0])


    def test_dump_session_error_stops_without_retry(self):
        worker, dev, usb, runner, clock, service, tmp = self.make(initial="edl", jobs=[])
        runner.dump_session_error = True
        worker.tick()
        self.assertEqual(runner.dumps, 1)          # no retry after a dead Sahara session
        self.assertEqual(runner.resets, 0)         # no reset commands from the worker
        phases = list((tmp / "artifacts" / "qvanise").glob("*/phase.log"))
        self.assertTrue(phases, "no artifact phase.log")
        blob = json.loads(phases[0].read_text())
        self.assertEqual(blob["dump_attempts"][-1].get("stopped"), "session_dead")

    def test_dump_retries_once_then_succeeds(self):
        worker, dev, usb, runner, clock, service, tmp = self.make(initial="edl", jobs=[])
        runner.dump_fail_times = 1
        worker.tick()
        self.assertEqual(runner.dumps, 2)          # bounded retry (<=2)
        self.assertEqual(runner.resets, 0)
        tag_dir = tmp / "artifacts" / "qvanise" / "0x6b0cb6c6"
        self.assertTrue((tag_dir / "dump.bin").is_file())
        self.assertFalse(worker.needs_physical)

    def test_worker_never_issues_extra_reset_after_dump(self):
        worker, dev, usb, runner, clock, service, tmp = self.make(initial="edl", jobs=[])
        worker.tick()
        self.assertEqual(runner.resets, 0)         # the dump tool already reset the device
        self.assertFalse(worker.needs_physical)
        self.assertIn("edl_reset_android", [a["action"] for a in worker.actions])

    def test_reset_failure_recovers_via_autoreset_window(self):
        worker, dev, usb, runner, clock, service, tmp = self.make(
            initial="edl", schedule=[(0, "edl"), (20, "android")])
        runner.cold_edl = True                     # every reset attempt fails
        worker.tick()
        # session-dead detection stops after the first reset attempt, then the
        # guard autoreset window brings Android back (bounded, no infinite retry).
        # the active ladder may issue one explicit edl reset before the guard
        # autoreset window brings Android back; bounded, no retry loop.
        self.assertEqual(runner.resets, 1)
        self.assertFalse(worker.needs_physical)    # guard autoreset brought the device back
        tag_dir = tmp / "artifacts" / "qvanise" / "0x6b0cb6c6"
        blob = json.loads((tag_dir / "phase.log").read_text())
        # phase.log must still record the reset bookkeeping for the round
        self.assertIn("reset_attempts", blob)
        self.assertEqual(blob.get("reset_target"), "android")

    def test_failed_dump_escalates_to_needs_physical_without_retry_loop(self):
        worker, dev, usb, runner, clock, service, tmp = self.make(initial="edl", jobs=[])
        runner.dump_fails = True                   # both dump attempts fail
        worker.tick()                              # dump failed: device never re-enumerated
        self.assertTrue(worker.needs_physical)
        self.assertEqual(runner.dumps, 2)          # bounded: exactly two attempts
        usb.set_state("edl")
        worker.edl_handled = False
        worker.prev_usb = None
        worker.tick()                              # needs_physical guard: no further dumping
        self.assertEqual(runner.dumps, 2)
class ExecutorTest(unittest.TestCase):
    """Executor: claim (fastboot+identity) -> boot -> wait EDL; never dump/reset."""

    def make(self, initial="fastboot", jobs=None, state_script=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "usb"
        usb = FakeUsb(root)
        usb.set_state(initial)
        clock = FakeClock()
        runner = FakeRunner(usb, clock, boot_goes_absent=True)
        cfg = ad.load_config()
        cfg["tools"]["edl_dir"] = str(Path(tmp.name) / "edl")
        cfg["reset"]["fastboot_wait_s"] = 1
        cfg["reset"]["gap_s"] = 0.2
        cfg["reset"]["attempts"] = 2
        workdir = Path(tmp.name) / "wd"
        dev = ad.QvaniseAdapter(cfg, sysfs_root=root, run=runner, sleep=clock.sleep,
                                clock=clock, workdir=workdir)
        service = FakeService(jobs, state_script=state_script, usb=usb)
        executor = X.TaskExecutor(dev, service, device_id="qvanise", poll_s=0.2,
                                  trigger_deadline_s=300, owner="test-exec",
                                  artifacts_root=Path(tmp.name) / "artifacts",
                                  workdir=workdir)
        return executor, dev, usb, runner, clock, service, Path(tmp.name)

    def test_boot_then_edl_delegates_to_worker_without_dump_or_reset(self):
        executor, dev, usb, runner, clock, service, tmp = self.make(
            jobs=[_job()], state_script=["fastboot", "absent", "edl"])
        result = executor.run_one()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["delegated_to_worker"])
        self.assertEqual(len(runner.boots), 1)
        self.assertEqual(runner.dumps, 0)          # worker owns the dump
        self.assertEqual(runner.resets, 0)         # worker owns the reset
        self.assertEqual(service.results, [])      # worker publishes the result

    def test_no_edd_reports_window_missed_without_device_ops(self):
        executor, dev, usb, runner, clock, service, tmp = self.make(
            initial="fastboot", jobs=[_job()],
            state_script=["fastboot", "absent", "absent"])
        executor.trigger_deadline_s = 1
        result = executor.run_one()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_edl")
        self.assertEqual(runner.dumps, 0)
        self.assertEqual(runner.resets, 0)
        job_id, owner, status, payload = service.results[0]
        self.assertEqual(status, "failed")
        self.assertTrue(payload["window_missed"])
        self.assertEqual(payload["max_window_attempts"], 2)

    def test_no_boot_when_state_not_fastboot(self):
        executor, dev, usb, runner, clock, service, tmp = self.make(
            initial="android", jobs=[_job()], state_script=["android"])
        result = executor.run_one()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "state_not_fastboot")
        self.assertEqual(runner.boots, [])
        self.assertEqual(service.results, [])

    def test_identity_mismatch_never_claims_or_boots(self):
        executor, dev, usb, runner, clock, service, tmp = self.make(
            jobs=[_job(serial="OTHER-SERIAL")],
            state_script=["fastboot", "fastboot"])
        result = executor.run_one()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_matching_job")
        self.assertEqual(runner.boots, [])
        self.assertEqual(service.claims, [])
if __name__ == "__main__":
    unittest.main(verbosity=2)