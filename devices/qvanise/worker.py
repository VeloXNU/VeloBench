#!/usr/bin/env python3
"""qvanise resident state worker (one daemon per device).

Scope (user requirement): this daemon only *observes* and *publishes* state; it
never boots an image and never dumps memory.

    every 0.2 s read USB sysfs (vidpid + serial; no adb decisions)
        fastboot (18d1:d00d)  -> publish {state: fastboot, vidpid, serial, at}
        EDL      (19d2:0112)  -> publish edl; if NO task is running: whitelist
                                 `edl reset --resetmode=fastboot` (reset only, no read)
        android  (19d2:1352 / 18d1:d001) -> publish android, stay idle
        absent                -> publish absent, wait

Task execution (boot -> EDL -> dump -> tag -> reset) lives in executor.py.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import urllib.error
import urllib.request
from pathlib import Path

from .adapter import QvaniseAdapter
from .usb_capture import UsbLogCapture, inspect_usb_log_bytes

log = logging.getLogger("qvanise.worker")
DEVICE_ID = "qvanise"

STATE_NAMES = dict(fastboot="fastboot", edl="edl", edl_qdl="edl",
                   usb_debug="booting", android="android", absent="absent",
                   other="absent")


class HttpService:
    """Minimal plugbench HTTP client (queue + device state)."""

    def __init__(self, base="http://127.0.0.1:8770", device_id=DEVICE_ID, timeout=5):
        self.base = base.rstrip("/")
        self.device_id = device_id
        self.timeout = timeout

    def _call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", "replace")[:300]
            raise RuntimeError("HTTP %s %s: %s" % (err.code, path, detail)) from err
        return json.loads(raw) if raw.strip() else {}

    def queue(self):
        return self._call("GET", "/api/devices/%s/queue" % self.device_id) or []

    def device_state(self, state, ident, window_seconds=None, needs_physical=None,
                     action=None, intent=None):
        event = dict(at=ident.get("at"), state=state, vidpid=ident.get("vidpid"),
                     serial=ident.get("serial"), serial_hint=ident.get("serial_hint"),
                     action=action)
        body = {"state": state, "last_event": event,
                "window_seconds": window_seconds,
                "needs_physical": needs_physical,
                "source": "qvanise-state-worker"}
        if intent is not None:
            body["intent"] = intent
        return self._call("PUT", "/api/devices/%s/state" % self.device_id, body)

    def device_state_get(self):
        """Full published snapshot (state, serial, intent, ...).

        The service wraps it as {"state": <snapshot>}; unwrap here so every
        caller sees the snapshot directly.
        """
        try:
            out = self._call("GET", "/api/devices/%s/state" % self.device_id)
        except (RuntimeError, OSError, ValueError):
            return {}
        if isinstance(out, dict):
            inner = out.get("state")
            if isinstance(inner, dict):
                return inner
            return out
        return {}

    def set_intent(self, owner, action, job_id=None, ttl_s=120):
        """Declare who owns the next fastboot window (best effort)."""
        try:
            snap = self.device_state_get()
            state = snap.get("state") or "absent"
            if owner is None:
                body = {"state": state, "intent": None, "source": "intent"}
            else:
                body = {"state": state, "source": "intent",
                        "intent": dict(owner=owner, action=action,
                                       job_id=job_id, ttl_s=ttl_s)}
            return self._call("PUT", "/api/devices/%s/state" % self.device_id, body)
        except (RuntimeError, OSError, ValueError):
            return {}

    def claim(self, job_id, owner, ttl_s=600):
        return self._call("POST", "/api/devices/%s/queue/%s/claim" % (self.device_id, job_id),
                          {"owner": owner, "ttl_s": ttl_s})

    def heartbeat(self, job_id, owner):
        """Keep the device lock alive while a round is being handled."""
        if not job_id or not owner:
            return {}
        try:
            return self._call(
                "POST", "/api/devices/%s/queue/%s/heartbeat" % (self.device_id, job_id),
                {"owner": owner})
        except (RuntimeError, OSError, ValueError):
            return {}

    def job_state(self, job_id, owner, **payload):
        body = dict(owner=owner)
        body.update(payload)
        return self._call("POST", "/api/devices/%s/queue/%s/state" % (self.device_id, job_id),
                          body)

    def result(self, job_id, owner, status, result):
        return self._call("POST", "/api/devices/%s/queue/%s/result" % (self.device_id, job_id),
                          {"owner": owner, "status": status, "result": result})

    def active(self):
        """fw service: GET /api/devices/<id>/active -> {job_id, fresh, waiting_for_dump,...}"""
        try:
            return self._call("GET", "/api/devices/%s/active" % self.device_id)
        except (RuntimeError, OSError, ValueError) as err:
            log.warning("active job lookup failed: %s", err)
            return None

    def has_running_job(self):
        try:
            jobs = self.queue()
        except (RuntimeError, OSError, ValueError):
            return False
        if isinstance(jobs, dict):
            jobs = jobs.get("jobs") or []
        return any(isinstance(j, dict) and j.get("status") == "running" for j in jobs)


class StateWorker:
    """Resident observer: publishes USB state; resets orphan EDL only."""

    def __init__(self, adapter=None, service=None, *, device_id=DEVICE_ID, poll_s=0.2,
                 workdir=None, orphan_reset=True, reset_on_edl_only_when_idle=True,
                 clock=None, artifacts_root=None, status_every=30.0,
                 fastboot_reset=None):
        self.adapter = adapter or QvaniseAdapter()
        self.adapter.cfg["dump_single_shot"] = True   # EDL is dumped exactly once
        self.artifacts_root = Path(artifacts_root) if artifacts_root else (
            Path.cwd() / "artifacts")
        self.needs_physical = False
        self.fail_streak = dict(dump=0, reset=0)
        self.service = service
        self.device_id = device_id
        self.poll_s = float(poll_s)
        self.clock = clock or __import__("time").time
        self.workdir = Path(workdir) if workdir else (
            Path.cwd() / "runtime" / "devices" / device_id)
        self.orphan_reset = bool(orphan_reset)
        self.reset_on_edl_only_when_idle = bool(reset_on_edl_only_when_idle)
        self.state = "UNKNOWN"
        self.prev_usb = None
        self.fastboot_appeared_at = None
        self.window_seconds = None
        self.edl_handled = False
        self.events = []
        self.actions = []
        self._usb_capture = None
        self._usb_capture_stats = None
        self._usb_staging_path = self.workdir / "usb-capture-active.log"
        self._usb_touch_stop = None
        self._usb_touch_thread = None
        self._usb_touch_job_id = None
        self._usb_touch_result = None
        self._last_usb_hb = 0.0
        self.status_every = float(status_every or 0)
        self._last_status_log = 0.0
        # Offline workers have no executor to hand a fastboot window to, so they
        # must never reset fastboot themselves (that would steal the boot window).
        self.fastboot_reset = bool(fastboot_reset) if fastboot_reset is not None \
            else (service is not None)

    def now(self):
        return self.adapter._clock()

    def sleep(self, seconds):
        self.adapter._sleep(seconds)

    def ident(self):
        ident = self.adapter.identify()
        ident = dict(ident)
        ident["at"] = round(self.now(), 3)
        return ident

    def record(self, ident, state, action=None, detail=None):
        entry = dict(at=ident.get("at"), state=state, vidpid=ident.get("vidpid"),
                     serial=ident.get("serial"), serial_hint=ident.get("serial_hint"),
                     action=action, window_seconds=self.window_seconds, detail=detail)
        self.events.append(entry)
        try:
            self.workdir.mkdir(parents=True, exist_ok=True)
            with open(self.workdir / "worker-events.jsonl", "a") as fh:
                fh.write(json.dumps(entry, sort_keys=True) + "\n")
        except OSError:
            pass
        log.info("state=%-7s vidpid=%s serial=%s%s", state,
                 ident.get("vidpid") or "-",
                 ident.get("serial") or ident.get("serial_hint") or "-",
                 (" action=" + action) if action else "")
        if self.service is not None:
            try:
                self.service.device_state(state, ident, window_seconds=self.window_seconds,
                                          action=action)
            except (RuntimeError, OSError, ValueError) as err:
                log.warning("state publish failed: %s", err)
        return entry

    def has_active_round(self):
        """Active round == running job + fresh device-lock heartbeat (service truth)."""
        if self.service is None:
            return False
        try:
            active = self.service.active()
        except (RuntimeError, OSError, ValueError) as err:
            log.warning("active read failed: %s", err)
            active = None
        if isinstance(active, dict):
            if active.get("job_id") is None:
                return False
            return bool(active.get("fresh") or active.get("waiting_for_dump"))
        try:
            data = self.service.queue()
        except (RuntimeError, OSError, ValueError) as err:
            log.warning("queue read failed: %s", err)
            return False
        if isinstance(data, dict):
            jobs = data.get("jobs") or []
            lock = data.get("lock")
        else:
            jobs, lock = (data or []), None
        if not lock:
            return False
        ts = lock.get("heartbeat_ts")
        if ts is None:
            raw = lock.get("heartbeat_at") or lock.get("acquired_at")
            try:
                from datetime import datetime
                ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
            except (TypeError, ValueError):
                return True   # unknown heartbeat: be conservative, treat as active
        ttl = float(lock.get("ttl_s") or 120)
        if self.clock() - float(ts) > ttl:
            return False      # task died / heartbeat stale -> orphan
        return True           # fresh device lock == an active round owns the EDL

    def _clear_usb_staging(self) -> None:
        stage_dir = self._usb_staging_path.parent
        for p in (self._usb_staging_path, stage_dir / "firmware.log",
                  stage_dir / "kernel.log", stage_dir / "ios.log"):
            try:
                p.unlink()
            except OSError:
                pass
        shots = stage_dir / "screenshots"
        if shots.is_dir():
            for sp in shots.glob("*.png"):
                try:
                    sp.unlink()
                except OSError:
                    pass

    def tick(self):
        ident = self.ident()
        usb = ident.get("state")
        state = STATE_NAMES.get(usb, "absent")
        changed = usb != self.prev_usb
        if state == "fastboot" and self.fastboot_appeared_at is None:
            self.fastboot_appeared_at = self.now()
            self.window_seconds = None
        elif state != "fastboot" and self.fastboot_appeared_at is not None:
            self.window_seconds = round(self.now() - self.fastboot_appeared_at, 2)
            self.fastboot_appeared_at = None
            changed = True
        if changed:
            self.prev_usb = usb
            self.state = state
            self.record(ident, state, action="usb_change")
        if usb == "usb_debug":
            if self._usb_capture is not None and not self._usb_capture.is_active():
                if self._usb_touch_stop is not None:
                    self._usb_touch_stop.set()
                self._usb_capture_stats = self._usb_capture.stop()
                self._usb_capture = None
            if self._usb_capture is None and ident.get("tty"):
                self.workdir.mkdir(parents=True, exist_ok=True)
                self._usb_capture = UsbLogCapture(
                    ident["tty"],
                    self._usb_staging_path,
                    vidpid=ident.get("vidpid") or "1209:316d",
                    clock=self.clock,
                )
                self._usb_capture.start()
                self.record(ident, state, action="usb_capture_start",
                            detail=dict(tty=ident.get("tty")))
            if self._usb_capture is not None and self.service is not None:
                try:
                    active = self.service.active() or {}
                except (RuntimeError, OSError, ValueError):
                    active = {}
                job_id = active.get("job_id")
                owner = active.get("lock_owner")
                if job_id and owner and (self.now() - self._last_usb_hb) >= 30.0:
                    try:
                        self.service.heartbeat(job_id, owner)
                        self._last_usb_hb = self.now()
                    except (RuntimeError, OSError, ValueError) as err:
                        log.warning("usb_debug heartbeat failed: %s", err)
                script_spec = active.get("usb_script") or (os.environ.get("VELOBENCH_USB_SCRIPT") or os.environ.get("PLUGBENCH_USB_SCRIPT"))
                if (script_spec and self._usb_touch_thread is None
                        and job_id != self._usb_touch_job_id):
                    import threading
                    from .usb_touch import run_touch_script
                    stop_ev = threading.Event()
                    self._usb_touch_stop = stop_ev
                    self._usb_touch_job_id = job_id
                    cap = self._usb_capture
                    run_tag = active.get("run_tag")
                    if run_tag:
                        safe_tag = "".join(
                            c if (c.isalnum() or c in "._-") else "_"
                            for c in str(run_tag)
                        ) or "unknown"
                        shots_dir = self.artifacts_root / self.device_id / safe_tag / "screenshots"
                    else:
                        shots_dir = self.workdir / "screenshots"

                    def _run_bench():
                        res = run_touch_script(
                            cap, script_spec, stop_event=stop_ev, output_dir=shots_dir
                        )
                        self._usb_touch_result = res
                        log.info("usb touch script finished: %s", res)

                    t = threading.Thread(
                        target=_run_bench, name="qvanise-usb-touch-bench", daemon=True
                    )
                    self._usb_touch_thread = t
                    t.start()
                    self.record(ident, state, action="usb_touch_start",
                                detail=dict(script=str(script_spec), job=job_id))
        elif self._usb_capture is not None:
            if self._usb_touch_stop is not None:
                self._usb_touch_stop.set()
            if self._usb_touch_thread is not None:
                self._usb_touch_thread.join(timeout=1.0)
                self._usb_touch_thread = None
                self._usb_touch_stop = None
            self._usb_capture_stats = self._usb_capture.stop()
            self._usb_capture = None
            self.record(ident, state, action="usb_capture_stop", detail=dict(
                bytes=self._usb_capture_stats.get("bytes", 0),
                lines=self._usb_capture_stats.get("lines", 0),
                banner_seen=self._usb_capture_stats.get("banner_seen", False),
            ))
        if changed and state == "fastboot" and not getattr(self, "_return_android_pending", False):
            self._usb_capture_stats = None
            self._usb_touch_job_id = None
            self._usb_touch_thread = None
            self._usb_touch_result = None
            self._clear_usb_staging()
        if state != "fastboot":
            self._fastboot_reset_done = False
        if state == "android":
            # Opt-in host-initiated fast exit (CTRL_REBOOT -> PSCI reset -> Android):
            # finalize using captured USB logs + screenshots without waiting for EDL.
            if (isinstance(self._usb_touch_result, dict)
                    and self._usb_touch_result.get("host_exit_sent")
                    and self._usb_staging_path.is_file()
                    and self._usb_staging_path.stat().st_size > 0
                    and self.service is not None):
                self._finish_host_exit_job(ident)
            # Android == clean slate: the EDL cycle (dump -> fastboot -> reboot ->
            # android) is finished, so drop every per-EDL flag and the manual-recovery
            # marker.  Later fastboot windows belong to a task, not to this worker.
            self.edl_handled = False
            self._return_android_pending = False
            self._fastboot_reset_done = False
            self._usb_capture_stats = None
            self._usb_touch_result = None
            self._clear_usb_staging()
            if self.needs_physical:
                self.needs_physical = False
                self.fail_streak = dict(dump=0, reset=0)
                if self.service is not None:
                    try:
                        self.service.device_state("android", ident, needs_physical=False,
                                                  action="edl_state_cleared")
                    except (RuntimeError, OSError, ValueError) as err:
                        log.warning("clear needs_physical failed: %s", err)
                log.info("android reached: EDL state cleared (needs_physical=False)")
        if state == "fastboot" and self.fastboot_reset and getattr(
                self, "_return_android_pending", False) and not self.needs_physical \
                and not getattr(self, "_fastboot_reset_done", False):
            intent = {}
            if self.service is not None:
                try:
                    intent = (self.service.device_state_get() or {}).get("intent") or {}
                except (RuntimeError, OSError, ValueError):
                    intent = {}
            if intent.get("owner") != "executor":
                # This fastboot window is ours (post-EDL reset or idle): bring the
                # device back to Android.  The executor never reboots fastboot.
                if self.service is not None:
                    self.service.set_intent("worker", "resetting_android")
                res = self.adapter.ensure_android_once(timeout_s=30.0)
                if self.service is not None:
                    self.service.set_intent(None, "done")
                self._fastboot_reset_done = True
                self.record(ident, "fastboot", action="reset_to_android",
                            detail=dict(ok=res.get("ok"), state=res.get("state")))
        if state == "edl" and not self.edl_handled:
            self.edl_handled = True
            if self.needs_physical:
                return self.state
            active = {}
            if self.service is not None:
                try:
                    active = self.service.active() or {}
                except (RuntimeError, OSError, ValueError):
                    active = {}
            job_id = active.get("job_id")
            owner = active.get("lock_owner")
            job_tag = active.get("run_tag")
            # ---- bounded EDL dump: <=2 attempts, stop on a dead Sahara session ----
            if job_id and owner and self.service is not None:
                self.service.heartbeat(job_id, owner)
            log.info("EDL detected: dumping RAMCON (job=%s tag=%s)", job_id, job_tag)
            self.record(ident, "edl", action="edl_dump")
            self.actions.append(dict(at=round(self.now(), 3), action="edl_dump",
                                     state="edl", job=job_id))
            artifacts, ramcon, dump_attempts = [], [], []
            for attempt in (1, 2):
                if attempt > 1:
                    if self._edl_session_dead():
                        dump_attempts.append(dict(attempt=attempt, stopped="session_dead"))
                        break
                    self._gap_sleep(3.0)
                arts = self.adapter.collect(["edl_ramcon"])
                ram = [a for a in arts if self._kind(a) == "ramcon"]
                dump_attempts.append(dict(attempt=attempt, ok=bool(ram),
                                          size=self._size(ram[0]) if ram else 0))
                if ram:
                    artifacts, ramcon = arts, ram
                    break
                if self._edl_session_dead():
                    dump_attempts[-1]["stopped"] = "session_dead"
                    break
            if ramcon:
                log.info("EDL dump ok: %s bytes", self._size(ramcon[0]))
            else:
                log.warning("EDL dump failed after %d attempt(s): %s",
                            len(dump_attempts), [a.get("stopped") for a in dump_attempts])
            if job_id and owner and self.service is not None:
                self.service.heartbeat(job_id, owner)   # dump may take a while
            dump_path = Path(self._path(ramcon[0])) if ramcon else None
            tag_info = self.adapter.discover_run_tag(dump_path, job_tag)
            # ---- worker-owned reset: after the dump, ensure the device is back in
            # Android (the dump tool's final reset may land in fastboot; reboot it
            # and confirm).  The executor never touches fastboot besides booting.
            if job_id and owner and self.service is not None:
                self.service.heartbeat(job_id, owner)   # keep lock through reset
            reset, reset_attempts, recovery_events = None, [], []
            self._return_android_pending = True
            self._fastboot_reset_done = False
            if self.service is not None:
                self.service.set_intent("worker", "resetting_android", job_id=job_id)
            # ---- post-dump ladder (Qualcomm Sahara spec based) -------------
            # The dump tool already sends 0x7 RESET when its session is alive.
            # If the target already dropped the session, the documented recovery
            # is 0x13 (reset Sahara state machine -> target re-sends HELLO) and
            # then 0x7 reset.  Only after that fall back to edl reset, then
            # guard autoreset, then needs_physical.
            if job_id and owner and self.service is not None:
                self.service.heartbeat(job_id, owner)   # keep lock through reset
            reset, reset_attempts, recovery_events = None, [], []
            self._return_android_pending = True
            self._fastboot_reset_done = False
            if self.service is not None:
                self.service.set_intent("worker", "resetting_android", job_id=job_id)

            state = self._wait_reenum(2.0)
            log.info("after dump: usb=%s (2s grace for the tool's own 0x7 reset)", state)

            if ramcon and state == "edl":
                log.info("still EDL -> sahara_reset.py (0x13 state-machine reset + 0x7)")
                rc, out = self.adapter.sahara_reset()
                reset_attempts.append(dict(attempt="sahara_reset", rc=rc,
                                           out=(out or "")[-300:]))
                log.info("sahara_reset rc=%s tail=%s", rc, (out or "").strip().splitlines()[-1:])
                state = self._wait_reenum(10.0)

            if ramcon and state == "edl":
                log.info("still EDL -> edl reset --resetmode=fastboot")
                rc, out = self.adapter._edl_reset("fastboot")
                reset_attempts.append(dict(attempt="edl_reset_fastboot", rc=rc,
                                           out=(out or "")[-200:]))
                log.info("edl reset fastboot rc=%s", rc)
                state = self._wait_reenum(10.0)

            log.info("after reset attempts: usb=%s (sahara_reset + edl reset done)", state)

            if ramcon and state in ("fastboot", "android"):
                log.info("device is back (%s) -> confirm Android", state)
                reset = self.adapter.ensure_android_once()
            if self.service is not None:
                self.service.set_intent(None, "done")
            reset_attempts.extend((reset or {}).get("attempts") or [])
            if reset and reset.get("ok"):
                self._return_android_pending = False
            if not reset or not reset.get("ok"):
                log.info("no Android yet: waiting guard autoreset (<=60s)")
                recovered = self._wait_autoreset_recovery(60.0)
                recovery_events.append(recovered)
                if recovered.get("state") in ("android", "fastboot"):
                    reset = dict(ok=recovered["state"] == "android",
                                 state=recovered["state"], mode="autoreset")
                    log.info("autoreset recovered: state=%s", recovered.get("state"))
                else:
                    self.needs_physical = True
                    log.warning("device stuck in EDL; needs physical power cycle")
            reset_target = "android"
            reset_fallback = False
            reset_detail = reset_attempts
            log.info("reset -> android: ok=%s state=%s",
                     (reset or {}).get("ok"), (reset or {}).get("state"))
            # The active endpoint can time out during boot. Once USB recovery is
            # complete, use the device-written tag to identify the owning round.
            if not (job_id and owner) and self.service and tag_info.get("source") == "dump":
                for attempt in range(3):
                    try:
                        candidate = self.service.active()
                    except (RuntimeError, OSError, ValueError):
                        candidate = None
                    if candidate is not None:
                        if (candidate.get("fresh") and candidate.get("job_id")
                                and candidate.get("lock_owner")
                                and candidate.get("run_tag") == tag_info["run_tag"]):
                            active = candidate
                            job_id = active["job_id"]
                            owner = active["lock_owner"]
                            job_tag = active["run_tag"]
                        break
                    if attempt < 2:
                        self.sleep(1)
            if ramcon:
                try:
                    evidence = self.adapter.parse(
                        artifacts,
                        parser_path=active.get("parser"),
                        run_tag=job_tag,
                    )
                except TypeError:
                    evidence = self.adapter.parse(artifacts)
            else:
                evidence = None
            stored = self.store_artifacts(tag_info, dump_path, evidence, job_id,
                                          dump_attempts=dump_attempts,
                                          reset_attempts=reset_detail,
                                          recovery_events=recovery_events,
                                          reset_target=reset_target,
                                          reset_fallback_fastboot=reset_fallback)
            self.phase_actions = getattr(self, "phase_actions", [])
            self.actions.append(dict(at=round(self.now(), 3), action="edl_reset_android",
                                     ok=bool(reset and reset.get("ok")),
                                     state=(reset or {}).get("state"),
                                     reset_target=reset_target,
                                     reset_fallback_fastboot=reset_fallback,
                                     reset_attempts=reset_detail))
            now_ident = self.ident()
            now_state = now_ident.get("state") or "edl"
            log.info("post-dump end state: usb=%s ok=%s reset_attempts=%s",
                     now_state, bool(reset and reset.get("ok")),
                     [a.get("attempt") for a in reset_detail])
            self.record(now_ident, now_state,
                        action="edl_reset_android" if (reset and reset.get("ok"))
                        else "edl_reset_failed",
                        detail=dict(reset_target=reset_target,
                                    reset_fallback_fastboot=reset_fallback,
                                    reset_attempts=reset_detail))
            # ---- circuit breaker: two consecutive failures in one stage ----
            self._stage_result("dump", bool(ramcon))
            self._stage_result("reset", bool(reset and reset.get("ok")))
            if self.needs_physical:
                self.record(self.ident(), "edl", action="needs_physical")
                if self.service is not None:
                    try:
                        self.service.device_state("edl", self.ident(), needs_physical=True,
                                                  action="needs_physical")
                    except (RuntimeError, OSError, ValueError):
                        pass
                # Never leave an active round hanging on a failed dump: publish a
                # failed result so the queue lock is released and the job is final.
                if job_id and owner:
                    try:
                        self.service.result(job_id, owner, "failed", dict(
                            run_tag=job_tag, run_tag_source="job",
                            dump=dict(ok=False, size=0, sha256=None),
                            parser_ok=False, post_state="edl", edl_delay_s=None,
                            dump_attempts=dump_attempts, reset_attempts=reset_detail,
                            reset_target=reset_target,
                            recovery_events=recovery_events,
                            needs_physical=True,
                            window_missed=True,
                            summary="needs_physical: EDL dump unavailable; manual recovery required"))
                        self.record(self.ident(), "edl", action="job_result_failed")
                    except (RuntimeError, OSError, ValueError) as err:
                        log.warning("failed-result publish failed: %s", err)
                return self.state
            if job_id and owner and stored is not None:
                result = dict(run_tag=stored.get("run_tag"),
                              run_tag_source=stored.get("run_tag_source"),
                              dump=dict(ok=bool(ramcon),
                                        size=self._size(ramcon[0]) if ramcon else 0,
                                        sha256=self._sha(ramcon[0]) if ramcon else None),
                              evidence=evidence, parser_ok=evidence is not None,
                              post_state=(reset or {}).get("state"),
                              edl_delay_s=None,
                              dump_attempts=dump_attempts,
                              reset_attempts=reset_detail,
                              reset_target=reset_target,
                              reset_fallback_fastboot=reset_fallback,
                              recovery_events=recovery_events,
                              artifacts=stored.get("artifacts") or [],
                              summary="EDL round -> %s" % stored.get("dir"))
                try:
                    self.service.result(job_id, owner, "done" if ramcon else "failed", result)
                    self.record(self.ident(), "edl", action="job_result")
                except (RuntimeError, OSError, ValueError) as err:
                    log.warning("job result publish failed: %s", err)
            else:
                orphan_ident = self.ident()
                self.state = orphan_ident.get("state") or self.state
                self.record(orphan_ident, self.state, action="orphan_dump",
                            detail=dict(tag=stored.get("run_tag") if stored else None,
                                        dir=stored.get("dir") if stored else None))
                self.actions.append(dict(at=round(self.now(), 3), action="orphan_dump",
                                         tag=stored.get("run_tag") if stored else None))
        if state != "edl":
            self.edl_handled = False
        return self.state

    def _wait_reenum(self, timeout_s):
        """Poll until the device leaves EDL (android/fastboot); return the state."""
        deadline = self.now() + float(timeout_s)
        while self.now() <= deadline:
            state = self.ident().get("state")
            if state in ("android", "fastboot"):
                return state
            self.sleep(0.5)
        return self.ident().get("state")

    def _sahara_kick(self):
        """Re-open the Sahara session with no table read; its reset may kick the device."""
        edl_dir = Path(self.adapter.cfg.get("tools", {}).get("edl_dir") or ".")
        try:
            self.adapter._run(
                self.adapter.sudo + ["env", "SKIP_EXTRA=1", "CAP_PARTITIONS=NONE",
                 str(edl_dir / ".venv/bin/python"), "-u", "sahara_dump_extra.py"],
                timeout=60, cwd=edl_dir)
        except (OSError, RuntimeError) as err:  # best effort
            log.warning("sahara kick failed: %s", err)

    def _gap_sleep(self, seconds):
        self.sleep(seconds)

    def _edl_session_dead(self):
        """A Sahara error state means the memory-debug session is gone: do not retry."""
        needles = ("Sahara error state", "Mode detected: error",
                   "couldn't find suitable", "not in sahara")
        try:
            logs = sorted(self.workdir.glob("dump-*.log"))
        except OSError:
            return False
        for path in logs[-2:]:
            try:
                text = path.read_text(errors="replace")
            except OSError:
                continue
            if any(needle in text for needle in needles):
                return True
        return False

    def _wait_autoreset_recovery(self, budget_s):
        """After a failed reset, wait for the guard autoreset window (<=180 s)."""
        started = self.now()
        poll = 1.0
        while self.now() - started <= float(budget_s):
            state = self.ident().get("state")
            if state in ("android", "fastboot"):
                return dict(waited_s=round(self.now() - started, 1), state=state,
                            result="recovered")
            self.sleep(poll)
        return dict(waited_s=round(self.now() - started, 1),
                    state=self.ident().get("state"), result="timeout")

    def _stage_result(self, stage, ok):
        if ok:
            self.fail_streak[stage] = 0
            return
        self.fail_streak[stage] = self.fail_streak.get(stage, 0) + 1
        if self.fail_streak[stage] >= 2:
            self.needs_physical = True
            self.record(self.ident(), self.state, action="circuit_breaker_" + stage)

    def _finish_host_exit_job(self, ident):
        """Finalize an opt-in fast_exit job directly from USB logs + screenshots."""
        active = {}
        try:
            active = self.service.active() or {}
        except (RuntimeError, OSError, ValueError):
            active = {}
        job_id = active.get("job_id")
        owner = active.get("lock_owner")
        job_tag = active.get("run_tag") or "unknown"
        if not (job_id and owner):
            return
        evidence = dict(
            run_tag=job_tag,
            panic=False,
            host_exit=True,
            markers={},
            usb_touch=self._usb_touch_result,
        )
        tag_info = dict(run_tag=job_tag, run_tag_source="job")
        stored = self.store_artifacts(
            tag_info,
            None,
            evidence,
            job_id=job_id,
            dump_attempts=[],
            reset_attempts=[dict(attempt="host_ctrl_reboot", rc=0)],
            recovery_events=[],
            reset_target="android",
        )
        result = dict(
            run_tag=stored.get("run_tag"),
            run_tag_source=stored.get("run_tag_source"),
            dump=dict(ok=False, size=0, sha256=None, skipped_fast_exit=True),
            evidence=evidence,
            parser_ok=True,
            post_state="android",
            edl_delay_s=None,
            host_exit=True,
            artifacts=stored.get("artifacts") or [],
            summary="fast_exit round -> %s" % stored.get("dir"),
        )
        try:
            self.service.result(job_id, owner, "done", result)
            self.record(ident, "android", action="job_result_fast_exit")
            log.info("fast_exit job %s (%s) finalized directly from USB logs", job_id, job_tag)
        except (RuntimeError, OSError, ValueError) as err:
            log.warning("fast_exit job result publish failed: %s", err)

    def store_artifacts(self, tag_info, dump_path, evidence, job_id=None,
                        dump_attempts=None, reset_attempts=None, recovery_events=None,
                        reset_target="android", reset_fallback_fastboot=False):
        """artifacts/<device>/<tag>/{dump.bin,evidence.json,phase.log} + index."""
        run_tag = str(tag_info.get("run_tag") or "unknown")
        safe = "".join(c if (c.isalnum() or c in "._-") else "_" for c in run_tag) or "unknown"
        out = self.artifacts_root / self.device_id / safe
        out.mkdir(parents=True, exist_ok=True)
        if dump_path is not None and Path(dump_path).is_file():
            shutil.copyfile(dump_path, out / "dump.bin")
        has_log = self._usb_staging_path.is_file() and self._usb_staging_path.stat().st_size > 0
        if has_log:
            usb_log_dest = out / "usb-kernel.log"
            shutil.copyfile(self._usb_staging_path, usb_log_dest)
            summary = inspect_usb_log_bytes(usb_log_dest.read_bytes())
            capture_meta = dict(self._usb_capture_stats or {})
            qul_banner_ok = bool(capture_meta.get("qul_mode") and summary["bytes"] > 0)
            banner_seen = bool(summary["banner_seen"] or qul_banner_ok)
            capture_meta.update(summary)
            capture_meta["banner_seen"] = banner_seen
            capture_meta["active"] = False
            capture_meta["path"] = str(usb_log_dest)
            (out / "usb-capture.json").write_text(
                json.dumps(capture_meta, indent=1, sort_keys=True) + "\n"
            )
            if isinstance(evidence, dict):
                evidence["usb_log"] = capture_meta
                markers = evidence.setdefault("markers", {})
                if isinstance(markers, dict):
                    markers["A.usb_log_captured"] = {
                        "bytes": summary["bytes"],
                        "lines": summary["lines"],
                        "banner_seen": banner_seen,
                        "sha256": summary["sha256"],
                        "path": str(usb_log_dest),
                    }
            try:
                self._usb_staging_path.unlink()
            except OSError:
                pass
            self._usb_capture_stats = None
        for qul_name in ("firmware.log", "kernel.log", "ios.log"):
            staged_qul = self._usb_staging_path.parent / qul_name
            if staged_qul.is_file() and staged_qul.stat().st_size > 0:
                shutil.copyfile(staged_qul, out / qul_name)
                try:
                    staged_qul.unlink()
                except OSError:
                    pass
        staged_shots = self._usb_staging_path.parent / "screenshots"
        if staged_shots.is_dir():
            (out / "screenshots").mkdir(parents=True, exist_ok=True)
            for sp in sorted(staged_shots.glob("*.png")):
                shutil.copyfile(sp, out / "screenshots" / sp.name)
                try:
                    sp.unlink()
                except OSError:
                    pass
        if dump_path is not None and Path(dump_path).is_file():
            try:
                from .qul_codec import parse_ramcon_qul_arena
                qul_ramcon = parse_ramcon_qul_arena(Path(dump_path).read_bytes())
                if qul_ramcon:
                    for key, live_name, rc_name in (
                        ("firmware", "firmware.log", "ramcon-firmware.log"),
                        ("kernel", "kernel.log", "ramcon-kernel.log"),
                        ("ios", "ios.log", "ramcon-ios.log"),
                    ):
                        blob = qul_ramcon["streams"][key]["data"]
                        if blob:
                            dest = out / (rc_name if (out / live_name).is_file() else live_name)
                            dest.write_bytes(blob)
            except Exception:
                pass
        shots_dir = out / "screenshots"
        shot_files = sorted(shots_dir.glob("*.png")) if shots_dir.is_dir() else []
        if isinstance(evidence, dict) and shot_files:
            shot_meta = []
            touch_shots = {}
            if isinstance(self._usb_touch_result, dict):
                for item in self._usb_touch_result.get("screenshots") or []:
                    if isinstance(item, dict) and item.get("path"):
                        touch_shots[Path(item["path"]).name] = item
            for p in shot_files:
                info = dict(touch_shots.get(p.name) or {})
                info.setdefault("file", p.name)
                info.setdefault("path", str(p))
                info["bytes"] = p.stat().st_size
                shot_meta.append(info)
            evidence["screenshots"] = shot_meta
        if isinstance(evidence, dict):
            try:
                from .fps import parse_fps_from_dir
                fps_data = parse_fps_from_dir(out)
                if fps_data:
                    evidence["fps"] = fps_data["fps"]
                    evidence["fps_phases"] = fps_data["fps_phases"]
            except Exception:
                pass
        (out / "evidence.json").write_text(json.dumps(evidence or {}, indent=1, sort_keys=True))
        phases = getattr(self, "phase_actions", [])
        phase_blob = dict(phases=phases, dump_attempts=dump_attempts or [],
                          reset_attempts=reset_attempts or [],
                          recovery_events=recovery_events or [],
                          reset_target=reset_target,
                          reset_fallback_fastboot=reset_fallback_fastboot)
        (out / "phase.log").write_text(json.dumps(phase_blob, indent=1, sort_keys=True) + "\n")
        if not job_id:
            (out / "orphan-dump.marker").write_text("no active round; EDL dump + reset\n")
        index = []
        for name in ("dump.bin", "evidence.json", "phase.log", "usb-kernel.log", "usb-capture.json",
                     "firmware.log", "kernel.log", "ios.log",
                     "ramcon-firmware.log", "ramcon-kernel.log", "ramcon-ios.log"):
            if name in ("usb-kernel.log", "usb-capture.json") and not has_log:
                continue
            path = out / name
            if path.is_file():
                blob = path.read_bytes()
                kind = ("ramcon" if name == "dump.bin" else
                        "evidence" if name == "evidence.json" else
                        "usb_log" if name in ("usb-kernel.log", "firmware.log", "kernel.log", "ios.log",
                                              "ramcon-firmware.log", "ramcon-kernel.log", "ramcon-ios.log") else
                        "metadata" if name == "usb-capture.json" else "log")
                index.append(dict(name=name, path=str(path),
                                  sha256=hashlib.sha256(blob).hexdigest(), size=len(blob),
                                  kind=kind))
        for p in shot_files:
            blob = p.read_bytes()
            index.append(dict(name=f"screenshots/{p.name}", path=str(p),
                              sha256=hashlib.sha256(blob).hexdigest(), size=len(blob),
                              kind="screenshot"))
        return dict(run_tag=run_tag, dir=str(out), artifacts=index,
                    run_tag_source=tag_info.get("source"))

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

    def run_forever(self, max_ticks=None):
        ticks = 0
        try:
            while True:
                self.tick()
                ticks += 1
                if self.status_every > 0:
                    now = self.now()
                    if now - self._last_status_log >= self.status_every:
                        self._last_status_log = now
                        intent = {}
                        if self.service is not None:
                            try:
                                intent = (self.service.device_state_get() or {}).get(
                                    "intent") or {}
                            except (RuntimeError, OSError, ValueError):
                                intent = {}
                        log.info("status: state=%s needs_physical=%s intent=%s/%s",
                                 self.state, self.needs_physical,
                                 intent.get("owner") or "-", intent.get("action") or "-")
                if max_ticks is not None and ticks >= max_ticks:
                    return 0
                self.sleep(self.poll_s)
        except KeyboardInterrupt:
            return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="qvanise resident state worker")
    parser.add_argument("--api", default=(os.environ.get("VELOBENCH_API") or os.environ.get("PLUGBENCH_API", "http://127.0.0.1:8770")))
    parser.add_argument("--device-id", default=DEVICE_ID)
    parser.add_argument("--poll", type=float, default=0.2)
    parser.add_argument("--workdir", default=None)
    parser.add_argument("--mode", choices=["http", "offline"], default="http")
    parser.add_argument("--no-orphan-reset", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--status-every", type=float, default=30.0,
                        help="seconds between periodic status lines (0 = off)")
    parser.add_argument("--fastboot-reset", choices=["auto", "on", "off"], default="auto",
                        help="auto: on with service, off offline (default)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    service = HttpService(args.api, args.device_id) if args.mode == "http" else None
    if service is not None:
        try:
            service.device_state_get()
        except (RuntimeError, OSError, ValueError) as err:
            print("service unreachable at %s: %s" % (args.api, err))
            return 2
    adapter = QvaniseAdapter(workdir=args.workdir)
    worker = StateWorker(adapter, service, device_id=args.device_id, poll_s=args.poll,
                         workdir=args.workdir, orphan_reset=not args.no_orphan_reset,
                         status_every=args.status_every,
                         fastboot_reset=({"on": True, "off": False}.get(args.fastboot_reset)))
    if args.once:
        print(json.dumps(dict(state=worker.tick(), events=worker.events,
                              actions=worker.actions), indent=1))
        return 0
    return worker.run_forever()


if __name__ == "__main__":
    raise SystemExit(main())