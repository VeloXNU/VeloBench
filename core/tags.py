#!/usr/bin/env python3
"""Unified run_tag artifact storage + index.

Layout:
  artifacts/<device_id>/<run_tag>/{dump.bin,evidence.json,phase.log,...}
  runtime/tags.json  -> {run_tag: {device_id, job_id, artifacts[], created_at, verdict, summary}}
A run tag is globally unique: every job (regardless of which task/worker ran it) is filed here.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path


def iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts if ts is not None else time.time()))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class TagStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.index_path = self.root / "runtime" / "tags.json"
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        self._index = self._load()

    def _load(self) -> dict:
        try:
            return json.loads(self.index_path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        tmp = self.index_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._index, indent=1))
        os.replace(tmp, self.index_path)

    def tag_dir(self, device_id: str, run_tag: str) -> Path:
        return self.root / "artifacts" / device_id / run_tag

    def record(self, device_id: str, run_tag: str, job: dict, artifacts=None,
               evidence=None) -> dict:
        tag = str(run_tag or "").strip()
        if not tag:
            raise ValueError("run_tag is required for unified storage")
        directory = self.tag_dir(device_id, tag)
        directory.mkdir(parents=True, exist_ok=True)
        files = []
        for item in artifacts or []:
            source = Path(item.get("path") if isinstance(item, dict) else str(item))
            if not source.is_absolute():
                source = self.root / source
            name = (item.get("name") if isinstance(item, dict) else None) or source.name
            kind = (item.get("kind") if isinstance(item, dict) else None) or "dump"
            if not source.is_file():
                continue
            target = directory / name
            if source.resolve() != target.resolve():
                shutil.copy2(source, target)
            files.append(dict(name=name, kind=kind,
                              path=str(target.relative_to(self.root)),
                              sha256=sha256_file(target), size=target.stat().st_size))
            primary_dump = kind in ("ramcon", "dump") and target.suffix.lower() == ".bin"                 and target.name != "dump.bin"
            if primary_dump and not (directory / "dump.bin").exists():
                shutil.copy2(target, directory / "dump.bin")
                files.append(dict(name="dump.bin", kind="dump",
                                  path=str((directory / "dump.bin").relative_to(self.root)),
                                  sha256=sha256_file(directory / "dump.bin"),
                                  size=(directory / "dump.bin").stat().st_size))
        # always provide evidence.json and preserve worker-written phase.log if present
        evidence_path = directory / "evidence.json"
        evidence_path.write_text(json.dumps(evidence or {}, indent=1, ensure_ascii=False))
        phase_path = directory / "phase.log"
        job_phases_text = "\n".join(
            "[%s] %s" % (p.get("at"), p.get("phase")) for p in job.get("phases") or []) + "\n"
        extra_files = [(evidence_path, "evidence")]
        if phase_path.is_file() and phase_path.stat().st_size > 0:
            job_phase_path = directory / "job_phases.log"
            job_phase_path.write_text(job_phases_text)
            extra_files.append((phase_path, "log"))
            extra_files.append((job_phase_path, "log"))
        else:
            phase_path.write_text(job_phases_text)
            extra_files.append((phase_path, "log"))
        for extra, kind in extra_files:
            files.append(dict(name=extra.name, kind=kind,
                              path=str(extra.relative_to(self.root)),
                              sha256=sha256_file(extra), size=extra.stat().st_size))
        files = list({item["path"]: item for item in files}.values())
        entry = dict(run_tag=tag, device_id=device_id, job_id=job.get("id"),
                     created_at=iso(), verdict=None, summary=None,
                     artifacts=files, path=str(directory.relative_to(self.root)),
                     tag_mismatch=False)
        self._index[tag] = dict(entry)
        self._save()
        return entry

    def update(self, run_tag: str, **fields) -> dict | None:
        entry = self._index.get(run_tag)
        if not entry:
            return None
        entry.update(fields)
        self._save()
        return entry

    def get(self, tag: str, device_id: str | None = None) -> dict | None:
        entry = self._index.get(tag)
        if not entry:
            return None
        if device_id and entry.get("device_id") != device_id:
            return None
        return entry

    def list(self, device_id: str | None = None, tag: str | None = None) -> list[dict]:
        rows = [e for e in self._index.values() if isinstance(e, dict)]
        if device_id:
            rows = [e for e in rows if e.get("device_id") == device_id]
        if tag:
            rows = [e for e in rows if e.get("run_tag") == tag]
        rows.sort(key=lambda e: e.get("created_at", ""), reverse=True)
        return rows
