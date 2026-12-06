#!/usr/bin/env python3
"""Lightweight per-device state event log persisted at runtime/devices/<id>/device_state.json.

The service is deliberately thin: a device worker (one per device) reports USB state events
through PUT /api/devices/<id>/state; the service stores the latest state plus the recent event
list and shows it in the UI. No state-machine transitions are enforced here.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

KNOWN_STATES = ("absent", "fastboot", "booting", "edl", "edl_stuck", "android",
                "needs_physical", "other")
MAX_EVENTS = 50


def iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts if ts is not None else time.time()))


class StateError(Exception):
    def __init__(self, message: str, code: int = 409):
        super().__init__(message)
        self.code = code


class DeviceStateStore:
    def __init__(self, root: Path, device_id: str, *, max_events: int = MAX_EVENTS):
        self.root = Path(root)
        self.device_id = device_id
        self.dir = self.root / "runtime" / "devices" / device_id
        self.path = self.dir / "device_state.json"
        self.guard = self.dir / ".device_state.guard"
        self.max_events = int(max_events)
        self.dir.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _lock(self):
        self.guard.touch(exist_ok=True)
        fd = os.open(self.guard, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _empty(self) -> dict:
        return dict(device_id=self.device_id, state="absent", since=iso(), last_event="init",
                    last_action=None, vidpid=None, serial=None, at=iso(),
                    window_seconds=None, needs_physical=False, events=[])

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return self._empty()
        data.setdefault("device_id", self.device_id)
        data.setdefault("state", "absent")
        data.setdefault("events", [])
        data.setdefault("needs_physical", False)
        return data

    def _save(self, data: dict) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, self.path)

    def write(self, state: str, *, event: str | None = None, action: str | None = None,
              vidpid=None, serial=None, at=None, window_seconds=None,
              needs_physical: bool | None = None, source: str = "worker",
              detail: dict | None = None, intent: dict | None = None) -> dict:
        """Store one worker-reported state event. Only `state in KNOWN_STATES` is enforced."""
        state = str(state).lower()
        if state not in KNOWN_STATES:
            raise StateError("unknown device state: %s (known: %s)"
                             % (state, ", ".join(KNOWN_STATES)))
        with self._lock():
            data = self.load()
            old = data.get("state", "absent")
            event_at = at or iso()
            if vidpid:
                data["vidpid"] = str(vidpid)
            if serial:
                data["serial"] = str(serial)
            data["state"] = state
            data["last_event"] = event or state
            data["last_action"] = action
            data["at"] = event_at
            data["window_seconds"] = window_seconds
            data["needs_physical"] = bool(needs_physical) if needs_physical is not None \
                else (state == "needs_physical")
            if state != old:
                data["since"] = event_at
            if intent is not None:
                data["intent"] = dict(intent, at=event_at) if intent else None
            data.setdefault("events", []).append(dict(
                at=event_at, from_state=old, state=state, event=event or state,
                action=action, window_seconds=window_seconds,
                needs_physical=data["needs_physical"], vidpid=data.get("vidpid"),
                serial=data.get("serial"), source=source,
                detail=detail or {}))
            data["events"] = data["events"][-self.max_events:]
            self._save(data)
            return data

    def snapshot(self) -> dict:
        data = self.load()
        since = data.get("since")
        duration = None
        try:
            duration = time.time() - time.mktime(time.strptime(since, "%Y-%m-%dT%H:%M:%S%z"))
        except (ValueError, TypeError, OverflowError):
            pass
        state = data.get("state", "absent")
        return dict(device_id=self.device_id, state=state, since=since,
                    duration_s=duration, last_event=data.get("last_event"),
                    last_action=data.get("last_action"), vidpid=data.get("vidpid"),
                    serial=data.get("serial"), at=data.get("at"),
                    window_seconds=data.get("window_seconds"),
                    intent=data.get("intent"),
                    needs_physical=bool(data.get("needs_physical")) or state == "needs_physical",
                    events=data.get("events", [])[-self.max_events:],
                    known_states=list(KNOWN_STATES))
