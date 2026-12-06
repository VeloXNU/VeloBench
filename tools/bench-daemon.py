#!/usr/bin/env python3
"""plugbench single-process supervisor.

One systemd unit (plugbench.service) starts this daemon; the daemon supervises:

  1. core.service            -- HTTP JSON API + SPA shell on 127.0.0.1:8770
  2. devices.qvanise.worker  -- USB state publisher + EDL dump/reset (once-per-round rules)
  3. devices.qvanise.executor-- claim/boot driver (no dump/reset)

Any child that exits is restarted with backoff. SIGTERM/SIGINT stops all children.
This keeps operation to `systemctl restart plugbench` while preserving the
device-worker/executor separation inside one unit.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
API = (os.environ.get("VELOBENCH_API") or os.environ.get("PLUGBENCH_API", "http://127.0.0.1:8770"))
PORT = (os.environ.get("VELOBENCH_PORT") or os.environ.get("PLUGBENCH_PORT", "8770"))
HOST = (os.environ.get("VELOBENCH_HOST") or os.environ.get("PLUGBENCH_HOST", "0.0.0.0"))  # LAN-visible by default
EXECUTOR_LOOP = "while :; do %s -m devices.qvanise.executor --once --api %s; sleep 3; done" % (PY, API)
CHILDREN = [
    ("http", [PY, "-m", "core.service", "--root", str(ROOT), "--host", HOST, "--port", PORT]),
    ("worker", [PY, "-m", "devices.qvanise.worker", "--api", API]),
    ("executor", ["/bin/sh", "-c", EXECUTOR_LOOP]),
]
# Optional camera recorder: captures a snapshot every few seconds while a round runs.
if os.environ.get("CAMERA_ENABLED", "1") != "0":
    CHILDREN.append(("camera", [PY, str(ROOT / "tools" / "camera_worker.py"), "--api", API]))
if os.environ.get("HW_TELEMETRY_ENABLED", "1") != "0":
    CHILDREN.append(("hw_telemetry", [PY, str(ROOT / "tools" / "hw_telemetry.py")]))

stopping = False


def _stop(*_args):
    global stopping
    stopping = True


def main() -> int:
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    procs: dict[str, subprocess.Popen] = {}
    for name, argv in CHILDREN:
        print(f"[bench] start {name}: {' '.join(argv)}", flush=True)
        procs[name] = subprocess.Popen(argv, cwd=ROOT)

    try:
        while not stopping:
            time.sleep(1.0)
            for name, argv in CHILDREN:
                proc = procs[name]
                if proc.poll() is None:
                    continue
                print(f"[bench] {name} exited rc={proc.returncode}; restarting", flush=True)
                time.sleep(2.0)
                procs[name] = subprocess.Popen(argv, cwd=ROOT)
    finally:
        for name, proc in procs.items():
            if proc.poll() is None:
                proc.terminate()
        deadline = time.time() + 10
        for name, proc in procs.items():
            try:
                proc.wait(timeout=max(0.1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                proc.kill()
        print("[bench] stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
