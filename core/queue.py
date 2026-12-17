#!/usr/bin/env python3
"""Per-device queue: state machine, priority, lock/TTL, isolated runtime namespace.

Layout: runtime/devices/<device_id>/{queue.json, device.lock, jobs/}
Rules: P1 [running] + [pending priority asc, created_at FIFO]; P2 insert pending only;
P3 no hard preempt (`preempt`/abort fields -> 400).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from core import judge as judge_mod

TERMINAL = ("done", "failed", "device_stuck", "cancelled", "recovered")
TRANSITIONS = {
    "pending": {"running", "cancelled"},
    "running": {"done", "failed", "device_stuck", "recovered", "pending"},
    "done": set(), "failed": set(), "device_stuck": set(),
    "cancelled": set(), "recovered": set(),
}
PRIORITY_BANDS = ((0, 9, "urgent"), (10, 19, "A"), (20, 29, "B"))
WDT_STANDARD = (30000, 45000)


def now() -> float:
    return time.time()


def iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts if ts is not None else now()))


def parse_ts(value) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def priority_band(priority: int) -> str:
    for low, high, name in PRIORITY_BANDS:
        if low <= priority <= high:
            return name
    return "normal"


def artifact_object(root: Path, item) -> dict:
    path = item.get("path") if isinstance(item, dict) else str(item)
    full = Path(path) if Path(path).is_absolute() else root / path
    size = sha = None
    if full.is_file():
        size = full.stat().st_size
        sha = sha256_file(full)
    name = item.get("name") if isinstance(item, dict) else full.name
    kind = item.get("kind") if isinstance(item, dict) else None
    if not kind:
        lower = (name or "").lower()
        kind = ("ramcon" if "ramcon" in lower or lower.endswith(".bin")
                else "evidence" if lower.endswith(".json")
                else "log" if lower.endswith(".log") else "dump")
    rel = str(full.relative_to(root)) if full.is_relative_to(root) else str(path)
    return dict(name=name, path=rel, sha256=sha, size=size, kind=kind)


class QueueError(Exception):
    def __init__(self, message: str, code: int = 400, detail=None):
        super().__init__(message)
        self.code = code
        self.detail = detail


class DeviceQueue:
    def __init__(self, root: Path, device_id: str, *, ttl_s: int = 600):
        self.root = Path(root)
        self.device_id = device_id
        self.base = self.root / "runtime" / "devices" / device_id
        self.jobs_dir = self.base / "jobs"
        self.state_path = self.base / "queue.json"
        self.lock_path = self.base / "device.lock"
        self.guard_path = self.base / ".queue.guard"
        self.ttl_s = int(ttl_s)
        self.base.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self._mu = threading.RLock()
        self._state = self._load()

    # ------------------------------------------------------------------ state
    def _load(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            data = {}
        data.setdefault("jobs", {})
        data.setdefault("paused", False)
        data.setdefault("pause_reason", "")
        data.setdefault("alerts", [])
        return data

    def _save(self) -> None:
        # step/step_label are display-only and only meaningful while running;
        # clear stale copies so finished jobs can never show "dump 中" again.
        for job in (self._state.get("jobs") or {}).values():
            if isinstance(job, dict) and job.get("status") != "running":
                job.pop("step", None)
                job.pop("step_label", None)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._state, indent=1))
        os.replace(tmp, self.state_path)

    @contextmanager
    def _guard(self, exclusive: bool = True):
        self.guard_path.touch(exist_ok=True)
        fd = os.open(self.guard_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    # ------------------------------------------------------------------- lock
    def _read_lock_locked(self):
        try:
            return json.loads(self.lock_path.read_text())
        except (OSError, ValueError):
            return None

    def _write_lock_locked(self, meta) -> None:
        if meta is None:
            try:
                self.lock_path.unlink()
            except FileNotFoundError:
                pass
            return
        tmp = self.lock_path.with_suffix(".lock.tmp")
        tmp.write_text(json.dumps(meta, indent=1))
        os.replace(tmp, self.lock_path)

    def _age(self, meta: dict) -> float:
        ts = parse_ts(meta.get("heartbeat_ts"))
        if ts is None:
            ts = parse_ts(meta.get("heartbeat_at")) or 0
        return now() - ts

    def lock_info(self):
        with self._guard(False):
            return self._read_lock_locked()

    def acquire_lock(self, owner: str, job_id: str, ttl_s: int | None = None) -> dict:
        with self._mu, self._guard():
            meta = self._read_lock_locked()
            if meta and self._age(meta) <= float(meta.get("ttl_s") or self.ttl_s):
                raise QueueError("device lock held by %s" % meta.get("owner"), code=409, detail=meta)
            if meta:
                self._reclaim_locked(meta, "TTL expired")
            meta = dict(owner=owner, job_id=job_id, acquired_at=iso(), heartbeat_at=iso(),
                        heartbeat_ts=now(), ttl_s=int(ttl_s or self.ttl_s), state="held",
                        pid=os.getpid(), host=socket.gethostname())
            self._write_lock_locked(meta)
            return meta

    def heartbeat_lock(self, owner: str, job_id: str) -> dict:
        with self._mu, self._guard():
            meta = self._read_lock_locked()
            if not meta:
                raise QueueError("no device lock", code=404)
            if meta.get("owner") != owner or meta.get("job_id") != job_id:
                raise QueueError("lock owner mismatch", code=409, detail=meta)
            meta.update(heartbeat_at=iso(), heartbeat_ts=now())
            self._write_lock_locked(meta)
            return meta

    def release_lock(self, owner: str, job_id: str | None = None) -> None:
        with self._mu, self._guard():
            meta = self._read_lock_locked()
            if meta and meta.get("owner") == owner and (job_id is None or meta.get("job_id") == job_id):
                self._write_lock_locked(None)

    def _reclaim_locked(self, meta: dict, reason: str) -> None:
        self._write_lock_locked(None)
        job = (self._state.get("jobs") or {}).get(meta.get("job_id"))
        if job and job.get("status") == "running":
            job["status"] = "pending" if int(job.get("attempts", 1)) < 2 else "recovered"
            job["updated_at"] = iso()
            self._log(job, "lock reclaimed: %s -> %s" % (reason, job["status"]))
        self._state.setdefault("alerts", []).append(
            dict(kind="lock_reclaimed", at=iso(), owner=meta.get("owner"),
                 job_id=meta.get("job_id"), reason=reason))
        self._save()

    def reclaim_stale(self):
        with self._mu, self._guard():
            meta = self._read_lock_locked()
            if meta and self._age(meta) > float(meta.get("ttl_s") or self.ttl_s):
                self._reclaim_locked(meta, "heartbeat TTL")
                return meta
            return None

    # ------------------------------------------------------------------- jobs
    def _path(self, job: dict) -> Path:
        return self.jobs_dir / ("%s.log" % job["id"])

    def _log(self, job: dict, message: str) -> None:
        with open(self._path(job), "a") as f:
            f.write("[%s] %s\n" % (iso(), message))

    def _phase(self, job: dict, name: str, **detail) -> None:
        entry = dict(phase=name, at=iso())
        entry.update({k: v for k, v in detail.items() if v is not None})
        job.setdefault("phases", []).append(entry)
        job["phases"] = job["phases"][-40:]

    def _transition(self, job: dict, new: str) -> None:
        if new not in TRANSITIONS.get(job.get("status"), set()):
            raise QueueError("illegal transition %s -> %s" % (job.get("status"), new), code=409)

    def _wdt(self, image: Path, debug_wdt, diagnostic_wdt=False) -> dict:
        if self.device_id == "honor_win" and image.suffix.lower() == ".efi":
            # Honor Win KBL RAM-only UEFI payloads reset in ~5s on fault and
            # auto-recover to Android without needing NT01's 30s/45s guard-manifest.
            return dict(ok=True, bark=5000, bite=10000, debug="honor_win_fast")
        try:
            constants = json.loads((image.parent / "guard-manifest.json").read_text()).get(
                "constants") or {}
            bark, bite = constants.get("WDT_BARK_MS"), constants.get("WDT_BITE_MS")
        except (OSError, ValueError):
            bark = bite = None
        if (bark, bite) == WDT_STANDARD:
            return dict(ok=True, bark=bark, bite=bite, debug=False)
        if debug_wdt in ("10000/15000", (10000, 15000)):
            return dict(ok=True, bark=bark, bite=bite, debug=True)
        # Explicit long-WDT diagnostic (lead only): allow any WDT up to 5 minutes
        # to distinguish "hang" from "slow path cut by watchdog".
        if diagnostic_wdt:
            try:
                ok_diag = (bark is not None and bite is not None
                           and 0 < int(bark) <= int(bite) <= 300000)
            except (TypeError, ValueError):
                ok_diag = False
            if ok_diag:
                return dict(ok=True, bark=bark, bite=bite, debug="diagnostic")
        return dict(ok=False, bark=bark, bite=bite, debug=bool(debug_wdt),
                    detail="WDT must be 30000/45000 (or explicit debug_wdt=10000/15000)")

    def enqueue(self, payload: dict) -> dict:
        for banned in ("preempt", "abort_requested", "preempted_by"):
            if banned in payload:
                raise QueueError("hard preempt is not supported (P2/P3)", code=400)
        image = Path(str(payload.get("image") or ""))
        if not image.is_absolute() or not image.is_file():
            raise QueueError("image must be an existing absolute path")
        sha = sha256_file(image)
        if payload.get("image_sha256") and str(payload["image_sha256"]).lower() != sha:
            raise QueueError("image_sha256 mismatch")
        run_tag = str(payload.get("run_tag") or "")
        if not re.fullmatch(r"0x[0-9a-fA-F]{8}", run_tag):
            raise QueueError("run_tag must be 0x + 8 hex digits")
        line = str(payload.get("line") or "B").upper()
        if line not in ("A", "B", "C"):
            raise QueueError("line must be A, B or C (C = display/console debug line)")
        priority = payload.get("priority")
        priority = (10 if line == "A" else 20) if priority is None else int(priority)
        if not 0 <= priority <= 99:
            raise QueueError("priority must be 0..99")
        timeout_s = int(payload.get("timeout_s", 300))
        if not 1 <= timeout_s <= 900:
            raise QueueError("timeout_s must be 1..900")
        edl_wait_s = int(payload.get("edl_wait_s", 180))
        if not 30 <= edl_wait_s <= 300:
            raise QueueError("edl_wait_s must be 30..300")
        parser = payload.get("parser")
        if parser:
            candidate = Path(parser)
            if not candidate.is_absolute():
                raise QueueError("parser must be an absolute path")
            if not candidate.is_file():
                raise QueueError("parser not found")
        wdt = self._wdt(image, payload.get("debug_wdt"),
                      diagnostic_wdt=bool(payload.get("diagnostic_wdt")))
        if not wdt["ok"]:
            raise QueueError("WDT gate: " + wdt["detail"])
        expected = payload.get("expected") or {}
        usb_script = payload.get("usb_script")
        if usb_script is not None:
            usb_script = str(usb_script).strip()
            if not usb_script or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", usb_script):
                raise QueueError("usb_script must be a simple filename ([A-Za-z0-9._-]{1,64})")
        with self._mu, self._guard():
            same = [j for j in self._state["jobs"].values() if j.get("run_tag") == run_tag]
            if same and not payload.get("force"):
                raise QueueError("run_tag already used", code=409, detail=same[0])
            job_id = "q-%s-%s" % (time.strftime("%Y%m%d%H%M%S"), uuid.uuid4().hex[:4])
            job = dict(
                id=job_id, device_id=self.device_id, line=line,
                agent=payload.get("agent") or "unknown",
                source=payload.get("source") or payload.get("agent") or "unknown",
                question=payload.get("question"), goal=payload.get("goal"),
                notes=payload.get("notes"),
                priority=priority, priority_band=priority_band(priority),
                run_tag=run_tag, image=str(image), image_sha256=sha,
                parser=str(parser) if parser else None, expected=expected,
                usb_script=usb_script,
                channels=payload.get("channels") or ["edl_ramcon"],
                timeout_s=timeout_s, edl_wait_s=edl_wait_s,
                debug_wdt=payload.get("debug_wdt"), wdt=wdt,
                identity=payload.get("identity") or {},
                status="pending", attempts=0, phases=[dict(phase="enqueued", at=iso())],
                created_at=iso(), updated_at=iso(), log=str(self._path({"id": job_id}).relative_to(self.root)),
                artifacts=[], evidence=None, verdict=None, reason=None, summary=None,
                result={}, preflight_state=None, post_state=None,
                window_missed=False, orphan_dump=None, tag_mismatch=False,
                dump_attempts=0, reset_attempts=0, reset_target="android",
                autoreset_wait_s=None, needs_physical=False,
                recovery_events=[], breaker_tripped=False,
                last_dump=None, last_reset=None,
            )
            if same and payload.get("force"):
                job["retry_of"] = same[0]["id"]
            self._state["jobs"][job_id] = job
            self._save()
            self._log(job, "enqueued line=%s priority=%d run_tag=%s" % (line, priority, run_tag))
            return job

    def get(self, job_id: str):
        with self._mu:
            return self._state["jobs"].get(job_id)

    def list(self) -> dict:
        with self._mu:
            jobs = list(self._state["jobs"].values())
            for j in jobs:
                j["priority_band"] = priority_band(int(j.get("priority", 50)))
            order = {s: i for i, s in enumerate(("running", "pending", "done", "failed",
                                                 "device_stuck", "recovered", "cancelled"))}
            jobs.sort(key=lambda j: (0 if j.get("status") in ("running", "pending") else 1,
                                     order.get(j.get("status"), 9), j.get("priority", 50),
                                     j.get("created_at", ""), j["id"]))
            return dict(device_id=self.device_id, jobs=jobs, lock=self.lock_info(),
                        paused=self._state.get("paused", False),
                        pause_reason=self._state.get("pause_reason", ""),
                        alerts=self._state.get("alerts", [])[-20:],
                        stats={s: sum(1 for j in jobs if j.get("status") == s) for s in
                               ("pending", "running", "done", "failed", "device_stuck",
                                "cancelled", "recovered")},
                        server_time=iso())

    def next_job(self):
        with self._mu:
            if self._state.get("paused"):
                return None
            pending = [j for j in self._state["jobs"].values() if j.get("status") == "pending"]
            if not pending:
                return None
            pending.sort(key=lambda j: (j.get("priority", 50), j.get("created_at", ""), j["id"]))
            return pending[0]

    def cancel(self, job_id: str, force: bool = False) -> dict:
        with self._mu:
            job = self.get(job_id)
            if not job:
                raise QueueError("no such job", code=404)
            if not force:
                self._transition(job, "cancelled")
            job["status"] = "cancelled"
            job["finished_at"] = iso()
            job["updated_at"] = iso()
            self._phase(job, "cancelled_force" if force else "cancelled")
            self._save()
            if force:
                # drop the stale device lock belonging to this job (if any)
                try:
                    meta = self.lock_info()
                except Exception:  # noqa: BLE001
                    meta = None
                if meta and meta.get("job_id") == job_id:
                    self.release_lock(meta.get("owner"), job_id)
            return job

    def claim(self, job_id: str, owner: str, identity: dict | None = None,
              ttl_s: int | None = None) -> tuple[dict, dict]:
        with self._mu:
            job = self.get(job_id)
            if not job:
                raise QueueError("no such job", code=404)
            if self._state.get("paused"):
                raise QueueError("queue paused: %s" % self._state.get("pause_reason"), code=409)
            expected = job.get("identity") or {}
            if identity is not None:
                # vidpid/node/state legitimately change across modes (android ->
                # fastboot -> edl), so identity is device_id + stable serial only.
                for key in ("device_id", "serial"):
                    if expected.get(key) and identity.get(key) and expected[key] != identity[key]:
                        raise QueueError("identity_mismatch", code=409,
                                         detail=dict(expected=expected, actual=identity))
            lock = self.acquire_lock(owner, job_id, ttl_s)
            self._transition(job, "running")
            job["status"] = "running"
            job["owner"] = owner
            job["attempts"] = int(job.get("attempts", 0)) + 1
            job["started_at"] = iso()
            job["updated_at"] = iso()
            job["heartbeat_at"] = iso()
            job["identity_actual"] = identity or {}
            self._phase(job, "claimed", owner=owner, attempt=job["attempts"])
            self._save()
            return job, lock

    def heartbeat(self, job_id: str, owner: str) -> dict:
        with self._mu:
            job = self.get(job_id)
            if not job or job.get("status") != "running":
                raise QueueError("job not running", code=409)
            if job.get("owner") != owner:
                raise QueueError("owner mismatch", code=409)
            job["heartbeat_at"] = iso()
            job["updated_at"] = iso()
            self.heartbeat_lock(owner, job_id)
            self._save()
            return job

    def update_state(self, job_id: str, owner: str, payload: dict) -> dict:
        with self._mu:
            job = self.get(job_id)
            if not job:
                raise QueueError("no such job", code=404)
            if job.get("owner") not in (None, owner):
                raise QueueError("owner mismatch", code=409)
            for key in ("preflight_state", "post_state"):
                if payload.get(key):
                    job[key] = payload[key]
            if payload.get("recovery_events") is not None:
                job["recovery_events"] = payload["recovery_events"]
            self._phase(job, "state", preflight_state=job.get("preflight_state"),
                        post_state=job.get("post_state"))
            job["updated_at"] = iso()
            self._save()
            return job

    def result(self, job_id: str, owner: str, status: str, result: dict | None = None,
               is_ready=None) -> dict:
        result = dict(result or {})
        with self._mu:
            job = self.get(job_id)
            if not job:
                raise QueueError("no such job", code=404)
            if job.get("status") == "running" and job.get("owner") not in (None, owner):
                raise QueueError("owner mismatch", code=409)
            status = str(status or "").lower()
            if status not in ("done", "failed", "recovered", "device_stuck"):
                raise QueueError("status must be done|failed|recovered|device_stuck")
            post = result.get("post_state")
            if result.get("window_missed"):
                judged = dict(verdict="INCONCLUSIVE", rule="W1",
                              reason=judge_mod.reason_text("W1", ["device window missed"]),
                              reasons=["device window missed"])
                job["verdict"] = judged["verdict"]
                job["reason"] = judged["reason"]
                job["result"] = result
                job["summary"] = judge_mod.summary(job, result.get("evidence"), result)
                attempts = int(job.get("attempts", 1))
                retry = attempts < int(result.get("max_window_attempts", 2))
                if retry:
                    self._transition(job, "pending")
                    job["status"] = "pending"
                else:
                    self._transition(job, "failed")
                    job["status"] = "failed"
                job["updated_at"] = iso()
                self._phase(job, "window_missed", attempts=attempts, retry=retry)
                self._save()
                try:
                    self.release_lock(owner, job_id)
                except Exception:
                    pass
                return job
            if post:
                job["post_state"] = post
            if result.get("preflight_state"):
                job["preflight_state"] = result["preflight_state"]
            if result.get("recovery_events") is not None:
                job["recovery_events"] = result["recovery_events"]
            evidence = result.get("evidence")
            if status == "device_stuck":
                new_status, judged = "device_stuck", dict(verdict="ERROR", rule="R-S2",
                                                          reason="device_stuck", reasons=[])
            elif status == "recovered":
                new_status, judged = "recovered", dict(verdict=job.get("verdict"),
                                                       rule="R-S2", reason="recovered", reasons=[])
            elif result.get("tag_mismatch"):
                judged = judge_mod.judge(job, evidence, tag_mismatch=True)
                new_status = "done"
            else:
                log_path = None
                for item in result.get("artifacts") or []:
                    path = Path(item["path"] if isinstance(item, dict) else item)
                    name = item.get("name") if isinstance(item, dict) else None
                    if (name or path.name) == "usb-kernel.log":
                        log_path = self.root / path
                        break
                result["log_checks"] = judge_mod.log_checks(job.get("expected") or {}, log_path)
                judged = judge_mod.judge(job, evidence, dump=result.get("dump"),
                                         post_state=post, parser_ok=result.get("parser_ok"),
                                         is_ready=is_ready, log_hits=result.get("log_checks"))
                new_status = "failed" if judged["verdict"] == "ERROR" else "done"
            self._transition(job, new_status)
            job["status"] = new_status
            job["verdict"] = judged["verdict"]
            job["reason"] = judged["reason"]
            job["evidence"] = evidence
            job["result"] = result
            job["window_missed"] = bool(result.get("window_missed"))
            job["orphan_dump"] = result.get("orphan_dump")
            job["tag_mismatch"] = bool(result.get("tag_mismatch"))
            for field in ("dump_attempts", "reset_attempts", "reset_target",
                          "autoreset_wait_s", "needs_physical", "recovery_events",
                          "breaker_tripped", "last_dump", "last_reset"):
                if result.get(field) is not None:
                    job[field] = result[field]
            job["summary"] = judge_mod.summary(job, evidence, result)
            job["artifacts"] = [artifact_object(self.root, a) for a in
                                (result.get("artifacts") or job.get("artifacts") or [])]
            job["finished_at"] = iso()
            job["updated_at"] = iso()
            self._phase(job, "finished", status=new_status, verdict=job["verdict"])
            ready = is_ready or (lambda st: st in ("fastboot", "android"))
            if post and not ready(post):
                self._state["paused"] = True
                self._state["pause_reason"] = "post_state=%s (expected fastboot/android)" % post
                self._state.setdefault("alerts", []).append(
                    dict(kind="post_state_bad", at=iso(), job_id=job_id, post_state=post))
            if status == "device_stuck":
                self._state["paused"] = True
                self._state["pause_reason"] = "device_stuck"
                self._state.setdefault("alerts", []).append(
                    dict(kind="device_stuck", at=iso(), job_id=job_id))
            self._save()
        try:
            self.release_lock(owner, job_id)
        except Exception:
            pass
        return job

    def pause(self, reason: str = "") -> dict:
        with self._mu:
            self._state["paused"] = True
            self._state["pause_reason"] = reason or "paused"
            self._state.setdefault("alerts", []).append(
                dict(kind="queue_paused", at=iso(), reason=self._state["pause_reason"]))
            self._save()
            return dict(paused=True, pause_reason=self._state["pause_reason"])

    def unpause(self) -> dict:
        with self._mu:
            self._state["paused"] = False
            self._state["pause_reason"] = ""
            self._save()
            return dict(paused=False)

    def append_phase(self, job_id: str, name: str, **detail) -> dict | None:
        with self._mu:
            job = self.get(job_id)
            if not job:
                return None
            entry = dict(phase=name, at=iso())
            entry.update({k: v for k, v in detail.items() if v is not None})
            job.setdefault("phases", []).append(entry)
            job["phases"] = job["phases"][-40:]
            job["updated_at"] = iso()
            self._save()
            return job

    def set_artifacts(self, job_id: str, artifacts: list) -> dict | None:
        with self._mu:
            job = self.get(job_id)
            if not job:
                return None
            job["artifacts"] = artifacts
            job["updated_at"] = iso()
            self._save()
            return job

    def detail(self, job_id: str) -> dict:
        with self._mu:
            job = self.get(job_id)
            if not job:
                raise QueueError("no such job", code=404)
            artifacts = [artifact_object(self.root, a) for a in job.get("artifacts") or []]
            out = dict(job)
            out["artifacts"] = artifacts
            return dict(job=out, verdict=job.get("verdict"), reason=job.get("reason"),
                        summary=job.get("summary"), evidence=job.get("evidence"),
                        artifacts=artifacts)
