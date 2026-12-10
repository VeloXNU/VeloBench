"""QcomUsbLink (QUL1 / QULR) codec for plugbench: RAMCON 3-log reader & live stream demux."""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from typing import Callable

QUL_ARENA_OFFSET = 0x0C0000
QUL_ARENA_SIZE = 0x0C0000
QUL_ARENA_MAGIC = 0x524C5551  # "QULR" LE
QUL_ARENA_VERSION = 1
QUL_STREAM_MAGIC = 0x534C5551  # "QULS" LE

QUL_WIRE_MAGIC = 0x314C5551  # "QUL1" LE
QUL_WIRE_MAGIC_BYTES = b"QUL1"
QUL_WIRE_HEADER_BYTES = 16
QUL_WIRE_MAX_PAYLOAD = 64 * 1024

CH_FW_LOG = 0x01
CH_KERN_LOG = 0x02
CH_IOS_LOG = 0x03
CH_CTRL_REQ = 0x10
CH_CTRL_RSP = 0x11
CH_INPUT = 0x20
CH_SNAP_META = 0x30
CH_SNAP_DATA = 0x31
CH_HANDOFF = 0x40

FLAG_COMPRESSED = 0x01
FLAG_EOF = 0x02
FLAG_URGENT = 0x04

CTRL_HELLO = 0x01
CTRL_PING = 0x02
CTRL_STATS = 0x03
CTRL_REPLAY_FW = 0x04
CTRL_SET_OSLOG_FILTER = 0x05
CTRL_SNAP_REQ = 0x06
CTRL_HANDOFF_IOS = 0x07
CTRL_REBOOT = 0x08
CTRL_TOUCH_CMD = 0x09
CTRL_PHASE = 0x0A

SNAP_ENC_RAW = 0
SNAP_ENC_LZ4 = 1

PIX_RGB24 = 1
PIX_BGRA32 = 2
PIX_RGBA32 = 3

_CRC32C_POLY = 0x82F63B78
_CRC32C_TABLE: list[int] | None = None


def _get_crc32c_table() -> list[int]:
    global _CRC32C_TABLE
    if _CRC32C_TABLE is None:
        tbl = []
        for i in range(256):
            c = i
            for _ in range(8):
                c = (c >> 1) ^ _CRC32C_POLY if (c & 1) else (c >> 1)
            tbl.append(c)
        _CRC32C_TABLE = tbl
    return _CRC32C_TABLE


def crc32c(data: bytes, init: int = 0) -> int:
    tbl = _get_crc32c_table()
    crc = (~init) & 0xFFFFFFFF
    for b in data:
        crc = tbl[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return (~crc) & 0xFFFFFFFF


def encode_frame(channel: int, payload: bytes = b"", flags: int = 0, seq: int = 0) -> bytes:
    if len(payload) > QUL_WIRE_MAX_PAYLOAD:
        raise ValueError(f"Payload too large: {len(payload)}")
    crc = crc32c(payload) if payload else 0
    hdr = struct.pack(
        "<IBBHII", QUL_WIRE_MAGIC, channel & 0xFF, flags & 0xFF, seq & 0xFFFF, len(payload), crc
    )
    return hdr + payload


def encode_ctrl_req(opcode: int, seq: int, arg1: int = 0, extra: bytes = b"") -> bytes:
    payload = struct.pack("<HHII", opcode & 0xFFFF, 0, seq & 0xFFFFFFFF, arg1 & 0xFFFFFFFF) + extra
    return encode_frame(CH_CTRL_REQ, payload, flags=0, seq=seq & 0xFFFF)


def decode_ctrl_rsp(payload: bytes) -> dict | None:
    if len(payload) < 12:
        return None
    opcode, status, seq, value = struct.unpack_from("<HHII", payload, 0)
    return dict(opcode=opcode, status=status, seq=seq, value=value, extra=payload[12:])


@dataclass
class WireFrame:
    channel: int
    flags: int
    seq: int
    payload: bytes


class QulStreamDecoder:
    """Streaming QUL1 decoder with resync and CRC32C check."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.frames_ok = 0
        self.bad_crc = 0
        self.resyncs = 0

    def feed(self, data: bytes, on_frame: Callable[[WireFrame], None] | None = None) -> list[WireFrame]:
        out: list[WireFrame] = []
        if not data:
            return out
        self._buf.extend(data)
        while len(self._buf) >= QUL_WIRE_HEADER_BYTES:
            idx = self._buf.find(QUL_WIRE_MAGIC_BYTES)
            if idx < 0:
                keep = min(3, len(self._buf))
                if len(self._buf) > keep:
                    self.resyncs += len(self._buf) - keep
                    del self._buf[: len(self._buf) - keep]
                break
            if idx > 0:
                self.resyncs += idx
                del self._buf[:idx]
            if len(self._buf) < QUL_WIRE_HEADER_BYTES:
                break

            magic, ch, flags, seq, length, expected_crc = struct.unpack_from(
                "<IBBHII", self._buf, 0
            )
            assert magic == QUL_WIRE_MAGIC
            if length > QUL_WIRE_MAX_PAYLOAD:
                self.resyncs += 4
                del self._buf[:4]
                continue

            total = QUL_WIRE_HEADER_BYTES + length
            if len(self._buf) < total:
                break

            payload = bytes(self._buf[QUL_WIRE_HEADER_BYTES:total])
            del self._buf[:total]

            actual_crc = crc32c(payload) if length else 0
            if actual_crc != expected_crc:
                self.bad_crc += 1
                continue

            self.frames_ok += 1
            frame = WireFrame(channel=ch, flags=flags, seq=seq, payload=payload)
            out.append(frame)
            if on_frame is not None:
                on_frame(frame)
        return out


def looks_like_qul1_stream(data: bytes) -> bool:
    """Return True if data starts with or contains a valid QUL1 header."""
    pos = data.find(QUL_WIRE_MAGIC_BYTES)
    if pos < 0 or pos + QUL_WIRE_HEADER_BYTES > len(data):
        return False
    magic, ch, _flags, _seq, length, expected_crc = struct.unpack_from("<IBBHII", data, pos)
    if magic != QUL_WIRE_MAGIC or length > QUL_WIRE_MAX_PAYLOAD:
        return False
    if ch not in (CH_FW_LOG, CH_KERN_LOG, CH_IOS_LOG, CH_CTRL_RSP, CH_SNAP_META, CH_SNAP_DATA, CH_HANDOFF):
        return False
    if pos + QUL_WIRE_HEADER_BYTES + length <= len(data):
        pay = data[pos + QUL_WIRE_HEADER_BYTES : pos + QUL_WIRE_HEADER_BYTES + length]
        if (crc32c(pay) if length else 0) != expected_crc:
            return False
    return True


def lz4_decompress_block(src: bytes, expected_len: int | None = None) -> bytes:
    ip = 0
    n = len(src)
    out = bytearray()
    while ip < n:
        token = src[ip]
        ip += 1
        lit_len = token >> 4
        if lit_len == 15:
            while True:
                if ip >= n:
                    raise ValueError("Truncated LZ4 literal length")
                b = src[ip]
                ip += 1
                lit_len += b
                if b != 255:
                    break
        if ip + lit_len > n:
            raise ValueError("Truncated LZ4 literals")
        out.extend(src[ip : ip + lit_len])
        ip += lit_len
        if ip >= n:
            break
        if ip + 2 > n:
            raise ValueError("Truncated LZ4 match offset")
        offset = src[ip] | (src[ip + 1] << 8)
        ip += 2
        if offset == 0 or offset > len(out):
            raise ValueError(f"Invalid LZ4 match offset={offset}")
        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                if ip >= n:
                    raise ValueError("Truncated LZ4 match length")
                b = src[ip]
                ip += 1
                match_len += b
                if b != 255:
                    break
        if offset >= match_len:
            start = len(out) - offset
            out.extend(out[start : start + match_len])
        else:
            pat = bytes(out[-offset:])
            reps, rem = divmod(match_len, offset)
            if reps:
                out.extend(pat * reps)
            if rem:
                out.extend(pat[:rem])
    res = bytes(out)
    if expected_len is not None and len(res) != expected_len:
        raise ValueError(f"LZ4 length mismatch: got {len(res)}, expected {expected_len}")
    return res


def encode_png(width: int, height: int, pixel_fmt: int, raw_pixels: bytes) -> bytes:
    rows = bytearray()
    if pixel_fmt == PIX_RGB24:
        stride = width * 3
        color_type = 2
        for y in range(height):
            rows.append(0)
            rows.extend(raw_pixels[y * stride : (y + 1) * stride])
    elif pixel_fmt in (PIX_RGBA32, PIX_BGRA32):
        stride = width * 4
        color_type = 6
        for y in range(height):
            rows.append(0)
            row = raw_pixels[y * stride : (y + 1) * stride]
            if pixel_fmt == PIX_RGBA32:
                rows.extend(row)
            else:
                for x in range(0, stride, 4):
                    rows.extend((row[x + 2], row[x + 1], row[x], row[x + 3]))
    else:
        raise ValueError(f"Unsupported pixel_fmt={pixel_fmt}")

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _read_ring_stream(arena_bytes: bytes, offset: int, expected_size: int) -> dict | None:
    hdr_sz = 72
    if offset < 48 or offset + hdr_sz + expected_size > len(arena_bytes):
        return None
    magic, cap, wp, rp, dropped, overflows, flags, _lock = struct.unpack_from(
        "<IIQQQQII", arena_bytes, offset
    )
    if magic != QUL_STREAM_MAGIC or cap != expected_size or cap == 0:
        return None
    payload = arena_bytes[offset + hdr_sz : offset + hdr_sz + cap]
    # Read full retained ring contents up to min(write_pos, capacity) so even if
    # write_pos >= read_pos was partially consumed, RAMCON preserves recent tail.
    retain = min(wp, cap)
    if retain == 0:
        text = b""
    else:
        start = (wp - retain) % cap
        if start + retain <= cap:
            text = payload[start : start + retain]
        else:
            first = cap - start
            text = payload[start:] + payload[: retain - first]
    return dict(
        capacity=cap,
        write_pos=wp,
        read_pos=rp,
        dropped_bytes=dropped,
        overflow_events=overflows,
        flags=flags,
        bytes=len(text),
        data=text,
    )


def parse_ramcon_qul_arena(ramcon: bytes) -> dict | None:
    """Inspect RAMCON + 0x0C0000 for a QulSharedArenaHeader ('QULR')."""
    if len(ramcon) < QUL_ARENA_OFFSET + 64:
        return None
    arena = ramcon[QUL_ARENA_OFFSET : QUL_ARENA_OFFSET + QUL_ARENA_SIZE]
    magic, version, boot_tag, arena_bytes, fw_exported, fw_off, fw_sz, kern_off, kern_sz, ios_off, ios_sz = struct.unpack_from(
        "<IIQIIIIIIII", arena, 0
    )
    if magic != QUL_ARENA_MAGIC or version != QUL_ARENA_VERSION or arena_bytes > len(arena):
        return None
    arena = arena[:arena_bytes]
    fw = _read_ring_stream(arena, fw_off, fw_sz)
    kern = _read_ring_stream(arena, kern_off, kern_sz)
    ios = _read_ring_stream(arena, ios_off, ios_sz)
    if fw is None or kern is None or ios is None:
        return None
    return dict(
        boot_tag=hex(boot_tag),
        arena_bytes=arena_bytes,
        fw_exported=bool(fw_exported),
        streams=dict(firmware=fw, kernel=kern, ios=ios),
    )
