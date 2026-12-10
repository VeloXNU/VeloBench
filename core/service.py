#!/usr/bin/env python3
"""plugbench HTTP service: per-device queue/lock API + server-rendered UI.

Run: python3 -m core.service --root ~/ios-prj/plugbench --host 127.0.0.1 --port 8770
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import importlib.util
import json
import os
import shutil
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from core.queue import DeviceQueue, QueueError
from core.device_state import DeviceStateStore, StateError
from core.tags import TagStore
from core.round import RoundRunner
from web.render import render_device, render_index, render_run

ROOT = Path(__file__).resolve().parent.parent

# Display-layer labels for the active round's real stage (device-worker still
# keys off the boolean waiting_for_dump).
ACTIVE_STEP_LABELS = {
    "pushing_image": "推镜像",
    "waiting_edl": "等 EDL",
    "dumping": "dump 中",
    "resetting_android": "复位回 Android",
    "running": "运行中",
}

# camera archive lives under artifacts/<device>/<run_tag>/camera/
_CAMERA_COMPONENT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_CAMERA_IMAGE_RE = re.compile(r"^[A-Za-z0-9_.-]+\.(?:jpg|jpeg)$", re.IGNORECASE)
_SCREENSHOT_IMAGE_RE = re.compile(r"^[A-Za-z0-9_.-]+\.png$", re.IGNORECASE)


MIN_JOB_BATTERY = 5


class BatteryHistory:
    """Keep the last measured percentage across empty or disconnected samples."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.file_id = None
        self.offset = 0
        self.sample = None

    def latest(self):
        with self.lock:
            try:
                with self.path.open("rb") as stream:
                    stat = os.fstat(stream.fileno())
                    file_id = (stat.st_dev, stat.st_ino)
                    if self.file_id != file_id or stat.st_size < self.offset:
                        self.offset = 0
                    self.file_id = file_id
                    stream.seek(self.offset)
                    for line in stream:
                        if not line.endswith(b"\n"):
                            break  # The collector is still writing this sample.
                        self.offset += len(line)
                        try:
                            row = json.loads(line)
                        except (ValueError, UnicodeError):
                            continue
                        battery = row.get("battery") if isinstance(row, dict) else None
                        level = battery.get("level") if isinstance(battery, dict) else None
                        if type(level) is int and 0 <= level <= 100:
                            self.sample = dict(level=level, at=row.get("at_iso") or row.get("at"),
                                               blocks_enqueue=level < MIN_JOB_BATTERY)
            except FileNotFoundError:
                pass
            return self.sample


class Service:
    def __init__(self, root: Path, adapters: dict | None = None, ttl_s: int = 120):
        self.root = Path(root)
        self.ttl_s = ttl_s
        self.adapters = dict(adapters or {})
        self.queues: dict[str, DeviceQueue] = {}
        self.states: dict[str, DeviceStateStore] = {}
        self.batteries = {dev: BatteryHistory(self.root / "runtime" / "telemetry" / (dev + ".jsonl"))
                          for dev in self.adapters}
        self.tags = TagStore(self.root)
        self._fps_cache: dict[tuple, dict] = {}
        self._fps_lock = threading.Lock()
        for device_id in self.adapters:
            self.queues[device_id] = DeviceQueue(self.root, device_id, ttl_s=ttl_s)
            self.states[device_id] = DeviceStateStore(self.root, device_id)

    # ------------------------------------------------------------- helpers
    def queue(self, device_id: str) -> DeviceQueue:
        if device_id not in self.queues:
            raise QueueError("unknown device: %s" % device_id, code=404)
        return self.queues[device_id]

    def adapter(self, device_id: str):
        return self.adapters.get(device_id)

    def device_ident(self, device_id: str) -> dict:
        adapter = self.adapter(device_id)
        if adapter is None:
            return dict(device_id=device_id, serial=None, vidpid=None, state="absent")
        try:
            ident = adapter.identify() or {}
        except Exception as exc:  # noqa: BLE001
            return dict(device_id=device_id, serial=None, vidpid=None, state="absent",
                        error=str(exc))
        ident.setdefault("device_id", device_id)
        return ident

    def state_store(self, device_id: str) -> DeviceStateStore:
        if device_id not in self.states:
            raise QueueError("unknown device: %s" % device_id, code=404)
        return self.states[device_id]

    def state_snapshot(self, device_id: str) -> dict:
        snapshot = self.state_store(device_id).snapshot()
        snapshot["battery"] = self.batteries[device_id].latest()
        return snapshot

    def dashboard_ident(self, device_id: str, snapshot: dict) -> dict:
        # The resident USB worker already publishes enumeration changes.
        event = snapshot.get("last_event")
        if not isinstance(event, dict):
            event = {}
        return dict(device_id=device_id, state=snapshot.get("state"),
                    serial=snapshot.get("serial") or event.get("serial"),
                    vidpid=snapshot.get("vidpid") or event.get("vidpid"))

    def device_view(self, device_id: str, compact=False) -> dict:
        snapshot = self.state_snapshot(device_id)
        ident = self.dashboard_ident(device_id, snapshot) if compact else self.device_ident(device_id)
        queue_view = self.queue(device_id).list()
        self.annotate_jobs(device_id, queue_view)
        if compact:
            fields = ("id", "run_tag", "status", "question", "goal", "notes", "agent", "source",
                      "updated_at", "created_at", "started_at", "finished_at", "attempts", "line",
                      "priority", "priority_band", "verdict", "step", "step_label")
            summaries = []
            for job in queue_view["jobs"]:
                row = {key: job[key] for key in fields if key in job}
                row["marker_count"] = len((job.get("expected") or {}).get("markers") or [])
                row["phases"] = [{k: phase[k] for k in ("phase", "at", "retry") if k in phase}
                                 for phase in job.get("phases") or []
                                 if phase.get("phase") in ("claimed", "window_missed")]
                fps_compact = (job.get("summary") or {}).get("fps") if isinstance(job.get("summary"), dict) else None
                if not isinstance(fps_compact, dict) and row.get("run_tag"):
                    fps_data = self._fps_for_run(
                        device_id, row["run_tag"], include_active=(row.get("status") == "running"))
                    if fps_data:
                        fps_compact = self._compact_fps(fps_data)
                if isinstance(fps_compact, dict) and fps_compact.get("has_data"):
                    row["fps"] = fps_compact
                summaries.append(row)
            queue_view["jobs"] = summaries
        return dict(queue=queue_view, state_snapshot=snapshot,
                    active=self.active(device_id), **ident)

    def active_step(self, device_id: str, job: dict | None,
                    snapshot: dict | None = None) -> str | None:
        """Derive the real round stage from persisted phases + adapter state.

        Uses the adapter's is_ready/dump_states/boot_states vocabulary instead of
        hard-coding device-specific state names.
        """
        if not job or job.get("status") not in ("running", "pending"):
            return None
        snapshot = snapshot if snapshot is not None else self.state_snapshot(device_id)
        state = snapshot.get("state")
        adapter = self.adapter(device_id)
        dump_states = set(adapter.dump_states()) if adapter is not None else set()
        boot_states = set(adapter.boot_states()) if adapter is not None else set()
        ready = bool(adapter is not None and adapter.is_ready(state))
        names = [str(entry.get("phase")) for entry in job.get("phases") or []
                 if isinstance(entry, dict)]
        has_claimed = "claimed" in names
        has_boot = "boot" in names
        has_dump = "edl_dump" in names
        has_reset = "reset_android" in names
        in_dump = bool(state) and state in dump_states
        if in_dump and not has_dump:
            return "dumping"
        if has_dump or has_reset:
            return "resetting_android"
        if has_boot:
            return "waiting_edl"
        if has_claimed and state and not in_dump and (state in boot_states or ready):
            return "pushing_image"
        return "running"

    def annotate_jobs(self, device_id: str, queue_view: dict) -> dict:
        """Attach step/step_label to running jobs for the task-list chips."""
        snapshot = self.state_snapshot(device_id)
        jobs = queue_view.get("jobs") or []
        for idx, job in enumerate(jobs):
            if not isinstance(job, dict):
                continue
            # Copies only: mutating the queue view must never leak step fields
            # into the persisted job dict (that made finished jobs show "dump 中").
            job = dict(job)
            job.pop("step", None)
            job.pop("step_label", None)
            if job.get("status") == "running":
                step = self.active_step(device_id, job, snapshot)
                if step:
                    job["step"] = step
                    job["step_label"] = ACTIVE_STEP_LABELS.get(step)
            jobs[idx] = job
        return queue_view

    # ------------------------------------------------------------ camera frames
    def _run_artifact_subdir(self, device_id: str, run_tag: str, subdir: str) -> Path:
        if device_id not in self.queues:
            raise QueueError("unknown device: %s" % device_id, code=404)
        if not _CAMERA_COMPONENT_RE.fullmatch(str(run_tag)):
            raise QueueError("invalid run_tag", code=404)
        return self.root / "artifacts" / str(device_id) / str(run_tag) / subdir

    def camera_dir(self, device_id: str, run_tag: str) -> Path:
        return self._run_artifact_subdir(device_id, run_tag, "camera")

    def screenshots_dir(self, device_id: str, run_tag: str) -> Path:
        return self._run_artifact_subdir(device_id, run_tag, "screenshots")

    def telemetry(self, device_id: str) -> dict:
        """Latest hardware telemetry (battery/thermal/wifi) + recent history."""
        import json as _json
        root = self.root / "runtime" / "telemetry"
        out = dict(device_id=device_id, latest=None, history=[])
        try:
            latest = root / ("%s.latest.json" % device_id)
            if latest.exists():
                out["latest"] = _json.loads(latest.read_text())
        except Exception:
            pass
        try:
            hist = root / ("%s.jsonl" % device_id)
            if hist.exists():
                lines = hist.read_text().splitlines()[-60:]
                out["history"] = [_json.loads(x) for x in lines if x.strip()]
        except Exception:
            pass
        return out

    def camera_frames(self, device_id: str, run_tag: str) -> dict:
        """List archived camera frames for one run (camera_worker index.json)."""
        directory = self.camera_dir(device_id, run_tag)
        raw = []
        index_path = directory / "index.json"
        if index_path.is_file():
            try:
                raw = json.loads(index_path.read_text())
            except (OSError, ValueError):
                raw = []
            if isinstance(raw, dict):
                raw = raw.get("frames") or []
        listed = []
        for entry in raw if isinstance(raw, list) else []:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("file") or "")
            if not _CAMERA_IMAGE_RE.fullmatch(name) or not (directory / name).is_file():
                continue
            try:
                at = int(entry.get("at"))
            except (TypeError, ValueError):
                at = 0
            listed.append(dict(file=name, at=at, bytes=entry.get("bytes"),
                              url="/camera/%s/%s/%s" % (device_id, run_tag, name)))
        listed.sort(key=lambda item: item["at"])
        return dict(device_id=device_id, run_tag=run_tag, frames=listed,
                    count=len(listed))

    @staticmethod
    def _resolve_image_in_dir(directory: Path, name: str, pattern: re.Pattern,
                              kind: str) -> Path:
        name = str(name)
        if not pattern.fullmatch(name):
            raise QueueError(f"invalid {kind}", code=404)
        path = (directory / name).resolve()
        try:
            base = directory.resolve()
        except OSError:
            raise QueueError(f"invalid {kind}", code=404)
        if path != base and base not in path.parents:
            raise QueueError(f"invalid {kind}", code=404)
        if not path.is_file():
            raise QueueError(f"{kind} not found", code=404)
        return path

    def camera_image(self, device_id: str, run_tag: str, name: str, thumbnail=False) -> bytes:
        path = self._resolve_image_in_dir(
            self.camera_dir(device_id, run_tag), name, _CAMERA_IMAGE_RE, "camera frame"
        )
        if thumbnail:
            try:
                from PIL import Image
            except ImportError:
                return path.read_bytes()
            with Image.open(path) as image:
                image.draft("RGB", (240, 150))
                image.thumbnail((240, 150))
                buffer = io.BytesIO()
                image.convert("RGB").save(buffer, "JPEG", quality=78)
                return buffer.getvalue()
        return path.read_bytes()

    def screenshot_frames(self, device_id: str, run_tag: str) -> dict:
        """List archived lossless USB display screenshots for one run."""
        directory = self.screenshots_dir(device_id, run_tag)
        listed = []
        if directory.is_dir():
            for path in sorted(directory.iterdir()):
                if not _SCREENSHOT_IMAGE_RE.fullmatch(path.name) or not path.is_file():
                    continue
                stat = path.stat()
                listed.append(dict(
                    file=path.name,
                    bytes=stat.st_size,
                    mtime=int(stat.st_mtime),
                    url="/screenshots/%s/%s/%s" % (device_id, run_tag, path.name),
                ))
        return dict(device_id=device_id, run_tag=run_tag, screenshots=listed,
                    count=len(listed))

    def screenshot_image(self, device_id: str, run_tag: str, name: str) -> bytes:
        path = self._resolve_image_in_dir(
            self.screenshots_dir(device_id, run_tag), name, _SCREENSHOT_IMAGE_RE, "screenshot"
        )
        return path.read_bytes()

    # ------------------------------------------------------ run fallback (live)
    def find_job_by_run_tag(self, run_tag: str, device_id: str | None = None):
        tag = str(run_tag)
        device_ids = [device_id] if device_id else list(self.queues)
        for dev in device_ids:
            if dev not in self.queues:
                continue
            try:
                jobs = self.queue(dev).list().get("jobs") or []
            except QueueError:
                continue
            for job in jobs:
                if isinstance(job, dict) and str(job.get("run_tag")) == tag:
                    return dev, job
        return None, None

    def in_progress_entry(self, run_tag: str, device_id: str | None = None) -> dict | None:
        """Live run page entry: job exists in a queue but its tag is not archived."""
        tag = str(run_tag)
        dev, job = self.find_job_by_run_tag(tag, device_id)
        if job is None:
            return None
        camera_available = False
        try:
            camera_available = (self.camera_dir(dev, tag) / "index.json").is_file()
        except QueueError:
            camera_available = False
        return dict(run_tag=tag, device_id=dev, job_id=job.get("id"),
                    status=job.get("status"), job_status=job.get("status"),
                    verdict=None, in_progress=True,
                    artifacts=[], phases=job.get("phases") or [],
                    evidence=job.get("evidence"), summary=job.get("summary"),
                    reason=job.get("reason"), created_at=job.get("created_at"),
                    updated_at=job.get("updated_at"),
                    camera_available=camera_available)

    # ------------------------------------------------------ FPS extraction/backfill
    @staticmethod
    def _compact_fps(fps_data: dict | None) -> dict | None:
        if not isinstance(fps_data, dict):
            return None
        try:
            from devices.qvanise.fps import compact_fps_summary
            return compact_fps_summary(fps_data.get("fps"), fps_data.get("fps_phases"))
        except Exception:  # noqa: BLE001
            return fps_data.get("fps")

    def _fps_for_run(self, device_id: str | None, run_tag: str | None,
                     include_active: bool = False) -> dict | None:
        if not device_id or not run_tag:
            return None
        try:
            from devices.qvanise.fps import parse_fps_from_dir, parse_fps_text
        except Exception:  # noqa: BLE001
            return None

        run_dir = self.root / "artifacts" / str(device_id) / str(run_tag)
        if run_dir.is_dir():
            ev_path = run_dir / "evidence.json"
            usb_path = run_dir / "usb-kernel.log"
            phase_path = run_dir / "phase.log"
            sig_parts = []
            for p in (ev_path, usb_path, phase_path):
                try:
                    st = p.stat()
                    sig_parts.append((p.name, st.st_mtime_ns, st.st_size))
                except OSError:
                    sig_parts.append((p.name, 0, 0))
            cache_key = ("arch", str(device_id), str(run_tag), tuple(sig_parts))
            with self._fps_lock:
                if cache_key in self._fps_cache:
                    return self._fps_cache[cache_key]
            result = None
            if ev_path.is_file():
                try:
                    ev = json.loads(ev_path.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(ev, dict) and isinstance(ev.get("fps"), dict) and ev["fps"].get("has_data"):
                        ev_phases = ev.get("fps_phases") or []
                        has_low1_metrics = any(
                            isinstance(p, dict) and p.get("avg_us") is not None for p in ev_phases
                        )
                        if has_low1_metrics or (not usb_path.is_file() and not (run_dir / "kernel.log").is_file()):
                            result = {"fps": ev["fps"], "fps_phases": ev_phases}
                except (OSError, ValueError):
                    pass
            if result is None:
                parsed_dir = parse_fps_from_dir(run_dir)
                if parsed_dir is not None:
                    result = parsed_dir
                elif ev_path.is_file():
                    try:
                        ev = json.loads(ev_path.read_text(encoding="utf-8", errors="replace"))
                        if isinstance(ev, dict) and isinstance(ev.get("fps"), dict) and ev["fps"].get("has_data"):
                            result = {"fps": ev["fps"], "fps_phases": ev.get("fps_phases") or []}
                    except (OSError, ValueError):
                        pass
            with self._fps_lock:
                if len(self._fps_cache) > 1024:
                    self._fps_cache.clear()
                self._fps_cache[cache_key] = result
            return result

        if include_active:
            active_log = self.root / "runtime" / "devices" / str(device_id) / "usb-capture-active.log"
            try:
                st = active_log.stat()
            except OSError:
                return None
            if st.st_size <= 0:
                return None
            cache_key = ("live", str(device_id), str(run_tag), st.st_mtime_ns, st.st_size)
            with self._fps_lock:
                if cache_key in self._fps_cache:
                    return self._fps_cache[cache_key]
            try:
                parsed = parse_fps_text(active_log.read_text(encoding="utf-8", errors="replace"))
                result = parsed if parsed["fps"].get("has_data") else None
            except OSError:
                result = None
            with self._fps_lock:
                self._fps_cache[cache_key] = result
            return result
        return None

    def enrich_fps_entry(self, entry: dict | None, *, full: bool = True) -> dict | None:
        if not isinstance(entry, dict):
            return entry
        out = dict(entry)
        dev = out.get("device_id")
        tag = out.get("run_tag")
        fps_data = self._fps_for_run(dev, tag, include_active=bool(out.get("in_progress")))
        if not fps_data:
            return out
        compact = self._compact_fps(fps_data)
        summary = dict(out.get("summary") or {}) if isinstance(out.get("summary"), dict) else {}
        if compact and "fps" not in summary:
            summary["fps"] = compact
        if summary:
            out["summary"] = summary
        out["fps"] = fps_data["fps"] if full else compact
        if full:
            out["fps_phases"] = fps_data["fps_phases"]
            if isinstance(out.get("evidence"), dict):
                ev = dict(out["evidence"])
                ev.setdefault("fps", fps_data["fps"])
                ev.setdefault("fps_phases", fps_data["fps_phases"])
                out["evidence"] = ev
        return out

    def enrich_job_detail_fps(self, device_id: str, detail: dict) -> dict:
        if not isinstance(detail, dict):
            return detail
        job = detail.get("job")
        tag = (job or {}).get("run_tag") if isinstance(job, dict) else None
        if not tag:
            return detail
        is_running = isinstance(job, dict) and job.get("status") == "running"
        fps_data = self._fps_for_run(device_id, tag, include_active=is_running)
        if not fps_data:
            return detail
        compact = self._compact_fps(fps_data)
        out = dict(detail)
        job_copy = dict(job)
        summary = dict(out.get("summary") or job_copy.get("summary") or {})
        if compact and not isinstance(summary.get("fps"), dict):
            summary["fps"] = compact
        ev = out.get("evidence") or job_copy.get("evidence")
        ev_copy = dict(ev) if isinstance(ev, dict) else {}
        if not isinstance(ev_copy.get("fps"), dict):
            ev_copy["fps"] = fps_data["fps"]
        if not ev_copy.get("fps_phases"):
            ev_copy["fps_phases"] = fps_data["fps_phases"]
        out["fps"] = fps_data["fps"]
        out["fps_phases"] = fps_data["fps_phases"]
        out["summary"] = summary or out.get("summary")
        if ev_copy:
            out["evidence"] = ev_copy
            job_copy["evidence"] = ev_copy
        if summary:
            job_copy["summary"] = summary
        job_copy["fps"] = fps_data["fps"]
        job_copy["fps_phases"] = fps_data["fps_phases"]
        out["job"] = job_copy
        return out

    def run_entry(self, run_tag: str, device_id: str | None = None) -> dict | None:
        """Archived tag first, then the live in-progress fallback."""
        entry = self.tags.get(str(run_tag), device_id)
        if entry:
            return self.enrich_fps_entry(entry, full=True)
        live = self.in_progress_entry(run_tag, device_id)
        return self.enrich_fps_entry(live, full=True) if live else None

    def devices(self, compact=False) -> list[dict]:
        out = []
        for device_id in self.queues:
            q = self.queue(device_id).list()
            snap = self.state_snapshot(device_id)
            ident = self.dashboard_ident(device_id, snap) if compact else self.device_ident(device_id)
            out.append(dict(device_id=device_id, state=snap["state"],
                            usb_state=ident.get("state"), serial=ident.get("serial"),
                            vidpid=ident.get("vidpid"), state_snapshot=snap,
                            active=self.active(device_id),
                            stats=q["stats"], lock=q["lock"]))
        return out

    # ------------------------------------------------------------- API ops
    def check_job_battery(self, device_id: str):
        battery = self.batteries[device_id].latest()
        if battery and battery["blocks_enqueue"]:
            raise QueueError("最近实测电量 %d%%，低于 %d%%，暂不接受或启动任务" %
                             (battery["level"], MIN_JOB_BATTERY), code=409,
                             detail=dict(reason="low_battery", battery=battery))

    def enqueue(self, device_id: str, payload: dict) -> dict:
        queue = self.queue(device_id)
        self.check_job_battery(device_id)
        adapter = self.adapter(device_id)
        if payload.get("identity") is None and adapter is not None:
            payload = dict(payload, identity=self.device_ident(device_id))
        return queue.enqueue(payload)

    def claim(self, device_id: str, job_id: str, payload: dict) -> dict:
        snap = self.state_snapshot(device_id)
        if snap.get("needs_physical"):
            self.queue(device_id).pause("needs_physical: device requires manual recovery")
            raise QueueError("needs_physical: device requires manual recovery; claim blocked",
                             code=409, detail=snap)
        self.check_job_battery(device_id)
        identity = self.device_ident(device_id)
        job, lock = self.queue(device_id).claim(job_id, payload.get("owner", "unknown"),
                                                identity=identity,
                                                ttl_s=payload.get("ttl_s"))
        return dict(job=job, lock=lock)

    def active(self, device_id: str) -> dict:
        """What the device-worker needs to know: is a round waiting for a dump right now?"""
        queue = self.queue(device_id)
        lock = queue.lock_info()
        running = [j for j in queue.list()["jobs"] if j.get("status") == "running"]
        job = None
        job_id = (lock or {}).get("job_id")
        if job_id:
            job = queue.get(job_id)
        if job is None and running:
            job = running[0]
            job_id = job["id"]
        fresh = False
        if lock:
            hb = float(lock.get("heartbeat_ts") or 0)
            fresh = (time.time() - hb) <= float(lock.get("ttl_s") or 120)
        # Display-layer stage: derived from persisted phases + adapter state
        # vocabulary. waiting_for_dump stays true only while actually dumping.
        snapshot = self.state_snapshot(device_id)
        step = self.active_step(device_id, job, snapshot) if job else None
        waiting_for_dump = step == "dumping"
        usb_script = None
        if job:
            usb_script = job.get("usb_script")
            if not usb_script:
                markers = (job.get("expected") or {}).get("markers") or []
                blob = f"{job.get('question') or ''} {job.get('goal') or ''} {job.get('image') or ''}"
                if any("NT01_BENCH_2M_DONE" in str(m) for m in markers) or "bench-human-2m" in blob:
                    usb_script = "human_2m.txt"
        return dict(device_id=device_id,
                    job_id=job_id,
                    lock_owner=(lock or {}).get("owner"),
                    heartbeat_at=(lock or {}).get("heartbeat_at"),
                    fresh=fresh,
                    step=step,
                    step_label=ACTIVE_STEP_LABELS.get(step) if step else None,
                    waiting_for_dump=waiting_for_dump,
                    usb_script=usb_script,
                    state=job.get("status") if job else None,
                    run_tag=job.get("run_tag") if job else None,
                    parser=job.get("parser") if job else None,
                    line=job.get("line") if job else None,
                    phases=(job.get("phases") or [])[-5:] if job else [])

    def revision(self) -> str:
        """Cheap fingerprint of device state + queues, used by the /api/events stream.

        It deliberately avoids adapter.identify() (USB I/O): state snapshots and
        queue files are enough to know that the console must refetch its data.
        """
        digest = hashlib.sha1()
        for device_id in sorted(self.queues):
            try:
                snapshot = self.state_snapshot(device_id)
            except QueueError:
                snapshot = {}
            box = self.queue(device_id).list()
            lock = box.get("lock") or {}
            seen = dict(
                device_id=device_id,
                state=snapshot.get("state"),
                at=snapshot.get("at"),
                last_event=str(snapshot.get("last_event")),
                paused=box.get("paused"),
                lock=lock.get("owner"),
                lock_job=lock.get("job_id"),
                stats=box.get("stats"),
                jobs=[(job.get("id"), job.get("status"), job.get("verdict"),
                       job.get("updated_at"), len(job.get("phases") or []))
                      for job in box.get("jobs") or []],
            )
            digest.update(json.dumps(seen, ensure_ascii=False, sort_keys=True,
                                     default=str).encode())
        return digest.hexdigest()

    def round(self, device_id: str, job_id: str, owner: str) -> dict:
        adapter = self.adapter(device_id)
        queue = self.queue(device_id)
        self.check_job_battery(device_id)
        runner = RoundRunner(adapter, queue, dry_run=adapter is None)
        job = runner.run(job_id, owner)
        if job and job.get("artifacts") and job.get("run_tag"):
            entry = self.tags.record(device_id, job["run_tag"], job,
                                     artifacts=job.get("artifacts"),
                                     evidence=job.get("evidence"))
            queue.set_artifacts(job_id, entry["artifacts"])
            self.tags.update(job["run_tag"], job_id=job_id, verdict=job.get("verdict"),
                             summary=job.get("summary"), job_status=job.get("status"))
            job = queue.get(job_id)
        return job

    def result(self, device_id: str, job_id: str, payload: dict) -> dict:
        """Thin tag layer: validate run_tag, file artifacts under artifacts/<dev>/<tag>/,
        index it, then let the queue compute verdict/summary."""
        queue = self.queue(device_id)
        job = queue.get(job_id)
        if not job:
            raise QueueError("no such job", code=404)
        owner = payload.get("owner", "worker")
        status = payload.get("status", "failed")
        result = dict(payload.get("result") or {})
        dump_tag = result.get("run_tag") or payload.get("run_tag")
        entry = None
        if dump_tag and dump_tag != job.get("run_tag"):
            result["tag_mismatch"] = True
            result["run_tag_expected"] = job.get("run_tag")
            result["run_tag_actual"] = dump_tag
            entry = self.tags.record(device_id, dump_tag, job,
                                     artifacts=result.get("artifacts"),
                                     evidence=result.get("evidence"))
            self.tags.update(dump_tag, tag_mismatch=True, job_id=job_id)
            result["artifacts"] = []
        else:
            entry = self.tags.record(device_id, job.get("run_tag"), job,
                                     artifacts=result.get("artifacts"),
                                     evidence=result.get("evidence"))
            result["run_tag"] = job.get("run_tag")
            result["artifacts"] = entry["artifacts"]
        adapter = self.adapter(device_id)
        is_ready = adapter.is_ready if adapter is not None else None
        out = queue.result(job_id, owner, status, result, is_ready=is_ready)
        if entry is not None:
            self.tags.update(entry["run_tag"], job_id=job_id, verdict=out.get("verdict"),
                             summary=out.get("summary"), job_status=out.get("status"))
        return out


def _instantiate_adapter(module, adapter_dir: Path, root: Path):
    """Preferred: make_adapter(dir). Then: Adapter class. Then: the single DeviceAdapter subclass."""
    from core.adapter import DeviceAdapter
    import inspect
    if hasattr(module, "make_adapter"):
        return module.make_adapter(adapter_dir)
    if hasattr(module, "Adapter"):
        return module.Adapter()
    candidates = [cls for _, cls in inspect.getmembers(module, inspect.isclass)
                  if cls is not DeviceAdapter and issubclass(cls, DeviceAdapter)
                  and cls.__module__ == module.__name__]
    if not candidates:
        raise RuntimeError("no DeviceAdapter subclass, make_adapter() or Adapter in %s" % adapter_dir)
    cls = candidates[0]
    workdir = root / "runtime" / "devices" / adapter_dir.name
    try:
        return cls(workdir=workdir)
    except TypeError:
        return cls()


def iso_time() -> str:
    import time as _time
    return _time.strftime("%Y-%m-%dT%H:%M:%S%z")


def phase_at_iso(value) -> str:
    """Phases may carry an executor clock value (float epoch) or an ISO stamp."""
    if isinstance(value, (int, float)) and float(value) > 1_000_000_000:
        return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(float(value)))
    if isinstance(value, str) and value:
        return value
    return iso_time()


def persist_reported_phases(queue: DeviceQueue, job_id: str, phases) -> int:
    """Persist executor-reported phase detail (phases are cumulative per call).

    The executor publishes ``phases=[{phase, at, ...detail}]`` through
    POST /api/devices/<id>/queue/<job>/state. queue.update_state only records
    preflight/post_state, so this display-layer bridge stores each new phase
    (with its detail fields) via the public append_phase API.
    """
    job = queue.get(job_id)
    if not job:
        return 0
    seen = {(str(entry.get("phase")), str(entry.get("at")))
            for entry in job.get("phases") or []}
    added = 0
    for entry in phases or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("phase")
        if not name:
            continue
        at = phase_at_iso(entry.get("at"))
        key = (str(name), str(at))
        if key in seen:
            continue
        detail = {key_: value for key_, value in entry.items()
                  if key_ not in ("phase", "at") and value is not None}
        queue.append_phase(job_id, str(name), at=at, **detail)
        seen.add(key)
        added += 1
    return added


def load_adapters(root: Path) -> dict:
    """Discover devices/<id>/adapter.py dynamically (no device-id hardcoding)."""
    adapters = {}
    for adapter_path in sorted((root / "devices").glob("*/adapter.py")):
        device_id = adapter_path.parent.name
        spec = importlib.util.spec_from_file_location("plugbench_adapter_%s" % device_id,
                                                      adapter_path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
            adapters[device_id] = _instantiate_adapter(module, adapter_path.parent, root)
        except Exception as exc:  # noqa: BLE001 - a broken device must not kill the server
            print("plugbench: adapter %s failed: %s" % (device_id, exc), file=sys.stderr)
    return adapters


def make_handler(service: Service):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def send(self, body, kind="application/json", code=200, cache="no-store", compress=False):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False)
            if isinstance(body, str):
                body = body.encode()
            encoding = self.headers.get("Accept-Encoding", "").lower().split(",")
            use_gzip = compress and "gzip" in [token.strip() for token in encoding]
            if use_gzip:
                body = gzip.compress(body, compresslevel=1)
            self.send_response(code)
            if compress:
                self.send_header("Vary", "Accept-Encoding")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(body)

        def body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            data = json.loads(raw.decode() or "{}")
            if not isinstance(data, dict):
                raise ValueError("body must be a JSON object")
            return data

        def stream_events(self):
            """Server-Sent Events: push a 'change' tick whenever device state or a
            queue changed. The SPA then refetches /api/* (single source of truth)."""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            last_revision = None
            last_beat = 0.0
            try:
                self.wfile.write(b"retry: 2000\n\n")
                self.wfile.flush()
                while True:
                    try:
                        revision = service.revision()
                    except Exception:  # noqa: BLE001 - never kill the stream
                        revision = None
                    now = time.time()
                    if revision != last_revision:
                        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now))
                        payload = json.dumps({"type": "change", "at": stamp})
                        self.wfile.write(("event: change\ndata: %s\n\n" % payload).encode())
                        self.wfile.flush()
                        last_revision = revision
                        last_beat = now
                    elif now - last_beat >= 10:
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
                        last_beat = now
                    time.sleep(0.8)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def do_GET(self):
            parts = [p for p in urlsplit(self.path).path.split("/") if p]
            if parts[:1] == ["static"] and len(parts) >= 2:
                static_root = (service.root / "web" / "static").resolve()
                path = (static_root / "/".join(parts[1:])).resolve()
                if path != static_root and static_root not in path.parents:
                    return self.send({"error": "not found"}, code=404)
                if path.is_file():
                    kind = {".js": "text/javascript; charset=utf-8",
                            ".mjs": "text/javascript; charset=utf-8",
                            ".css": "text/css; charset=utf-8",
                            ".svg": "image/svg+xml",
                            ".json": "application/json",
                            ".map": "application/json",
                            ".woff2": "font/woff2",
                            ".png": "image/png",
                            ".ico": "image/x-icon"}.get(
                                path.suffix.lower(), "application/octet-stream")
                    return self.send(path.read_bytes(), kind)
                return self.send({"error": "not found"}, code=404)
            if parts[:1] == ["camera"] and len(parts) == 4:
                try:
                    blob = service.camera_image(parts[1], parts[2], parts[3], thumbnail=
                        parse_qs(urlsplit(self.path).query).get("thumbnail") == ["1"])
                except QueueError as exc:
                    return self.send({"error": str(exc)}, code=exc.code)
                return self.send(blob, "image/jpeg", cache="private, max-age=86400")
            if parts[:1] == ["screenshots"] and len(parts) == 4:
                try:
                    blob = service.screenshot_image(parts[1], parts[2], parts[3])
                except QueueError as exc:
                    return self.send({"error": str(exc)}, code=exc.code)
                return self.send(blob, "image/png", cache="private, max-age=86400")
            if not parts:
                return self.send(render_index(None), "text/html; charset=utf-8")
            if parts[0] == "devices" and len(parts) == 2:
                try:
                    service.queue(parts[1])  # Validate the device before serving the static shell.
                    return self.send(render_device(None),
                                     "text/html; charset=utf-8")
                except QueueError as exc:
                    return self.send({"error": str(exc)}, code=exc.code)
            if parts[0] == "runs" and len(parts) == 2:
                # Always serve the SPA shell; RunDetail shows the live job or
                # "not found" after fetching the JSON API.
                return self.send(render_run({}), "text/html; charset=utf-8")
            if parts[0] != "api":
                return self.send({"error": "not found"}, code=404)
            if parts[1:] == ["events"]:
                return self.stream_events()
            try:
                if len(parts) == 5 and parts[1] == "runs" and parts[3] == "artifacts":
                    tag, name = unquote(parts[2]), unquote(parts[4])
                    entry = service.tags.get(tag)
                    if not entry or Path(name).name != name or not any(
                        a.get("name") == name for a in entry["artifacts"] if isinstance(a, dict)
                    ):
                        return self.send({"error": "artifact not found"}, code=404)
                    directory = service.tags.tag_dir(entry["device_id"], tag)
                    path = (directory / name).resolve()
                    root = (service.root / "artifacts").resolve()
                    if (path.parent != directory.absolute() or root not in path.parents
                            or not path.is_file()):
                        return self.send({"error": "artifact not found"}, code=404)
                    preview = path.suffix.lower() in {".log", ".txt", ".json", ".jsonl", ".csv"}
                    with path.open("rb") as stream:
                        params = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                        if "page" in params:
                            raw = params["page"][0]
                            if not preview or not re.fullmatch(r"[0-9]{1,14}", raw):
                                return self.send({"error": "invalid preview page"}, code=400)
                            page = int(raw)
                            limit = 32 * 1024
                            size = path.stat().st_size
                            if page and page * limit >= size:
                                return self.send({"error": "page outside file"}, code=416)
                            stream.seek(page * limit)
                            data = stream.read(limit + 3)
                            # Assign a UTF-8 character crossing a page boundary
                            # to the page containing its first byte.
                            start = 0
                            while page and start < min(3, len(data)) and data[start] & 0xc0 == 0x80:
                                start += 1
                            end = min(limit, len(data))
                            while end < len(data) and data[end] & 0xc0 == 0x80:
                                end += 1
                            return self.send(dict(text=data[start:end].decode("utf-8", "replace"),
                                                  page=page, more=(page + 1) * limit < size))
                        self.send_response(200)
                        self.send_header("Content-Type", "text/plain; charset=utf-8" if preview
                                         else "application/octet-stream")
                        mode = "inline" if preview else "attachment"
                        self.send_header("Content-Disposition", f"{mode}; filename*=UTF-8''{quote(name)}")
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.send_header("Content-Length", str(path.stat().st_size))
                        self.end_headers()
                        shutil.copyfileobj(stream, self.wfile)
                    return
                if parts[1:] == ["devices"]:
                    return self.send(service.devices(compact=parse_qs(urlsplit(self.path).query).get("view") == ["list"]))
                if parts[1:] == ["runs"]:
                    params = parse_qs(urlsplit(self.path).query)
                    tag = params.get("tag", [None])[0]
                    device = params.get("device", [None])[0]
                    runs = service.tags.list(device_id=device, tag=tag)
                    if tag and not runs:
                        live = service.in_progress_entry(tag, device)
                        if live:
                            runs = [live]
                    runs = [service.enrich_fps_entry(r, full=bool(tag)) for r in runs]
                    return self.send({"runs": runs})
                if len(parts) >= 3 and parts[1] == "devices":
                    device_id = parts[2]
                    tail = parts[3:]
                    if not tail:
                        compact = parse_qs(urlsplit(self.path).query).get("view") == ["list"]
                        return self.send(service.device_view(device_id, compact=compact), compress=compact)
                    if tail == ["queue"]:
                        q = service.queue(device_id)
                        q.reclaim_stale()
                        queue_view = q.list()
                        service.annotate_jobs(device_id, queue_view)
                        return self.send(queue_view)
                    if tail == ["lock"]:
                        return self.send({"lock": service.queue(device_id).lock_info()})
                    if tail == ["state"]:
                        return self.send({"state": service.state_snapshot(device_id)})
                    if tail == ["active"]:
                        service.queue(device_id).reclaim_stale()
                        return self.send(service.active(device_id))
                    if len(tail) == 3 and tail[0] == "runs" and tail[2] == "camera":
                        return self.send(service.camera_frames(device_id, tail[1]))
                    if len(tail) == 3 and tail[0] == "runs" and tail[2] == "screenshots":
                        return self.send(service.screenshot_frames(device_id, tail[1]))
                    if tail == ["telemetry"]:
                        return self.send(service.telemetry(device_id))
                    if len(tail) == 2 and tail[0] == "runs":
                        entry = service.run_entry(tail[1], device_id)
                        if not entry:
                            return self.send({"error": "no such run_tag for device"}, code=404)
                        return self.send(entry)
                    if len(tail) == 2 and tail[0] == "queue":
                        detail = service.queue(device_id).detail(tail[1])
                        job = detail.get("job")
                        if isinstance(job, dict) and job.get("status") != "running":
                            job.pop("step", None)
                            job.pop("step_label", None)
                        detail = service.enrich_job_detail_fps(device_id, detail)
                        return self.send(detail)
                return self.send({"error": "not found"}, code=404)
            except QueueError as exc:
                return self.send({"error": str(exc), "detail": exc.detail}, code=exc.code)

        def do_PUT(self):
            parts = [p for p in urlsplit(self.path).path.split("/") if p]
            try:
                data = self.body()
                if len(parts) == 4 and parts[:2] == ["api", "devices"] and parts[3] == "state":
                    device_id = parts[2]
                    store = service.state_store(device_id)
                    state = store.write(data.get("state"),
                                       event=data.get("event") or data.get("last_event"),
                                       action=data.get("action"),
                                       vidpid=data.get("vidpid"), serial=data.get("serial"),
                                       at=data.get("at"),
                                       window_seconds=data.get("window_seconds"),
                                       needs_physical=data.get("needs_physical"),
                                       source=data.get("source") or "worker",
                                       detail=data.get("detail"),
                                       intent=data.get("intent"))
                    queue = service.queue(device_id)
                    job_id = data.get("job_id")
                    if not job_id:
                        active = service.active(device_id)
                        job_id = active.get("job_id")
                    job = queue.get(job_id) if job_id else None
                    action = data.get("action")
                    detail = data.get("detail") or {}
                    if job:
                        if action == "edl_dump":
                            job["dump_attempts"] = int(detail.get("attempt")
                                                       or job.get("dump_attempts", 0) + 1)
                            job["last_dump"] = dict(sha256=detail.get("sha256") or data.get("sha256"),
                                                    size=detail.get("size") or data.get("size"),
                                                    duration_s=detail.get("duration_s"))
                            queue.set_artifacts(job["id"], job.get("artifacts") or [])
                            job.setdefault("recovery_events", []).append(dict(
                                action="edl_dump", at=iso_time(), attempt=job["dump_attempts"],
                                **job["last_dump"]))
                            queue.append_phase(job["id"], "edl_dump", **job["last_dump"])
                        elif action == "reset_android":
                            job["reset_attempts"] = int(detail.get("attempt")
                                                        or job.get("reset_attempts", 0) + 1)
                            job["reset_target"] = "android"
                            job["last_reset"] = dict(result=detail.get("result") or data.get("result"),
                                                     duration_s=detail.get("duration_s"))
                            job.setdefault("recovery_events", []).append(dict(
                                action="reset_android", at=iso_time(),
                                attempt=job["reset_attempts"], **job["last_reset"]))
                            queue.append_phase(job["id"], "reset_android", **job["last_reset"])
                        elif action == "edl_dump_error":
                            job.setdefault("recovery_events", []).append(dict(
                                action="edl_dump_error", at=iso_time(),
                                session_alive=detail.get("session_alive"),
                                error=detail.get("error")))
                            queue.append_phase(job["id"], "edl_dump_error",
                                               error=detail.get("error"))
                        elif action == "autoreset_wait":
                            job["autoreset_wait_s"] = detail.get("duration_s")
                            job.setdefault("recovery_events", []).append(dict(
                                action="autoreset_wait", at=iso_time(),
                                duration_s=job["autoreset_wait_s"]))
                            queue.append_phase(job["id"], "autoreset_wait",
                                               duration_s=job["autoreset_wait_s"])
                        elif action == "breaker_tripped":
                            job["breaker_tripped"] = True
                            job["needs_physical"] = True
                            job.setdefault("recovery_events", []).append(dict(
                                action="breaker_tripped", at=iso_time(),
                                stage=detail.get("stage"), rounds=detail.get("rounds")))
                            queue.append_phase(job["id"], "breaker_tripped",
                                               stage=detail.get("stage"))
                            queue.pause("breaker_tripped: %s" % (detail.get("stage") or "EDL"))
                        queue._save()
                    if state.get("needs_physical"):
                        queue.pause("needs_physical: device requires manual recovery")
                    elif state.get("state") in ("fastboot", "android"):
                        # A healthy re-enumeration auto-resumes a queue that was only
                        # paused because the device needed manual recovery.
                        q = queue.list()
                        if q.get("paused") and "needs_physical" in (q.get("pause_reason") or ""):
                            queue.unpause()
                    return self.send({"state": state})
                return self.send({"error": "not found"}, code=404)
            except QueueError as exc:
                return self.send({"error": str(exc), "detail": exc.detail}, code=exc.code)
            except StateError as exc:
                return self.send({"error": str(exc)}, code=getattr(exc, "code", 409))
            except ValueError as exc:
                return self.send({"error": str(exc)}, code=400)

        def do_POST(self):
            parts = [p for p in urlsplit(self.path).path.split("/") if p]
            try:
                data = self.body()
                if len(parts) >= 4 and parts[0] == "api" and parts[1] == "devices":
                    device_id, tail = parts[2], parts[3:]
                    queue = service.queue(device_id)
                    if tail == ["queue", "enqueue"]:
                        return self.send({"job": service.enqueue(device_id, data)})
                    if len(tail) == 3 and tail[0] == "queue":
                        job_id, action = tail[1], tail[2]
                        if action == "claim":
                            return self.send(service.claim(device_id, job_id, data))
                        if action == "heartbeat":
                            return self.send({"job": queue.heartbeat(job_id, data.get("owner", ""))})
                        if action == "state":
                            phases = data.get("phases")
                            if isinstance(phases, list):
                                persist_reported_phases(queue, job_id, phases)
                                has_job_fields = any(
                                    key in data for key in
                                    ("preflight_state", "post_state", "recovery_events"))
                                if has_job_fields:
                                    return self.send({"job": queue.update_state(
                                        job_id, data.get("owner", ""), data)})
                                return self.send({"job": queue.get(job_id)})
                            return self.send({"job": queue.update_state(job_id, data.get("owner", ""), data)})
                        if action == "result":
                            return self.send({"job": service.result(device_id, job_id, data)})
                        if action == "cancel":
                            return self.send({"job": queue.cancel(job_id,
                                                                  force=bool(data.get("force")))})
                        if action == "run":
                            return self.send({"job": service.round(device_id, job_id,
                                                                    data.get("owner", "runner"))})
                    if tail == ["control", "pause"]:
                        return self.send(queue.pause(data.get("reason", "")))
                    if tail == ["control", "unpause"]:
                        return self.send(queue.unpause())
                    if tail == ["lock", "release"]:
                        queue.release_lock(data.get("owner", ""), data.get("job_id"))
                        return self.send({"released": True})
                return self.send({"error": "not found"}, code=404)
            except QueueError as exc:
                return self.send({"error": str(exc), "detail": exc.detail}, code=exc.code)
            except ValueError as exc:
                return self.send({"error": str(exc)}, code=400)

    return Handler


def serve(service: Service, host: str = "127.0.0.1", port: int = 8770) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(service))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--ttl", type=int, default=120)
    args = parser.parse_args(argv)
    root = Path(args.root).expanduser().resolve()
    service = Service(root, load_adapters(root), ttl_s=args.ttl)
    server = serve(service, args.host, args.port)
    print("plugbench on http://%s:%d/ (devices: %s)"
          % (args.host, args.port, ", ".join(service.queues) or "none"))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
