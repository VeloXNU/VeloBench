# VeloBench RUNBOOK

> Every physical hardware run goes through the VeloBench queue: one per-device worker handles EDL dump/reset, executor handles `fastboot boot`, and `core.service` handles queueing, judging, and archiving.
> Web UI & API: `http://127.0.0.1:8770/` (override via `VELOBENCH_URL` / `VELOBENCH_API`).

## 0. Architecture & Components

| Component | Description |
| :--- | :--- |
| `tools/bench-daemon.py` | Process supervisor launching API service, worker, executor, and optional camera worker |
| `core.service` | HTTP JSON API (`/api/*`) + static React SPA |
| `devices.<board>.worker` | USB sysfs monitor; performs 2 MiB `RAMCON` dump + Sahara/EDL reset + publishes device events |
| `devices.<board>.executor` | Polls every 3s: when a pending job exists and device is ready, claims and runs `fastboot boot` |

## 1. Health Check

```bash
curl -s http://127.0.0.1:8770/api/devices | python3 -m json.tool | head
```

## 2. Submitting a Single Hardware Run

```bash
python3 tools/run_task.py \
  --image /abs/path/to/wrapped/mu-guard.img \
  --tag 0x6b0d03f3 \
  --force
```

Artifacts are archived under `artifacts/<device>/<tag>/` (`dump.bin`, `evidence.json`, `phase.log`).

## 3. Mandatory Queue & Safety Rules

1. **No preemption**: active jobs run to completion; priority only orders pending items.
2. **One active job per physical device**: parallel lanes serialize automatically.
3. **Identity**: `device_id + serial` + `usb_ports` topology filtering.
4. **Watchdog**: Guard WDT stays `30s` bark / `45s` bite (`debug_wdt` only when explicitly requested).
5. **Forbidden**: `flash`, `erase`, `set_active`, partition writes, or QDL (`05c6:9008`) Firehose loader uploads.
