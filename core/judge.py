#!/usr/bin/env python3
"""Deterministic J1-J8 judgement for normalized evidence (device independent).

Evidence contract (normalized, produced by a device parser):
  {
    "markers": {"NAME": true/false, ...},
    "panic": bool,
    "boot6_id5": int (B-line optional),
    "thread_continue": bool (B-line optional),
    "a3": {"A3KB": bool, "A3BS": bool} (A-line optional),
    "post_state": "fastboot" (optional duplicate of result.post_state),
    "dump": {"ok": bool, "size": int, "sha256": str} (optional duplicate),
  }
Verdicts: PASS | FAIL | INCONCLUSIVE | ERROR. First matching rule wins.
"""
from __future__ import annotations

from fnmatch import fnmatchcase


def log_checks(expected, log_path):
    """Match case-sensitive whole-line globs against this run's kernel log."""
    patterns = {key: None for field in ("markers", "must_absent")
                for key in expected.get(field) or [] if key.startswith("log:")}
    if not patterns or log_path is None:
        return patterns
    number = 0
    pending = set(patterns)
    try:
        with log_path.open(encoding="utf-8", errors="replace") as stream:
            for number, line in enumerate(stream, 1):
                line = line.rstrip("\r\n")
                for key in list(pending):
                    if fnmatchcase(line, key[4:]):
                        patterns[key] = number
                        pending.remove(key)
                if not pending:
                    break
    except OSError:
        return patterns
    if number:
        patterns.update(dict.fromkeys(pending, False))
    return patterns


REASON_ZH = {
    "J1": "J1 dump 失败/尺寸不符/未回 fastboot",
    "J2": "J2 parser 缺失或 evidence 无效",
    "J3": "J3 全部预期标记命中",
    "J4": "J4 预期标记全部未命中",
    "J5": "J5 部分预期标记命中（需人工/重跑）",
    "J6": "J6 B 线 boot6/thread_continue 校验失败",
    "J7": "J7 A 线 A3KB/A3BS 校验失败",
    "J8": "J8 记录到 panic 且未允许",
    "W1": "W1 设备窗口丢失（未等到 EDL/boot 后消失）",
    "T1": "T1 run_tag 不一致（dump tag != job tag）",
}
DUMP_BYTES = 2 * 1024 * 1024


def reason_text(rule: str | None, reasons=None) -> str:
    text = REASON_ZH.get(rule or "", rule or "")
    detail = "; ".join(str(r) for r in (reasons or []) if r)
    return ("%s\uff1a%s" % (text, detail)) if detail else text


def marker_map(evidence: dict) -> dict:
    for key in ("markers", "hits", "found"):
        value = (evidence or {}).get(key)
        if isinstance(value, dict):
            return value
    return {}


def judge(job: dict, evidence: dict | None, *, dump: dict | None = None,
          post_state: str | None = None, parser_ok: bool | None = None,
          window_missed: bool = False, tag_mismatch: bool = False,
          is_ready=None, log_hits=None) -> dict:
    evidence = evidence if isinstance(evidence, dict) else None

    def out(verdict: str, rule: str, *reasons: str) -> dict:
        kept = [r for r in reasons if r]
        return dict(verdict=verdict, rule=rule, reasons=kept, reason=reason_text(rule, kept))

    if window_missed:
        return out("INCONCLUSIVE", "W1", "device window missed (boot/disappear before EDL)")
    if tag_mismatch:
        return out("INCONCLUSIVE", "T1", "run_tag in result/dump != job.run_tag")
    dump = dict(dump or (evidence or {}).get("dump") or {})
    size = dump.get("size") if dump.get("size") is not None else dump.get("bytes")
    post = post_state or (evidence or {}).get("post_state")
    if dump.get("ok") is False:
        return out("ERROR", "J1", "dump failed")
    if size is not None and int(size) != DUMP_BYTES:
        return out("ERROR", "J1", "dump size %s != 2 MiB" % size)
    ready = is_ready or (lambda st: st in ("fastboot", "android"))
    if post is not None and not ready(post):
        return out("ERROR", "J1", "post_state=%s is not a device-ready state" % post)
    if evidence is not None and size is None and not dump:
        return out("INCONCLUSIVE", "J2", "no dump evidence")

    if parser_ok is None and evidence is not None and evidence.get("parser_ok") is not None:
        parser_ok = evidence.get("parser_ok")
    if not job.get("parser"):
        return out("INCONCLUSIVE", "J2", "no parser requested (raw dump only)")
    if parser_ok is False:
        return out("INCONCLUSIVE", "J2", "parser failed/crashed")
    if evidence is None:
        return out("INCONCLUSIVE", "J2", "no evidence JSON")

    expected = job.get("expected") or {}
    markers = marker_map(evidence)
    wanted = list(expected.get("markers") or [])
    must_absent = list(expected.get("must_absent") or [])
    if not wanted and job.get("line") == "B":
        wanted = ["N01BOOT6.id5", "thread_continue"]
    if bool(evidence.get("panic") or evidence.get("meta_panic")) and not expected.get("panic_ok"):
        return out("FAIL", "J8", "panic recorded and expected.panic_ok is false")

    checks = log_hits or {}
    markers = dict(markers)
    globs = [key for key in wanted + must_absent if key.startswith("log:")]
    for key in globs:
        markers[key] = checks.get(key)
    hits = [m for m in wanted if bool(markers.get(m))]
    absent_hits = [m for m in must_absent if bool(markers.get(m))]
    if absent_hits:
        return out("FAIL", "J3", "must_absent marker present: " + ", ".join(absent_hits))
    if any(checks.get(key) is None for key in globs):
        return out("INCONCLUSIVE", "J2", "缺少本轮可读的 usb-kernel.log")
    if wanted and len(hits) == len(wanted):
        if job.get("line") == "B":
            if "boot6_id5" in evidence and evidence["boot6_id5"] != 1:
                return out("FAIL", "J6", "N01BOOT6.id5=%s != 1" % evidence["boot6_id5"])
            if evidence.get("thread_continue") is False:
                return out("FAIL", "J6", "thread_continue not hit")
        if job.get("line") == "A":
            a3 = evidence.get("a3") or {}
            if a3 and not (a3.get("A3KB") or a3.get("A3BS")):
                return out("FAIL", "J7", "A3KB/A3BS tag markers not decoded")
        return out("PASS", "J3", "all expected markers present: " + ", ".join(hits))
    if wanted and not hits:
        return out("FAIL", "J4", "none of expected markers present")
    if hits:
        return out("INCONCLUSIVE", "J5", "partial markers %d/%d: %s"
                   % (len(hits), len(wanted), ", ".join(hits)))
    return out("INCONCLUSIVE", "J5", "no explicit expected.markers in job")


def summary(job: dict, evidence: dict | None, result: dict | None = None) -> dict:
    evidence = evidence or {}
    result = result or {}
    dump = result.get("dump") or evidence.get("dump") or {}
    markers = marker_map(evidence)
    out = dict(
        **({"log_checks": result["log_checks"]} if result.get("log_checks") else {}),
        markers_found=[k for k, v in {**markers, **(result.get("log_checks") or {})}.items() if v],
        panic=bool(evidence.get("panic") or evidence.get("meta_panic")),
        edl_delay_s=result.get("edl_delay_s"),
        post_state=result.get("post_state") or evidence.get("post_state") or job.get("post_state"),
        dump=dict(size=dump.get("size") if dump.get("size") is not None else dump.get("bytes"),
                  sha256=dump.get("sha256")),
    )
    fps_raw = evidence.get("fps") if isinstance(evidence, dict) else None
    fps_phases = evidence.get("fps_phases") if isinstance(evidence, dict) else None
    if isinstance(fps_raw, dict) and fps_raw.get("has_data"):
        compact = {
            key: fps_raw.get(key)
            for key in ("has_data", "avg_fps", "active_fps", "overall_fps",
                        "peak_interval_fps", "peak_phase_fps", "phases_count",
                        "live_beats", "total_swaps", "sw_submit", "sw_retire",
                        "vsync_total", "fsr_final", "fsr_fault_beats")
        }
        if isinstance(fps_phases, list) and fps_phases:
            compact["phases"] = [
                {
                    "phase": p.get("phase"),
                    "dur_ms": p.get("dur_ms"),
                    "fps": p.get("fps"),
                    "afps": p.get("afps"),
                    "sw_ret": p.get("sw_ret"),
                }
                for p in fps_phases if isinstance(p, dict)
            ]
        out["fps"] = compact
    return out
