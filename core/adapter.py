#!/usr/bin/env python3
"""DeviceAdapter interface (implemented per device under devices/<device_id>/)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Artifact:
    name: str
    path: str
    sha256: str | None = None
    size: int | None = None
    kind: str = "dump"
    metadata: dict = field(default_factory=dict)

    def as_dict(self, root: Path | None = None) -> dict:
        data = dict(name=self.name, path=self.path, sha256=self.sha256,
                    size=self.size, kind=self.kind)
        if root is not None:
            full = Path(self.path)
            if not full.is_absolute():
                full = root / full
            if full.is_relative_to(root):
                data["path"] = str(full.relative_to(root))
        if self.metadata:
            data["metadata"] = self.metadata
        return data


class DeviceAdapter(ABC):
    """All device I/O lives behind this interface. The core never runs adb/fastboot/edl itself."""

    @abstractmethod
    def capabilities(self) -> dict:
        """start_states, ops, channels, steady_state ..."""

    @abstractmethod
    def identify(self) -> dict:
        """{device_id, serial, vidpid, state} read-only; used for claim identity checks."""

    def ready_states(self) -> list[str]:
        """States that count as a healthy end-of-round / steady state (device-specific)."""
        caps = self.capabilities() or {}
        states = list(caps.get("ready_states") or [])
        steady = caps.get("steady_state")
        if steady and steady not in states:
            states.append(steady)
        return states or ["fastboot"]

    def is_ready(self, state: str | None) -> bool:
        return bool(state) and state in self.ready_states()

    def boot_states(self) -> list[str]:
        return list((self.capabilities() or {}).get("start_states") or ["fastboot"])

    def dump_states(self) -> list[str]:
        return list((self.capabilities() or {}).get("dump_states") or ["edl", "edl_qdl"])

    def prepare(self) -> dict:
        """Preflight steady state. EDL leftovers may be reset; may return needs_physical."""
        return dict(ok=True, state=self.identify().get("state"))

    def boot(self, image: Path) -> dict:
        raise NotImplementedError

    def wait_trigger(self, deadline_s: float) -> dict:
        raise NotImplementedError

    def collect(self, channels: list[str]) -> list[Artifact]:
        raise NotImplementedError

    def reset(self, steady_state: str = "fastboot") -> dict:
        raise NotImplementedError

    def verify_post(self) -> dict:
        return dict(ok=True, state=self.identify().get("state"))

    def recover_orphan(self, state: str) -> dict:
        return dict(ok=False, state=state, detail="not implemented")
