#!/usr/bin/env python3
"""Submit one B-line task to plugbench and follow it to completion.

Flow (executor + worker do the device work):
    android -> adb reboot bootloader -> fastboot boot <image>
    -> worker: EDL dump -> reset Android -> job result

Requirements: plugbench.service running (HTTP + worker + executor).
Usage:
    python3 tools/run_task.py --image IMG --tag 0x... [--force]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlsplit
from pathlib import Path

DEFAULT_BASE = (
    "http://127.0.0.1:8770" if sys.platform == "darwin" else "http://127.0.0.1:8770"
)
BASE = os.environ.get("PLUGBENCH_URL", DEFAULT_BASE).rstrip("/")
DEVICE = "qvanise"
ROOT = Path(__file__).resolve().parent.parent


def call(path, method="GET", payload=None, timeout=30):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode()
    return json.loads(body) if body.strip().startswith(("{", "[")) else body


def device_state():
    out = call("/api/devices/%s/state" % DEVICE)
    snap = out.get("state") if isinstance(out, dict) else None
    if isinstance(snap, dict):
        return snap
    return out if isinstance(out, dict) else {}


def boot_only(image: str, timeout_s: float = 120.0) -> int:
    """Standalone task half: android -> adb reboot bootloader -> fastboot boot.

    No service/queue/executor involved.  The device worker (separate process)
    handles the EDL dump + reset-to-Android that follows.
    """
    sys.path.insert(0, str(ROOT))
    from devices.qvanise.adapter import QvaniseAdapter

    adapter = QvaniseAdapter()
    state = adapter.identify().get("state")
    print("%s usb=%s" % (time.strftime("%H:%M:%S"), state), flush=True)
    if state == "android":
        serial = adapter.identify().get("serial")
        print("%s android -> adb reboot bootloader (%s)"
              % (time.strftime("%H:%M:%S"), serial), flush=True)
        adapter._run(["adb", "-s", str(serial), "reboot", "bootloader"], timeout=20)
        state = None
    deadline = time.time() + timeout_s
    while time.time() <= deadline:
        state = adapter.identify().get("state")
        if state == "fastboot":
            break
        time.sleep(1.0)
    print("%s usb=%s" % (time.strftime("%H:%M:%S"), state), flush=True)
    if state != "fastboot":
        print("no fastboot window (state=%s); aborting" % state, file=sys.stderr)
        return 2
    print("%s PUSH fastboot boot %s ..." % (time.strftime("%H:%M:%S"), image), flush=True)
    started = time.time()
    boot = adapter.boot(image)
    print("%s PUSH %s rc=%s in %.1fs"
          % (time.strftime("%H:%M:%S"), "ok" if boot.get("ok") else "FAILED",
             boot.get("rc"), time.time() - started), flush=True)
    if not boot.get("ok"):
        print(str(boot.get("log") or "")[-600:], file=sys.stderr)
        return 2
    print("boot sent; worker (separate process) now handles EDL dump/reset", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one task via plugbench queue")
    parser.add_argument("--image", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--line", default="A", choices=["A", "B", "C"],
                        help="target build line (default: A)")
    parser.add_argument("--parser", default=str(ROOT / "devices/qvanise/parser.py"),
                        help="parser script path, or 'none' for raw dump only")
    parser.add_argument("--expect", action="append", default=[],
                        help="marker name or log:<whole-line glob> for usb-kernel.log (repeatable)")
    parser.add_argument("--must-absent", action="append", default=[],
                        help="forbidden marker name or log:<whole-line glob> (repeatable)")
    parser.add_argument("--panic-ok", action="store_true",
                        help="do not auto-fail if a panic record is present")
    parser.add_argument("--question", default=None)
    parser.add_argument("--goal", default=None)
    parser.add_argument("--agent", default=os.environ.get("NT01_AGENT") or os.environ.get("USER") or "unknown",
                        help="agent/model identifier shown in plugbench UI (e.g. gemini_usb-log)")
    parser.add_argument("--priority", type=int, default=(os.environ.get("VELOBENCH_PRIORITY") or os.environ.get("PLUGBENCH_PRIORITY", "10")),
                        help="queue priority (0–99, default 10 or PLUGBENCH_PRIORITY)")
    parser.add_argument("--usb-script", default=(os.environ.get("VELOBENCH_USB_SCRIPT") or os.environ.get("PLUGBENCH_USB_SCRIPT")) or None,
                        help="optional touch_scripts filename (e.g. camera_e2e.txt)")
    parser.add_argument("--force", action="store_true", help="allow duplicate run_tag")
    parser.add_argument("--timeout", type=float, default=900.0)
    parser.add_argument("--boot-only", action="store_true",
                        help="direct task half only: android->fastboot->boot, no service/queue")
    parser.add_argument("--bootloader-wait", type=float, default=120.0)
    args = parser.parse_args()
    if not 0 <= args.priority <= 99:
        parser.error("--priority must be between 0 and 99")

    if args.boot_only:
        return boot_only(args.image, args.bootloader_wait)

    try:
        call("/api/devices")
    except Exception as err:  # noqa: BLE001
        print("plugbench service not reachable at %s (%s)." % (BASE, err), file=sys.stderr)
        print("start it first:  sudo systemctl start plugbench", file=sys.stderr)
        return 2

    remote = None
    if urlsplit(BASE).hostname not in ("127.0.0.1", "localhost", "::1"):
        from remote_files import RemoteFiles
        remote = RemoteFiles(BASE, args.tag)
        if str(args.parser).lower() != "none" and args.parser != str(ROOT / "devices/qvanise/parser.py"):
            parser.error("Remote runs support the qvanise parser or --parser none")
        args.image = remote.stage(args.image)
        if str(args.parser).lower() != "none":
            args.parser = remote.root + "/devices/qvanise/parser.py"

    # avoid a second worker fighting for the device
    if remote is None:
        probe = subprocess.run(["pgrep", "-af", "devices.qvanise.worker"], capture_output=True,
                               text=True)
        workers = [ln for ln in probe.stdout.splitlines() if "bench-daemon" not in ln]
        if len(workers) > 1:
            print("multiple workers running:\n  " + "\n  ".join(workers), file=sys.stderr)
            print("stop extra ones first (e.g. the offline worker).", file=sys.stderr)
            return 2

    try:
        call("/api/devices/%s/control/unpause" % DEVICE, "POST", {})
    except Exception:  # noqa: BLE001 - may already be running
        pass

    parser_val = None if str(args.parser).lower() == "none" else args.parser
    expected = {}
    if args.expect:
        expected["markers"] = list(args.expect)
    if args.must_absent:
        expected["must_absent"] = list(args.must_absent)
    if args.panic_ok:
        expected["panic_ok"] = True

    payload = dict(line=args.line, agent=args.agent, priority=args.priority, run_tag=args.tag,
                   image=args.image, timeout_s=600, edl_wait_s=300,
                   parser=parser_val, expected=expected,
                   question=args.question or ("manual task %s" % args.tag),
                   goal=args.goal or "manual task")
    if args.usb_script:
        payload["usb_script"] = args.usb_script
    if args.force:
        payload["force"] = True
    try:
        job = call("/api/devices/%s/queue/enqueue" % DEVICE, "POST", payload)["job"]
    except Exception as err:  # noqa: BLE001
        print("enqueue failed: %s" % err, file=sys.stderr)
        return 2
    job_id = job["id"]
    print("job: %s (tag %s)" % (job_id, args.tag), flush=True)

    deadline = time.time() + args.timeout
    last_state = last_status = None
    while time.time() <= deadline:
        state = device_state().get("state")
        job = call("/api/devices/%s/queue/%s" % (DEVICE, job_id))
        job = job.get("job") or job
        status = job.get("status")
        if state != last_state:
            print("  %s usb=%s" % (time.strftime("%H:%M:%S"), state), flush=True)
            last_state = state
        if status != last_status:
            print("  %s job=%s verdict=%s" % (time.strftime("%H:%M:%S"), status,
                                              job.get("verdict")), flush=True)
            last_status = status
        if status in ("done", "failed", "device_stuck", "cancelled"):
            summary = job.get("summary") or {}
            print("\nresult: status=%s verdict=%s" % (status, job.get("verdict")))
            print("  reason   :", job.get("reason"))
            print("  run_tag  :", job.get("run_tag"))
            print("  dump     :", (summary.get("dump") or {}).get("sha256"))
            print("  markers  :", summary.get("markers_found"))
            print("  artifacts:", "artifacts/%s/%s/" % (DEVICE, job.get("run_tag")))
            if remote and status in ("done", "failed", "device_stuck"):
                remote.collect(ROOT)
            if remote:
                remote.release()
            return 0 if job.get("verdict") == "PASS" else 1
        time.sleep(3)
    print("timeout waiting for job", file=sys.stderr)
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
