"""FPS and swap-rate extraction from NT01 kernel logs (NT01_PHASE_FPS, NT01_FPS, NT01_GPU_LIVE)."""
from __future__ import annotations

import re
from pathlib import Path

_STAMP_RE = re.compile(r"\[\s*(\d+(?:\.\d+)?)\s*\]:")
_PHASE_FPS_RE = re.compile(r"NT01_PHASE_FPS\s+([^\r\n]+)")
_PHASE_LOW1_RE = re.compile(r"NT01_PHASE_LOW1\s+([^\r\n]+)")
_NT01_FPS_RE = re.compile(r"NT01_FPS\s+([A-Za-z0-9_.-]+)\s+([^\r\n]+)")
_BENCH_DONE_RE = re.compile(r"NT01_BENCH_2M_DONE\s+([^\r\n]+)")
_GPU_LIVE_RE = re.compile(r"NT01_GPU_LIVE\s+([^\r\n]+)")
_P50_RE = re.compile(r"^(\d+)\((\d+(?:\.\d+)?)Hz\)$")
_HIST_RE = re.compile(r"^\[(\d+),(\d+),(\d+),(\d+)\]$")
_DROP_PAIR_RE = re.compile(r"^(\d+)/(\d+)$")

# SMMU FSR fault bits checked by Nt01Hwsched.inc (line 1489).
FSR_FAULT_MASK = 0xC00001FE


def _parse_kv_tokens(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for tok in text.strip().split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k] = v
    return out


def _to_int(val, default=None):
    if val is None:
        return default
    try:
        return int(str(val), 0)
    except (TypeError, ValueError):
        return default


def _to_float(val, default=None):
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _fsr_is_fault(fsr_str: str | None) -> bool:
    val = _to_int(fsr_str, 0)
    return bool(val & FSR_FAULT_MASK)


def _merge_stamp(existing: dict, t_s: float | None) -> None:
    if existing.get("t_s") is None and t_s is not None:
        existing["t_s"] = round(t_s, 3)


def parse_fps_text(text: str) -> dict:
    """Parse NT01_PHASE_FPS, NT01_FPS, NT01_BENCH_2M_DONE, and NT01_GPU_LIVE from log text."""
    phase_fps_map: dict[tuple, dict] = {}
    phase_fps_order: list[tuple] = []
    phase_low1_seen: set[tuple] = set()
    phase_low1_by_phase: dict[str, list[dict]] = {}
    nt01_fps_map: dict[tuple, dict] = {}
    nt01_fps_order: list[tuple] = []
    live_by_beat: dict[int, dict] = {}
    bench_done: dict | None = None

    for raw_line in (text or "").splitlines():
        stamp_m = _STAMP_RE.search(raw_line)
        t_s = float(stamp_m.group(1)) if stamp_m else None

        for m in _PHASE_FPS_RE.finditer(raw_line):
            kv = _parse_kv_tokens(m.group(1))
            phase = kv.get("phase")
            if not phase:
                continue
            dur_ms = _to_int(kv.get("dur_ms"), 0)
            sw_sub = _to_int(kv.get("sw_sub"))
            sw_ret = _to_int(kv.get("sw_ret"))
            frames = _to_int(kv.get("frames"), sw_ret)
            fps = _to_float(kv.get("fps"))
            if fps is None and dur_ms and frames is not None:
                fps = round(frames * 1000.0 / dur_ms, 1)
            afps = _to_float(kv.get("afps"))
            vsync = _to_int(kv.get("vsync"))
            fsr = kv.get("fsr")
            key = (phase, dur_ms, sw_sub, sw_ret, frames)
            if key in phase_fps_map:
                _merge_stamp(phase_fps_map[key], t_s)
            else:
                rec = {
                    "source": "NT01_PHASE_FPS",
                    "phase": phase,
                    "t_s": round(t_s, 3) if t_s is not None else None,
                    "dur_ms": dur_ms,
                    "frames": frames,
                    "sw_sub": sw_sub,
                    "sw_ret": sw_ret,
                    "fps": fps,
                    "afps": afps,
                    "vsync": vsync,
                    "fsr": fsr,
                    "fsr_fault": _fsr_is_fault(fsr) if fsr else False,
                }
                phase_fps_map[key] = rec
                phase_fps_order.append(key)

        for m in _PHASE_LOW1_RE.finditer(raw_line):
            kv = _parse_kv_tokens(m.group(1))
            phase = kv.get("phase")
            if not phase:
                continue
            n_frames = _to_int(kv.get("n"))
            min_us = _to_int(kv.get("min_us"))
            max_us = _to_int(kv.get("max_us"))
            avg_us = _to_int(kv.get("avg_us"))
            drop_act = drop_tot = None
            drop_val = kv.get("drop")
            if drop_val:
                dm = _DROP_PAIR_RE.match(drop_val)
                if dm:
                    drop_act = int(dm.group(1))
                    drop_tot = int(dm.group(2))
                else:
                    single_drop = _to_int(drop_val)
                    if single_drop is not None:
                        drop_act = drop_tot = single_drop
            low1_key = (phase, n_frames, min_us, max_us, avg_us, drop_act, drop_tot)
            if low1_key in phase_low1_seen:
                continue
            phase_low1_seen.add(low1_key)
            phase_low1_by_phase.setdefault(phase, []).append({
                "n_frames": n_frames,
                "min_us": min_us,
                "max_us": max_us,
                "avg_us": avg_us,
                "drop_act": drop_act,
                "drop_tot": drop_tot,
                "lp50_us": _to_int(kv.get("lp50")),
                "lp95_us": _to_int(kv.get("lp95")),
                "lp99_us": _to_int(kv.get("lp99")),
                "low1_us": _to_int(kv.get("low1_us")),
                "low1_fps": _to_float(kv.get("low1_fps")),
            })

        for m in _NT01_FPS_RE.finditer(raw_line):
            phase = m.group(1)
            kv = _parse_kv_tokens(m.group(2))
            dur_ms = _to_int(kv.get("ms"), 0)
            frames = _to_int(kv.get("x"), 0)
            fps = _to_float(kv.get("fps"))
            afps = _to_float(kv.get("afps"))
            p50_us = p50_hz = None
            if kv.get("p50"):
                pm = _P50_RE.match(kv["p50"])
                if pm:
                    p50_us = int(pm.group(1))
                    p50_hz = float(pm.group(2))
            hist = None
            if kv.get("h"):
                hm = _HIST_RE.match(kv["h"])
                if hm:
                    hist = [int(hm.group(i)) for i in range(1, 5)]
            key = (phase, dur_ms, frames)
            if key in nt01_fps_map:
                _merge_stamp(nt01_fps_map[key], t_s)
            else:
                rec = {
                    "source": "NT01_FPS",
                    "phase": phase,
                    "t_s": round(t_s, 3) if t_s is not None else None,
                    "dur_ms": dur_ms,
                    "frames": frames,
                    "sw_ret": frames,
                    "fps": fps,
                    "afps": afps,
                    "p50_us": p50_us,
                    "p50_hz": p50_hz,
                    "p90_us": _to_int(kv.get("p90")),
                    "p95_us": _to_int(kv.get("p95")),
                    "p99_us": _to_int(kv.get("p99")),
                    "min_us": _to_int(kv.get("min")),
                    "max_us": _to_int(kv.get("max")),
                    "hist": hist,
                }
                nt01_fps_map[key] = rec
                nt01_fps_order.append(key)

        for m in _BENCH_DONE_RE.finditer(raw_line):
            kv = _parse_kv_tokens(m.group(1))
            cand = {
                "total_ms": _to_int(kv.get("total_ms")),
                "avg_fps": _to_float(kv.get("avg_fps")),
                "sw_sub": _to_int(kv.get("sw_sub")),
                "sw_ret": _to_int(kv.get("sw_ret")),
                "t_s": round(t_s, 3) if t_s is not None else None,
            }
            if bench_done is None:
                bench_done = cand
            else:
                _merge_stamp(bench_done, t_s)

        for m in _GPU_LIVE_RE.finditer(raw_line):
            kv = _parse_kv_tokens(m.group(1))
            beat = _to_int(kv.get("b"))
            if beat is None:
                continue
            sw_parts = (kv.get("sw") or "").split("/")
            if len(sw_parts) != 4:
                continue
            sw_sub = _to_int(sw_parts[0], 0)
            sw_cpu = _to_int(sw_parts[1], 0)
            sw_pres = _to_int(sw_parts[2], 0)
            sw_ret = _to_int(sw_parts[3], 0)
            fsr = kv.get("fsr") or "0x0"
            if beat in live_by_beat:
                _merge_stamp(live_by_beat[beat], t_s)
            else:
                live_by_beat[beat] = {
                    "b": beat,
                    "t_s": round(t_s, 3) if t_s is not None else None,
                    "ctx": _to_int(kv.get("ctx"), 0),
                    "sub": _to_int(kv.get("sub"), 0),
                    "ret": _to_int(kv.get("ret"), 0),
                    "to": _to_int(kv.get("to"), 0),
                    "err": _to_int(kv.get("err"), 0),
                    "fsr": fsr,
                    "fsr_fault": _fsr_is_fault(fsr),
                    "rbbm": kv.get("rbbm") or "0x0",
                    "vsync": _to_int(kv.get("vsync"), 0),
                    "sw_submit": sw_sub,
                    "sw_cpu": sw_cpu,
                    "sw_present": sw_pres,
                    "sw_retire": sw_ret,
                    "bfd": _to_int(kv.get("bfd"), 0),
                }

    # Merge NT01_PHASE_FPS + NT01_FPS per phase so phases emitting both become one rich row.
    fps_phases: list[dict] = []
    if phase_fps_order:
        nt01_by_phase: dict[str, list[dict]] = {}
        for k in nt01_fps_order:
            r = nt01_fps_map[k]
            nt01_by_phase.setdefault(r["phase"], []).append(r)
        for k in phase_fps_order:
            rec = dict(phase_fps_map[k])
            matches = nt01_by_phase.get(rec["phase"])
            if matches:
                extra = matches.pop(0)
                for field in ("afps", "p50_us", "p50_hz", "p90_us", "p95_us", "p99_us", "min_us", "max_us", "hist"):
                    if rec.get(field) is None and extra.get(field) is not None:
                        rec[field] = extra[field]
                if rec.get("t_s") is None and extra.get("t_s") is not None:
                    rec["t_s"] = extra["t_s"]
            low1_matches = phase_low1_by_phase.get(rec["phase"])
            if low1_matches:
                low1 = low1_matches.pop(0)
                for field in ("n_frames", "min_us", "max_us", "avg_us", "drop_act", "drop_tot", "low1_us", "low1_fps"):
                    if rec.get(field) is None and low1.get(field) is not None:
                        rec[field] = low1[field]
                for src_f, dst_f in (("lp50_us", "p50_us"), ("lp95_us", "p95_us"), ("lp99_us", "p99_us")):
                    if rec.get(dst_f) is None and low1.get(src_f) is not None:
                        rec[dst_f] = low1[src_f]
            fps_phases.append(rec)
        # Append any leftover NT01_FPS phases not covered by NT01_PHASE_FPS
        for k in nt01_fps_order:
            r = nt01_fps_map[k]
            if r in (nt01_by_phase.get(r["phase"]) or []):
                fps_phases.append(r)
    else:
        fps_phases = [nt01_fps_map[k] for k in nt01_fps_order]

    # Build NT01_GPU_LIVE interval timeline sorted by beat.
    beats = [live_by_beat[b] for b in sorted(live_by_beat)]
    live_intervals: list[dict] = []
    prev = None
    for cur in beats:
        dt_s = None
        d_sub = d_cpu = d_pres = d_ret = d_vsync = d_err = d_to = 0
        fps = submit_fps = None
        if prev is not None:
            if cur["t_s"] is not None and prev["t_s"] is not None and cur["t_s"] > prev["t_s"]:
                dt_s = round(cur["t_s"] - prev["t_s"], 3)
            d_sub = max(0, cur["sw_submit"] - prev["sw_submit"])
            d_cpu = max(0, cur["sw_cpu"] - prev["sw_cpu"])
            d_pres = max(0, cur["sw_present"] - prev["sw_present"])
            d_ret = max(0, cur["sw_retire"] - prev["sw_retire"])
            d_vsync = max(0, cur["vsync"] - prev["vsync"])
            d_err = max(0, cur["err"] - prev["err"])
            d_to = max(0, cur["to"] - prev["to"])
            if dt_s and dt_s > 0:
                fps = round(d_ret / dt_s, 1)
                submit_fps = round(d_sub / dt_s, 1)
        live_intervals.append({
            "b": cur["b"],
            "t_s": cur["t_s"],
            "dt_s": dt_s,
            "sw_submit": cur["sw_submit"],
            "sw_cpu": cur["sw_cpu"],
            "sw_present": cur["sw_present"],
            "sw_retire": cur["sw_retire"],
            "d_sw_sub": d_sub,
            "d_sw_cpu": d_cpu,
            "d_sw_pres": d_pres,
            "d_sw_ret": d_ret,
            "fps": fps,
            "submit_fps": submit_fps,
            "vsync": cur["vsync"],
            "d_vsync": d_vsync,
            "fsr": cur["fsr"],
            "fsr_fault": cur["fsr_fault"],
            "err": cur["err"],
            "d_err": d_err,
            "to": cur["to"],
            "d_to": d_to,
        })
        prev = cur

    # Compute summary metrics
    total_phase_ms = sum((p.get("dur_ms") or 0) for p in fps_phases)
    total_phase_frames = sum((p.get("sw_ret") if p.get("sw_ret") is not None else (p.get("frames") or 0))
                             for p in fps_phases)
    phases_avg_fps = round(total_phase_frames * 1000.0 / total_phase_ms, 1) if total_phase_ms > 0 else None

    afps_vals = [p["afps"] for p in fps_phases if p.get("afps") is not None and p.get("dur_ms")]
    phases_active_fps = None
    if afps_vals:
        w_sum = sum(p["afps"] * p["dur_ms"] for p in fps_phases if p.get("afps") is not None and p.get("dur_ms"))
        w_ms = sum(p["dur_ms"] for p in fps_phases if p.get("afps") is not None and p.get("dur_ms"))
        if w_ms > 0:
            phases_active_fps = round(w_sum / w_ms, 1)

    overall_fps = None
    live_active_fps = None
    peak_interval_fps = None
    timed_beats = [b for b in beats if b.get("t_s") is not None]
    if len(timed_beats) >= 2:
        dt_total = timed_beats[-1]["t_s"] - timed_beats[0]["t_s"]
        if dt_total > 0:
            overall_fps = round((timed_beats[-1]["sw_retire"] - timed_beats[0]["sw_retire"]) / dt_total, 1)
    active_intervals = [iv for iv in live_intervals if (iv.get("dt_s") or 0) >= 1.0 and iv.get("d_sw_ret", 0) > 0]
    if active_intervals:
        act_sw = sum(iv["d_sw_ret"] for iv in active_intervals)
        act_dt = sum(iv["dt_s"] for iv in active_intervals)
        if act_dt > 0:
            live_active_fps = round(act_sw / act_dt, 1)
        peak_interval_fps = max((iv["fps"] for iv in active_intervals if iv["fps"] is not None), default=None)

    peak_phase_fps = None
    phase_fps_nums = [p["fps"] for p in fps_phases if p.get("fps") is not None]
    if phase_fps_nums:
        peak_phase_fps = max(phase_fps_nums)

    last_beat = beats[-1] if beats else None
    sw_submit = last_beat["sw_submit"] if last_beat else (
        bench_done.get("sw_sub") if bench_done and bench_done.get("sw_sub") is not None
        else (sum(p.get("sw_sub") or 0 for p in fps_phases) if fps_phases else 0)
    )
    sw_retire = last_beat["sw_retire"] if last_beat else (
        bench_done.get("sw_ret") if bench_done and bench_done.get("sw_ret") is not None
        else total_phase_frames
    )
    sw_cpu = last_beat["sw_cpu"] if last_beat else 0
    sw_present = last_beat["sw_present"] if last_beat else 0
    vsync_total = last_beat["vsync"] if last_beat else sum(p.get("vsync") or 0 for p in fps_phases)
    err_total = last_beat["err"] if last_beat else 0
    to_total = last_beat["to"] if last_beat else 0
    fsr_final = last_beat["fsr"] if last_beat else (fps_phases[-1].get("fsr") if fps_phases else None)
    fsr_fault_beats = sum(1 for b in beats if b.get("fsr_fault"))
    if not beats and any(p.get("fsr_fault") for p in fps_phases):
        fsr_fault_beats = sum(1 for p in fps_phases if p.get("fsr_fault"))

    avg_fps = (
        bench_done["avg_fps"] if bench_done and bench_done.get("avg_fps") is not None
        else (phases_avg_fps if phases_avg_fps is not None else overall_fps)
    )
    active_fps = phases_active_fps if phases_active_fps is not None else live_active_fps

    min_vals = [p["min_us"] for p in fps_phases if p.get("min_us") is not None]
    max_vals = [p["max_us"] for p in fps_phases if p.get("max_us") is not None]
    min_frame_us = min(min_vals) if min_vals else None
    max_frame_us = max(max_vals) if max_vals else None
    avg_items = [
        (p["avg_us"], p.get("n_frames") or p.get("sw_ret") or p.get("frames") or 1)
        for p in fps_phases
        if p.get("avg_us") is not None
    ]
    avg_frame_us = None
    if avg_items:
        w_tot = sum(w for _, w in avg_items)
        if w_tot > 0:
            avg_frame_us = round(sum(v * w for v, w in avg_items) / w_tot)
    drop_act_vals = [p["drop_act"] for p in fps_phases if p.get("drop_act") is not None]
    drop_tot_vals = [p["drop_tot"] for p in fps_phases if p.get("drop_tot") is not None]
    drop_frames = sum(drop_act_vals) if drop_act_vals else None
    drop_frames_total = sum(drop_tot_vals) if drop_tot_vals else None
    low1_vals = [p["low1_fps"] for p in fps_phases if p.get("low1_fps") is not None]
    low1_fps = min(low1_vals) if low1_vals else None

    summary = {
        "has_data": bool(fps_phases or beats),
        "avg_fps": avg_fps,
        "active_fps": active_fps,
        "overall_fps": overall_fps,
        "peak_interval_fps": peak_interval_fps,
        "peak_phase_fps": peak_phase_fps,
        "min_frame_us": min_frame_us,
        "max_frame_us": max_frame_us,
        "avg_frame_us": avg_frame_us,
        "drop_frames": drop_frames,
        "drop_frames_total": drop_frames_total,
        "low1_fps": low1_fps,
        "phases_count": len(fps_phases),
        "live_beats": len(beats),
        "total_swaps": sw_retire,
        "sw_submit": sw_submit,
        "sw_cpu": sw_cpu,
        "sw_present": sw_present,
        "sw_retire": sw_retire,
        "drop_vs_submit": max(0, sw_submit - sw_retire),
        "vsync_total": vsync_total,
        "err_total": err_total,
        "to_total": to_total,
        "fsr_final": fsr_final,
        "fsr_fault_beats": fsr_fault_beats,
        "bench_done": bench_done,
        "live_intervals": live_intervals,
    }
    return {"fps": summary, "fps_phases": fps_phases}


def compact_fps_summary(fps_summary: dict | None, fps_phases: list[dict] | None = None) -> dict | None:
    """Return a lightweight summary suitable for queue list cards and job.summary."""
    if not isinstance(fps_summary, dict) or not fps_summary.get("has_data"):
        return None
    out = {
        "has_data": True,
        "avg_fps": fps_summary.get("avg_fps"),
        "active_fps": fps_summary.get("active_fps"),
        "overall_fps": fps_summary.get("overall_fps"),
        "peak_interval_fps": fps_summary.get("peak_interval_fps"),
        "peak_phase_fps": fps_summary.get("peak_phase_fps"),
        "min_frame_us": fps_summary.get("min_frame_us"),
        "max_frame_us": fps_summary.get("max_frame_us"),
        "avg_frame_us": fps_summary.get("avg_frame_us"),
        "drop_frames": fps_summary.get("drop_frames"),
        "drop_frames_total": fps_summary.get("drop_frames_total"),
        "low1_fps": fps_summary.get("low1_fps"),
        "phases_count": fps_summary.get("phases_count", 0),
        "live_beats": fps_summary.get("live_beats", 0),
        "total_swaps": fps_summary.get("total_swaps", 0),
        "sw_submit": fps_summary.get("sw_submit", 0),
        "sw_retire": fps_summary.get("sw_retire", 0),
        "vsync_total": fps_summary.get("vsync_total", 0),
        "fsr_final": fps_summary.get("fsr_final"),
        "fsr_fault_beats": fps_summary.get("fsr_fault_beats", 0),
    }
    if fps_phases:
        out["phases"] = [
            {
                "phase": p.get("phase"),
                "dur_ms": p.get("dur_ms"),
                "fps": p.get("fps"),
                "afps": p.get("afps"),
                "sw_ret": p.get("sw_ret"),
                "min_us": p.get("min_us"),
                "max_us": p.get("max_us"),
                "avg_us": p.get("avg_us"),
                "drop_act": p.get("drop_act"),
                "drop_tot": p.get("drop_tot"),
                "low1_fps": p.get("low1_fps"),
            }
            for p in fps_phases
        ]
    return out


def parse_fps_from_dir(run_dir: str | Path) -> dict | None:
    """Read usb-kernel.log (and fallback phase.log / dump.bin text) from an artifact dir."""
    directory = Path(run_dir)
    chunks: list[str] = []
    for name in ("usb-kernel.log", "kernel.log", "phase.log"):
        path = directory / name
        if name == "kernel.log" and chunks:
            continue
        if path.is_file():
            try:
                chunks.append(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass
    if not chunks:
        dump_path = directory / "dump.bin"
        if dump_path.is_file():
            try:
                raw = dump_path.read_bytes()
                if b"NT01_PHASE_FPS" in raw or b"NT01_FPS" in raw or b"NT01_GPU_LIVE" in raw:
                    chunks.append(raw.decode("latin1", "replace"))
            except OSError:
                pass
    if not chunks:
        return None
    parsed = parse_fps_text("\n".join(chunks))
    if not parsed["fps"].get("has_data"):
        return None
    return parsed
