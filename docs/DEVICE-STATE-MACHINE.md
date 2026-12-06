# 设备状态机（plugbench core）

每台设备一个持久化状态文件：`runtime/devices/<device_id>/device_state.json`。
它由 adapter/supervisor 通过 `PUT /api/devices/<id>/state` 或内部 `DeviceStateStore.write()` 回写；
服务端负责迁移校验、claim 门槛、新鲜度看护和 UI 展示。**不靠抓 USB 窗口**。

## 1. 状态

| state | 含义 |
|---|---|
| `absent` | 设备不在 USB（冷 EDL 等待/物理断开也别写成 fastboot） |
| `fastboot` | 稳态；**唯一允许开始新轮次的状态** |
| `booting` | 已 `fastboot boot`，等待崩溃/进入 EDL |
| `edl` | EDL 窗口内（可 dump） |
| `edl_stuck` | EDL 复位失败/不可恢复，等待自动 autoreset 或人工 |
| `android` | Android 起来但不可控（adb unauthorized 也归此类） |
| `needs_physical` | 需要人工物理重启；**禁止新轮次** |

```
absent ──► fastboot ──► booting ──► edl ──► fastboot
   ▲  ▲        │  ▲         │        │
   │  │        ▼  │         ▼        ▼
   │  └──── android ◄──── edl_stuck ──► needs_physical
   │           │                         │
   └───────────┴──── 人工物理重启 ◄──────┘
```
允许迁移表见 `core/device_state.py:TRANSITIONS`；非法迁移返回 **409**。
`needs_physical` 只能由人工恢复为 `absent/fastboot/edl`。

## 2. 文件格式

```json
{
 "device_id": "qvanise",
 "state": "fastboot",
 "since": "2026-11-30T09:00:00+0800",
 "last_event": "bootloader",
 "window_seconds": 120,
 "needs_physical": false,
 "heartbeat_ts": 1796000400.0,
 "updated_at": "2026-11-30T09:00:00+0800",
 "events": [
   {"at": "...", "from_state": "absent", "state": "fastboot", "event": "bootloader",
    "window_seconds": null, "needs_physical": false, "source": "adapter"}
 ]
}
```
- `events[]` 保留最近 100 条；`window_seconds` 可表示当前窗口宽度（如 EDL 窗口）。
- 写入必须带心跳（`heartbeat_ts`，epoch 秒）；陈旧判定 = `now - heartbeat_ts > stale_after_s`（默认 120s）。

## 3. 轮次门槛（claim）

`POST /api/devices/<id>/queue/<job>/claim` 与 `POST .../run` 前，服务端检查：

1. `state == fastboot`
2. `needs_physical == false`
3. 状态不 stale（心跳新鲜）
4. `adapter.identify()` 的 serial+vidpid 与 job.identity 一致

不满足 → **409**，job **保持 pending、attempts 不增加、锁不获取**。
`needs_physical`/stale 时返回带 detail 的错误，UI 提示人工恢复。

## 4. 窗口丢失（window_missed）

`RoundRunner` boot 后 `wait_trigger` 返回 `ok=false`/`state=absent`：

- 该轮判 **INCONCLUSIVE（规则 W1）**，result.window_missed=true；
- `attempts+1`；`attempts < 2` → job 回 `pending`（保留重试），否则 `failed`；
- 锁释放、phases 记录 `window_missed`。

## 5. 超时/看护

- 服务启动后后台线程每 5s 执行 `Service.watchdog_once()`：扫描各设备 `device_state.json` 心跳；
  过期则记录 `device_state_stale` 告警（UI 显示 stale）。
- `GET /api/devices/<id>/state` 与 UI 总是基于当前时间计算 `stale/duration_s`，不依赖后台线程。
- `stale` 设备上 claim/run 一律 409，避免“抓窗口”。

## 6. UI

设备页 `/devices/<id>`：
- 状态徽章：fastboot/edl/edl_stuck/android/absent/needs_physical（stale 追加 `(stale)`）；
- `since/duration_s/window_seconds/stale_after_s`；
- `NEEDS_PHYSICAL` 红色告警 + 禁止新轮次提示；stale 黄色提示；
- 状态事件时间线（state@time/event/source）。

## 7. 不变量

- 一台设备同一时刻最多一个锁；锁 TTL 默认 120s、心跳 10s；
- job 状态机只允许 R-S1 迁移（pending→running→…），终态释放锁；
- `post_state != fastboot` → 队列 pause + alert；
- **只有 FASTBOOT 且新鲜、非 needs_physical 才能开始新一轮**；
- 状态写入必须源自 adapter/supervisor（服务不根据一次 USB 枚举猜测状态）。


## 5. device-worker 与 task 的边界

- **device-worker**：只按 USB 判断状态并 `PUT /api/devices/<id>/state`（含复位事件 action）；
  在自动复位前先 `GET /api/devices/<id>/active`，若 `waiting_for_dump=true` 或 `fresh=true`
  说明 task 正在等 dump，**不得** reset 抢 EDL；
- **task 执行器**：claim job → boot → 等 EDL → dump → 解析 run_tag → `POST .../result`
  带 `{run_tag, artifacts[]}`；服务端按 job.run_tag 校验并建 `artifacts/<dev>/<tag>/` 索引；
- worker 不需要上报 boot/dump 事件。


## 6. EDL 职责与 needs_physical

- **device-worker**：负责**一次** EDL dump（2 MiB，记录 size/sha）与 **best-effort reset**；通过 `PUT .../state` 的 `action=edl_dump` / `action=reset_android`（带 job_id、detail）上报，
  服务端写入设备事件时间线与 job phases（`dump_attempts`/`reset_attempts` 各应=1）。
- **task/executor**：只 boot，不 dump/reset。
- worker 失败可上报 `needs_physical=true`：服务端 pause 队列并阻止新 claim；UI 红色“需要人工恢复”，
  人工恢复后由 worker 回写新状态（清 needs_physical）。


## 7. EDL 有界重试与熔断

- **dump ≤2**：仅会话活着重试；Sahara/会话错误立即停（worker 上报 `action=edl_dump_error`，服务端只记录，不重试）。
> **实测事实（2026-11-30）**：Sahara dump 结束后设备通常已丢弃会话，
> `edl reset` 会报 `Sahara error state`；EDL 里 guard autoreset 不复位。
> 因此 reset 只能 best-effort：失败后设备停在 EDL，需**物理断电**
> （`needs_physical`）。不要承诺 reset 次数内一定成功。

- **reset→Android（best-effort）**：dump 后先等 ≤8s 让 dump 工具自己的 final reset 生效；
  仍 EDL 则主动试一次 `edl reset --resetmode=fastboot`，再一次 Sahara kick；
  仍失败 → 等 guard autoreset ≤60s → `needs_physical`（人工断电）。
- **熔断**：连续 2 轮同阶段失败 → `action=breaker_tripped` → 服务端置 `breaker_tripped=true`、`needs_physical=true`、
  pause 队列并阻止新 claim；人工物理恢复后由 worker 回写新状态。
- 服务端字段：`dump_attempts/reset_attempts/reset_target/autoreset_wait_s/needs_physical/recovery_events[]/breaker_tripped`。
