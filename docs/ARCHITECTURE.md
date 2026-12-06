# plugbench — 通用单轮测试台（独立仓库）

设备无关的“单轮测试”框架：**输入 → 执行/恢复 → 判定 → 改状态**，每台设备用适配器插件接入。
本仓库是独立仓库（新），**不与旧 autotest-workbench 共享代码/数据**，旧仓库冻结归档。

## 目标

- 任意设备（qvanise/gauguin/未来设备）用同一套队列、规则、UI；
- 设备数据强隔离：一台设备的队列/锁/产物/日志绝不能串到另一台；
- 前端可用、好看（见 §6 决策）；
- B 线等调试任务通过队列独立跑，不影响其它线的移植进度。

## 目录

```
core/                # 设备无关
  service.py         # 队列服务（HTTP API/UI/锁/优先级）
  queue.py           # job 状态机、优先级、lock/TTL
  round.py           # 四段协议编排
  judge.py           # J1–J8 判定（只吃 normalized evidence）
  artifacts.py       # 产物索引 {name,path,sha256,size,kind}
  channels/          # 结果采集插件
    edl_ramcon.py usb_live.py ufs_log.py fastboot_vars.py pstore.py net.py
  parsers/           # 标记协议解析插件（a2/a3/b4…）
devices/
  <device_id>/
    adapter.py       # DeviceAdapter 实现
    parser.py        # 该设备标记解析
    config.yaml      # serial/vidpid/稳态/超时/WDT/结果通道能力
    tests.py         # mock 单测
web/                 # 服务端模板 + 静态 CSS（Phase 1）；Phase 2 可加 Vue
docs/                # API / 接入 / 规则 / 适配器开发指南
tests/               # 核心单测（不依赖真机）
runtime/devices/<device_id>/   # 每设备独立数据（queue.json/lock/jobs/logs）
```

## DeviceAdapter 接口

```python
class DeviceAdapter(ABC):
    def capabilities(self) -> dict: ...      # start_states, ops, channels, steady_state
    def identify(self) -> dict: ...          # {device_id, serial, vidpid, state}
    def prepare(self) -> dict: ...           # 预检：EDL 残留复位/等待 autoreset/needs_physical
    def boot(self, image: Path) -> dict: ... # fastboot boot only
    def wait_trigger(self, deadline: float) -> dict:  # 等 EDL/其它触发态
    def collect(self, channels: list[str]) -> list[Artifact]: ...
    def reset(self, steady_state: str) -> dict: ...   # 无条件复位，必须验证
    def verify_post(self) -> dict: ...
    def recover_orphan(self, state: str) -> dict: ... # 白名单恢复；冷 EDL 支持等待 autoreset
```

## 硬性规则（继承并强化）

- 白名单：`fastboot boot`、单次 EDL RAMCON dump、`edl reset --resetmode=fastboot`；禁 flash/erase/分区/loader（除设备适配器 config 显式声明的复位 loader，且只允许 reset）；
- 看门狗 30/45s 不可放松（debug 短 WDT 需 job 显式标记）；
> **实测事实（2026-11-30）**：EDL dump 结束后 Sahara 会话通常已断，
> `edl reset --resetmode=fastboot` 无 loader 无法重连（Sahara error state）；
> reset 只是 best-effort，失败时设备停在 EDL，需物理断电。

- 复位目标：轮次前 fastboot；EDL 后 best-effort 回 Android，失败即 `needs_physical`；
- 每轮四条产物：dump/日志/evidence/result（sha 可追溯）。

## 设备数据隔离（强制）

- 所有路径按 `device_id` 命名空间：`runtime/devices/<device_id>/`；
- job/锁/日志/产物都带 `device_id` 与设备身份（serial+vidpid）；
- 服务端校验：claim 前比对 USB 实际身份 vs job.device_id，不一致 → 拒绝（409 identity_mismatch）；
- 一设备一把锁，互不影响；
- UI 顶部设备选择器，切换只显示该设备数据；
- 单测：构造两台 mock 设备，验证数据/锁/产物完全隔离。

## 前端决策

- **Phase 1（先做）**：服务端渲染 HTML + 静态 CSS（无 npm 构建依赖），做出清晰好看的队列/设备面板（卡片式、状态色、阶段时间线、verdict 徽章、artifact 列表）；
- **Phase 2（可选）**：如需更强交互，再引入 Vue 3 + Vite（独立 `web/spa/`，构建产物由服务托管）；核心 API 已 JSON 化，切换无后端改动。
- 不引入重型前端框架到 Phase 1，避免测试台部署依赖 node 环境。

## 迁移策略

- 不做历史兼容/数据迁移；`runtime/` 全新开始；
- 旧 `autotest-workbench` 保留只读归档（不再作为执行入口）；
- 现有 qvanise 行为在 adapter 中复刻（包含冷 EDL 等待 autoreset 的恢复路径）。
