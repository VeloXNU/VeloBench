#!/usr/bin/env python3
"""Keep the NT01 device busy ONLY for a defined, bounded experiment campaign.

This is not a "run forever" loop: a campaign has an objective, a maximum number
of rounds and a rationale.  When the campaign is exhausted the watcher stops
enqueueing and lets the device rest (real A/B jobs always take priority anyway).

Env:
    KEEPBUSY_ENABLED   1 (default) / 0
    PLUGBENCH_API      default http://127.0.0.1:8770
    KEEPBUSY_DEVICE    default qvanise
    KEEPBUSY_DIR       default .../work-fw-evidence/backlog
    KEEPBUSY_PRIORITY  default 30
    KEEPBUSY_INTERVAL  default 15
    KEEPBUSY_MAX       campaign round limit (default 3)
    KEEPBUSY_OBJECTIVE campaign description (default: C27 first-exception reproducibility)
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

API = (os.environ.get("VELOBENCH_API") or os.environ.get("PLUGBENCH_API", "http://127.0.0.1:8770"))
DEVICE = os.environ.get("KEEPBUSY_DEVICE", "qvanise")
BACKLOG = Path(os.environ.get("KEEPBUSY_DIR",
                              str(Path.home() / "ios-prj/nt01-unixnu/work-fw-evidence/backlog")))
PRIORITY = int(os.environ.get("KEEPBUSY_PRIORITY", "30"))
INTERVAL = float(os.environ.get("KEEPBUSY_INTERVAL", "15"))
MAX_ROUNDS = int(os.environ.get("KEEPBUSY_MAX", "3"))
OBJECTIVE = os.environ.get("KEEPBUSY_OBJECTIVE",
                           "C27 first-exception reproducibility (3 samples)")
PARSER = os.environ.get("KEEPBUSY_PARSER",
                        str(Path.home() / "ios-prj/nt01-unixnu/work-harness/parse-b4-ramcon.py"))
STATE = ROOT / "runtime" / "keepbusy-state.json"


def get(path: str):
    with urllib.request.urlopen(API.rstrip("/") + path, timeout=8) as resp:
        return json.loads(resp.read().decode() or "{}")


def post(path: str, payload: dict):
    req = urllib.request.Request(API.rstrip("/") + path,
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode() or "{}")


def active_jobs():
    try:
        data = get("/api/devices/%s/queue" % DEVICE)
    except Exception:
        return []
    return [j for j in (data.get("jobs") or []) if j.get("status") in ("running", "pending")]


def device_state():
    try:
        return get("/api/devices/%s" % DEVICE).get("state") or ""
    except Exception:
        return ""


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {"objective": OBJECTIVE, "max_rounds": MAX_ROUNDS, "runs": []}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=1))


def list_entries():
    if not BACKLOG.is_dir():
        return []
    out = []
    for d in sorted(BACKLOG.iterdir()):
        if not d.is_dir():
            continue
        tag_file = d / "run-tag.txt"
        img = d / "wrapped" / "nt01-mu-guard.host-only.img"
        if not tag_file.exists() or not img.exists():
            continue
        out.append((tag_file.read_text().strip(), img, d.name))
    return out


def next_entry(state: dict, entries):
    used = {r.get("backlog") for r in state.get("runs") or []}
    for _tag, img, name in entries:
        if name not in used:
            return img, name
    return None


def main() -> int:
    if os.environ.get("KEEPBUSY_ENABLED", "1") == "0":
        print("[keepbusy] disabled", flush=True)
        return 0
    state = load_state()
    print("[keepbusy] campaign: %s (%d/%d rounds done)" % (
        state.get("objective"), len(state.get("runs") or []), state.get("max_rounds")), flush=True)
    while True:
        try:
            state = load_state()
            done = len(state.get("runs") or [])
            if done >= int(state.get("max_rounds") or MAX_ROUNDS):
                print("[keepbusy] campaign complete (%d/%d) — device resting" % (
                    done, state.get("max_rounds")), flush=True)
                time.sleep(max(30, INTERVAL))
                continue
            if not active_jobs():
                st = device_state()
                if st in ("android", "fastboot"):
                    entries = list_entries()
                    nxt = next_entry(state, entries)
                    if nxt is None:
                        print("[keepbusy] backlog exhausted for this campaign", flush=True)
                    else:
                        img, name = nxt
                        tag = (img.parent.parent / "run-tag.txt").read_text().strip()
                        payload = dict(line="B", agent="keepbusy", priority=PRIORITY,
                                       force=True, run_tag=tag, image=str(img), parser=PARSER,
                                       timeout_s=600, edl_wait_s=300,
                                       question="keepbusy %s: %s" % (name, state.get("objective")),
                                       goal="bounded reproducibility campaign",
                                       expected={"markers": ["N01BOOT6.id5"]})
                        try:
                            res = post("/api/devices/%s/queue/enqueue" % DEVICE, payload)
                            job = res.get("job") or {}
                            state.setdefault("runs", []).append(
                                dict(backlog=name, tag=tag, job=job.get("id"),
                                     at=time.strftime("%Y-%m-%dT%H:%M:%S%z")))
                            save_state(state)
                            print("[keepbusy] round %d/%d enqueued: %s (%s)" % (
                                len(state["runs"]), state.get("max_rounds"),
                                name, job.get("id")), flush=True)
                        except Exception as err:  # noqa: BLE001
                            print("[keepbusy] enqueue failed: %s" % err, flush=True)
        except Exception as err:  # noqa: BLE001
            print("[keepbusy] error: %s" % err, flush=True)
        time.sleep(max(5, INTERVAL))


if __name__ == "__main__":
    raise SystemExit(main())
