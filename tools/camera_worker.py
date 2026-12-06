#!/usr/bin/env python3
"""Optional camera recorder for plugbench rounds.

While a round is running, grab one snapshot every N seconds from the bench camera
(ustreamer HTTP endpoint) and file it under the round's artifact directory:

    artifacts/<device>/<run_tag>/camera/frame-<unix-ms>.jpg
    artifacts/<device>/<run_tag>/camera/index.json

It never touches the device (no adb/fastboot/edl); it only reads the queue/active
API and the camera HTTP snapshot.  Enabled/disabled via env:

    CAMERA_ENABLED  1 (default) / 0
    CAMERA_URL      default http://127.0.0.1:8767/snapshot
    CAMERA_INTERVAL default 2 (seconds)
    CAMERA_DEVICE   default qvanise

Reference: the old harness used ffmpeg 1 fps MJPEG capture + screen-state
classification (work-harness/attempt.py, screenstate.py); this reuses the same
ustreamer source but keeps a simple JPEG-per-interval archive for review.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

API_DEFAULT = "http://127.0.0.1:8770"


def _api_get(api: str, path: str, timeout=5):
    with urllib.request.urlopen(api.rstrip("/") + path, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "{}")


def running_job(api: str, device: str):
    """Return (job_id, run_tag) of the device's running job, or (None, None)."""
    try:
        data = _api_get(api, "/api/devices/%s/active" % device)
    except Exception:  # service may be restarting
        return None, None
    if isinstance(data, dict) and data.get("state") == "running":
        return data.get("job_id"), data.get("run_tag")
    return None, None


def fetch_snapshot(url: str, timeout=8) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read()


def mac_snapshot(app, timeout=16):
    import fcntl

    # Serialize both launchd and manual captures in the user's private temp directory.
    lock_path = Path(tempfile.gettempdir()) / "plugbench-camera.lock"
    with lock_path.open("a") as lock, tempfile.TemporaryDirectory() as directory:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # open -W can time out while the GUI app is still finishing a capture.
        executable = str(Path(app) / "Contents/MacOS/PlugbenchCamera")
        processes = subprocess.check_output(["/bin/ps", "-axo", "comm="], text=True)
        if executable in (line.strip() for line in processes.splitlines()):
            raise RuntimeError("previous camera capture is still running")
        frame = Path(directory) / "snapshot.jpg"
        subprocess.run(["/usr/bin/open", "-n", "-g", "-W", "-a", app, "--args", str(frame)],
                       check=True, timeout=timeout)
        blob = frame.read_bytes()
        if not blob.startswith(b"\xff\xd8") or not blob.endswith(b"\xff\xd9"):
            raise ValueError("invalid camera JPEG")
        return blob


def capture_loop(api: str, device: str, url: str, interval: float,
                 root: Path, once: bool = False, fetcher=fetch_snapshot, calibration=None) -> int:
    """Record frames while a round runs; returns 0 on normal exit."""
    current_tag = None
    cam_dir = None
    index = []
    frames = 0
    print("[camera] watching %s (device=%s interval=%.1fs url=%s)"
          % (api, device, interval, url), flush=True)
    while True:
        job_id, run_tag = running_job(api, device)
        if job_id and run_tag:
            if run_tag != current_tag:
                current_tag = run_tag
                cam_dir = root / "artifacts" / device / str(run_tag) / "camera"
                cam_dir.mkdir(parents=True, exist_ok=True)
                # A recorder restart can occur during a run.
                index_file = cam_dir / "index.json"
                index = json.loads(index_file.read_text()) if index_file.exists() else []
                print("[camera] round %s started -> %s" % (run_tag, cam_dir), flush=True)
            try:
                blob = fetcher(url)
                if calibration is not None:
                    from screen_crop import screen_crop
                    blob = screen_crop(blob, calibration)
            except Exception as err:  # noqa: BLE001
                print("[camera] snapshot failed: %s" % err, flush=True)
            else:
                stamp = int(time.time() * 1000)
                name = "frame-%d.jpg" % stamp
                (cam_dir / name).write_bytes(blob)
                index.append(dict(at=stamp, file=name, bytes=len(blob)))
                (cam_dir / "index.json").write_text(json.dumps(index, indent=1))
                frames += 1
        else:
            if current_tag is not None:
                print("[camera] round %s finished (%d frames)" % (current_tag, frames), flush=True)
                current_tag, cam_dir, index, frames = None, None, [], 0
        if once:
            return 0
        time.sleep(max(0.5, interval))


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="plugbench optional camera recorder")
    parser.add_argument("--api", default=(os.environ.get("VELOBENCH_API") or os.environ.get("PLUGBENCH_API", API_DEFAULT)))
    parser.add_argument("--device", default=os.environ.get("CAMERA_DEVICE", "qvanise"))
    parser.add_argument("--url", default=os.environ.get("CAMERA_URL",
                                                        "http://127.0.0.1:8767/snapshot"))
    parser.add_argument("--interval", type=float,
                        default=float(os.environ.get("CAMERA_INTERVAL", "2")))
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    if os.environ.get("CAMERA_ENABLED", "1") == "0":
        print("[camera] disabled by CAMERA_ENABLED=0", flush=True)
        return 0
    app = os.environ.get("CAMERA_MAC_APP")
    screen = os.environ.get("CAMERA_SCREEN_CALIBRATION")
    calibration = json.loads(Path(screen).read_text()) if screen else None
    source = app or args.url
    return capture_loop(args.api, args.device, source, args.interval,
                        Path(args.root), once=args.once, fetcher=mac_snapshot if app else fetch_snapshot,
                        calibration=calibration)


if __name__ == "__main__":
    raise SystemExit(main())
