# plugbench HTTP API

启动：

```bash
cd ~/ios-prj/plugbench
python3 -m core.service --root ~/ios-prj/plugbench --host 127.0.0.1 --port 8770
```

设备适配器从 `devices/<device_id>/adapter.py` 自动发现（`make_adapter(dir)` 或 `Adapter()`）；
每个设备独立数据目录 `runtime/devices/<device_id>/`（queue.json / device.lock / jobs/）。
UI：`GET /`（设备选择）、`GET /devices/<device_id>`（队列卡片/锁/时间线/verdict/artifacts）。

## Endpoints

| method | path | 说明 |
|---|---|---|
| GET | `/api/devices` | 设备列表（含 state/serial/vidpid/stats/lock） |
| GET | `/api/devices/{id}` | 设备详情 + 队列 |
| GET | `/api/devices/{id}/queue` | 队列视图（jobs/lock/paused/stats） |
| GET | `/api/devices/{id}/queue/{job_id}` | `{job, verdict, reason, summary, evidence, artifacts[]}` |
| GET | `/api/devices/{id}/lock` | 锁元数据 |
| POST | `/api/devices/{id}/queue/enqueue` | 入队 |
| POST | `/api/devices/{id}/queue/{job_id}/claim` | `{"owner","ttl_s"}`；claim 前比对 serial+vidpid，不一致 409 identity_mismatch |
| POST | `/api/devices/{id}/queue/{job_id}/heartbeat` | `{"owner"}` |
| POST | `/api/devices/{id}/queue/{job_id}/result` | `{"owner","status","result":{...}}`，服务端按 J1–J8 算 verdict/reason/summary |
| POST | `/api/devices/{id}/queue/{job_id}/state` | 中间回写 `preflight_state/post_state/recovery_events` |
| POST | `/api/devices/{id}/queue/{job_id}/cancel` | 仅 pending |
| POST | `/api/devices/{id}/queue/{job_id}/run` | 服务端用 adapter 执行一轮（调试/无 worker 时） |
| POST | `/api/devices/{id}/control/pause|unpause` | `{"reason"}` |
| POST | `/api/devices/{id}/lock/release` | `{"owner","job_id"}` |

## Job 入队字段

```json
{
  "line": "A|B", "agent": "...", "source": "test/提交人",
  "question": "本轮要回答的问题", "goal": "目标", "notes": "...",
  "priority": 20, "run_tag": "0x6b0cb6c6",
  "image": "/abs/path/wrapped/nt01-mu-guard.host-only.img",
  "image_sha256": "可选，服务端会计算比对",
  "parser": "/abs/path/parser.py 可选",
  "expected": {"markers": ["N01BOOT6.id5", "thread_continue"], "must_absent": []},
  "channels": ["edl_ramcon"], "timeout_s": 300, "edl_wait_s": 180,
  "debug_wdt": "10000/15000 可选"
}
```

- 优先级分层：0–9 urgent、10–19 A、20–29 B、50 normal；范围 0–99。
- **P1** 队列顺序 `[running] + [pending priority asc, created_at FIFO]`；
- **P2** 只能插 pending，不打断 running；
- **P3** 无 hard preempt：`preempt`/abort 字段 → 400。
- 输入校验：sha、run_tag `0x`+8hex 唯一、line A/B、timeout 1–900、edl_wait_s 30–300、parser 存在、WDT 30/45（debug 需显式）。

## verdict（服务端自动计算，不接受人工输入）

- J1 dump 失败/非 2 MiB/post_state≠fastboot → **ERROR**
- J2 parser 缺失/崩溃/无 evidence → **INCONCLUSIVE**
- J3 全部 expected.markers 命中且 must_absent 无 → **PASS**
- J4 全部未命中 → **FAIL**；J5 部分 → **INCONCLUSIVE**
- J6 B 线 boot6_id5/thread_continue；J7 A 线 A3KB/A3BS；J8 panic 未允许 → **FAIL**

`GET /queue/{id}` 的 `summary` 固定字段：`markers_found`、`panic`、`edl_delay_s`、`post_state`、`dump{size,sha256}`；
`artifacts[]` = `{name,path,sha256,size,kind}`，kind ∈ ramcon|log|evidence|dump。

## curl 示例

```bash
BASE=http://127.0.0.1:8770/api/devices/mockA
curl -s $BASE/queue | python3 -m json.tool
curl -s -X POST $BASE/queue/enqueue -H 'Content-Type: application/json' -d '{
  "line":"B","agent":"tester","image":"/abs/wrapped.img","run_tag":"0xdeadbe01",
  "expected":{"markers":["N01BOOT6.id5","thread_continue"]},"edl_wait_s":260}'
curl -s -X POST $BASE/queue/<job-id>/claim -H 'Content-Type: application/json' -d '{"owner":"worker"}'
curl -s -X POST $BASE/queue/<job-id>/heartbeat -H 'Content-Type: application/json' -d '{"owner":"worker"}'
curl -s -X POST $BASE/queue/<job-id>/result -H 'Content-Type: application/json' -d '{
  "owner":"worker","status":"done","result":{
    "post_state":"fastboot","edl_delay_s":12,
    "dump":{"ok":true,"size":2097152,"sha256":"..."},
    "evidence":{"markers":{"N01BOOT6.id5":true,"thread_continue":true},
                "boot6_id5":1,"thread_continue":true,"panic":false},
    "artifacts":["runtime/devices/mockA/jobs/<job-id>/RAMCON.BIN"]}}'
```

## 活跃轮次（device-worker 用）

`GET /api/devices/{id}/active` → 判断是否有 task 正在等 dump（避免 worker 误 reset 抢 EDL）：

```json
{"device_id":"qvanise","job_id":"q-...","lock_owner":"task/runner",
 "heartbeat_at":"...","fresh":true,"waiting_for_dump":true,
 "state":"running","run_tag":"0x6b0cb6c6","phases":[...]}
```
- `job_id=null`/`waiting_for_dump=false` 时 worker 可安全复位/等待；
- `fresh=false` 表示锁心跳已过期，worker 可按锁 TTL 回收策略处理。

UI 设备页同时显示“活跃轮次 / waiting_for_dump”。

## 统一 run_tag 存储

`artifacts/<device_id>/<run_tag>/`：`dump.bin`、`evidence.json`、`phase.log` + 原始 artifacts；
索引 `runtime/tags.json`：`tag → {device_id, job_id, artifacts[], created_at, verdict, summary, tag_mismatch}`。

- `GET /api/devices/{id}/runs/{tag}` → 该设备的 tag 详情；
- `GET /api/runs?device=&tag=` → 按 tag/设备查询（不论哪个 task 执行）；
- `GET /runs/{tag}` → run 详情 HTML（dump/evidence/phases/verdict）。

### result 的 run_tag 校验

`POST .../queue/{id}/result` body 里 `result.run_tag`（task 从 dump 解析）必须等于 `job.run_tag`：

- 一致：artifacts 落到 `artifacts/<device>/<tag>/` 并建索引；
- 不一致：job `verdict=INCONCLUSIVE`、`reason` 含 `T1 run_tag 不一致`、`tag_mismatch=true`，UI/详情可见。

## device-worker 边界

worker 只回写设备状态事件与复位事件（`PUT .../state`），**不上报 boot/dump**；
boot/dump/解析由 task 执行器负责，result 里带 `run_tag` 与 artifacts。

## EDL 职责：worker 一次 dump + 一次 reset（task 只 boot）

device-worker 通过 `PUT /api/devices/<id>/state` 上报 EDL 处理事件（带 job_id 时服务端同时写 job phases）：

```json
{"state":"edl","event":"dump_done","action":"edl_dump","job_id":"q-...",
 "detail":{"size":2097152,"sha256":"...","duration_s":3.5}}
{"state":"android","event":"reset_done","action":"reset_android","job_id":"q-...",
 "detail":{"result":"ok","duration_s":1.2}}
{"state":"needs_physical","event":"needs_physical","action":"notify",
 "needs_physical":true,"detail":{"reason":"..."}}
```

job 字段（result 也可回写）：

> **reset 是 best-effort**：dump 完成后设备常已丢弃 Sahara 会话，reset 可能
> 全部失败；此时设备停在 EDL，只能物理断电（`needs_physical`）。不要依赖
> reset_attempts 成功来保证设备回到 Android。

- `dump_attempts`（上限 2）、`reset_attempts`（best-effort，可能全失败）、`reset_target="android"`
- `last_dump{sha256,size,duration_s}`、`last_reset{result,duration_s}`
- `needs_physical`：为 true 时服务端 **pause 队列并阻止新 claim（409）**；UI 红色“需要人工恢复”

UI 设备页“最近 EDL 处理”显示 dump sha/大小/耗时与 reset→android 结果/耗时；job 卡片显示 attempts/target。

## EDL 有界重试策略（worker 实现，服务端记录）

| 阶段 | 上限 | 规则 |
|---|---|---|
| dump | ≤2 次 | 仅 EDL 会话活着才重试；Sahara/会话错误 → 立即停（上报 `action=edl_dump_error`） |
| reset→android | ≤3 次 | 间隔 3–5s；失败先 `action=autoreset_wait`（≤180s）再试 |
| autoreset 等待 | ≤180s | 记录 `autoreset_wait_s` |
| 熔断 | 连续 2 轮同阶段失败 | 上报 `action=breaker_tripped` → `breaker_tripped=true`、`needs_physical=true`、队列 pause |

job 字段：`dump_attempts`(≤2)、`reset_attempts`(≤3)、`reset_target="android"`、`autoreset_wait_s`、
`needs_physical`、`recovery_events[]`、`breaker_tripped`、`last_dump{sha256,size,duration_s}`、`last_reset{result,duration_s}`。
worker 事件 detail 可带 `attempt/session_alive/error/result/duration_s/stage/rounds`；服务端写入
设备事件时间线与 job phases。`needs_physical`/`breaker_tripped` → 阻止新 claim（409）+ UI 红色告警。
