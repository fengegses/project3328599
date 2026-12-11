# eval/ — 评测与数据交付

版本：2026-12-11；依据 `docs/methodology.md` v0.2 与 Issue #12。

本目录负责 workload 执行、原始数据整理、统计汇总和图表生成。性能结论必须来自可追溯的 `measured=true` 原始数据；skeleton 占位数据不得进入报告。

## 1. 环境分层与数据边界

| 环境 | 目标环境 | 用途 | 数据用途 |
| --- | --- | --- | --- |
| L1 | Docker：Ubuntu 26.04 宿主 + openEuler 24.03 用户态 | Agent 功能闭环、契约与异常路径 | 趋势参考 |
| L2-bare | openEuler 24.03-SP3 + Linux 6.12.119 裸机 | 三基线性能、真实 sched_ext、主数据采集 | **主数据唯一来源** |
| L2-vm | openEuler 24.03-SP3 + Linux 6.12.119 OVA | 联调预演、三类 workload 冒烟 | 趋势参考 |
| L2-stock | openEuler 24.03-SP3 原生 6.6 | E_NOT_SUPPORTED 与降级兼容 | 兼容性证据 |
| L3 | Ubuntu 26.04 + Linux 6.12.119 | 跨发行版单 workload smoke | 附录 |

L2-bare 的 CPU 拓扑、P-core cpuset、governor、turbo、SwapUsed 和 scx 版本必须以数据机现场采集为准。不得把其他机器的 0-15 直接复制到 L2-bare。L2-vm、L3 的数据不得替代 L2-bare 主数据。

## 2. 交付物与实际指标

- `workloads/`：`latency.sh`、`throughput.sh`、`mixed.sh` 及对应 Python runner。
- `run_all.sh`：统一入口。每个 rep 顺序执行 latency、throughput、mixed；当前没有单 workload 选择参数。
- `summarize.py`：生成环境指纹、合并每轮结果、计算 median / IQR。
- `plots/make_plots.py`：从 `summary.json` 生成图表；非 measured 结果不出图。
- `README-运行说明.md`：环境准备、测试步骤、证据与验收说明。

| workload | 实现 | 当前代码实际输出 |
| --- | --- | --- |
| latency | nginx + wrk2（默认 2500 rps、8 threads、64 connections） | `p50_us`、`p99_us`、`p999_us`、`timeout_rate`、`requests` |
| throughput | 固定源码树 make 并行编译 | `duration_s`、`cpu_util`、`jobs` |
| mixed | sysbench CPU + redis-benchmark | `redis_p50_us`、`throughput_eps`、`ctx_switch_count` |

注意：mixed runner 当前输出 `redis_p50_us`，不是 p99，不得把 p50 写成 p99。throughput runner 默认 jobs 来自 Python 可见 CPU 数，正式采集前须核对它与固定的 P-core 并行度是否一致；不一致时先修正 runner 并重跑。

## 3. 统一入口与参数

~~~bash
./eval/run_all.sh \
  --profile l2 \
  --baseline a \
  --mode real \
  --reps 5 \
  --cpuset "$P_CPUSET"
~~~

| 参数 | 含义 |
| --- | --- |
| `--profile l1/l2/l3` | 结果元数据标签；l2 可用于 L2-bare 或 L2-vm，实际环境类型须另行记录 |
| `--baseline a/b/c` | A=原生 EEVDF；B=固定 scx_rusty；C=openEuler 6.6 原生 EEVDF |
| `--adaptive` | 检查 policy_service socket 并读取 Agent 摘要；不会自行启动 Agent |
| `--reps N` | 重复轮数；正式矩阵为 5 |
| `--mode skeleton/real` | skeleton 生成占位数据；real 才执行负载 |
| `--cpuset LIST` | 现场确认的绑核集合；正式测试必须显式传入 |
| `--duration SEC` / `--warmup SEC` | 稳态时长默认 60 秒、预热默认 10 秒 |

每个 rep 都执行三类 workload。脚本不会自动启动 nginx、Redis、scheduler 或 Agent，必须按运行说明预先准备。

## 4. 结果目录

~~~text
results/<YYYYMMDD>-<profile>-b<baseline>-<timestamp>/
├── env-fingerprint.json
├── parts/rep-<N>-{latency,throughput,mixed}.json
├── raw/rep-<N>.json
├── summary.json
├── latency.png
├── throughput.png
└── switch.png
~~~

- `env-fingerprint.json`：内核、发行版、CPU 拓扑、BTF、sched_ext、governor、turbo、scx 版本、profile、baseline、cpuset 等。
- `parts/`：每轮每个 workload 的原始结果；`raw/rep-N.json`：该轮三类负载的合并结果。
- `summary.json`：测量状态、预期/实际轮数、各指标 median / IQR、固定变量状态和自适应摘要字段。
- 当前 runner 不生成 `summary.csv`。
- fingerprint schema 不自动区分 L2-bare 与 L2-vm；必须在 Issue #12 或结果回执中另记环境类型。

## 5. 数据真实性与验收

1. `mode=skeleton` 全部 `measured=false`，仅验证流程，不得进入报告。
2. `mode=real` 依赖缺失或负载失败时应非零退出，不得手工补值。
3. 正式五轮须核对 `reps_found == reps_expected == 5`，且结果目录包含 fingerprint、raw、summary。
4. 同时核对 `status=measured`、`measured=true`、`fixed_vars.applied`，并复核 kernel、distro、cpuset、governor、turbo。
5. 自适应的 switch_count、degradation_rate、degraded、failed 只从 `agent-summary.json` 读取；缺失时为 null，不得推算。
6. `run_all.sh --adaptive` 只检查 `/run/ace/policy.sock`，不会启动 Agent。须按 `docs/interface.md` §6.2 单独运行 Agent，并把摘要放在本次结果目录根部或 `run-01/`。
7. 可入报告的自适应轮次须满足 `degraded=false`、`failed=0`、`validate decisions` 退出码为 0；rollbacks 大于 0 时需说明。
8. 所有项目记录 PASS / FAIL / BLOCKED、命令、关键输出和日志路径。未执行项写 BLOCKED。

## 6. 三基线与角色

- **A**：L2-bare openEuler 24.03-SP3 + 6.12.119，sched_ext 不加载，原生 EEVDF。
- **B**：同一台 L2-bare 数据机固定 scx_rusty，全程不切换。
- **C**：L2-stock openEuler 24.03-SP3 原生 6.6 EEVDF，仅作兼容性对照，不进入主性能结论。
- **Adaptive**：L2-bare 上 Agent + policy_service 自适应切换，单独保留 Agent 摘要和 decisions 日志。

角色边界按 Issue #12：C 负责 L2-bare 主数据、L2-vm 预演、采集与报告；A 负责 scx、A3 observer、D7 和内核问题；B 负责 L1、Agent 契约/单测、validate/replay 与证据审计。

仓库 `results/` 当前只有 `.gitkeep`，尚无已提交的正式测量结果；不得据此声称性能矩阵已完成。
