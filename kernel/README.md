# kernel/ — 内核与 BPF（负责人 A）

本目录归 A，B 不改这里；A 也不改 `agent/` 与 `tests/contract/`。唯一交界是 `docs/interface.md`。

## 交付物

1. `kernel/observer/`：eBPF（libbpf 或 aya，不用 bcc）采集 `sched_switch` / `sched_wakeup`，
   计算 runnable latency 分位、PSI、cgroup 用量，输出 1 Hz JSONL，schema 见
   `docs/interface.md` §2，默认落盘 `/var/lib/ace/observations.jsonl`。
2. `kernel/policy_service/`：HTTP over Unix socket（`/run/ace/policy.sock`），实现
   `GET /policies`、`POST /apply`、`GET /status`、`POST /unload`，错误码与四条硬约定见
   `docs/interface.md` §1。
   - **D2 先交 mock**：不真切换，sleep 300 ms 返回 ok。B 拿到 mock 当天就能跑通闭环。
   - **D7 交真实实现**：`apply(scx_simple)`、`apply(scx_rusty)` 可热切换、可回滚。
3. `kernel/scx_ace/`：基于 scx 模板改造的调度器，参数化 slice / 抢占粒度 / 亲和性，
   面向 6.12 kfunc 编写，scx 基线为 v1.0.10（见 `docs/kernel-decision.md`）。
4. `kernel/tests/`：loader 错误分支、切换时序、watchdog fallback 的单测。
5. L2-stock 兼容冒烟：openEuler 24.03-SP3 默认 6.6 内核上
   `make && python3 -m agent.cli run --profile config/profiles/l2-degraded.yaml`
   （或真机指向真实服务），留日志和录屏。

## 当前环境缺口（2026-12-01 更新）

- 数据机已安装并手动启动 `6.12.119`，`/sys/kernel/sched_ext`、BTF、`/dev/kvm`、Docker cgroup v2 正常；
  GRUB 默认仍为 `7.0.0-42-generic`，实验时手动选择 6.12.119，7.0 只保留救援。
- C 的 OVA 已具备 openEuler 24.03-SP3 + 6.12.119 + scx v1.0.10；A 优先复用其 scx 源码/构建脚本。
- **B 数据机 scx 工具链尚未安装**：`scx_simple` / `scx_rusty` / `scx_lavd` / `scx_loader` 均不在 PATH。
  A 需要按 6.12.119 + scx v1.0.10 编译；`pahole` 由 `dwarves` 包提供
  （openEuler 容器里同样用 `dwarves`，Dockerfile 已处理）。
- 2026-12-01 B 侧验证：T0–T5、T7 通过；T6 因上述 scx 工具链和 `/run/ace/policy.sock` 缺失阻塞。
- 安装后先跑：`scx_simple --help`、`scx_loader` 加载/卸载，确认 watchdog 正常。

## 禁止事项

- 不把 scx 二进制与调度器源码放进 `results/`（只放 JSON 与图表）。
- 不改 `agent/` 的决策逻辑；接口不够用时提 PR 改 `docs/interface.md`，B 评估后升版本号。
- 不把赛题 PDF、官方资料提交到公开仓库。


## A3 / D7 交付状态（2026-12-10）

- **A3 observer 实现已加入**：`kernel/observer/` 使用 libbpf CO-RE/BTF 采集 sched_wakeup、sched_switch runnable latency，用户态聚合 1 Hz 指标并写入 `/var/lib/ace/observations.jsonl`。构建与 schema CI 已通过；目标机 BPF attach、cgroup 数据和 Agent validate 仍需在 openEuler 6.12.119 实机完成。
- **D7 policy_service 已合入**：PR #9 已进入 main。后续 P1-0 加固与真机验收脚本在 `feature/d7-p1-real-acceptance` 分支。
- **实机验收状态不能由 CI 替代**：A3 JSONL 校验与 D7 `apply(scx_simple) → apply(scx_rusty) → unload` 必须在目标机执行并留存日志；未执行前标记 BLOCKED。
