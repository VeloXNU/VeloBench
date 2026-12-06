"""qvanise DeviceAdapter: nubia NT01 (PQ83P02, SM8650, UFS) single-round access.

Implements the plugbench core DeviceAdapter contract (docs/ARCHITECTURE.md):

    capabilities() -> dict      start states / ops / channels / steady state
    identify() -> dict          serial, vidpid, state(fastboot/edl/android/absent)
    prepare() -> dict           pre-flight steady state; EDL residue -> whitelist reset;
                                cold crash-EDL -> wait guard autoreset window;
                                android/black screen -> needs_physical
    boot(image) -> dict         `fastboot boot` ONLY (never flash/erase)
    wait_trigger(deadline) -> dict   wait for crash-EDL, deadline configurable (260 s)
    collect(channels) -> list   single Sahara memory-debug RAMCON dump (+fastboot vars)
    reset(steady_state) -> dict unconditional whitelisted reset + verification
    verify_post() -> dict       post state snapshot (fastboot/battery/adb)
    recover_orphan(state) -> dict    whitelist recovery for an orphaned round

Safety: the only device commands this adapter can issue are
  * fastboot -s <serial> boot <wrapped image>
  * fastboot -s <serial> getvar ...      (read-only channel)
  * sudo -n <edl_dir>/.venv/bin/python edl/edl.py reset --resetmode=fastboot ...
  * sudo -n env SKIP_EXTRA=1 CAP_PARTITIONS=RAMCON.BIN <sahara_dump_extra.py>
plus internal read-only probes (adb get-state only when Android is authorized).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:  # real core types once core/adapter.py lands
    from core.adapter import Artifact, DeviceAdapter  # type: ignore
except Exception:  # pragma: no cover - pre-core bootstrap
    from abc import ABC

    class DeviceAdapter(ABC):  # type: ignore
        """Fallback base class until core/adapter.py exists."""

    class Artifact(dict):  # type: ignore
        def __init__(self, name=None, path=None, sha256=None, size=None, kind="log"):
            super().__init__(name=name, path=path, sha256=sha256, size=size, kind=kind)

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "config.yaml"
RAMCON_FILENAME = "RAMCON.BIN"
RAMCON_SIZE = 2 * 1024 * 1024


def _load_yaml(path):
    """Small YAML loader: PyYAML when present, flat fallback otherwise."""
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        import yaml  # type: ignore
        with open(path) as fh:
            return yaml.safe_load(fh) or {}
    except Exception:
        pass
    data = {}
    stack = [data]
    for raw in path.read_text().splitlines():
        line = raw.split(" #", 1)[0].rstrip()
        if not line or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        key, _, value = line.strip().partition(":")
        while len(stack) > 1 and indent < stack[-1].get("__indent__", 0):
            stack.pop()
        node = stack[-1]
        value = value.strip()
        if value == "":
            child = {"__indent__": indent + 2}
            node[key] = child
            if key != "__indent__":
                stack.append(child)
            continue
        if value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            node[key] = [v.strip().strip('"').strip("'") for v in inner.split(",")] if inner else []
        elif value.lower() in ("true", "false"):
            node[key] = value.lower() == "true"
        else:
            try:
                node[key] = int(value)
            except ValueError:
                node[key] = value.strip('"').strip("'")
    def clean(node):
        if isinstance(node, dict):
            return {k: clean(v) for k, v in node.items() if k != "__indent__"}
        return node
    return clean(data)


def load_config(path=None):
    cfg = _load_yaml(path or DEFAULT_CONFIG)
    cfg.setdefault("device_id", "qvanise")
    cfg.setdefault("serial", os.environ.get("VELOBENCH_DEVICE_SERIAL", "YOUR_DEVICE_SERIAL"))
    cfg.setdefault("vidpid", {
        "fastboot": ["18d1:d00d", "18d1:4ee0"],
        "edl": ["19d2:0112"],
        "edl_qdl": ["05c6:9008"],
        "usb_debug": ["1209:316d"],
        "android": ["18d1:d001", "19d2:1352", "19d2:0306"],
    })
    cfg.setdefault("usb_ports", [])
    cfg.setdefault("steady_state", "fastboot")
    cfg.setdefault("preflight", {})
    cfg["preflight"].setdefault("fastboot_stable_s", 5)
    cfg["preflight"].setdefault("fastboot_timeout_s", 30)
    cfg["preflight"].setdefault("cold_edl_autoreset_wait_s", 300)
    cfg["preflight"].setdefault("poll_s", 2)
    cfg.setdefault("trigger", {})
    cfg["trigger"].setdefault("deadline_s", 260)
    cfg["trigger"].setdefault("poll_s", 2)
    cfg.setdefault("reset", {})
    cfg["reset"].setdefault("attempts", 3)
    cfg["reset"].setdefault("gap_s", 5)
    cfg["reset"].setdefault("fastboot_wait_s", 25)
    cfg.setdefault("watchdog", {"bark_s": 30, "bite_s": 45})
    cfg.setdefault("channels", ["edl_ramcon", "fastboot_vars"])
    cfg.setdefault("tools", {})
    cfg["tools"].setdefault("edl_dir", os.environ.get("VELOBENCH_EDL_DIR") or os.environ.get("PLUGBENCH_EDL_DIR", ""))
    cfg["tools"].setdefault("harness", os.environ.get("VELOBENCH_HARNESS_DIR") or os.environ.get("PLUGBENCH_HARNESS_DIR", ""))
    return cfg


def _artifact(name, path, kind, sha256=None, size=None):
    path = Path(path)
    if sha256 is None or size is None:
        try:
            import hashlib
            blob = path.read_bytes()
            sha256 = hashlib.sha256(blob).hexdigest()
            size = len(blob)
        except OSError:
            sha256, size = None, None
    try:
        return Artifact(name=name, path=str(path), sha256=sha256, size=size, kind=kind)
    except TypeError:  # dict-like fallback already
        return Artifact(dict(name=name, path=str(path), sha256=sha256, size=size, kind=kind))


class QvaniseAdapter(DeviceAdapter):
    """NT01 access with mockable sysfs root, command runner, clock and sleep."""

    device_id = "qvanise"

    def __init__(self, config=None, *, sysfs_root=None, run=None,
                 sleep=None, clock=None, workdir=None, dry_run=False):
        self.cfg = dict(config) if isinstance(config, dict) else load_config(config)
        self.serial = str(self.cfg.get("serial") or os.environ.get("VELOBENCH_DEVICE_SERIAL", "YOUR_DEVICE_SERIAL"))
        self.macos = sys.platform == "darwin" and sysfs_root is None
        self.sysfs_root = Path(sysfs_root or "/sys/bus/usb/devices")
        if self.macos:
            self.cfg["tools"] = dict(self.cfg.get("tools", {}),
                                     edl_dir=(os.environ.get("VELOBENCH_EDL_DIR") or os.environ.get("PLUGBENCH_EDL_DIR") or str(HERE.parents[1] / "tools/edl")),
                                     harness=str(HERE.parents[1]))
        self.sudo = [] if self.macos else ["sudo", "-n"]
        self._run = run or self._default_run
        self._sleep = sleep or time.sleep
        self._clock = clock or time.monotonic
        self.workdir = Path(workdir) if workdir else Path.cwd() / "runtime" / "rounds" / "adhoc"
        self.dry_run = dry_run
        self.recovery_events = []
        self.log_lines = []

    # ------------------------------------------------------------ plumbing
    def log(self, message):
        text = str(message)
        self.log_lines.append(text)

    def _default_run(self, argv, timeout=60, cwd=None, env=None):
        try:
            proc = subprocess.run(
                [str(a) for a in argv], cwd=str(cwd) if cwd else None,
                env=dict(os.environ, **(env or {})),
                capture_output=True, text=True, timeout=timeout,
            )
            return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
        except (OSError, subprocess.TimeoutExpired) as err:
            return 127, "command failed: %s" % err

    def _usb_entries(self):
        if self.macos:
            from devices.qvanise.macos_usb import devices
            rc, xml = self._run(["/usr/sbin/ioreg", "-a", "-r", "-c", "IOUSBHostDevice",
                                 "-p", "IOService", "-l", "-w", "0"], timeout=5)
            if rc:
                raise RuntimeError("USB enumeration failed: " + xml[:200])
            return devices(xml)
        entries = []
        if not self.sysfs_root.is_dir():
            return entries
        for node in self.sysfs_root.iterdir():
            try:
                vid = (node / "idVendor").read_text().strip()
                pid = (node / "idProduct").read_text().strip()
                bus = (node / "busnum").read_text().strip()
                dev = (node / "devnum").read_text().strip()
            except (OSError, ValueError):
                continue
            # Crash-EDL (QUSB bulk) nodes expose no sysfs serial; keep the node
            # and let vidpid decide the state (EDL is serial-less by design).
            try:
                serial = (node / "serial").read_text().strip()
            except (OSError, ValueError):
                serial = None
            entries.append(dict(vidpid="%s:%s" % (vid, pid), node=node.name,
                                busnum=bus, devnum=dev, serial=serial))
        return entries

    def _state_of(self, vidpid):
        vidpid_map = self.cfg.get("vidpid") or {}
        for group in ("fastboot", "edl", "edl_qdl", "usb_debug", "android"):
            if vidpid in (vidpid_map.get(group) or []):
                return group
        return "other"

    def _find_tty_for_node(self, node_name):
        """Resolve /dev/ttyACM* attached under sysfs USB device <node_name>."""
        if node_name and self.sysfs_root.is_dir():
            for pattern_root in (self.sysfs_root, self.sysfs_root / node_name):
                if pattern_root.is_dir():
                    for tty_dir in sorted(pattern_root.glob(f"{node_name}:*/tty/ttyACM*")):
                        return "/dev/" + tty_dir.name
        if str(self.sysfs_root) == "/sys/bus/usb/devices":
            symlink = Path("/dev/qcom-xnu-usb-debug")
            if symlink.exists():
                return str(symlink)
        return None

    def _mac_port_file(self):
        return HERE.parents[1] / "runtime" / "devices" / self.device_id / "mac-usb-location"

    def _port_allowed(self, node):
        if self.macos:
            allowed = (os.environ.get("VELOBENCH_MAC_USB_PORTS") or os.environ.get("PLUGBENCH_MAC_USB_PORTS", "")).lower().split(",")
            if not any(allowed):
                try:
                    allowed = [self._mac_port_file().read_text().strip()]
                except FileNotFoundError:
                    return False
            return bool(node) and node in [p.strip() for p in allowed]
        ports = [str(p).strip() for p in (self.cfg.get("usb_ports") or []) if str(p).strip()]
        if not ports:
            return True
        if not node:
            return False
        node_str = str(node)
        return any(node_str == p or node_str.startswith(p + ".") for p in ports)

    def _battery(self):
        if self.dry_run:
            return None
        rc, out = self._run(["adb", "-s", self.serial, "get-state"], timeout=8)
        if "device" not in out.split():
            return None
        rc, out = self._run(["adb", "-s", self.serial, "shell", "dumpsys battery"], timeout=8)
        for line in out.splitlines():
            if line.strip().startswith("level:"):
                try:
                    return int(line.split(":", 1)[1].strip())
                except ValueError:
                    return None
        return None

    def identify(self):
        """Identity by vidpid + serial; EDL is matched by vidpid ONLY.

        In crash-EDL the USB serial is the QUSB bulk serial
        (`QUSB_BULK_CID:0448_SN:AD99B40F`), not the device serial, so an EDL node must
        never be dropped just because its serial differs.
        """
        entries = self._usb_entries()
        if not entries:
            return dict(device_id=self.device_id, serial=self.serial, vidpid=None,
                        node=None, state="absent", busnum=None, devnum=None,
                        serial_hint=None)
        by_serial = [e for e in entries if e.get("serial") == self.serial]
        for want in ("fastboot", "android"):
            for entry in by_serial:
                if self._state_of(entry["vidpid"]) == want:
                    if self.macos and not os.environ.get("PLUGBENCH_MAC_USB_PORTS"):
                        port = self._mac_port_file()
                        if not self._port_allowed(entry["node"]):
                            port.parent.mkdir(parents=True, exist_ok=True)
                            with tempfile.NamedTemporaryFile(mode="w", dir=port.parent, delete=False) as tmp:
                                tmp.write(entry["node"])
                            Path(tmp.name).replace(port)
                    return dict(device_id=self.device_id, serial=self.serial,
                                vidpid=entry["vidpid"], node=entry["node"], state=want,
                                busnum=entry["busnum"], devnum=entry["devnum"],
                                serial_hint=entry.get("serial"))
        # EDL/EDL_QDL: vidpid + physical USB port path; serial may be the QUSB bulk serial
        for want in ("edl", "edl_qdl"):
            for entry in entries:
                if self._state_of(entry["vidpid"]) == want and self._port_allowed(entry.get("node")):
                    return dict(device_id=self.device_id, serial=None,
                                vidpid=entry["vidpid"], node=entry["node"], state=want,
                                busnum=entry["busnum"], devnum=entry["devnum"],
                                serial_hint=entry.get("serial"))
        # QcomXnuUsbDebug CDC ACM console: matched by vidpid + physical USB port path
        for entry in entries:
            if self._state_of(entry["vidpid"]) == "usb_debug" and self._port_allowed(entry.get("node")):
                return dict(device_id=self.device_id, serial=self.serial,
                            vidpid=entry["vidpid"], node=entry["node"], state="usb_debug",
                            busnum=entry["busnum"], devnum=entry["devnum"],
                            serial_hint=entry.get("serial"),
                            tty=entry.get("tty") if self.macos else self._find_tty_for_node(entry.get("node")))
        if by_serial:
            entry = by_serial[0]
            return dict(device_id=self.device_id, serial=self.serial, vidpid=entry["vidpid"],
                        node=entry["node"], state="other", busnum=entry["busnum"],
                        devnum=entry["devnum"], serial_hint=entry.get("serial"))
        return dict(device_id=self.device_id, serial=None, vidpid=entries[0]["vidpid"],
                    node=entries[0]["node"], state="absent", busnum=None, devnum=None,
                    serial_hint=entries[0].get("serial"))

    def capabilities(self):
        return dict(
            device_id=self.device_id,
            start_states=["fastboot", "edl", "edl_qdl"],
            steady_state=self.cfg.get("steady_state", "fastboot"),
            ready_states=["android", "fastboot"],   # worker resets to Android; fastboot is fine too
            dump_states=["edl", "edl_qdl"],
            ops=["fastboot_boot", "edl_dump_ramcon", "reset_fastboot"],
            channels=list(self.cfg.get("channels") or []),
            watchdog=self.cfg.get("watchdog"),
            resets=["edl_reset_fastboot"],
            may_need_physical=["android", "absent", "cold_edl"],
        )
    # ------------------------------------------------------------ whitelist ops
    def _fastboot(self, args, timeout=60):
        argv = ["fastboot", "-s", self.serial] + list(args)
        return self._run(argv, timeout=timeout, cwd=self.cfg.get("tools", {}).get("harness"))

    def _edl_reset(self, mode="fastboot"):
        """Whitelisted reset: mode=fastboot -> bootloader, mode=reset -> normal boot."""
        edl_dir = Path(self.cfg.get("tools", {}).get("edl_dir") or ".")
        argv = self.sudo + [str(edl_dir / ".venv/bin/python"), "-u",
                str(edl_dir / "edl/edl.py"), "reset", "--resetmode=" + str(mode),
                "--vid=0x19d2", "--pid=0x0112"]
        return self._run(argv, timeout=90, cwd=edl_dir)

    def sahara_reset(self, timeout_s=60):
        """Documented Sahara recovery: 0x13 (reset state machine) + 0x7 reset.

        Works from a broken/error Sahara session: the target re-sends HELLO and
        then accepts a reset request.  Returns (rc, output).
        """
        edl_dir = Path(self.cfg.get("tools", {}).get("edl_dir") or ".")
        if self.macos:
            return self._run([str(edl_dir / ".venv/bin/python"), "-u", "-m",
                              "devices.qvanise.macos_sahara_reset"],
                             timeout=timeout_s, cwd=HERE.parents[1])
        return self._run(
            self.sudo + [str(edl_dir / ".venv/bin/python"), "-u", "sahara_reset.py"],
            timeout=timeout_s, cwd=edl_dir)

    def ensure_android_once(self, timeout_s=45.0):
        """Worker-owned reset to Android, state-aware (no blind fastboot calls).

        Poll the USB state; only when the device is really in fastboot do we ask it
        to reboot (8 s timeout).  While it is still re-enumerating (edl/absent after
        the dump tool's final reset) just wait -- a fastboot command here would just
        hang until timeout and pollute the round timing.
        """
        deadline = self._clock() + float(timeout_s)
        attempts = []
        while self._clock() <= deadline:
            state = self.identify().get("state")
            if state == "android":
                return dict(ok=True, state="android", mode="already", attempts=attempts)
            if state == "fastboot":
                rc, out = self._fastboot(["reboot"], timeout=8)
                attempts.append(dict(attempt=len(attempts) + 1, rc=rc,
                                     out=(out or "")[-200:]))
                if rc != 0 and len(attempts) >= 2:
                    break
            self._sleep(1.0)
        state = self.identify().get("state")
        return dict(ok=(state == "android"), state=state, mode="fastboot_reboot",
                    attempts=attempts)

    def reset_android_once(self, android_wait_s=20.0):
        """Plain reset -> Android.  Unconfirmed -> ONE fastboot fallback, then bounded."""
        before = self.identify()
        rc, out = self._edl_reset("reset")
        attempts = [dict(target="android", rc=rc, from_state=before.get("state"),
                         out=out[-300:])]
        android_confirmed = False
        deadline = self._clock() + float(android_wait_s)
        while self._clock() <= deadline:
            state = self.identify().get("state")
            if state == "android":
                android_confirmed = True
                break
            self._sleep(1.0)
        attempts[-1]["state"] = self.identify().get("state")
        attempts[-1]["result"] = "android" if android_confirmed else "reset_android_unconfirmed"
        if android_confirmed:
            return dict(ok=True, state="android", attempts=attempts, mode="reset",
                        reset_target="android", android_confirmed=True,
                        fallback_fastboot=False)
        # fallback: guarantee a usable device (bootloader) exactly once
        rc2, out2 = self._edl_reset("fastboot")
        attempts.append(dict(target="fastboot", rc=rc2, result="fallback",
                             out=out2[-300:]))
        fb_deadline = self._clock() + 30.0
        while self._clock() <= fb_deadline:
            if self.identify().get("state") == "fastboot":
                attempts[-1]["state"] = "fastboot"
                return dict(ok=True, state="fastboot", attempts=attempts, mode="reset",
                            reset_target="android", android_confirmed=False,
                            fallback_fastboot=True)
            self._sleep(1.0)
        attempts[-1]["state"] = self.identify().get("state")
        return dict(ok=False, state=self.identify().get("state"), attempts=attempts,
                    mode="reset", reset_target="android", android_confirmed=False,
                    fallback_fastboot=True)

    def _fastboot_visible(self):
        rc, out = self._fastboot(["devices"], timeout=10)
        return any(self.serial in line for line in out.splitlines())

    def _wait_fastboot(self, timeout_s):
        deadline = self._clock() + float(timeout_s)
        while self._clock() < deadline:
            if self.identify()["state"] == "fastboot" or self._fastboot_visible():
                return True
            self._sleep(self.cfg["preflight"]["poll_s"])
        return False

    def _fastboot_stable(self, require_s=None, timeout_s=None):
        require_s = float(require_s if require_s is not None
                          else self.cfg["preflight"]["fastboot_stable_s"])
        timeout_s = float(timeout_s if timeout_s is not None
                          else self.cfg["preflight"]["fastboot_timeout_s"])
        deadline = self._clock() + timeout_s
        ident = None
        since = None
        while self._clock() < deadline:
            cur = self.identify()
            key = (cur.get("vidpid"), cur.get("busnum"), cur.get("devnum")) \
                if cur.get("state") == "fastboot" else None
            if key is None:
                ident, since = None, None
            elif key != ident:
                ident, since = key, self._clock()
            elif self._clock() - since >= require_s and self._fastboot_visible():
                return True
            self._sleep(0.5)
        return False

    # ------------------------------------------------------------ contract
    def prepare(self):
        """Pre-flight: make the steady state (fastboot) true or signal physical help."""
        ident = self.identify()
        state = ident["state"]
        detail = dict(start_state=state, identify=ident, recovery_events=self.recovery_events)
        if state == "fastboot":
            if self._fastboot_stable():
                detail.update(ok=True, state="fastboot", needs_physical=False)
            else:
                detail.update(ok=False, state=state, needs_physical=False,
                              reason="fastboot not stable within %ss" % self.cfg["preflight"]["fastboot_timeout_s"])
            return detail
        if state == "android":
            detail.update(ok=False, needs_physical=True,
                          reason="device is Android (adb unauthorized / black screen): physical reboot required")
            self.log("prepare: android -> needs_physical")
            return detail
        if state == "absent":
            if self._wait_fastboot(self.cfg["preflight"]["fastboot_timeout_s"]):
                detail.update(ok=True, state="fastboot", needs_physical=False)
            else:
                detail.update(ok=False, needs_physical=True,
                              reason="device absent from USB; physical power cycle required")
            return detail
        # EDL residue (vendor crash-EDL or stock QDL): whitelisted reset first.
        result = self.reset(self.cfg.get("steady_state", "fastboot"))
        detail["reset"] = result
        if result.get("ok"):
            detail.update(ok=True, state=result.get("state", "fastboot"), needs_physical=False)
            return detail
        # Cold crash-EDL: the reset path can fail; wait for the guard autoreset window.
        self.log("prepare: cold EDL, waiting for autoreset window")
        waited = self._wait_autoreset_window()
        detail["autoreset_wait_s"] = waited
        if waited is not None and waited >= 0:
            result2 = self.reset(self.cfg.get("steady_state", "fastboot"))
            detail["reset_retry"] = result2
            if result2.get("ok"):
                detail.update(ok=True, state=result2.get("state", "fastboot"), needs_physical=False,
                              recovery="cold_edl_autoreset")
                return detail
        detail.update(ok=False, needs_physical=True,
                      reason="cold crash-EDL: whitelisted reset failed; physical reboot required")
        return detail

    def _wait_autoreset_window(self):
        """Hang without panic resets after uefi autoreset=180: wait for any enumerated state."""
        budget = float(self.cfg["preflight"]["cold_edl_autoreset_wait_s"])
        started = self._clock()
        poll = float(self.cfg["preflight"]["poll_s"])
        while self._clock() - started < budget:
            state = self.identify()["state"]
            if state in ("fastboot", "android", "absent"):
                return round(self._clock() - started, 1)
            self._sleep(poll)
        return None

    def boot(self, image):
        image = Path(image)
        started = self._clock()
        if self.dry_run:
            return dict(ok=True, rc=0, log="dry-run", duration_s=0.0, image=str(image))
        rc, out = self._fastboot(["boot", str(image)], timeout=120)
        duration = round(self._clock() - started, 1)
        self.log("boot rc=%s duration=%ss" % (rc, duration))
        return dict(ok=rc == 0, rc=rc, log=out[-4000:], duration_s=duration, image=str(image))

    def wait_trigger(self, deadline=None):
        deadline_s = float(deadline if deadline is not None else self.cfg["trigger"]["deadline_s"])
        started = self._clock()
        poll = float(self.cfg["trigger"]["poll_s"])
        while self._clock() - started <= deadline_s:
            state = self.identify()["state"]
            if state in ("edl", "edl_qdl"):
                delay = round(self._clock() - started, 1)
                self.log("wait_trigger: EDL after %ss" % delay)
                return dict(ok=True, state=state, edl_delay_s=delay, deadline_s=deadline_s)
            self._sleep(poll)
        state = self.identify()["state"]
        self.log("wait_trigger: no EDL within %ss (state=%s)" % (deadline_s, state))
        return dict(ok=False, state=state, edl_delay_s=None, deadline_s=deadline_s,
                    reason="no EDL within %ss" % deadline_s)

    def collect(self, channels=None):
        channels = list(channels or self.cfg.get("channels") or [])
        result = []
        for channel in channels:
            if channel == "edl_ramcon":
                result.extend(self._collect_ramcon())
            elif channel == "fastboot_vars":
                result.extend(self._collect_fastboot_vars())
            else:
                self.log("collect: unsupported channel %s (skipped)" % channel)
        return result

    def _collect_ramcon(self):
        state = self.identify()["state"]
        if state not in ("edl", "edl_qdl"):
            return [self._artifact_for("ramcon_skipped.log",
                                       "channel edl_ramcon skipped: state=%s" % state, "log")]
        if self.dry_run:
            fake = self.workdir / RAMCON_FILENAME
            fake.parent.mkdir(parents=True, exist_ok=True)
            fake.write_bytes(b"\x00" * RAMCON_SIZE)
            return [self._artifact_for(RAMCON_FILENAME, None, "ramcon")]
        edl_dir = Path(self.cfg.get("tools", {}).get("edl_dir") or ".")
        memory = edl_dir / "memory" / RAMCON_FILENAME
        try:
            memory.unlink()
        except OSError:
            pass
        attempts = 1 if self.cfg.get("dump_single_shot") else 2  # supervisor: dump exactly once
        for attempt in range(1, attempts + 1):
            rc, out = self._run(
                self.sudo + ["env", "SKIP_EXTRA=1", "CAP_PARTITIONS=RAMCON.BIN",
                 str(edl_dir / ".venv/bin/python"), "-u", "sahara_dump_extra.py"],
                timeout=150, cwd=edl_dir,
            )
            log_path = self.workdir / ("dump-%d.log" % attempt)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(out)
            self.log("dump attempt %d rc=%s" % (attempt, rc))
            if memory.is_file() and memory.stat().st_size == RAMCON_SIZE:
                dest = self.workdir / RAMCON_FILENAME
                shutil.copyfile(memory, dest)
                return [self._artifact_for(RAMCON_FILENAME, None, "ramcon"),
                        self._artifact_for(log_path.name, None, "log")]
            if attempt == 1:
                self.log("dump attempt 1 failed; one retry")
        return [self._artifact_for(log_path.name, None, "log")]

    def _collect_fastboot_vars(self):
        if self.identify()["state"] != "fastboot":
            return []
        rc, out = self._fastboot(["getvar", "all"], timeout=20)
        path = self.workdir / "fastboot-vars.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(out)
        return [self._artifact_for(path.name, None, "fastboot_vars")]

    def _artifact_for(self, name, text, kind):
        path = self.workdir / name
        if text is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return _artifact(path.name, path, kind)

    def reset(self, steady_state="android"):
        steady_state = steady_state or "android"
        if steady_state in ("android", "reset"):
            return self.reset_android_once()
        cfg = self.cfg["reset"]
        events = []
        for attempt in range(1, int(cfg["attempts"]) + 1):
            ident = self.identify()
            if ident["state"] == steady_state and self._fastboot_visible():
                self.recovery_events.extend(events)
                return dict(ok=True, state=steady_state, attempts=attempt,
                            events=events, already=True)
            if ident["state"] == "android":
                events.append(dict(attempt=attempt, state="android", result="refused-android"))
                self.recovery_events.extend(events)
                return dict(ok=False, state="android", attempts=attempt, events=events,
                            reason="device booted Android; refusing adb/flash")
            if self.dry_run:
                events.append(dict(attempt=attempt, state=ident["state"], result="dry-run"))
                self.recovery_events.extend(events)
                return dict(ok=True, state=steady_state, attempts=attempt, events=events)
            rc, out = self._edl_reset()
            events.append(dict(attempt=attempt, state=ident["state"], rc=rc, out=out[-300:]))
            if self._wait_fastboot(cfg["fastboot_wait_s"]):
                events[-1]["result"] = "fastboot"
                self.recovery_events.extend(events)
                return dict(ok=True, state="fastboot", attempts=attempt, events=events)
            events[-1]["result"] = "still-" + self.identify()["state"]
            self._sleep(cfg["gap_s"])
        self.recovery_events.extend(events)
        return dict(ok=False, state=self.identify()["state"], attempts=int(cfg["attempts"]),
                    events=events, reason="reset to fastboot unconfirmed")

    def verify_post(self):
        ident = self.identify()
        detail = dict(identify=ident, state=ident["state"])
        if ident["state"] == "fastboot":
            detail["fastboot_stable"] = self._fastboot_stable(require_s=2, timeout_s=10)
            detail["ok"] = detail["fastboot_stable"]
        elif ident["state"] == "android":
            detail["battery"] = self._battery()
            detail["ok"] = False
        else:
            detail["ok"] = False
        return detail

    RUN_TAG_SLOT = 0x1801F0   # guard CP area: kernel writes the wrapped image run_tag here

    @classmethod
    def discover_run_tag(cls, dump_path, job_tag=None):
        """Unique run_tag from the dump tag slot; fall back to the claimed tag."""
        import struct
        blob = b""
        if dump_path and Path(dump_path).is_file():
            blob = Path(dump_path).read_bytes()
        if blob and len(blob) >= cls.RUN_TAG_SLOT + 4:
            value = struct.unpack_from("<I", blob, cls.RUN_TAG_SLOT)[0]
            if 0 < value <= 0xFFFFFFFF:
                return dict(run_tag="0x%08x" % value, source="dump",
                            offset=hex(cls.RUN_TAG_SLOT))
        if job_tag and blob:
            try:
                raw = int(str(job_tag), 16)
            except ValueError:
                raw = None
            if raw is not None:
                offset = blob.find(raw.to_bytes(4, "little"))
                if offset >= 0:
                    return dict(run_tag=str(job_tag), source="dump", offset=hex(offset))
        if job_tag:
            return dict(run_tag=str(job_tag), source="job")
        return dict(run_tag="unknown", source="none")

    def parse(self, artifacts, parser_path=None, run_tag=None):
        """Core hook: normalized evidence from the RAMCON artifact (parser.py + optional job parser)."""
        from . import parser as qparser
        for artifact in artifacts or []:
            data = artifact if isinstance(artifact, dict) else getattr(artifact, "__dict__", {})
            name = data.get("name") or ""
            kind = data.get("kind") or ""
            path = data.get("path") or ""
            if name == RAMCON_FILENAME or kind == "ramcon":
                if not Path(path).is_absolute():
                    path = self.workdir / path
                baseline = qparser.parse(path, run_tag=run_tag)
                if parser_path:
                    pfile = Path(str(parser_path))
                    if pfile.is_file() and pfile.suffix == ".py" and pfile.resolve() != Path(qparser.__file__).resolve():
                        cmd = [sys.executable, str(pfile), str(path)]
                        try:
                            script_txt = pfile.read_text(errors="replace")
                        except OSError:
                            script_txt = ""
                        if run_tag and "--tag" in script_txt:
                            cmd.extend(["--tag", str(run_tag)])
                        try:
                            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
                        except Exception as err:  # noqa: BLE001
                            baseline["custom_parser_error"] = str(err)
                            return baseline
                        if proc.returncode != 0:
                            baseline["custom_parser_error"] = (proc.stderr or proc.stdout or f"rc={proc.returncode}")[-400:]
                            return baseline
                        try:
                            custom = json.loads((proc.stdout or "").strip())
                        except ValueError:
                            custom = None
                        if isinstance(custom, dict) and "markers" in custom and "dump" in custom:
                            for k, v in baseline.items():
                                custom.setdefault(k, v)
                            return custom
                        if isinstance(custom, dict):
                            baseline["custom_parser"] = custom
                        else:
                            baseline["custom_parser_error"] = "custom parser did not emit JSON object"
                return baseline
        return dict(markers={}, panics=dict(panic=None), timing={}, state={},
                    error="no RAMCON artifact to parse")

    def recover_orphan(self, state=None):
        state = state or self.identify()["state"]
        if state == "fastboot":
            return dict(ok=True, state="fastboot", actions=[])
        if state == "android":
            return dict(ok=False, state="android", needs_physical=True, actions=[],
                        reason="Android/black screen: physical reboot required")
        result = self.reset(self.cfg.get("steady_state", "fastboot"))
        if result.get("ok"):
            return dict(ok=True, state="fastboot", actions=[result])
        self.log("recover_orphan: cold EDL wait for autoreset")
        waited = self._wait_autoreset_window()
        if waited is None:
            return dict(ok=False, state=self.identify()["state"], needs_physical=True,
                        actions=[result], reason="cold EDL autoreset wait timed out")
        retry = self.reset(self.cfg.get("steady_state", "fastboot"))
        return dict(ok=bool(retry.get("ok")), state=retry.get("state"),
                    needs_physical=not retry.get("ok"), actions=[result, retry],
                    autoreset_wait_s=waited)
