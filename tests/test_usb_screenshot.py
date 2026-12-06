"""Unit tests for direct USB CDC ACM lossless screenshot protocol & plugbench routes."""
import base64
import json
import os
import pty
import struct
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.service import QueueError, Service, serve
from devices.qvanise import usb_capture as qusb
from devices.qvanise import usb_touch as qtouch
from tests.mock_adapter import MockAdapter


def _rle_encode_rgb24(rgb: bytes) -> bytes:
    """Reference [count, R, G, B] RLE encoder matching Nt01UsbSnap.h."""
    out = bytearray()
    n = len(rgb)
    i = 0
    while i + 2 < n:
        r0, g0, b0 = rgb[i], rgb[i + 1], rgb[i + 2]
        run = 1
        while i + run * 3 + 2 < n and run < 255:
            j = i + run * 3
            if rgb[j] == r0 and rgb[j + 1] == g0 and rgb[j + 2] == b0:
                run += 1
            else:
                break
        out.extend((run, r0, g0, b0))
        i += run * 3
    return bytes(out)


def _reply(session: int, seq: int, verb: str, status: str, detail: str = "") -> bytes:
    body = f"SXNU1R {session:016X} {seq:08X} {verb} {status}"
    if detail:
        body += " " + detail
    body_b = body.encode("ascii")
    crc = qtouch.frame_crc32(body_b)
    return body_b + f" {crc:08X}\n".encode("ascii")


def _snap_data_line(frame_id: int, offset: int, chunk: bytes, corrupt_crc: bool = False) -> bytes:
    b64 = base64.b64encode(chunk).decode("ascii")
    body = f"SXNU1S {frame_id} {offset} {b64}".encode("ascii")
    crc = qtouch.frame_crc32(body) ^ (0xFF if corrupt_crc else 0)
    return body + f" {crc:08X}\n".encode("ascii")


def _snap_end_line(frame_id: int, encoded_bytes: int, data_crc: int) -> bytes:
    body = f"SXNU1S {frame_id} END {encoded_bytes} {data_crc:08X}".encode("ascii")
    crc = qtouch.frame_crc32(body)
    return body + f" {crc:08X}\n".encode("ascii")


def _png_ihdr(png_bytes: bytes) -> tuple[int, int, int, int]:
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
    length, ctype = struct.unpack(">I4s", png_bytes[8:16])
    assert ctype == b"IHDR" and length == 13
    w, h, bit_depth, color_type = struct.unpack(">IIBB", png_bytes[16:26])
    return w, h, bit_depth, color_type


class UsbScreenshotTest(unittest.TestCase):
    def test_bgra_to_rgb_rotate_and_pure_zlib_png_roundtrip(self):
        pixels_rgb = [
            (255, 0, 0),   (0, 255, 0),
            (0, 0, 255),   (240, 200, 10),
            (12, 34, 56),  (200, 210, 220),
        ]
        bgra = bytearray()
        for r, g, b in pixels_rgb:
            bgra.extend((b, g, r, 0xFF))
        rgb = qtouch.convert_bgra_to_rgb24(2, 3, bytes(bgra))
        self.assertEqual(rgb, b"".join(bytes(p) for p in pixels_rgb))

        bgra_strided = b"".join(bgra[i * 8 : i * 8 + 8] + b"\x99\x88\x77\x66" for i in range(3))
        self.assertEqual(qtouch.convert_bgra_to_rgb24(2, 3, bgra_strided, stride=12), rgb)

        rw, rh, rot90 = qtouch.rotate_rgb24(2, 3, rgb, rotate=90)
        self.assertEqual((rw, rh), (3, 2))
        self.assertEqual(rot90[:9], bytes((12, 34, 56, 0, 0, 255, 255, 0, 0)))

        for rot in (0, 180, 270):
            w_r, h_r, _ = qtouch.rotate_rgb24(2, 3, rgb, rotate=rot)
            self.assertEqual(w_r * h_r, 6)

        png_zlib = qtouch.encode_png_rgb24(rw, rh, rot90, use_pillow=False)
        self.assertEqual(_png_ihdr(png_zlib), (3, 2, 8, 2))
        self.assertEqual(png_zlib[-12:], struct.pack(">I4sI", 0, b"IEND", zlib.crc32(b"IEND") & 0xFFFFFFFF))

        try:
            from PIL import Image
            import io
            with Image.open(io.BytesIO(png_zlib)) as im:
                self.assertEqual(im.size, (3, 2))
                self.assertEqual(im.mode, "RGB")
                self.assertEqual(im.tobytes(), rot90)
            png_pil = qtouch.encode_png_rgb24(rw, rh, rot90, use_pillow=True)
            with Image.open(io.BytesIO(png_pil)) as im2:
                self.assertEqual(im2.tobytes(), rot90)
        except ImportError:
            pass

    def _run_sim_screenshot(self, encoding: str, width: int, height: int, scale: int,
                            rotate: int = 0, inject_busy: bool = False,
                            corrupt_chunk_crc: bool = False,
                            corrupt_frame_crc: bool = False,
                            drop_chunk: bool = False,
                            unsupported: bool = False):
        rgb = bytearray()
        for y in range(height):
            for x in range(width):
                rgb.extend(((x * 31 + y * 17) & 0xFF, (y * 53) & 0xFF, (x * 19 + 40) & 0xFF))
        rgb_bytes = bytes(rgb)
        if encoding == "raw":
            encoded = rgb_bytes
        elif encoding == "rle":
            encoded = _rle_encode_rgb24(rgb_bytes)
        elif encoding == "zlib":
            encoded = zlib.compress(rgb_bytes, 1)
        else:
            raise ValueError(encoding)

        # Kernel computes CRC32 over the streamed payload bytes (`encoded`).
        data_crc = zlib.crc32(encoded) & 0xFFFFFFFF
        if corrupt_frame_crc:
            data_crc ^= 0x1

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            log_path = tmp_dir / "usb-kernel.log"
            out_png = tmp_dir / "shot.png"
            master_fd, slave_fd = pty.openpty()
            cap = qusb.UsbLogCapture(os.ttyname(slave_fd), log_path)
            stop_sim = threading.Event()
            session = 0xCAFEBABE12345678
            seen_verbs: list[str] = []

            def _sim():
                buf = b""
                busy_once = False
                while not stop_sim.is_set():
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        raw_line, buf = buf.split(b"\n", 1)
                        text = raw_line.decode("ascii", errors="replace").strip("\r")
                        parts = text.split(" ")
                        if len(parts) < 5 or parts[0] != "SXNU1":
                            continue
                        seq = int(parts[2], 16)
                        verb = parts[3]
                        seen_verbs.append(verb)
                        if verb == "HELLO":
                            os.write(master_fd, _reply(
                                session, seq, "HELLO", "OK",
                                f"session={session:016X} last_seq=00000000 control=1",
                            ))
                        elif verb.startswith("SNAP"):
                            if unsupported:
                                os.write(master_fd, _reply(session, seq, "SNAP", "ERR", "reason=unknown_verb"))
                                continue
                            if inject_busy and not busy_once:
                                busy_once = True
                                os.write(master_fd, _reply(session, seq, "SNAP", "ERR", "state=busy"))
                                continue
                            os.write(master_fd, _reply(
                                session, seq, "SNAP", "OK",
                                f"id=1 width={width} height={height} scale={scale} fmt=RGB24 "
                                f"encoding={encoding} raw={len(rgb_bytes)} encoded={len(encoded)} crc32={data_crc:08X}",
                            ))
                            os.write(master_fd, b"NT01_USB_SNAP: simulated start\n")
                            off = 0
                            chunk_sz = max(7, len(encoded) // 3)
                            idx = 0
                            while off < len(encoded):
                                part = encoded[off : off + chunk_sz]
                                if not (drop_chunk and idx == 1):
                                    os.write(master_fd, _snap_data_line(
                                        1, off, part, corrupt_crc=(corrupt_chunk_crc and idx == 1)
                                    ))
                                off += len(part)
                                idx += 1
                                os.write(master_fd, b"NT01_USB_SNAP: chunk interleaved log\n")
                            os.write(master_fd, _snap_end_line(1, len(encoded), data_crc))

            sim_t = threading.Thread(target=_sim, daemon=True)
            sim_t.start()
            cap.start()
            try:
                client = qtouch.UsbControlClient(cap)
                client.hello(timeout=2.0)
                info = client.screenshot(out_png, scale=scale, rotate=rotate, timeout=3.0, chunk_timeout=0.5)
                log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
                return info, out_png.read_bytes(), rgb_bytes, log_text, seen_verbs
            finally:
                stop_sim.set()
                cap.stop()
                for fd in (master_fd, slave_fd):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                sim_t.join(timeout=1.0)

    def test_screenshot_raw_rle_zlib_and_isolation(self):
        for enc, scale, rotate, busy in [
            ("raw", 1, 0, False),
            ("rle", 2, 90, True),
            ("zlib", 1, 180, False),
        ]:
            info, png_bytes, expected_rgb, log_text, verbs = self._run_sim_screenshot(
                enc, 16, 8, scale=scale, rotate=rotate, inject_busy=busy
            )
            self.assertEqual(info["encoding"], enc)
            self.assertEqual(info["scale"], scale)
            self.assertNotIn("SXNU1S", log_text)
            self.assertIn("NT01_USB_SNAP: simulated start", log_text)
            rw, rh, expected_rot = qtouch.rotate_rgb24(16, 8, expected_rgb, rotate=rotate)
            self.assertEqual((info["width"], info["height"]), (rw, rh))
            self.assertEqual(_png_ihdr(png_bytes), (rw, rh, 8, 2))
            if busy:
                self.assertEqual(sum(1 for v in verbs if v.startswith("SNAP:")), 2)
            try:
                from PIL import Image
                import io
                with Image.open(io.BytesIO(png_bytes)) as im:
                    self.assertEqual(im.tobytes(), expected_rot)
            except ImportError:
                pass

    def test_screenshot_error_detection(self):
        with self.assertRaisesRegex(RuntimeError, "corrupt SXNU1S"):
            self._run_sim_screenshot("raw", 8, 6, 1, corrupt_chunk_crc=True)
        with self.assertRaisesRegex(RuntimeError, "CRC"):
            self._run_sim_screenshot("zlib", 8, 6, 1, corrupt_frame_crc=True)
        with self.assertRaisesRegex(RuntimeError, "offset gap"):
            self._run_sim_screenshot("raw", 8, 6, 1, drop_chunk=True)
        with self.assertRaisesRegex(RuntimeError, "SNAP:1"):
            self._run_sim_screenshot("raw", 8, 6, 1, unsupported=True)

    def test_touch_script_screenshot_directive_and_graceful_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            script = tmp_dir / "shots.txt"
            script.write_text(
                "phase SHOT\nsleep 5\nscreenshot home_half 2 0\nend_phase\n",
                encoding="utf-8",
            )
            parsed = qtouch.parse_touch_script(script.read_text(encoding="utf-8"))
            self.assertEqual([cmd["op"] for cmd in parsed], ["phase", "sleep", "screenshot", "phase"])
            self.assertEqual(parsed[2]["name"], "home_half")
            self.assertEqual(parsed[2]["scale"], 2)
            self.assertEqual(parsed[2]["rotate"], 0)
            self.assertEqual(parsed[3]["name"], "END")

            for strict in (False, True):
                out_dir = tmp_dir / f"out_{strict}"
                log_path = tmp_dir / f"usb_{strict}.log"
                master_fd, slave_fd = pty.openpty()
                cap = qusb.UsbLogCapture(os.ttyname(slave_fd), log_path)
                stop_sim = threading.Event()
                session = 0x1122334455667788

                def _sim_unsup():
                    os.write(
                        master_fd,
                        b"QCOM XNU USB CDC ACM v1\nNT01_SWIPE: unlocked\nNT01_USB_TOUCH: ready\n",
                    )
                    buf = b""
                    while not stop_sim.is_set():
                        try:
                            c = os.read(master_fd, 4096)
                        except OSError:
                            break
                        if not c:
                            break
                        buf += c
                        while b"\n" in buf:
                            ln, buf = buf.split(b"\n", 1)
                            parts = ln.decode("ascii", errors="replace").strip("\r").split(" ")
                            if len(parts) < 5 or parts[0] != "SXNU1":
                                continue
                            seq = int(parts[2], 16)
                            verb = parts[3]
                            if verb == "HELLO":
                                os.write(master_fd, _reply(
                                    session, seq, "HELLO", "OK",
                                    f"session={session:016X} last_seq=00000000 control=1",
                                ))
                            elif verb.startswith("PHASE:"):
                                os.write(master_fd, _reply(session, seq, "PHASE", "OK", "state=queued"))
                            elif verb.startswith("SNAP"):
                                os.write(master_fd, _reply(session, seq, "SNAP", "ERR", "reason=unknown_verb"))

                t = threading.Thread(target=_sim_unsup, daemon=True)
                t.start()
                cap.start()
                try:
                    res = qtouch.run_touch_script(
                        cap, script, ready_timeout_s=2.0, output_dir=out_dir,
                        strict_screenshots=strict,
                    )
                    if strict:
                        self.assertFalse(res["ok"])
                    else:
                        self.assertTrue(res["ok"], msg=f"unexpected failure: {res}")
                        self.assertEqual(res["screenshots"], [])
                        self.assertEqual(len(res["screenshots_errors"]), 1)
                        self.assertEqual(res["screenshots_errors"][0]["name"], "home_half")
                finally:
                    stop_sim.set()
                    cap.stop()
                    for fd in (master_fd, slave_fd):
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                    t.join(timeout=1.0)

    def test_service_screenshot_listing_and_fetch(self):
        import urllib.request
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shot_dir = root / "artifacts" / "mockA" / "0xdeadbeef" / "screenshots"
            shot_dir.mkdir(parents=True)
            png_blob = qtouch.encode_png_rgb24(2, 2, b"\xff\x00\x00\x00\xff\x00\x00\x00\xff\xff\xff\xff", use_pillow=False)
            (shot_dir / "home_half.png").write_bytes(png_blob)

            svc = Service(root, {"mockA": MockAdapter("mockA", "SERIAL-A", "1:1")})
            listing = svc.screenshot_frames("mockA", "0xdeadbeef")
            self.assertEqual(listing["count"], 1)
            self.assertEqual(listing["screenshots"][0]["file"], "home_half.png")
            self.assertEqual(listing["screenshots"][0]["url"], "/screenshots/mockA/0xdeadbeef/home_half.png")
            self.assertEqual(svc.screenshot_image("mockA", "0xdeadbeef", "home_half.png"), png_blob)
            with self.assertRaises(QueueError):
                svc.screenshot_image("mockA", "0xdeadbeef", "../secret.png")

            srv = serve(svc, "127.0.0.1", 0)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                with urllib.request.urlopen(f"{base}/api/devices/mockA/runs/0xdeadbeef/screenshots", timeout=2.0) as r:
                    self.assertEqual(r.status, 200)
                    data = json.loads(r.read())
                    self.assertEqual(data["count"], 1)
                with urllib.request.urlopen(f"{base}/screenshots/mockA/0xdeadbeef/home_half.png", timeout=2.0) as r:
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.headers.get("Content-Type"), "image/png")
                    self.assertEqual(r.read(), png_blob)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
