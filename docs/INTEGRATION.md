# plugbench 接入指南

## 1. 设备适配器

在 `devices/<device_id>/adapter.py` 实现 `core.adapter.DeviceAdapter`，可选模块级
`make_adapter(device_dir) -> DeviceAdapter` 或 `Adapter` 类；服务启动时自动发现。
接口：

```python
class DeviceAdapter(ABC):
    def capabilities(self) -> dict            # start_states/ops/channels/steady_state
    def identify(self) -> dict                # {device_id, serial, vidpid, state}
    def prepare(self) -> dict                 # 预检：EDL 残留复位/等 autoreset/needs_physical
    def boot(self, image: Path) -> dict       # 只允许 fastboot boot
    def wait_trigger(self, deadline_s) -> dict
    def collect(self, channels) -> list[Artifact]
    def reset(self, steady_state="fastboot") -> dict
    def verify_post(self) -> dict
    def recover_orphan(self, state) -> dict
```

- 设备 I/O（adb/fastboot/edl）只在 adapter 内；core/queue/judge/round 不直接操作设备。
- 每台设备独立命名空间：`runtime/devices/<device_id>/`。
- claim 前服务用 `adapter.identify()` 与 job.identity（serial+vidpid）比对，不一致 409。

## 2. 结果通道

`core/channels/` 按 job.channels 选择；Phase 1 已实现 `edl_ramcon`、`fastboot_vars`，
`usb_live`/`ufs_log`/`pstore`/`net` 为占位（调用会抛 NotImplementedError）。
adapter 提供 `channel_collect(name, job)` 或 `collect(channels)`。

## 3. parser 与 evidence

parser 为可执行脚本/模块，输入 dump 路径，输出 normalized evidence：

```json
{"markers": {"N01BOOT6.id5": true, "thread_continue": true},
 "boot6_id5": 1, "thread_continue": true, "panic": false,
 "dump": {"ok": true, "size": 2097152, "sha256": "..."},
 "post_state": "fastboot"}
```

J1–J8 由 `core.judge` 按规则表求值；服务端不接受人工 verdict。

## 4. 一轮协议

`core.round.RoundRunner.run(job_id, owner)`：

```
claim(identity 校验) → prepare → boot → wait_trigger(edl_wait_s)
→ collect(channels) → adapter.parse → reset(fastboot) → verify_post → queue.result(自动 verdict)
```

- 复位是队列默认行为；`post_state != fastboot` → 服务自动 pause + alert。
- `device_stuck` → 队列 pause，不碰设备，等人工恢复。
- worker 模式：外部 worker 通过 `/claim`、`/heartbeat`、`/state`、`/result` 回写；
  也可 `POST .../run` 让服务端直接跑一轮（调试/无 worker）。

## 5. 本地开发

```bash
cd ~/ios-prj/plugbench
python3 -m unittest discover -s tests -v     # 核心单测（无真机）
python3 -m core.service --port 8770          # UI: http://127.0.0.1:8770/
```

新增设备：`mkdir devices/foo` + `adapter.py`（可带 `config.yaml`/`parser.py`/`tests.py`），
重启服务即可，数据自动落在 `runtime/devices/foo/`。

## 6. 无真机 mock 演示

仓库自带正式 mock 设备（不会接触硬件，可与 qvanise 共存）：

```bash
cd ~/ios-prj/plugbench
# 一条命令跑完整一轮：enqueue -> mock boot/EDL/dump(2MiB synthetic) -> judge -> tag 索引
python3 tools/mock_demo.py
```

输出示例字段：`job_id / run_tag / status / verdict / reason / summary / artifacts / tag index / tag dir`。
产物落 `artifacts/mock/<run_tag>/`（dump.bin/evidence.json/phase.log），`/runs/<tag>` 可打开详情。

- `devices/mock/adapter.py`：`MockAdapter`（device_id=mock, serial=MOCK-0001, vidpid=1d6b:0001；
  boot 后进入脚本化 booting→EDL，collect 生成 2MiB synthetic RAMCON，在 0x1801F0 写入 job run_tag，
  parse 返回 PASS evidence）；`make_adapter(dir)` 自动被 `load_adapters` 发现。
- 环境变量 `MOCK_EDL_DELAY_S` 可模拟 EDL 延迟（默认 0）。
- 单测：`python3 -m unittest tests.test_mock_device -v`。
