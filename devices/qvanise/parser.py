"""qvanise unified A-line + B-line marker parser: 2 MiB RAMCON -> normalized evidence.

Preserves all B-line fields (`N01BOOT6`, `META1`/`META2`, `N01SMM1`, `N01UFS1`, ...)
and adds structured decoding for A-line (`NT01`) tagged records:
  0x09A000  N01INTRD   DarwinBoot initrd pointer/size
  0x180000  NT01       Guard header + 0x1801F0 NT01_RUN_TAG
  0x180B00  P1xx       PID 1 launchd handoff / EL0 / SVC records (10 x 32 B)
  0x180C40  EXS5       exec_mach_imgact stage record
  0x180DC0  A5EB       early BSD / IOKit / root-wait stages
  0x180F80  A5GP       ShengUfs GPT + OS/SystemOS volume mount stages
  0x1B0000  NT01 time  5 x 32 B UEFI timing marks (0x4e5430f1..0x4e5430f5)
  0x1B2200  PNF5/PNT5  A-line panic format/rendered message
  0x1B2880  DRT1/SDO4  Display route & SDE observation census
  0x1B2E00  GST1       Adreno 750 GMU TCM + HFI table setup record
  0x180000+ text       XCON / PMGR / GMUSEG diagnostic markers
"""
from __future__ import annotations

import hashlib
import json
import re
import struct
from pathlib import Path

RAMCON_SIZE = 2 * 1024 * 1024

CP_SLOTS = {
    "0x180440": 0x180440,
    "0x180700": 0x180700,
    "0x180708": 0x180708,
    "0x180710": 0x180710,
    "0x181840": 0x181840,
    "0x181898": 0x181898,
    "0x181910": 0x181910,
}

META1 = 0x198000
META2 = 0x199000
N01SMM1 = 0x91000
N01UFS1 = 0x92000
N01UFS2 = 0x93000
N01BOOT1 = 0x94000
N01ROOT1 = 0x96000
N01INTRD = 0x9A000
N01BOOT6 = 0x9D000

PID1_STAGES = (
    "initial_thread_selected",
    "initial_thread_running",
    "path_attempt",
    "exec_activate_return",
    "process_signature_return",
    "release_exec_thread",
    "execve_return",
    "return_to_user_path",
    "first_event_from_EL0",
    "first_SVC_from_EL0",
)

EXS5_STAGES = (
    "exec_mach_imgact_enter",
    "load_machfile_enter",
    "load_machfile_return",
    "vm_map_setup_enter",
    "vm_map_setup_return",
    "task_set_exc_guard_default_enter",
    "task_set_exc_guard_default_return",
    "task_set_ctrl_port_default_enter",
    "task_set_ctrl_port_default_return",
    "ipc_task_enable_enter",
    "ipc_task_enable_return",
    "process_signature_enter",
    "process_signature_return",
)

A5EB_STAGES = (
    "enter", "early_call", "early_return", "autoconf_call", "kminit_call",
    "kminit_return", "pseudo_call", "pseudo_return", "iokit_call", "publish_call",
    "publish_return", "iokit_return", "display_call", "display_return", "autoconf_return",
    "net_call", "net_return", "inittodr_call", "inittodr_return", "setconf_call",
    "iofind_call", "iobsd_wait", "iobsd_match", "root_wait", "root_match",
    "iofind_return", "setconf_return",
)

_GMUSEG_RE = re.compile(
    rb"GMUSEG([24])\s+where=(\d+)\s+size=(\d+)\s+bits=(\d+)\s+"
    rb"pa=([0-9a-fA-F]+)\s+span=(\d+)\s+off=(\d+)\s+limit=([0-9a-fA-F]+)"
)


def _u32(data, off):
    return struct.unpack_from("<I", data, off)[0]


def _s32(val):
    return val - (1 << 32) if val >= (1 << 31) else val


def _u64(data, off):
    return struct.unpack_from("<Q", data, off)[0]


def _ascii(data, off, size=32):
    return data[off:off + size].split(b"\x00")[0].decode("latin1", "replace")


def _ring(data):
    events = []
    pos = 0
    while True:
        pos = data.find(b"[UNX:", pos)
        if pos < 0 or pos + 4 >= len(data):
            break
        end = data.find(b"]", pos)
        if end < 0 or end - pos > 128:
            pos += 5
            continue
        events.append(data[pos + 5:end].decode("latin1", "replace"))
        pos = end + 1
    return events


def _parse_tag(run_tag) -> int:
    if isinstance(run_tag, int):
        return run_tag & 0xFFFFFFFF
    if isinstance(run_tag, str) and run_tag.strip():
        try:
            return int(run_tag.strip(), 0) & 0xFFFFFFFF
        except ValueError:
            return 0
    return 0


def _decode_aline(data: bytes, run_tag_hint: int = 0) -> tuple[dict, dict]:
    """Decode A-line tagged RAMCON slots; returns (a_line_dict, a_markers)."""
    nbytes = len(data)
    guard_magic = _u32(data, 0x180000) if nbytes >= 0x180004 else 0
    guard_tag = _u32(data, 0x1801F0) if nbytes >= 0x1801F4 else 0
    bootargs_cp = _u32(data, 0x180240) if nbytes >= 0x180244 else 0
    tag = guard_tag or run_tag_hint
    inv_tag = tag ^ 0xFFFFFFFF

    # 1. UEFI timing marks (0x1b0000)
    time_marks = []
    uefi_handoff = False
    if nbytes >= 0x1b00a0:
        for slot in range(5):
            t, cnt, st, hz = struct.unpack_from("<4Q", data, 0x1b0000 + slot * 32)
            if 0x4E5430F1 <= t <= 0x4E5430F5:
                time_marks.append(dict(slot=slot, tag=hex(t), counter=cnt, status=hex(st), hz=hz))
                if t == 0x4E5430F4:
                    uefi_handoff = True

    # 2. N01INTRD (0x9a000)
    initrd = None
    if nbytes >= N01INTRD + 24 and data[N01INTRD:N01INTRD + 8] == b"N01INTRD":
        initrd = dict(base=hex(_u64(data, N01INTRD + 8)), size=_u64(data, N01INTRD + 16))

    # 3. A-line panic (0x1b2200)
    a_panic = None
    if tag and nbytes >= 0x1b2480:
        w = struct.unpack_from("<8I", data, 0x1b2200)
        if w[0] in (0x504E4635, 0x504E5435) and w[1] == tag and w[2] == inv_tag:
            msg_len, fmt_len = w[5], w[6]
            if msg_len <= 511 and fmt_len <= 96:
                a_addr = 0x1b2220
                raw_fmt = data[a_addr:a_addr + fmt_len].decode("utf-8", "backslashreplace").rstrip("\x00")
                rendered = (data[a_addr + 96:a_addr + 96 + msg_len].decode("utf-8", "backslashreplace").rstrip("\x00")
                            if w[0] == 0x504E5435 else None)
                a_panic = dict(
                    magic="PNT5" if w[0] == 0x504E5435 else "PNF5",
                    caller=hex(w[3] | (w[4] << 32)),
                    raw_format=raw_fmt,
                    rendered=rendered,
                )

    # 4. Early BSD (0x180dc0)
    early_bsd = None
    if tag and nbytes >= 0x180e00:
        w = struct.unpack_from("<16I", data, 0x180dc0)
        if tuple(w[:3]) == (0x41354542, tag, inv_tag) and 1 <= w[3] <= len(A5EB_STAGES):
            seen = [s for i, s in enumerate(A5EB_STAGES) if w[4] & (1 << i)]
            early_bsd = dict(
                last=A5EB_STAGES[w[3] - 1],
                seen=seen,
                sequence=w[7],
                iokit_return=_s32(w[8]) if "iokit_return" in seen else None,
                autoconf_return=_s32(w[9]) if "autoconf_return" in seen else None,
                iofind_return=_s32(w[10]) if "iofind_return" in seen else None,
                root_wait_count=w[11],
            )

    # 5. UFS / Mount (0x180f80)
    ufs_probe = None
    if tag and nbytes >= 0x181000:
        w = struct.unpack_from("<32I", data, 0x180f80)
        if tuple(w[:3]) == (0x41354750, tag, inv_tag) and 1 <= w[3] <= 16:
            ufs_probe = dict(
                stage=w[3],
                reason_hash=hex(w[4]),
                gpt_result=w[7] if w[3] >= 8 else None,
                volume_result=w[17] if w[3] >= 10 else None,
                pages_read=w[18] if w[3] >= 10 else None,
            )

    # 6. Exec stage (0x180c40)
    exec_stage = None
    if tag and nbytes >= 0x180c60:
        s = struct.unpack_from("<7I", data, 0x180c40)
        if tuple(s[:3]) == (0x45585335, tag, inv_tag) and 1 <= s[3] <= len(EXS5_STAGES):
            exec_stage = dict(
                last=EXS5_STAGES[s[3] - 1],
                seen=[nm for i, nm in enumerate(EXS5_STAGES) if s[4] & (1 << i)],
                tid=hex(s[5] | (s[6] << 32)),
            )

    # 7. PID 1 records (0x180b00)
    pid1 = {}
    if tag and nbytes >= 0x180b00 + len(PID1_STAGES) * 32:
        for st, name in enumerate(PID1_STAGES, 1):
            key, d, tid, value = struct.unpack_from("<4Q", data, 0x180b00 + (st - 1) * 32)
            if key != (((0x50310000 + st) << 32) | tag) or (d & 0xFFFFFFFF) != inv_tag or tid == 0:
                continue
            detail = d >> 32
            rec = dict(tid=tid, detail=detail, value=value)
            if st in (1, 2):
                rec["pid"] = detail
            elif st in (4, 5, 6, 7):
                rec["errno"] = detail
                if st == 6:
                    rec["exec_done"] = bool(value & 1)
            elif st >= 9:
                rec["user_pc"] = hex(value)
                rec["saved_mode"] = detail & 31
            pid1[name] = rec

    # 8. Display route & SDE observation (0x1b2880 / 0x1b28c0)
    display_route = None
    if tag and nbytes >= 0x1b2900:
        r = struct.unpack_from("<16I", data, 0x1b2880)
        if r[0] == 0x44525431 and r[1:4] == (tag, inv_tag, 1):
            s = struct.unpack_from("<16I", data, 0x1b28c0)
            sde_ok = (s[:4] == (0x53444F34, tag, inv_tag, r[15]))
            display_route = dict(sde_count=r[15], sde_observed=bool(sde_ok and r[15] == 12))

    # 9. GPU GMU GST1 + HFI table (0x1b2e00)
    gpu_gst1 = None
    if tag and nbytes >= 0x1b2f10:
        w = struct.unpack_from("<68I", data, 0x1b2e00)
        if w[:4] == (0x47535431, tag, inv_tag, 1):
            m = list(w[27:36])
            t = list(w[36:68])
            hfi_vals = struct.unpack_from("<10I", data, 0x1b2e00 + 4 * (36 + 22))
            gpu_gst1 = dict(
                tcm_phase=t[0],
                client=t[1],
                reset=[t[2], t[10], t[13]],
                init_result=[hex(t[3]), hex(t[11]), hex(t[14])],
                domain_fields=m,
                hfi_stage=hfi_vals[0],
                hfi_gmu_va=hex(hfi_vals[1]),
            )

    # 9b. UIW1 UI daemon liveness (backboardd 0x1b2580, SpringBoard 0x1b26a0)
    uiw1 = {}
    if tag and nbytes >= 0x1b2700:
        for role, off, count in (("backboardd", 0x1b2580, 32), ("SpringBoard", 0x1b26a0, 24)):
            w = struct.unpack_from(f"<{count}I", data, off)
            if w[:3] == (0x55495731, tag, inv_tag) and w[6] > 0:
                uiw1[role] = dict(
                    pid=w[6],
                    snapshots=w[3],
                    ticks=w[4] | (w[5] << 32),
                    state=hex(w[8]),
                )

    # 10. Console / PMGR / GMUSEG text markers in high region
    hi = data[0x180000:] if nbytes > 0x180000 else b""
    has_xcon = b"XCON" in hi
    has_pmgr = b"PMGR" in hi
    gmuseg = []
    for match in _GMUSEG_RE.finditer(hi):
        gmuseg.append(dict(
            kind=int(match.group(1)),
            where=int(match.group(2)),
            size=int(match.group(3)),
            bits=int(match.group(4)),
            pa="0x" + match.group(5).decode(),
            limit="0x" + match.group(8).decode(),
        ))

    a_line = dict(
        guard_magic=hex(guard_magic),
        guard_tag=hex(guard_tag),
        bootargs_checkpoint=hex(bootargs_cp),
        uefi_handoff=uefi_handoff,
        time_marks=time_marks,
        initrd=initrd,
        panic=a_panic,
        early_bsd=early_bsd,
        ufs_probe=ufs_probe,
        exec_stage=exec_stage,
        pid1=pid1,
        display_route=display_route,
        gpu_gst1=gpu_gst1,
        uiw1=uiw1,
        has_xcon=has_xcon,
        has_pmgr=has_pmgr,
        gmuseg=gmuseg,
    )

    rel = pid1.get("release_exec_thread") or {}
    a_markers = {
        "A.guard_nt01": guard_magic == 0x4E543031,
        "A.bootargs_from_toml": bootargs_cp == 0x4E5430D1,
        "A.uefi_handoff": uefi_handoff,
        "A.initrd_recorded": initrd is not None,
        "A.early_bsd": early_bsd is not None,
        "A.ufs_probe": ufs_probe is not None,
        "A.ufs_mounted": bool(ufs_probe and ufs_probe.get("stage", 0) >= 10 and ufs_probe.get("volume_result") == 0),
        "A.exec_stage": exec_stage is not None,
        "A.pid1_selected": "initial_thread_selected" in pid1,
        "A.pid1_release_ok": bool(rel.get("errno") == 0 and rel.get("exec_done")),
        "A.pid1_el0": "first_event_from_EL0" in pid1,
        "A.pid1_svc": "first_SVC_from_EL0" in pid1,
        "A.display_route": display_route is not None,
        "A.sde_observed": bool(display_route and display_route.get("sde_observed")),
        "A.gpu_gst1": gpu_gst1 is not None,
        "A.gpu_tcm_loaded": bool(gpu_gst1 and gpu_gst1.get("tcm_phase") == 9),
        "A.gpu_hfi_table": bool(gpu_gst1 and gpu_gst1.get("hfi_stage") == 4),
        "A.backboardd_uiw1": "backboardd" in uiw1,
        "A.springboard_uiw1": "SpringBoard" in uiw1,
        "A.xcon": has_xcon,
        "A.pmgr": has_pmgr,
        "A.gmuseg_rejected": bool(gmuseg),
        "A.panic": a_panic is not None,
    }
    try:
        from .qul_codec import parse_ramcon_qul_arena
    except ImportError:
        try:
            from qul_codec import parse_ramcon_qul_arena
        except ImportError:
            import sys as _sys
            import importlib.util as _ilu
            _qc_path = Path(__file__).resolve().with_name("qul_codec.py")
            _qc_spec = _ilu.spec_from_file_location("_qvanise_qul_codec", _qc_path)
            _qc_mod = _ilu.module_from_spec(_qc_spec)
            _sys.modules["_qvanise_qul_codec"] = _qc_mod
            _qc_spec.loader.exec_module(_qc_mod)
            parse_ramcon_qul_arena = _qc_mod.parse_ramcon_qul_arena
    qul = parse_ramcon_qul_arena(data)
    if qul is not None:
        a_line["qul_arena"] = {
            "boot_tag": qul["boot_tag"],
            "arena_bytes": qul["arena_bytes"],
            "fw_exported": qul["fw_exported"],
            "streams": {
                k: {
                    "bytes": v["bytes"],
                    "write_pos": v["write_pos"],
                    "read_pos": v["read_pos"],
                    "dropped_bytes": v["dropped_bytes"],
                    "overflow_events": v["overflow_events"],
                }
                for k, v in qul["streams"].items()
            },
        }
        a_markers["A.qul_fw_log"] = bool(qul["streams"]["firmware"]["bytes"] > 0)
    return a_line, a_markers


def parse_bytes(data: bytes, run_tag: int | str | None = None) -> dict:
    """Return normalized evidence (markers/panics/timing/state + A-line & B-line raw blocks)."""
    if len(data) < RAMCON_SIZE // 2:
        raise ValueError("RAMCON too small: %d bytes" % len(data))
    boot6 = {}
    for i in range(16):
        off = N01BOOT6 + i * 16
        boot6[str(i)] = dict(
            tag=hex(_u64(data, off)),
            payload=hex(_u64(data, off + 8)),
        )
    boot6_id5 = boot6["5"]["payload"]
    thread_continue = bool(int(boot6["6"]["payload"], 16) or int(boot6["8"]["payload"], 16))

    meta_fmt = _u64(data, META1 + 0x28)
    meta_retaddr = _u64(data, META1 + 0x30)
    meta_panic = _u32(data, META1 + 0x20) == 0x50414E43  # "PANC"
    exc = dict(
        tag=hex(_u64(data, META2)),
        esr=hex(_u64(data, META2 + 0x08)),
        far=hex(_u64(data, META2 + 0x10)),
        elr=hex(_u64(data, META2 + 0x18)),
        spsr=hex(_u64(data, META2 + 0x20)),
        sp=hex(_u64(data, META2 + 0x28)),
        x0=hex(_u64(data, META2 + 0x30)),
        x1=hex(_u64(data, META2 + 0x38)),
        x2=hex(_u64(data, META2 + 0x40)),
        x3=hex(_u64(data, META2 + 0x48)),
        retaddr=hex(_u64(data, META2 + 0x58)),
    )
    ring = _ring(data)
    markers = {
        "N01BOOT6.id5": boot6_id5 == "0x1",
        "thread_continue": thread_continue,
    }
    for key, value in boot6.items():
        markers[f"N01BOOT6.id{key}"] = value["payload"] != "0x0"

    a_line, a_markers = _decode_aline(data, _parse_tag(run_tag))
    markers.update(a_markers)

    boot6_id5_int = int(boot6_id5, 16)
    has_b_markers = boot6_id5_int != 0 or any(value["payload"] != "0x0" for value in boot6.values())
    has_a_records = any(
        a_line.get(k) for k in ("panic", "early_bsd", "ufs_probe", "exec_stage", "pid1", "display_route", "gpu_gst1")
    ) or a_line.get("guard_magic") == hex(0x4E543031)
    detected_line = "B" if has_b_markers else ("A" if has_a_records else "unknown")

    a_panic = a_line.get("panic")
    panic = bool(meta_panic or (a_panic is not None))
    blob_sha = hashlib.sha256(data).hexdigest()

    return dict(
        dump=dict(ok=len(data) == RAMCON_SIZE, size=len(data), sha256=blob_sha),
        run_tag=a_line.get("guard_tag"),
        line=detected_line,
        # ---- core/judge.py normalized evidence contract (top level) ----
        markers=markers,
        panic=panic,
        meta_panic=meta_panic,
        a_panic=a_panic is not None,
        boot6_id5=boot6_id5_int,
        thread_continue=thread_continue,
        # ---- richer detail kept for the UI / humans ----
        a_line=a_line,
        panics=dict(
            panic=panic,
            meta_panic=meta_panic,
            a_panic=a_panic,
            meta_fmt=hex(meta_fmt),
            meta_retaddr=hex(meta_retaddr),
            meta_ascii=_ascii(data, META1 + 0x48, 160),
            exc=exc,
        ),
        timing=dict(ring_events=len(ring), ring=ring[:64], uefi_marks=a_line.get("time_marks")),
        state=dict(
            boot6_id5=boot6_id5_int,
            thread_continue=thread_continue,
            n01boot6=boot6,
            cp={name: hex(_u32(data, off)) for name, off in CP_SLOTS.items() if _u32(data, off)},
            n01smm1_magic=_ascii(data, N01SMM1, 8),
            n01ufs1=dict(
                windows=_u32(data, N01UFS1 + 0x08),
                manifest_status=_u32(data, N01UFS1 + 0x0C),
                magic0=hex(_u32(data, N01UFS1 + 0x10)),
                magic1=hex(_u32(data, N01UFS1 + 0x14)),
                ext4_magic=hex(_u32(data, N01UFS1 + 0x20)),
                ext4_blocks=hex(_u32(data, N01UFS1 + 0x24)),
                userdata_first=_u64(data, N01UFS1 + 0x30),
                userdata_last=_u64(data, N01UFS1 + 0x38),
            ),
            n01ufs2_magic=_ascii(data, N01UFS2, 8),
            n01boot1_count=_u64(data, N01BOOT1),
            n01root1=[
                dict(tag=hex(_u64(data, N01ROOT1 + i * 16)),
                     value=hex(_u64(data, N01ROOT1 + i * 16 + 8)))
                for i in range(8)
            ],
            a_line=a_line,
        ),
    )


def parse(path, run_tag: int | str | None = None) -> dict:
    path = Path(path)
    data = path.read_bytes()
    evidence = parse_bytes(data, run_tag=run_tag)
    evidence["dump"] = dict(
        ok=len(data) == RAMCON_SIZE,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )
    evidence["artifact"] = dict(
        name=path.name,
        path=str(path),
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
        kind="evidence",
    )
    try:
        from devices.qvanise.fps import parse_fps_from_dir
        fps_data = parse_fps_from_dir(path.parent)
        if fps_data:
            evidence["fps"] = fps_data["fps"]
            evidence["fps_phases"] = fps_data["fps_phases"]
    except Exception:
        pass
    return evidence


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("dump", type=Path)
    ap.add_argument("--tag", default=None)
    ns = ap.parse_args()
    print(json.dumps(parse(ns.dump, run_tag=ns.tag), indent=2))
