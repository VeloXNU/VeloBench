#!/usr/bin/env python3
"""Hardware telemetry collector for plugbench (A/B lines both benefit).

Polls the device while it is in a "ready" Android state and records battery /
thermal / charger / WiFi snapshots into runtime/telemetry/<device>.jsonl plus a
latest.json.  Never touches fastboot/EDL; it only runs `adb shell` reads.

Env:
    HW_TELEMETRY_ENABLED  1 (default) / 0
    HW_TELEMETRY_INTERVAL default 60 (seconds)
    PLUGBENCH_API         default http://127.0.0.1:8770
    HW_TELEMETRY_DEVICE   default qvanise
    HW_TELEMETRY_BATTERY_MIN  warn threshold (default 25)
    HW_TELEMETRY_TEMP_MAX     warn threshold in C (default 42)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

API = (os.environ.get("VELOBENCH_API") or os.environ.get("PLUGBENCH_API", "http://127.0.0.1:8770"))
DEVICE = os.environ.get("HW_TELEMETRY_DEVICE", "qvanise")
INTERVAL = float(os.environ.get("HW_TELEMETRY_INTERVAL", "60"))
BATTERY_MIN = float(os.environ.get("HW_TELEMETRY_BATTERY_MIN", "25"))
TEMP_MAX = float(os.environ.get("HW_TELEMETRY_TEMP_MAX", "42"))
OUT = ROOT / "runtime" / "telemetry"


def default_serial(device_id: str) -> str:
    """Resolve target ADB serial from ADB_SERIAL or the device adapter config."""
    env_serial = os.environ.get("ADB_SERIAL", "").strip()
    if env_serial:
        return env_serial
    try:
        from devices.qvanise.adapter import load_config
        if device_id == "qvanise":
            return str((load_config() or {}).get("serial") or "").strip()
        cfg_path = ROOT / "devices" / device_id / "config.yaml"
        return str((load_config(cfg_path) or {}).get("serial") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def adb(args, timeout=10, serial: str | None = None) -> str:
    ser = serial if serial is not None else default_serial(DEVICE)
    cmd = (["adb", "-s", ser] if ser else ["adb"]) + list(args)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            return ""
        return (proc.stdout or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def sh(cmd: str, timeout=10) -> str:
    return adb(["shell", cmd], timeout=timeout)


def device_state(device_id: str) -> str:
    try:
        with urllib.request.urlopen(API.rstrip("/") + "/api/devices/%s" % device_id, timeout=5) as resp:
            return json.loads(resp.read().decode() or "{}").get("state") or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def parse_battery(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip().lower().replace(" ", "_")
        val = val.strip().split()[0] if val.strip() else ""
        if key in ("level", "voltage", "temperature", "status", "present", "plugged", "current_now",
                   "charge_counter", "health"):
            try:
                out[key] = int(val) if val.lstrip("-").isdigit() else val
            except Exception:  # noqa: BLE001
                out[key] = val
    if "temperature" in out and isinstance(out["temperature"], int):
        out["temperature_c"] = out["temperature"] / 10.0
    return out


def parse_thermal(text: str) -> dict:
    temps = []
    for line in text.splitlines():
        low = line.lower()
        if "temperature" in low and "=" in line:
            for part in line.split():
                if "=" in part:
                    k, _, v = part.partition("=")
                    try:
                        temps.append(float(v))
                    except ValueError:
                        continue
    if not temps:
        return {}
    return dict(max_c=max(temps), avg_c=round(sum(temps) / len(temps), 1), sensors=len(temps))


def snapshot() -> dict:
    st = device_state(DEVICE)
    if st != "android":
        return dict(at=time.time(), at_iso=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    device=DEVICE, state=st,
                    model="", build="", android="",
                    battery={}, thermal={}, wifi="", charging="", warnings=[])
    snap = dict(at=time.time(), at_iso=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                device=DEVICE, state=st,
                model=sh("getprop ro.product.model"), build=sh("getprop ro.build.display.id"),
                android=sh("getprop ro.build.version.release"))
    battery = parse_battery(sh("dumpsys battery"))
    snap["battery"] = battery
    snap["thermal"] = parse_thermal(sh("dumpsys thermalservice"))
    snap["wifi"] = sh("cmd wifi status 2>/dev/null | head -4") or sh("dumpsys wifi | grep -m3 -i 'Wi-Fi is' ")
    snap["charging"] = sh("cat /sys/class/power_supply/*/status 2>/dev/null | head -3")
    warn = []
    lvl = battery.get("level")
    if isinstance(lvl, int) and lvl <= BATTERY_MIN:
        warn.append("battery_low:%d" % lvl)
    temp = battery.get("temperature_c")
    if isinstance(temp, (int, float)) and temp >= TEMP_MAX:
        warn.append("temp_high:%.1fC" % temp)
    snap["warnings"] = warn
    return snap


def append(snap: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / ("%s.jsonl" % DEVICE)
    with path.open("a") as fh:
        fh.write(json.dumps(snap) + "\n")
    (OUT / ("%s.latest.json" % DEVICE)).write_text(json.dumps(snap, indent=1))
    if snap.get("warnings"):
        print("[hw] WARN %s %s" % (snap["at_iso"], ",".join(snap["warnings"])), flush=True)


def main() -> int:
    if os.environ.get("HW_TELEMETRY_ENABLED", "1") == "0":
        print("[hw] disabled", flush=True)
        return 0
    print("[hw] telemetry every %.0fs (device=%s api=%s)" % (INTERVAL, DEVICE, API), flush=True)
    while True:
        try:
            snap = snapshot()
            append(snap)
            b = snap.get("battery") or {}
            t = snap.get("thermal") or {}
            print("[hw] %s state=%s level=%s temp=%s" % (
                snap["at_iso"], snap["state"], b.get("level"),
                b.get("temperature_c", t.get("max_c"))), flush=True)
        except Exception as err:  # noqa: BLE001
            print("[hw] error: %s" % err, flush=True)
        time.sleep(max(10, INTERVAL))


if __name__ == "__main__":
    raise SystemExit(main())
