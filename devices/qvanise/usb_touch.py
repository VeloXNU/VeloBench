"""Data-driven USB CDC ACM touch & phase controller for QcomXnuUsbDebug (SXNU1)."""
from __future__ import annotations

import argparse
import base64
import io
import logging
import os
import re
import shutil
import struct
import threading
import time
import zlib
from pathlib import Path

from .qul_codec import (
    CTRL_HANDOFF_IOS,
    CTRL_PHASE,
    CTRL_PING,
    CTRL_REBOOT,
    CTRL_SNAP_REQ,
    CTRL_TOUCH_CMD,
    SNAP_ENC_LZ4,
    decode_ctrl_rsp,
    encode_ctrl_req,
)

log = logging.getLogger("qvanise.usb_touch")

TOUCH_MAX_X = 30479
TOUCH_MAX_Y = 20319
TOUCH_MIN_FRAMES = 1
TOUCH_MAX_FRAMES = 120
DEFAULT_SWIPE_FRAMES = 42
DEFAULT_TAP_FRAMES = 8
TOUCH_STEP_US = 8000

_PHASE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,23}$")
_SCREENSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_DEFAULT_SCRIPTS_DIR = Path(__file__).resolve().parent / "touch_scripts"
_VALID_ROTATIONS = (0, 90, 180, 270)


def frame_crc32(payload: bytes) -> int:
    return zlib.crc32(payload) & 0xFFFFFFFF


def encode_frame(session: int, seq: int, verb: str) -> bytes:
    """Build an SXNU1 CRC32-framed USB control command terminated by LF."""
    body = f"SXNU1 {session:016X} {seq:08X} {verb}".encode("ascii")
    crc = frame_crc32(body)
    return body + f" {crc:08X}\n".encode("ascii")


def parse_reply(line: bytes | str) -> dict | None:
    """Parse and CRC-verify an SXNU1R reply line."""
    raw = line.decode("ascii", errors="ignore") if isinstance(line, (bytes, bytearray)) else str(line)
    raw = raw.strip("\r\n")
    if not raw.startswith("SXNU1R "):
        return None
    parts = raw.split(" ")
    if len(parts) < 6:
        return None
    crc_hex = parts[-1]
    if len(crc_hex) != 8:
        return None
    try:
        expected_crc = int(crc_hex, 16)
    except ValueError:
        return None
    body_bytes = " ".join(parts[:-1]).encode("ascii", errors="ignore")
    if frame_crc32(body_bytes) != expected_crc:
        return None
    try:
        session = int(parts[1], 16)
        seq = int(parts[2], 16)
    except ValueError:
        return None
    verb = parts[3]
    status = parts[4]
    fields: dict[str, str] = {}
    for tok in parts[5:-1]:
        if "=" in tok:
            k, v = tok.split("=", 1)
            fields[k] = v
    return {
        "session": session,
        "seq": seq,
        "verb": verb,
        "status": status,
        "fields": fields,
        "raw": raw,
    }


def parse_snap_frame(line: bytes | str) -> dict | None:
    """Parse and CRC-verify an SXNU1S screenshot data or END frame."""
    raw = line.decode("ascii", errors="ignore") if isinstance(line, (bytes, bytearray)) else str(line)
    raw = raw.strip("\r\n")
    if not raw.startswith("SXNU1S "):
        return None
    parts = raw.split(" ")
    if len(parts) < 5:
        return None
    crc_hex = parts[-1]
    if len(crc_hex) != 8:
        return None
    try:
        expected_crc = int(crc_hex, 16)
    except ValueError:
        return None
    body_bytes = " ".join(parts[:-1]).encode("ascii", errors="ignore")
    if frame_crc32(body_bytes) != expected_crc:
        return None
    try:
        frame_id = int(parts[1])
    except ValueError:
        return None
    if parts[2] == "END":
        if len(parts) != 6 or len(parts[4]) != 8:
            return None
        try:
            total = int(parts[3])
            data_crc = int(parts[4], 16)
        except ValueError:
            return None
        return {"kind": "end", "frame_id": frame_id, "encoded_bytes": total, "crc32": data_crc}
    if len(parts) != 5:
        return None
    try:
        offset = int(parts[2])
        payload = base64.b64decode(parts[3], validate=True)
    except Exception:
        return None
    if offset < 0:
        return None
    return {"kind": "data", "frame_id": frame_id, "offset": offset, "data": payload}


def decode_rle_rgb24(payload: bytes, expected_bytes: int) -> bytes:
    """Decode [count, R, G, B] runs (count 1..255) into packed RGB24."""
    if len(payload) % 4 != 0 or expected_bytes % 3 != 0:
        raise ValueError("invalid RLE payload or expected size")
    out = bytearray(expected_bytes)
    pos = 0
    mv = memoryview(payload)
    for i in range(0, len(payload), 4):
        count = mv[i]
        if count <= 0:
            raise ValueError("zero RLE run count")
        run_bytes = count * 3
        if pos + run_bytes > expected_bytes:
            raise ValueError("RLE output exceeds expected size")
        pixel = bytes(mv[i + 1 : i + 4])
        out[pos : pos + run_bytes] = pixel * count
        pos += run_bytes
    if pos != expected_bytes:
        raise ValueError(f"RLE decoded {pos} bytes != expected {expected_bytes}")
    return bytes(out)


def convert_bgra_to_rgb24(width: int, height: int, bgra: bytes, stride: int | None = None) -> bytes:
    """Convert BGRA8888 (B, G, R, A) rows into packed RGB24 bytes."""
    if width <= 0 or height <= 0:
        raise ValueError("dimensions must be positive")
    row_stride = width * 4 if stride is None else int(stride)
    if row_stride < width * 4 or len(bgra) < row_stride * (height - 1) + width * 4:
        raise ValueError("BGRA buffer too small")
    out = bytearray(width * height * 3)
    mv = memoryview(bgra)
    for y in range(height):
        row = mv[y * row_stride : y * row_stride + width * 4]
        dst = y * width * 3
        out[dst : dst + width * 3 : 3] = row[2::4]
        out[dst + 1 : dst + width * 3 : 3] = row[1::4]
        out[dst + 2 : dst + width * 3 : 3] = row[0::4]
    return bytes(out)


def rotate_rgb24(width: int, height: int, rgb24: bytes, rotate: int = 0) -> tuple[int, int, bytes]:
    """Rotate packed RGB24 clockwise by 0, 90, 180, or 270 degrees."""
    deg = int(rotate) % 360
    if deg not in _VALID_ROTATIONS:
        raise ValueError(f"unsupported rotation {rotate!r}; expected one of {_VALID_ROTATIONS}")
    if len(rgb24) != width * height * 3:
        raise ValueError("rgb24 length mismatch")
    if deg == 0:
        return width, height, rgb24
    try:
        from PIL import Image
        im = Image.frombytes("RGB", (width, height), rgb24)
        if deg == 90:
            im = im.transpose(Image.Transpose.ROTATE_270)
        elif deg == 180:
            im = im.transpose(Image.Transpose.ROTATE_180)
        elif deg == 270:
            im = im.transpose(Image.Transpose.ROTATE_90)
        return im.width, im.height, im.tobytes()
    except ImportError:
        pass
    out = bytearray(len(rgb24))
    if deg == 180:
        for y in range(height):
            sy = height - 1 - y
            for x in range(width):
                sx = width - 1 - x
                di = (y * width + x) * 3
                si = (sy * width + sx) * 3
                out[di : di + 3] = rgb24[si : si + 3]
        return width, height, bytes(out)
    out_w, out_h = height, width
    if deg == 90:
        for dy in range(out_h):
            for dx in range(out_w):
                sx = dy
                sy = height - 1 - dx
                di = (dy * out_w + dx) * 3
                si = (sy * width + sx) * 3
                out[di : di + 3] = rgb24[si : si + 3]
    else:  # 270 CW == 90 CCW
        for dy in range(out_h):
            for dx in range(out_w):
                sx = width - 1 - dy
                sy = dx
                di = (dy * out_w + dx) * 3
                si = (sy * width + sx) * 3
                out[di : di + 3] = rgb24[si : si + 3]
    return out_w, out_h, bytes(out)


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def encode_png_rgb24(width: int, height: int, rgb24: bytes, *, use_pillow: bool = True) -> bytes:
    """Encode packed RGB24 into a lossless PNG (Pillow when available, pure-Python zlib fallback)."""
    if width <= 0 or height <= 0 or len(rgb24) != width * height * 3:
        raise ValueError("invalid dimensions or RGB24 payload size")
    if use_pillow:
        try:
            from PIL import Image
            buf = io.BytesIO()
            Image.frombytes("RGB", (width, height), rgb24).save(buf, format="PNG")
            return buf.getvalue()
        except ImportError:
            pass
    row_bytes = width * 3
    raw_scanlines = bytearray(height * (1 + row_bytes))
    mv = memoryview(rgb24)
    for y in range(height):
        dst = y * (1 + row_bytes)
        raw_scanlines[dst] = 0  # filter type 0 (None)
        raw_scanlines[dst + 1 : dst + 1 + row_bytes] = mv[y * row_bytes : (y + 1) * row_bytes]
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_scanlines), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _sleep_interruptible(seconds: float, stop_event: threading.Event | None = None) -> bool:
    if seconds <= 0:
        return not (stop_event is not None and stop_event.is_set())
    if stop_event is not None:
        return not stop_event.wait(seconds)
    time.sleep(seconds)
    return True


class UsbControlClient:
    """Synchronous SXNU1 / QUL1 client riding on top of an active UsbLogCapture."""

    def __init__(self, capture, *, stop_event: threading.Event | None = None):
        self.capture = capture
        self.stop_event = stop_event
        self.session: int = 0
        self.seq: int = 0

    def _is_qul(self) -> bool:
        return bool(getattr(self.capture, "is_qul_mode", False))

    def _read_matching_reply(self, expected_verb: str, expected_seq: int | None, timeout: float) -> dict | None:
        deadline = time.monotonic() + max(0.05, float(timeout))
        while time.monotonic() < deadline:
            if self.stop_event is not None and self.stop_event.is_set():
                return None
            rem = max(0.05, deadline - time.monotonic())
            raw = self.capture.pop_reply(timeout=rem)
            if raw is None:
                return None
            rep = parse_reply(raw)
            if rep is None:
                continue
            if rep["verb"] != expected_verb:
                continue
            if expected_seq is not None and rep["seq"] != expected_seq:
                continue
            return rep
        return None

    def _read_qul_rsp(self, expected_opcode: int, expected_seq: int, timeout: float) -> dict | None:
        deadline = time.monotonic() + max(0.05, float(timeout))
        while time.monotonic() < deadline:
            if self.stop_event is not None and self.stop_event.is_set():
                return None
            rem = max(0.05, deadline - time.monotonic())
            raw = self.capture.pop_reply(timeout=rem)
            if raw is None:
                return None
            rsp = decode_ctrl_rsp(raw)
            if rsp is None:
                continue
            if rsp["opcode"] != expected_opcode or rsp["seq"] != expected_seq:
                continue
            return rsp
        return None

    def _qul_command(self, opcode: int, *, arg1: int = 0, extra: bytes = b"",
                     timeout: float = 2.0, busy_retries: int = 60, busy_delay_s: float = 0.03) -> dict:
        if not self.session:
            self.hello(timeout=timeout)
        for _ in range(max(1, busy_retries)):
            if self.stop_event is not None and self.stop_event.is_set():
                raise InterruptedError("stopped")
            self.seq += 1
            req_seq = self.seq
            pkt = encode_ctrl_req(opcode, req_seq, arg1=arg1, extra=extra)
            if not self.capture.write_control(pkt, timeout=timeout):
                raise RuntimeError(f"failed writing QUL1 ctrl op=0x{opcode:02x}")
            rsp = self._read_qul_rsp(opcode, req_seq, timeout=timeout)
            if rsp is None:
                raise TimeoutError(f"timed out waiting for QUL1 CTRL_RSP op=0x{opcode:02x} seq={req_seq}")
            if rsp["status"] == 0:
                return rsp
            if rsp["status"] == 2:  # QUL_STATUS_ERR_BUSY
                if not _sleep_interruptible(busy_delay_s, self.stop_event):
                    raise InterruptedError("stopped")
                continue
            raise RuntimeError(f"QUL1 command op=0x{opcode:02x} rejected status={rsp['status']}")
        raise TimeoutError(f"QUL1 command op=0x{opcode:02x} stayed busy after {busy_retries} retries")

    def hello(self, timeout: float = 2.0) -> int:
        if self._is_qul():
            self.capture.drain_replies()
            self.seq += 1
            req_seq = self.seq
            pkt = encode_ctrl_req(CTRL_PING, req_seq)
            if not self.capture.write_control(pkt, timeout=timeout):
                raise RuntimeError("failed writing QUL1 PING")
            rsp = self._read_qul_rsp(CTRL_PING, req_seq, timeout=timeout)
            if not rsp or rsp["status"] != 0:
                raise RuntimeError(f"QUL1 PING failed: {rsp}")
            self.session = rsp["value"] or 0x51554C31
            return self.session
        self.capture.drain_replies()
        pkt = encode_frame(0, 0, "HELLO")
        if not self.capture.write_control(pkt, timeout=timeout):
            raise RuntimeError("failed writing HELLO over USB control")
        rep = self._read_matching_reply("HELLO", 0, timeout=timeout)
        if not rep or rep["status"] != "OK":
            raise RuntimeError(f"HELLO failed: {rep}")
        fields = rep["fields"]
        sess_hex = fields.get("session")
        self.session = int(sess_hex, 16) if sess_hex else rep["session"]
        last_seq_hex = fields.get("last_seq")
        self.seq = int(last_seq_hex, 16) if last_seq_hex else 0
        if not self.session:
            raise RuntimeError(f"HELLO returned zero session: {rep}")
        return self.session

    def command(self, verb: str, *, timeout: float = 2.0,
                busy_retries: int = 60, busy_delay_s: float = 0.03) -> dict:
        if not self.session:
            self.hello(timeout=timeout)
        verb_name = verb.split(":", 1)[0]
        resynced = False
        for _ in range(max(1, busy_retries)):
            if self.stop_event is not None and self.stop_event.is_set():
                raise InterruptedError("stopped")
            next_seq = self.seq + 1
            pkt = encode_frame(self.session, next_seq, verb)
            if not self.capture.write_control(pkt, timeout=timeout):
                raise RuntimeError(f"failed writing {verb}")
            rep = self._read_matching_reply(verb_name, next_seq, timeout=timeout)
            if rep is None:
                if not resynced:
                    resynced = True
                    self.hello(timeout=timeout)
                    continue
                raise TimeoutError(f"timed out waiting for SXNU1R {verb_name} seq={next_seq}")
            # Kernel commits last_seq whenever it queues a reply for an accepted frame.
            self.seq = next_seq
            if rep["status"] == "OK":
                return rep
            state = rep["fields"].get("state", "")
            if state == "busy":
                if not _sleep_interruptible(busy_delay_s, self.stop_event):
                    raise InterruptedError("stopped")
                continue
            raise RuntimeError(f"command {verb} rejected: {rep['raw']}")
        raise TimeoutError(f"command {verb} stayed busy after {busy_retries} retries")

    def touch(self, x0: int, y0: int, x1: int, y1: int, frames: int = DEFAULT_SWIPE_FRAMES) -> dict:
        cx0 = max(0, min(TOUCH_MAX_X, int(x0)))
        cy0 = max(0, min(TOUCH_MAX_Y, int(y0)))
        cx1 = max(0, min(TOUCH_MAX_X, int(x1)))
        cy1 = max(0, min(TOUCH_MAX_Y, int(y1)))
        cf = max(TOUCH_MIN_FRAMES, min(TOUCH_MAX_FRAMES, int(frames)))
        if self._is_qul():
            extra = struct.pack("<5H", cx0, cy0, cx1, cy1, cf)
            rep = self._qul_command(CTRL_TOUCH_CMD, extra=extra)
        else:
            rep = self.command(f"TOUCH:{cx0:04X}{cy0:04X}{cx1:04X}{cy1:04X}{cf:04X}")
        # Wait for the stroke duration so following sleeps represent real dwell time.
        stroke_s = cf * (TOUCH_STEP_US / 1_000_000.0) + 0.015
        _sleep_interruptible(stroke_s, self.stop_event)
        return rep

    def phase(self, name: str) -> dict:
        if not _PHASE_NAME_RE.match(name):
            raise ValueError(f"invalid phase name: {name!r}")
        if self._is_qul():
            return self._qul_command(CTRL_PHASE, extra=name.encode("ascii"))
        return self.command(f"PHASE:{name}")

    def reboot(self) -> dict:
        if self._is_qul():
            return self._qul_command(CTRL_REBOOT, timeout=5.0)
        return self.command("REBOOT", timeout=5.0)

    def handoff_ios(self) -> dict:
        if self._is_qul():
            return self._qul_command(CTRL_HANDOFF_IOS, arg1=1, timeout=5.0)
        raise RuntimeError("handoff_ios requires QUL mode")

    def _screenshot_qul(
        self,
        output_path: str | Path,
        *,
        scale: int,
        rot: int,
        timeout: float,
        use_pillow: bool,
    ) -> dict:
        if hasattr(self.capture, "drain_qul_snaps"):
            self.capture.drain_qul_snaps()
        t0 = time.monotonic()
        rsp = self._qul_command(CTRL_SNAP_REQ, arg1=scale, timeout=timeout)
        frame_id = int(rsp["value"])
        deadline = t0 + max(float(timeout), 5.0)
        done = None
        while True:
            if self.stop_event is not None and self.stop_event.is_set():
                raise InterruptedError("stopped")
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"QUL1 screenshot id={frame_id} timed out")
            item = self.capture.pop_qul_snap(timeout=rem)
            if item is None:
                raise TimeoutError(f"QUL1 screenshot id={frame_id} stalled")
            if int(item["frame_id"]) == frame_id:
                done = item
                break

        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        src_path = Path(done["path"])
        out_w = int(done["width"])
        out_h = int(done["height"])
        if rot != 0 and done.get("rgb24") is not None:
            out_w, out_h, rot_rgb = rotate_rgb24(out_w, out_h, done["rgb24"], rot)
            png_blob = encode_png_rgb24(out_w, out_h, rot_rgb, use_pillow=use_pillow)
            tmp_dest = dest.with_name(f".{dest.name}.{threading.get_ident()}.tmp")
            tmp_dest.write_bytes(png_blob)
            tmp_dest.replace(dest)
            try:
                src_path.unlink()
            except OSError:
                pass
            png_bytes = len(png_blob)
        else:
            if src_path.resolve() != dest.resolve():
                shutil.move(str(src_path), str(dest))
            png_bytes = int(done["png_bytes"])

        elapsed = max(0.001, time.monotonic() - t0)
        enc_bytes = int(done["encoded_bytes"])
        return {
            "path": str(dest),
            "frame_id": frame_id,
            "width": out_w,
            "height": out_h,
            "scale": scale,
            "rotate": rot,
            "encoding": "lz4" if int(done["encoding"]) == SNAP_ENC_LZ4 else "raw",
            "raw_bytes": int(done["raw_bytes"]),
            "encoded_bytes": enc_bytes,
            "png_bytes": png_bytes,
            "crc32": f"{int(done['raw_crc32c']):08x}",
            "elapsed_s": round(elapsed, 3),
            "throughput_mbps": round((enc_bytes / (1024.0 * 1024.0)) / elapsed, 2),
        }

    def screenshot(
        self,
        output_path: str | Path,
        *,
        scale: int = 1,
        rotate: int = 0,
        timeout: float = 15.0,
        chunk_timeout: float = 5.0,
        use_pillow: bool = True,
    ) -> dict:
        """Capture a lossless PNG screenshot over SXNU1 or QUL1."""
        scale = int(scale)
        if scale not in (1, 2):
            raise ValueError(f"invalid screenshot scale: {scale!r} (expected 1 or 2)")
        rot = int(rotate) % 360
        if rot not in _VALID_ROTATIONS:
            raise ValueError(f"invalid rotation: {rotate!r}")
        if self._is_qul():
            return self._screenshot_qul(
                output_path, scale=scale, rot=rot, timeout=timeout, use_pillow=use_pillow
            )
        if hasattr(self.capture, "drain_snap_frames"):
            self.capture.drain_snap_frames()

        t0 = time.monotonic()
        rep = self.command(f"SNAP:{scale}", timeout=timeout)
        fields = rep["fields"]
        frame_id = int(fields["id"])
        width = int(fields["width"])
        height = int(fields["height"])
        encoding = fields.get("encoding", "raw")
        raw_bytes = int(fields["raw"])
        encoded_bytes = int(fields["encoded"])
        expected_crc = int(fields["crc32"], 16)
        if raw_bytes != width * height * 3:
            raise RuntimeError(f"screenshot raw size mismatch: {raw_bytes} != {width}*{height}*3")

        assembled = bytearray()
        end_seen = False
        overall_deadline = t0 + max(float(timeout), float(chunk_timeout))
        while True:
            if self.stop_event is not None and self.stop_event.is_set():
                raise InterruptedError("stopped")
            rem = overall_deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(
                    f"screenshot id={frame_id} timed out at {len(assembled)}/{encoded_bytes} bytes"
                )
            raw_line = self.capture.pop_snap_frame(timeout=min(float(chunk_timeout), rem))
            if raw_line is None:
                raise TimeoutError(
                    f"screenshot id={frame_id} stalled at {len(assembled)}/{encoded_bytes} bytes"
                )
            pkt = parse_snap_frame(raw_line)
            if pkt is None:
                raise RuntimeError(f"corrupt SXNU1S frame: {raw_line[:64]!r}")
            if pkt["frame_id"] != frame_id:
                continue
            if pkt["kind"] == "end":
                if pkt["encoded_bytes"] != encoded_bytes or pkt["crc32"] != expected_crc:
                    raise RuntimeError(
                        f"screenshot END mismatch: got ({pkt['encoded_bytes']}, {pkt['crc32']:#x}), "
                        f"expected ({encoded_bytes}, {expected_crc:#x})"
                    )
                end_seen = True
                break
            if pkt["offset"] != len(assembled):
                raise RuntimeError(
                    f"screenshot offset gap: got {pkt['offset']}, expected {len(assembled)}"
                )
            assembled.extend(pkt["data"])
            if len(assembled) > encoded_bytes:
                raise RuntimeError(
                    f"screenshot overflow: {len(assembled)} > {encoded_bytes}"
                )

        if not end_seen or len(assembled) != encoded_bytes:
            raise RuntimeError(
                f"incomplete screenshot: {len(assembled)}/{encoded_bytes} bytes"
            )
        actual_crc = frame_crc32(bytes(assembled))
        if actual_crc != expected_crc:
            raise RuntimeError(
                f"screenshot CRC32 mismatch: got {actual_crc:08x}, expected {expected_crc:08x}"
            )

        payload = bytes(assembled)
        if encoding == "raw":
            rgb24 = payload
        elif encoding == "rle":
            rgb24 = decode_rle_rgb24(payload, raw_bytes)
        elif encoding == "zlib":
            rgb24 = zlib.decompress(payload)
        else:
            raise RuntimeError(f"unsupported screenshot encoding: {encoding!r}")
        if len(rgb24) != raw_bytes:
            raise RuntimeError(f"decoded RGB24 length {len(rgb24)} != {raw_bytes}")

        out_w, out_h, rot_rgb = rotate_rgb24(width, height, rgb24, rot)
        png_blob = encode_png_rgb24(out_w, out_h, rot_rgb, use_pillow=use_pillow)

        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest.with_name(f".{dest.name}.{threading.get_ident()}.tmp")
        tmp_dest.write_bytes(png_blob)
        tmp_dest.replace(dest)

        elapsed = max(0.001, time.monotonic() - t0)
        return {
            "path": str(dest),
            "frame_id": frame_id,
            "width": out_w,
            "height": out_h,
            "scale": scale,
            "rotate": rot,
            "encoding": encoding,
            "raw_bytes": raw_bytes,
            "encoded_bytes": encoded_bytes,
            "png_bytes": len(png_blob),
            "crc32": f"{expected_crc:08x}",
            "elapsed_s": round(elapsed, 3),
            "throughput_mbps": round((encoded_bytes / (1024.0 * 1024.0)) / elapsed, 2),
        }


def parse_touch_script(text: str) -> list[dict]:
    """Parse plain-text gesture commands (# comment, phase, end_phase, swipe, tap, sleep)."""
    cmds: list[dict] = []
    for lineno, raw_line in enumerate((text or "").splitlines(), start=1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        op = parts[0].lower()
        if op == "phase":
            if len(parts) != 2 or not _PHASE_NAME_RE.match(parts[1]):
                raise ValueError(f"line {lineno}: invalid phase directive: {raw_line!r}")
            cmds.append({"op": "phase", "name": parts[1], "line": lineno})
        elif op == "end_phase":
            if len(parts) != 1:
                raise ValueError(f"line {lineno}: end_phase takes no arguments")
            cmds.append({"op": "phase", "name": "END", "line": lineno})
        elif op == "swipe":
            if len(parts) not in (5, 6):
                raise ValueError(f"line {lineno}: swipe expects x0 y0 x1 y1 [frames]")
            x0, y0, x1, y1 = (int(v) for v in parts[1:5])
            frames = int(parts[5]) if len(parts) == 6 else DEFAULT_SWIPE_FRAMES
            if not (0 <= x0 <= TOUCH_MAX_X and 0 <= x1 <= TOUCH_MAX_X and
                    0 <= y0 <= TOUCH_MAX_Y and 0 <= y1 <= TOUCH_MAX_Y and
                    TOUCH_MIN_FRAMES <= frames <= TOUCH_MAX_FRAMES):
                raise ValueError(f"line {lineno}: swipe out of bounds: {raw_line!r}")
            cmds.append({
                "op": "touch", "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                "frames": frames, "line": lineno,
            })
        elif op == "tap":
            if len(parts) not in (3, 4):
                raise ValueError(f"line {lineno}: tap expects x y [frames]")
            x, y = int(parts[1]), int(parts[2])
            frames = int(parts[3]) if len(parts) == 4 else DEFAULT_TAP_FRAMES
            if not (0 <= x <= TOUCH_MAX_X and 0 <= y <= TOUCH_MAX_Y and
                    TOUCH_MIN_FRAMES <= frames <= TOUCH_MAX_FRAMES):
                raise ValueError(f"line {lineno}: tap out of bounds: {raw_line!r}")
            cmds.append({
                "op": "touch", "x0": x, "y0": y, "x1": x, "y1": y,
                "frames": frames, "line": lineno,
            })
        elif op == "sleep":
            if len(parts) != 2:
                raise ValueError(f"line {lineno}: sleep expects <ms>")
            ms = int(parts[1])
            if ms < 0:
                raise ValueError(f"line {lineno}: negative sleep {ms}")
            cmds.append({"op": "sleep", "ms": ms, "line": lineno})
        elif op == "screenshot":
            if len(parts) not in (2, 3, 4):
                raise ValueError(f"line {lineno}: screenshot expects <name> [scale] [rotate]")
            name = parts[1]
            if not _SCREENSHOT_NAME_RE.match(name) or ".." in name or "/" in name or "\\" in name:
                raise ValueError(f"line {lineno}: invalid screenshot name {name!r}")
            scale = int(parts[2]) if len(parts) >= 3 else 1
            if scale not in (1, 2):
                raise ValueError(f"line {lineno}: screenshot scale must be 1 or 2, got {scale}")
            rotate = int(parts[3]) if len(parts) == 4 else 0
            if rotate not in _VALID_ROTATIONS:
                raise ValueError(f"line {lineno}: screenshot rotate must be 0/90/180/270, got {rotate}")
            cmds.append({
                "op": "screenshot",
                "name": name,
                "scale": scale,
                "rotate": rotate,
                "line": lineno,
            })
        elif op == "fast_exit":
            if len(parts) != 1:
                raise ValueError(f"line {lineno}: fast_exit takes no arguments")
            cmds.append({"op": "fast_exit", "line": lineno})
        elif op == "handoff_ios":
            if len(parts) != 1:
                raise ValueError(f"line {lineno}: handoff_ios takes no arguments")
            cmds.append({"op": "handoff_ios", "line": lineno})
        else:
            raise ValueError(f"line {lineno}: unknown command {parts[0]!r}")
    return cmds


def resolve_script_path(script_spec: str | Path) -> Path:
    p = Path(script_spec)
    if p.is_file():
        return p
    cand = _DEFAULT_SCRIPTS_DIR / str(script_spec)
    if cand.is_file():
        return cand
    if not str(script_spec).endswith(".txt"):
        cand2 = _DEFAULT_SCRIPTS_DIR / f"{script_spec}.txt"
        if cand2.is_file():
            return cand2
    raise FileNotFoundError(f"touch script not found: {script_spec}")


def estimate_script_seconds(commands: list[dict]) -> float:
    total = 0.0
    for cmd in commands:
        if cmd["op"] == "touch":
            total += cmd["frames"] * (TOUCH_STEP_US / 1_000_000.0) + 0.02
        elif cmd["op"] == "sleep":
            total += cmd["ms"] / 1000.0
        elif cmd["op"] == "phase":
            total += 0.02
        elif cmd["op"] == "screenshot":
            total += 1.5
    return round(total, 2)


def run_touch_script(
    capture,
    script_spec: str | Path = "human_2m.txt",
    *,
    stop_event: threading.Event | None = None,
    ready_marker: bytes | str = b"NT01_USB_TOUCH: ready",
    unlock_marker: bytes | str = b"NT01_SWIPE: unlocked",
    abort_markers: tuple[bytes | str, ...] = (
        b"NT01_SWIPE: timeout",
        b"NT01_SWIPE: skipped",
        b"NT01_USB_TOUCH: aborted",
    ),
    ready_timeout_s: float = 165.0,
    output_dir: str | Path | None = None,
    strict_screenshots: bool = False,
) -> dict:
    """Wait for desktop unlock + USB touch readiness, run the script, and flush PHASE:DONE."""
    script_path = resolve_script_path(script_spec)
    commands = parse_touch_script(script_path.read_text(encoding="utf-8"))
    wait_markers = [m for m in (ready_marker, unlock_marker) if m]
    if wait_markers:
        if hasattr(capture, "wait_for_log_all"):
            status = capture.wait_for_log_all(
                wait_markers,
                abort_markers=abort_markers,
                timeout=ready_timeout_s,
                stop_event=stop_event,
            )
            if status != "ok":
                reason = status if (status and status.startswith("aborted:")) else "ready_marker_timeout"
                return {"ok": False, "reason": reason, "script": str(script_path)}
        else:
            for marker in wait_markers:
                if not capture.wait_for_log(marker, timeout=ready_timeout_s, stop_event=stop_event):
                    return {"ok": False, "reason": "ready_marker_timeout", "script": str(script_path)}

    client = UsbControlClient(capture, stop_event=stop_event)
    # Brief retry loop around HELLO in case QUD polls right after IOLog flush.
    hello_err = None
    for _ in range(15):
        if stop_event is not None and stop_event.is_set():
            return {"ok": False, "reason": "stopped", "script": str(script_path)}
        try:
            client.hello(timeout=1.5)
            hello_err = None
            break
        except (RuntimeError, TimeoutError, OSError) as exc:
            hello_err = exc
            if not _sleep_interruptible(0.25, stop_event):
                return {"ok": False, "reason": "stopped", "script": str(script_path)}
    if hello_err is not None:
        return {"ok": False, "reason": f"hello_failed:{hello_err}", "script": str(script_path)}

    t0 = time.monotonic()
    phases_marked: list[str] = []
    touches_sent = 0
    screenshots: list[dict] = []
    screenshots_errors: list[dict] = []
    if output_dir is not None:
        shots_dir = Path(output_dir)
    elif getattr(capture, "output_path", None) is not None:
        shots_dir = Path(capture.output_path).parent / "screenshots"
    else:
        shots_dir = Path.cwd() / "screenshots"
    want_fast_exit = (os.environ.get("PLUGBENCH_USB_FAST_EXIT") == "1")
    try:
        for cmd in commands:
            if stop_event is not None and stop_event.is_set():
                return {
                    "ok": False, "reason": "stopped", "script": str(script_path),
                    "phases": phases_marked, "touches": touches_sent,
                    "screenshots": screenshots, "screenshots_errors": screenshots_errors,
                }
            op = cmd["op"]
            if op == "phase":
                client.phase(cmd["name"])
                if cmd["name"] not in ("END", "DONE"):
                    phases_marked.append(cmd["name"])
            elif op == "touch":
                client.touch(cmd["x0"], cmd["y0"], cmd["x1"], cmd["y1"], cmd["frames"])
                touches_sent += 1
            elif op == "sleep":
                if not _sleep_interruptible(cmd["ms"] / 1000.0, stop_event):
                    return {
                        "ok": False, "reason": "stopped", "script": str(script_path),
                        "phases": phases_marked, "touches": touches_sent,
                        "screenshots": screenshots, "screenshots_errors": screenshots_errors,
                    }
            elif op == "screenshot":
                fname = cmd["name"] if cmd["name"].lower().endswith(".png") else f"{cmd['name']}.png"
                dest = shots_dir / fname
                try:
                    info = client.screenshot(dest, scale=cmd["scale"], rotate=cmd["rotate"])
                    screenshots.append({"name": cmd["name"], **info})
                except (RuntimeError, TimeoutError, OSError, ValueError) as exc:
                    if strict_screenshots:
                        raise
                    log.warning("screenshot %s failed (continuing): %s", cmd["name"], exc)
                    screenshots_errors.append({"name": cmd["name"], "error": str(exc)})
            elif op == "fast_exit":
                want_fast_exit = True
            elif op == "handoff_ios":
                client.handoff_ios()
                log.info("usb touch script: CTRL_HANDOFF_IOS acknowledged")
                _sleep_interruptible(2.0, stop_event)
                break
        client.phase("DONE")
        host_exit_sent = False
        if want_fast_exit:
            _sleep_interruptible(0.5, stop_event)
            try:
                client.reboot()
                host_exit_sent = True
                log.info("usb touch script: host-initiated CTRL_REBOOT acknowledged")
            except (RuntimeError, TimeoutError, OSError) as exc:
                log.warning("usb touch script: CTRL_REBOOT not supported or failed (%s); falling back to autoreset", exc)
    except InterruptedError:
        return {
            "ok": False, "reason": "stopped", "script": str(script_path),
            "phases": phases_marked, "touches": touches_sent,
            "screenshots": screenshots, "screenshots_errors": screenshots_errors,
        }
    except (RuntimeError, TimeoutError, OSError) as exc:
        log.warning("usb touch script failed: %s", exc)
        return {
            "ok": False, "reason": str(exc), "script": str(script_path),
            "phases": phases_marked, "touches": touches_sent,
            "screenshots": screenshots, "screenshots_errors": screenshots_errors,
        }
    return {
        "ok": True,
        "script": str(script_path),
        "phases": phases_marked,
        "touches": touches_sent,
        "screenshots": screenshots,
        "screenshots_errors": screenshots_errors,
        "host_exit_sent": host_exit_sent,
        "elapsed_s": round(time.monotonic() - t0, 2),
    }


def _main() -> None:
    ap = argparse.ArgumentParser(description="Inspect or execute a plain-text NT01 USB touch script.")
    ap.add_argument("--script", default="human_2m.txt", help="Script name or path")
    ap.add_argument("--tty", help="CDC ACM tty path (if omitted, validates and prints duration)")
    ap.add_argument("--no-wait-ready", action="store_true", help="Skip waiting for NT01_USB_TOUCH: ready")
    ap.add_argument("--screenshot", help="Capture a single PNG screenshot to this path and exit")
    ap.add_argument("--scale", type=int, default=1, choices=[1, 2], help="Screenshot scale factor (1 or 2)")
    ap.add_argument("--rotate", type=int, default=0, choices=[0, 90, 180, 270], help="Clockwise rotation")
    args = ap.parse_args()

    if args.screenshot:
        if not args.tty:
            ap.error("--screenshot requires --tty")
        from .usb_capture import UsbLogCapture
        tmp_log = Path("/tmp/nt01-usb-touch-manual.log")
        cap = UsbLogCapture(args.tty, tmp_log)
        cap.start()
        try:
            client = UsbControlClient(cap)
            client.hello(timeout=2.0)
            info = client.screenshot(args.screenshot, scale=args.scale, rotate=args.rotate)
            print(info)
        finally:
            cap.stop()
        return

    path = resolve_script_path(args.script)
    cmds = parse_touch_script(path.read_text(encoding="utf-8"))
    est = estimate_script_seconds(cmds)
    phases = [c["name"] for c in cmds if c["op"] == "phase" and c["name"] not in ("END", "DONE")]
    print(f"script={path} commands={len(cmds)} phases={phases} estimated_s={est}")
    if not args.tty:
        return

    from .usb_capture import UsbLogCapture
    tmp_log = Path("/tmp/nt01-usb-touch-manual.log")
    cap = UsbLogCapture(args.tty, tmp_log)
    cap.start()
    try:
        res = run_touch_script(
            cap, path,
            ready_marker=b"" if args.no_wait_ready else b"NT01_USB_TOUCH: ready",
            unlock_marker=b"" if args.no_wait_ready else b"NT01_SWIPE: unlocked",
        )
        print(res)
    finally:
        cap.stop()


if __name__ == "__main__":
    _main()
