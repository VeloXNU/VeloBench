"""Background Linux USB CDC ACM logger for QcomXnuUsbDebug (1209:316d)."""
from __future__ import annotations

import collections
import hashlib
import os
import select
import termios
import threading
import time
import tty
from pathlib import Path

BANNER_BYTES = b"QCOM XNU USB CDC ACM v1"


def inspect_usb_log_bytes(data: bytes) -> dict:
    """Summarize captured raw USB CDC ACM bytes for metadata and verification."""
    lines = data.splitlines()
    return {
        "bytes": len(data),
        "lines": len(lines),
        "banner_seen": BANNER_BYTES in data,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _configure_raw_tty(fd: int) -> None:
    """Switch TTY to raw mode without flushing buffered early kernel logs."""
    try:
        tty.setraw(fd, termios.TCSANOW)
        attrs = termios.tcgetattr(fd)
        attrs[2] |= termios.CLOCAL | termios.CREAD
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
    except termios.error:
        pass


class UsbLogCapture:
    """Non-blocking reader thread draining a local CDC ACM tty to disk."""

    def __init__(self, tty_path: str | Path, output_path: str | Path, *,
                 vidpid: str = "1209:316d", clock=None):
        self.tty_path = str(tty_path)
        self.output_path = Path(output_path)
        self.vidpid = str(vidpid)
        self._clock = clock or time.time
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._started_at: float | None = None
        self._ended_at: float | None = None
        self._bytes = 0
        self._error: str | None = None
        self._active = False
        self._fd: int | None = None
        self._write_lock = threading.Lock()
        self._ctl_cond = threading.Condition(self._lock)
        self._ctl_replies: collections.deque[bytes] = collections.deque(maxlen=256)
        self._snap_frames: collections.deque[bytes] = collections.deque()
        self._snap_frame_count = 0
        self._rx_line_buf = bytearray()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._started_at = round(self._clock(), 3)
            self._ended_at = None
            self._error = None
            self._active = True
        self._thread = threading.Thread(
            target=self._run, name="qvanise-usb-log-capture", daemon=True
        )
        self._thread.start()

    def is_active(self) -> bool:
        t = self._thread
        return bool(self._active and t is not None and t.is_alive())

    def stop(self, timeout: float = 2.0) -> dict:
        self._stop.set()
        with self._lock:
            self._ctl_cond.notify_all()
        t = self._thread
        if t is not None:
            t.join(timeout=timeout)
        with self._lock:
            if self._ended_at is None:
                self._ended_at = round(self._clock(), 3)
            self._active = False
            self._ctl_cond.notify_all()
        return self.stats()

    def write_control(self, data: bytes, timeout: float = 2.0) -> bool:
        """Write raw control bytes onto the open CDC ACM fd without closing/reopening it."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        with self._lock:
            while self._fd is None and not self._stop.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0 or not self._active:
                    return False
                self._ctl_cond.wait(timeout=min(0.1, rem))
            fd = self._fd
        if fd is None:
            return False
        payload = bytes(data)
        with self._write_lock:
            view = memoryview(payload)
            offset = 0
            while offset < len(view):
                rem = deadline - time.monotonic()
                if rem <= 0 or self._stop.is_set():
                    return False
                try:
                    _, wlist, _ = select.select([], [fd], [], min(0.1, rem))
                except (OSError, ValueError):
                    return False
                if not wlist:
                    continue
                try:
                    written = os.write(fd, view[offset:])
                except BlockingIOError:
                    continue
                except OSError:
                    return False
                if written <= 0:
                    return False
                offset += written
        return True

    def drain_replies(self) -> None:
        with self._lock:
            self._ctl_replies.clear()

    def pop_reply(self, timeout: float = 2.0) -> bytes | None:
        deadline = time.monotonic() + max(0.05, float(timeout))
        with self._lock:
            while not self._ctl_replies:
                if self._stop.is_set() or (not self._active and self._fd is None):
                    return None
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None
                self._ctl_cond.wait(timeout=min(0.1, rem))
            return self._ctl_replies.popleft()

    def drain_snap_frames(self) -> list[bytes]:
        with self._lock:
            out = list(self._snap_frames)
            self._snap_frames.clear()
            return out

    def pop_snap_frame(self, timeout: float = 2.0) -> bytes | None:
        deadline = time.monotonic() + max(0.05, float(timeout))
        with self._lock:
            while not self._snap_frames:
                if self._stop.is_set() or (not self._active and self._fd is None):
                    return None
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None
                self._ctl_cond.wait(timeout=min(0.1, rem))
            return self._snap_frames.popleft()

    def wait_for_log(self, needle: bytes | str, timeout: float = 150.0,
                     stop_event: threading.Event | None = None) -> bool:
        return self.wait_for_log_all((needle,), timeout=timeout, stop_event=stop_event) == "ok"

    def wait_for_log_all(
        self,
        needles: tuple[bytes | str, ...] | list[bytes | str],
        *,
        abort_markers: tuple[bytes | str, ...] | list[bytes | str] = (),
        timeout: float = 150.0,
        stop_event: threading.Event | None = None,
    ) -> str | None:
        """Wait until all needles appear in the captured log or an abort marker matches.

        Returns ``"ok"`` when every needle is present, ``"aborted:<marker>"`` if an abort
        marker is seen first, or ``None`` on timeout/stop/EOF.
        """
        targets = [
            n.encode("utf-8") if isinstance(n, str) else bytes(n)
            for n in needles if n
        ]
        aborts = [
            a.encode("utf-8") if isinstance(a, str) else bytes(a)
            for a in abort_markers if a
        ]

        def _check(data: bytes) -> str | None:
            for ab in aborts:
                if ab in data:
                    return f"aborted:{ab.decode('utf-8', errors='replace')}"
            if all(t in data for t in targets):
                return "ok"
            return None

        deadline = time.monotonic() + max(0.1, float(timeout))
        while True:
            try:
                if self.output_path.is_file():
                    hit = _check(self.output_path.read_bytes())
                    if hit is not None:
                        return hit
            except OSError:
                pass
            if self._stop.is_set() or (stop_event is not None and stop_event.is_set()):
                return None
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            with self._lock:
                if not self._active and self._ended_at is not None:
                    break
                self._ctl_cond.wait(timeout=min(0.25, rem))
        try:
            if self.output_path.is_file():
                return _check(self.output_path.read_bytes())
        except OSError:
            pass
        return None

    def stats(self) -> dict:
        data = b""
        if self.output_path.is_file():
            try:
                data = self.output_path.read_bytes()
            except OSError:
                data = b""
        summary = inspect_usb_log_bytes(data) if data else {
            "bytes": 0, "lines": 0, "banner_seen": False, "sha256": None,
        }
        with self._lock:
            return {
                "tty": self.tty_path,
                "vidpid": self.vidpid,
                "output_path": str(self.output_path),
                "started_at": self._started_at,
                "ended_at": self._ended_at,
                "bytes": summary["bytes"],
                "lines": summary["lines"],
                "banner_seen": summary["banner_seen"],
                "sha256": summary["sha256"],
                "snap_frames": self._snap_frame_count,
                "error": self._error,
                "active": self._active,
            }

    def _run(self) -> None:
        fd: int | None = None
        out_fh = None
        try:
            fd = os.open(self.tty_path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            _configure_raw_tty(fd)
            with self._lock:
                self._fd = fd
                self._ctl_cond.notify_all()
            out_fh = self.output_path.open("ab")
            while not self._stop.is_set():
                rlist, _, _ = select.select([fd], [], [], 0.1)
                if not rlist:
                    continue
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    continue
                except OSError as exc:
                    with self._lock:
                        self._error = str(exc)
                    break
                if not chunk:
                    # Wait briefly on stop event in case device is closing
                    if self._stop.wait(0.05):
                        break
                    # EOF on PTY slave / disconnected ttyACM
                    break
                self._rx_line_buf.extend(chunk)
                replies_found: list[bytes] = []
                snaps_found: list[bytes] = []
                log_chunks: list[bytes] = []
                while True:
                    nl = self._rx_line_buf.find(b"\n")
                    if nl < 0:
                        break
                    raw_with_cr = bytes(self._rx_line_buf[:nl])
                    del self._rx_line_buf[: nl + 1]
                    raw_line = raw_with_cr.rstrip(b"\r")
                    snap_pos = raw_line.find(b"SXNU1S ")
                    if snap_pos >= 0:
                        if snap_pos > 0:
                            log_chunks.append(raw_line[:snap_pos] + b"\n")
                        snaps_found.append(raw_line[snap_pos:])
                        continue
                    log_chunks.append(raw_with_cr + b"\n")
                    ctl_pos = raw_line.find(b"SXNU1R ")
                    if ctl_pos >= 0:
                        replies_found.append(raw_line[ctl_pos:])
                if log_chunks:
                    out_fh.write(b"".join(log_chunks))
                    out_fh.flush()
                with self._lock:
                    self._bytes += len(chunk)
                    for rep in replies_found:
                        self._ctl_replies.append(rep)
                    for sf in snaps_found:
                        self._snap_frames.append(sf)
                        self._snap_frame_count += 1
                    self._ctl_cond.notify_all()
        except OSError as exc:
            with self._lock:
                self._error = str(exc)
        finally:
            if out_fh is not None:
                try:
                    if self._rx_line_buf:
                        tail = bytes(self._rx_line_buf)
                        self._rx_line_buf.clear()
                        if b"SXNU1S " not in tail:
                            out_fh.write(tail)
                    out_fh.flush()
                    out_fh.close()
                except OSError:
                    pass
            with self._lock:
                self._fd = None
                self._ctl_cond.notify_all()
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            with self._lock:
                self._ended_at = round(self._clock(), 3)
                self._active = False
                self._ctl_cond.notify_all()
