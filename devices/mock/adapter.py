#!/usr/bin/env python3
"""Formal mock device for plugbench (no hardware). Safe to run alongside qvanise.

Sequence: fastboot -> boot() -> booting -> wait_trigger() -> edl -> collect() -> reset() -> fastboot.
The synthetic RAMCON dump embeds the job run_tag at offset 0x1801F0 (u32 LE), matching the
qvanise executor convention, and parse() returns normalized PASS evidence.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from core.adapter import Artifact, DeviceAdapter

RAMCON_SIZE = 2 * 1024 * 1024
RUN_TAG_OFFSET = 0x1801F0


class MockAdapter(DeviceAdapter):
    device_id = "mock"

    def __init__(self, workdir: Path | str | None = None):
        self.root = Path(workdir) if workdir else Path.cwd() / "runtime" / "devices" / "mock"
        self.root.mkdir(parents=True, exist_ok=True)
        self.serial = "MOCK-0001"
        self.vidpid = "1d6b:0001"
        self.state = "fastboot"
        self.delay_s = float(os.environ.get("MOCK_EDL_DELAY_S", "0"))
        self.current_job = None

    # ------------------------------------------------------------- contract
    def capabilities(self) -> dict:
        return dict(device_id=self.device_id, serial=self.serial, vidpid=self.vidpid,
                    start_states=["fastboot", "edl"], ops=["boot", "reset"],
                    channels=["edl_ramcon", "fastboot_vars"], steady_state="fastboot",
                    ready_states=["fastboot", "android"], dump_states=["edl"],
                    watchdog=dict(bark_ms=30000, bite_ms=45000))

    def identify(self) -> dict:
        return dict(device_id=self.device_id, serial=self.serial,
                    vidpid=self.vidpid, state=self.state)

    def prepare(self) -> dict:
        if self.state == "edl":
            return dict(ok=True, state=self.state, reset=dict(action="auto_reset_fastboot"))
        return dict(ok=True, state=self.state)

    def boot(self, image: Path) -> dict:
        self.state = "booting"
        self.boot_image = str(image)
        return dict(ok=True, image=str(image), state=self.state)

    def wait_trigger(self, deadline_s: float = 180) -> dict:
        if self.delay_s > 0:
            time.sleep(min(self.delay_s, float(deadline_s)))
        if self.state not in ("booting", "fastboot"):
            return dict(ok=False, state=self.state)
        self.state = "edl"
        return dict(ok=True, state="edl", waited_s=self.delay_s)

    def channel_collect(self, name: str, job: dict | None = None) -> list:
        if job is not None:
            self.current_job = job
        if name == "fastboot_vars":
            return self.collect(["fastboot_vars"])
        return self.collect(["edl_ramcon"])

    def collect(self, channels=None) -> list:
        channels = channels or ["edl_ramcon"]
        job = self.current_job or {}
        job_id = job.get("id") or "adhoc"
        out = []
        if "edl_ramcon" in channels:
            directory = self.root / "jobs" / job_id
            directory.mkdir(parents=True, exist_ok=True)
            raw = directory / "RAMCON.BIN"
            data = bytearray(RAMCON_SIZE)
            try:
                tag = int(str(job.get("run_tag") or "0x0"), 16)
            except ValueError:
                tag = 0
            data[RUN_TAG_OFFSET:RUN_TAG_OFFSET + 4] = tag.to_bytes(4, "little")
            data[0x40:0x48] = b"MOCKRNC1"
            raw.write_bytes(bytes(data))
            out.append(Artifact(name="RAMCON.BIN", path=str(raw), kind="ramcon",
                                size=RAMCON_SIZE, sha256=_sha(raw)))
        if "fastboot_vars" in channels:
            directory = self.root / "jobs" / job_id
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / "fastboot_vars.json"
            path.write_text(json.dumps(dict(serial=self.serial, vidpid=self.vidpid,
                                            state=self.state)))
            out.append(Artifact(name="fastboot_vars.json", path=str(path),
                                kind="dump", size=path.stat().st_size, sha256=_sha(path)))
        return out

    def parse(self, artifacts) -> dict:
        job = self.current_job or {}
        dump = next((a for a in artifacts or [] if getattr(a, "kind", "") == "ramcon"), None)
        size = getattr(dump, "size", None)
        sha = getattr(dump, "sha256", None)
        path = getattr(dump, "path", None)
        run_tag = None
        if path:
            full = Path(path) if Path(path).is_absolute() else self.root / path
            try:
                tag = int.from_bytes(full.read_bytes()[RUN_TAG_OFFSET:RUN_TAG_OFFSET + 4], "little")
                run_tag = hex(tag)
            except OSError:
                run_tag = job.get("run_tag")
        return dict(markers={"N01BOOT6.id5": True, "thread_continue": True,
                             "CP": True, "EDL": True},
                    boot6_id5=1, thread_continue=True, panic=False,
                    dump=dict(ok=bool(dump), size=size, sha256=sha),
                    run_tag=run_tag, run_tag_source="dump", post_state="fastboot")

    def reset(self, steady_state: str = "fastboot") -> dict:
        self.state = steady_state
        return dict(ok=True, state=self.state, attempts=1)

    def verify_post(self) -> dict:
        return dict(ok=self.state == "fastboot", state=self.state)

    def recover_orphan(self, state: str) -> dict:
        self.state = "fastboot"
        return dict(ok=True, state=self.state, action="mock_reset")


def _sha(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def make_adapter(adapter_dir: Path):
    repo_root = Path(adapter_dir).resolve().parent.parent
    return MockAdapter(workdir=repo_root / "runtime" / "devices" / "mock")
