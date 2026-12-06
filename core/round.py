#!/usr/bin/env python3
"""Four-phase round orchestration: input -> execute/collect -> judge -> state."""
from __future__ import annotations

from pathlib import Path

from core import judge as judge_mod
from core.channels import collect as collect_channels


class RoundRunner:
    def __init__(self, adapter, queue, *, dry_run: bool = False):
        self.adapter = adapter
        self.queue = queue
        self.dry_run = dry_run

    def _phase(self, job, name, **detail):
        entry = dict(phase=name, at=__import__("time").strftime(
            "%Y-%m-%dT%H:%M:%S%z"))
        entry.update({k: v for k, v in detail.items() if v is not None})
        job.setdefault("phases", []).append(entry)

    def run(self, job_id: str, owner: str) -> dict:
        job = self.queue.get(job_id)
        if not job:
            raise KeyError(job_id)
        identity = None
        if self.adapter is not None:
            identity = self.adapter.identify()
        job, lock = self.queue.claim(job_id, owner, identity=identity, ttl_s=job.get("timeout_s", 120))
        try:
            if self.dry_run or self.adapter is None:
                return self._run_dry(job, owner)
            pre = self.adapter.prepare()
            self._phase(job, "prepared", state=pre.get("state"), detail=pre.get("detail"))
            if not pre.get("ok"):
                return self.queue.result(job["id"], owner, "device_stuck",
                                         dict(summary="preflight failed: %s" % pre))
            image = Path(job["image"])
            self._phase(job, "boot", image=str(image))
            boot = self.adapter.boot(image)
            self._phase(job, "booted", detail=boot.get("detail"))
            self._phase(job, "wait_trigger", deadline_s=job.get("edl_wait_s", 180))
            trigger = self.adapter.wait_trigger(float(job.get("edl_wait_s", 180)))
            self._phase(job, "trigger", state=trigger.get("state"), detail=trigger.get("detail"))
            if not trigger.get("ok") or trigger.get("state") in ("absent", None):
                return self.queue.result(job["id"], owner, "failed", dict(
                    window_missed=True, post_state=trigger.get("state") or "absent",
                    summary="window_missed: device disappeared before EDL"))
            artifacts = collect_channels(self.adapter, job.get("channels"), job)
            artifact_dicts = [a.as_dict(self.queue.root) if hasattr(a, "as_dict") else dict(a)
                              for a in artifacts]
            self._phase(job, "collect", channels=job.get("channels"), artifacts=len(artifact_dicts))
            evidence = None
            if hasattr(self.adapter, "parse"):
                evidence = self.adapter.parse(artifacts)
            reset = self.adapter.reset("fastboot")
            post = self.adapter.verify_post()
            self._phase(job, "reset", steady=reset.get("state"))
            result = dict(artifacts=artifact_dicts, evidence=evidence,
                          post_state=post.get("state"), parser_ok=evidence is not None,
                          dump=evidence.get("dump") if isinstance(evidence, dict) else None,
                          summary="round complete")
            status = "failed" if result["post_state"] != "fastboot" else "done"
            return self.queue.result(job["id"], owner, status, result)
        finally:
            try:
                self.queue.release_lock(owner, job_id)
            except Exception:
                pass

    def _run_dry(self, job: dict, owner: str) -> dict:
        expected = job.get("expected") or {}
        markers = {m: True for m in expected.get("markers") or
                   (["N01BOOT6.id5", "thread_continue"] if job.get("line") == "B" else [])}
        evidence = dict(markers=markers, panic=False, boot6_id5=1, thread_continue=True,
                        dump=dict(ok=True, size=2 * 1024 * 1024, sha256="dry-run"),
                        post_state="fastboot")
        self._phase(job, "dry_run", detail="no device touched")
        return self.queue.result(job["id"], owner, "done", dict(
            evidence=evidence, dump=evidence["dump"], parser_ok=True,
            post_state="fastboot", edl_delay_s=0, artifacts=[],
            summary="dry-run: queue/judge/state machine only"))
