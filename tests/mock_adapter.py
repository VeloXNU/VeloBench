#!/usr/bin/env python3
"""In-memory device adapters for core tests (no real USB)."""
from __future__ import annotations

from pathlib import Path

from core.adapter import Artifact, DeviceAdapter


class MockAdapter(DeviceAdapter):
    def __init__(self, device_id="mockA", serial="MOCK-A", vidpid="1d6b:0001",
                 state="fastboot"):
        self.device_id = device_id
        self.serial = serial
        self.vidpid = vidpid
        self.state = state
        self.booting = False

    def capabilities(self) -> dict:
        return dict(start_states=["fastboot", "edl"], ops=["boot", "reset"],
                    channels=["edl_ramcon", "fastboot_vars"], steady_state="fastboot")

    def identify(self) -> dict:
        return dict(device_id=self.device_id, serial=self.serial,
                    vidpid=self.vidpid, state=self.state)

    def prepare(self) -> dict:
        return dict(ok=True, state=self.state)

    def boot(self, image: Path) -> dict:
        self.booting = True
        self.state = "booting"
        return dict(ok=True, image=str(image))

    def wait_trigger(self, deadline_s: float) -> dict:
        self.state = "edl"
        return dict(ok=True, state="edl", waited_s=0.0)

    def collect(self, channels):
        return [Artifact(name="RAMCON.BIN", path="runtime/mock-RAMCON.BIN",
                         sha256="0" * 64, size=2 * 1024 * 1024, kind="ramcon")]

    def channel_collect(self, name, job):
        return self.collect([name])

    def parse(self, artifacts):
        return dict(markers={"N01BOOT6.id5": True, "thread_continue": True},
                    boot6_id5=1, thread_continue=True, panic=False,
                    dump=dict(ok=True, size=2 * 1024 * 1024, sha256="0" * 64),
                    post_state="fastboot")

    def reset(self, steady_state="fastboot") -> dict:
        self.state = steady_state
        self.booting = False
        return dict(ok=True, state=self.state)

    def verify_post(self) -> dict:
        return dict(ok=True, state=self.state)
