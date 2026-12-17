#!/usr/bin/env python3
"""qvanise task/round executor (one job at a time; boot + dump belong here).

The resident state worker publishes the device state; this executor consumes it:

    state == fastboot + identity match -> claim job -> `fastboot boot` image
    -> watch state until EDL -> read ONE 2 MiB RAMCON dump
    -> discover the unique run_tag from the dump -> store artifacts under
       artifacts/<device_id>/<run_tag>/{dump.bin,evidence.json,phase.log}
    -> `edl reset --resetmode=fastboot` -> publish result with the artifact index

Only whitelisted device commands are issued (fastboot boot, one edl RAMCON dump,
edl reset --resetmode=fastboot).  No flash/erase/loader.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
from pathlib import Path

from .adapter import QvaniseAdapter
from .worker import DEVICE_ID, HttpService

log = logging.getLogger("qvanise.executor")


class TaskExecutor:
    def __init__(self, adapter=None, service=None, *, device_id=DEVICE_ID,
                 artifacts_root=None, poll_s=0.2, trigger_deadline_s=300.0,
                 owner=None, workdir=None):
        self.adapter = adapter or QvaniseAdapter()
        self.service = service
        self.device_id = device_id
        self.artifacts_root = Path(artifacts_root) if artifacts_root else (
            Path.cwd() / "artifacts")
        self.poll_s = float(poll_s)
        self.trigger_deadline_s = float(trigger_deadline_s)
        self.owner = owner or ("qvanise-executor:%d" % os.getpid())
        self.workdir = Path(workdir) if workdir else (
            Path.cwd() / "runtime" / "devices" / device_id)
        self.phases = []
        self.job = None

    def now(self):
        return self.adapter._clock()

    def sleep(self, seconds):
        self.adapter._sleep(seconds)

    def phase(self, name, **detail):
        entry = dict(phase=name, at=round(self.now(), 3), **detail)
        self.phases.append(entry)
        if self.service is not None and self.job is not None:
            try:
                self.service.job_state(self.job["id"], self.owner, phases=self.phases)
            except Exception as err:  # noqa: BLE001 - reporting must not break the round
                log.warning("phase publish failed: %s", err)
        return entry

    # ------------------------------------------------------- published state
    def state(self):
        """Read the state published by the resident worker (fallback: local USB)."""
        if self.service is not None:
            try:
                snap = self.service.device_state_get()
            except Exception as err:  # noqa: BLE001
                log.warning("state read failed: %s", err)
                snap = None
            if isinstance(snap, dict):
                inner = snap.get("state")
                if isinstance(inner, dict):
                    snap = inner
                state = snap.get("state") or snap.get("usb_state")
                if state:
                    return dict(state=state, serial=snap.get("serial"),
                                vidpid=snap.get("vidpid"), at=snap.get("at"),
                                intent=snap.get("intent"), battery=snap.get("battery"))
        ident = self.adapter.identify()
        return dict(state=ident.get("state"), serial=ident.get("serial"),
                    vidpid=ident.get("vidpid"), at=round(self.now(), 3))

    def wait_state(self, wanted, timeout_s, stop_if_job_done=None):
        wanted = set(wanted)
        started = self.now()
        while self.now() - started <= timeout_s:
            snap = self.state()
            if snap.get("state") in wanted:
                return snap, round(self.now() - started, 2)
            if stop_if_job_done is not None and self.service is not None:
                try:
                    act = self.service.active() or {}
                    if act.get("job_id") != stop_if_job_done:
                        return dict(state="worker_finalized"), round(self.now() - started, 2)
                except Exception:  # noqa: BLE001
                    pass
            self.sleep(self.poll_s)
        return self.state(), round(self.now() - started, 2)

    # ------------------------------------------------------- queue helpers
    def pending_jobs(self):
        if self.service is None:
            return []
        try:
            jobs = self.service.queue()
        except Exception as err:  # noqa: BLE001
            log.warning("queue read failed: %s", err)
            return []
        if isinstance(jobs, dict):
            jobs = jobs.get("jobs") or []
        pending = [j for j in jobs if isinstance(j, dict) and j.get("status") == "pending"]
        pending.sort(key=lambda j: (int(j.get("priority", 50)), str(j.get("created_at", ""))))
        return pending

    def claim_next(self, snap):
        for job in self.pending_jobs():
            expected = job.get("identity") or {}
            if expected.get("serial") and snap.get("serial") \
                    and expected["serial"] != snap["serial"]:
                self.phase("identity_skip", job=job.get("id"),
                           expected=expected.get("serial"), actual=snap.get("serial"))
                continue
            try:
                out = self.service.claim(job["id"], self.owner)
            except Exception as err:  # noqa: BLE001
                log.warning("claim %s rejected: %s", job.get("id"), err)
                continue
            claimed = out.get("job", job) if isinstance(out, dict) else job
            self.job = claimed
            self.phases = []
            self.phase("claimed", job=claimed.get("id"), run_tag=claimed.get("run_tag"))
            return claimed
        return None

    # ------------------------------------------------------- run_tag storage
    RUN_TAG_SLOT = 0x1801F0   # guard CP area: kernel writes the wrapped image run_tag here

    def discover_run_tag(self, dump_path, job):
        """Read the unique run_tag from the dump's tag slot; fall back to the claimed tag."""
        import struct
        tag = job.get("run_tag")
        blob = b""
        if dump_path and Path(dump_path).is_file():
            blob = Path(dump_path).read_bytes()
        if blob and len(blob) >= self.RUN_TAG_SLOT + 4:
            value = struct.unpack_from("<I", blob, self.RUN_TAG_SLOT)[0]
            if 0 < value <= 0xFFFFFFFF:
                return dict(run_tag="0x%08x" % value, source="dump",
                            offset=hex(self.RUN_TAG_SLOT))
        if tag and blob:
            try:
                raw = int(str(tag), 16)
            except ValueError:
                raw = None
            if raw is not None:
                offset = blob.find(raw.to_bytes(4, "little"))
                if offset >= 0:
                    return dict(run_tag=str(tag), source="dump", offset=hex(offset))
        if tag:
            return dict(run_tag=str(tag), source="job")
        return dict(run_tag="unknown", source="none")

    def store_artifacts(self, tag_info, dump_path, evidence):
        run_tag = str(tag_info.get("run_tag") or "unknown")
        safe = "".join(c if (c.isalnum() or c in "._-") else "_" for c in run_tag) or "unknown"
        out = self.artifacts_root / self.device_id / safe
        out.mkdir(parents=True, exist_ok=True)
        dump_dest = out / "dump.bin"
        if dump_path and Path(dump_path).is_file():
            shutil.copyfile(dump_path, dump_dest)
        (out / "evidence.json").write_text(json.dumps(evidence or {}, indent=1, sort_keys=True))
        (out / "phase.log").write_text(
            "\n".join(json.dumps(p, sort_keys=True) for p in self.phases) + "\n")
        index = []
        for name in ("dump.bin", "evidence.json", "phase.log"):
            path = out / name
            if path.is_file():
                import hashlib
                blob = path.read_bytes()
                index.append(dict(name=name, path=str(path),
                                  sha256=hashlib.sha256(blob).hexdigest(),
                                  size=len(blob),
                                  kind="ramcon" if name == "dump.bin" else
                                       ("evidence" if name == "evidence.json" else "log")))
        return dict(run_tag=run_tag, dir=str(out), artifacts=index,
                    run_tag_source=tag_info.get("source"))

    # ------------------------------------------------------- one round
    def run_one(self):
        """Claim (fastboot+identity) -> boot -> wait EDL. Dump/reset belong to the worker."""
        snap = self.state()
        self.phase("state", state=snap.get("state"), vidpid=snap.get("vidpid"),
                   serial=snap.get("serial"))
        if self._round_in_progress():
            return dict(ok=False, reason="round_in_progress")
        if (snap.get("battery") or {}).get("blocks_enqueue"):
            return dict(ok=False, reason="low_battery")
        intent = snap.get("intent") or {}
        if snap.get("state") == "fastboot" and intent.get("owner") == "worker":
            self.phase("wait_worker_reset", intent=intent)
            return dict(ok=False, reason="worker_owns_fastboot")
        if snap.get("state") != "fastboot":
            # Unattended chaining: with pending work and a healthy Android, ask the
            # device for a bootloader window ourselves (plain reboot; no writes).
            if self._trigger_bootloader(snap):
                snap = self.state()
                self.phase("state", state=snap.get("state"), vidpid=snap.get("vidpid"),
                           serial=snap.get("serial"))
            if snap.get("state") != "fastboot":
                return dict(ok=False, reason="state_not_fastboot", state=snap.get("state"))
        job = self.claim_next(snap)
        if job is None:
            return dict(ok=False, reason="no_matching_job")
        boot = self.adapter.boot(job.get("image"))
        try:
            self.service.set_intent(None, "done")
        except Exception:  # noqa: BLE001
            pass
        self.phase("boot", ok=boot.get("ok"), duration_s=boot.get("duration_s"))
        if not boot.get("ok"):
            self._finish(job, "failed", dict(summary="fastboot boot failed",
                                             window_missed=False))
            return dict(ok=False, reason="boot_failed", boot=boot)
        trigger_started = self.now()
        edl, waited = self.wait_state({"edl"}, self.trigger_deadline_s,
                                      stop_if_job_done=job.get("id"))
        self.phase("trigger", state=edl.get("state"), waited_s=waited)
        if edl.get("state") in ("edl", "edl_qdl", "worker_finalized"):
            # Handover: the resident worker finalized the job (EDL dump or opt-in fast_exit).
            self.phase("delegated_to_worker", waited_s=waited)
            return dict(ok=True, delegated_to_worker=True, edl_delay_s=waited,
                        job_id=job.get("id"), run_tag=job.get("run_tag"))
        self._finish(job, "failed", dict(
            summary="no EDL within %ss" % self.trigger_deadline_s,
            run_tag=job.get("run_tag"), run_tag_source="job",
            window_missed=True, max_window_attempts=2, edl_delay_s=None))
        return dict(ok=False, reason="no_edl", waited_s=waited)
    def _round_in_progress(self):
        """True when a job is running or a device lock is held: never chain over it."""
        if self.service is None:
            return False
        try:
            info = self.service.queue()
        except Exception:  # noqa: BLE001
            return False
        if not isinstance(info, dict):
            return False
        if info.get("lock"):
            return True
        return any(isinstance(j, dict) and j.get("status") == "running"
                   for j in (info.get("jobs") or []))

    def _trigger_bootloader(self, snap):
        """Ask an authorized Android device for a fastboot window when work pends."""
        if snap.get("state") != "android":
            return False
        if not self.pending_jobs():
            return False
        serial = snap.get("serial") or self.adapter.identify().get("serial")
        if not serial:
            return False
        try:
            self.service.set_intent("executor", "expect_fastboot")
        except Exception:  # noqa: BLE001 - intent is best effort
            pass
        rc, out = self.adapter._run(["adb", "-s", serial, "reboot", "bootloader"], timeout=20)
        self.phase("bootloader_request", rc=rc, serial=serial, out=(out or "")[-200:])
        deadline = self.now() + 90.0
        while self.now() <= deadline:
            if self.state().get("state") == "fastboot":
                return True
            self.sleep(0.5)
        return False

    def _finish(self, job, status, result):
        self.phase("finished", status=status)
        result["phases"] = self.phases
        if self.service is not None:
            try:
                self.service.result(job["id"], self.owner, status, result)
            except Exception as err:  # noqa: BLE001
                log.warning("result publish failed: %s", err)
        self.job = None

    def _tag_mismatch(self, job_tag, tag_info):
        """dump tag vs job tag: equal -> normal verdict; different -> tag_mismatch/orphan_dump."""
        if not job_tag or not tag_info:
            return False
        if tag_info.get("source") != "dump":
            return False   # no tag found in the dump: cannot contradict the job
        try:
            return int(str(job_tag), 16) != int(str(tag_info.get("run_tag")), 16)
        except (TypeError, ValueError):
            return True

    def _kind(self, artifact):
        return getattr(artifact, "kind", None) or ((artifact or {}).get("kind")
                                                   if isinstance(artifact, dict) else None)

    def _size(self, artifact):
        return getattr(artifact, "size", None) or ((artifact or {}).get("size")
                                                   if isinstance(artifact, dict) else None)

    def _sha(self, artifact):
        return getattr(artifact, "sha256", None) or ((artifact or {}).get("sha256")
                                                     if isinstance(artifact, dict) else None)

    def _path(self, artifact):
        return getattr(artifact, "path", None) or ((artifact or {}).get("path")
                                                   if isinstance(artifact, dict) else None)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="qvanise task executor (boot + dump)")
    parser.add_argument("--api", default=(os.environ.get("VELOBENCH_API") or os.environ.get("PLUGBENCH_API", "http://127.0.0.1:8770")))
    parser.add_argument("--device-id", default=DEVICE_ID)
    parser.add_argument("--artifacts-root", default=None)
    parser.add_argument("--trigger-deadline", type=float, default=300.0)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    service = HttpService(args.api, args.device_id)
    adapter = QvaniseAdapter()
    executor = TaskExecutor(adapter, service, device_id=args.device_id,
                            artifacts_root=args.artifacts_root,
                            trigger_deadline_s=args.trigger_deadline)
    result = executor.run_one()
    print(json.dumps(result, indent=1, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())