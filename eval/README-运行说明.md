# 评测线执行说明（L2-bare 主数据）

版本：2026-12-11。依据 `docs/methodology.md` v0.2、`docs/interface.md` v0.2 与 Issue #12。任何未执行的步骤均标记 BLOCKED，不得用模拟结果代替实测。

## 0. 环境边界

| 环境 | 系统 | 用途 | 结果等级 |
| --- | --- | --- | --- |
| L2-bare | openEuler 24.03-SP3 + Linux 6.12.119 裸机 | 正式三基线与自适应主数据、D7/A3 真机验收 | 主数据 |
| L2-vm | openEuler 24.03-SP3 + Linux 6.12.119 OVA | 预演、三类 workload 冒烟 | 趋势参考 |
| L2-stock | openEuler 24.03-SP3 原生 6.6 | E_NOT_SUPPORTED 与降级兼容 | 兼容性证据 |
| L3 | Ubuntu 26.04 + Linux 6.12.119 | 单 workload × 1 次跨发行版 smoke | 附录 |
| L1 | Docker（由 B 维护） | 功能闭环与契约测试 | 趋势参考 |

主性能数据只能来自 C 的 L2-bare 裸机。L2-vm、L3 不能替代 L2-bare。若 L2-bare 未就绪，Issue #12 对应项标记 BLOCKED 并说明原因。

## 1. 执行前确认：数据机指纹

在目标机执行并保存完整输出：

~~~bash
date -Is
cat /etc/os-release
uname -r
lscpu -e=CPU,CORE,SOCKET,MAXMHZ,MINMHZ
lscpu
nproc
free -h
grep -E 'MemAvailable|SwapTotal|SwapFree' /proc/meminfo
swapon --show
taskset -pc "$$"
cpupower frequency-info
cat /sys/devices/system/cpu/intel_pstate/no_turbo 2>/dev/null || true
cat /sys/kernel/sched_ext/state 2>/dev/null || true
test -r /sys/kernel/btf/vmlinux && echo BTF_OK || echo BTF_MISSING
command -v scx_simple || true
command -v scx_rusty || true
~~~

L2-bare 预期：openEuler 24.03-SP3、内核 6.12.119（可带发行版后缀）、BTF 可读、cgroup v2 可用、sched_ext 初始状态 disabled，且具备 scx_simple 与 scx_rusty。把 CPU 型号、逻辑 CPU 数、物理核/线程拓扑、内存、Swap、governor、turbo、scx 版本写入 Issue #12。

## 2. 绑核与固定变量

**禁止照抄其他机器的 0-15。** 先用 lscpu 与 thread_siblings_list 确认本机 P-core 对应的逻辑 CPU：

~~~bash
lscpu -e=CPU,CORE,SOCKET,MAXMHZ,MINMHZ
for f in /sys/devices/system/cpu/cpu*/topology/thread_siblings_list; do
  printf '%s: ' "$f"; cat "$f"
done
~~~

按现场拓扑确定 P-core 逻辑 CPU 列表，再设置：

~~~bash
export P_CPUSET='填写本机确认后的 P-core 逻辑 CPU 列表'
echo "P_CPUSET=$P_CPUSET"
taskset -c "$P_CPUSET" true
~~~

workload、Agent、observer、policy_service 必须使用同一集合；绑核集合改变后，整组 A/B/adaptive 基线必须重跑。

~~~bash
sudo cpupower frequency-set -g performance
cpupower frequency-info
cat /sys/devices/system/cpu/intel_pstate/no_turbo 2>/dev/null || true
grep -E 'MemAvailable|SwapTotal|SwapFree' /proc/meminfo
swapon --show
~~~

要求：governor=performance、Turbo 关闭、SwapUsed=0、空闲内存保留 4–6 GiB，并记录散热/温度。若 cpufreq 不存在或无法关闭 Turbo，记录原因并标记 BLOCKED/待确认；不能只凭 runner 的 fixed_vars.applied=true 判定全部固定变量合格。

## 3. workload 依赖与准备

| 负载 | 依赖 | 前置条件 |
| --- | --- | --- |
| latency | nginx、wrk2 | nginx 在 127.0.0.1:80 监听；wrk2 支持 -R 和 --latency |
| throughput | gcc、make、Python 3 | 固定源码树存在，默认 /usr/src/ace-build-tree |
| mixed | sysbench、redis-server、redis-benchmark | Redis 在 127.0.0.1:6379 监听 |

L2-bare 使用 openEuler 的 dnf/启用软件源安装依赖；不要把 L3 Ubuntu 的 apt 命令直接用于 openEuler。包名以目标机实际启用的软件源为准，安装后确认 nginx、wrk2、sysbench、redis-server、redis-benchmark、gcc、make、python3 均可执行。

L3 Ubuntu 附录环境可使用：

~~~bash
sudo apt update
sudo apt install -y build-essential make gcc git jq bc \
  nginx sysbench redis-server redis-tools sysstat \
  linux-tools-common linux-tools-generic python3-matplotlib fonts-wqy-zenhei
~~~

### 3.1 wrk2

~~~bash
cd /tmp
git clone https://github.com/giltene/wrk2.git
cd wrk2
make -j"$(nproc)"
sudo cp wrk /usr/local/bin/wrk2
wrk2 --version
~~~

若缺少 OpenSSL/zlib 开发头文件：Ubuntu 安装 libssl-dev、zlib1g-dev；openEuler 按启用仓库安装 openssl-devel、zlib-devel 后重新编译。

### 3.2 throughput 固定源码树

默认目录 /usr/src/ace-build-tree，可用 ACE_BUILD_TREE 指定。目录不存在或没有 Makefile 时，runner 会以 E_SRCTREE 失败，不会跳过该负载。

~~~bash
sudo mkdir -p /usr/src/ace-build-tree
sudo chown "$USER":"$(id -gn)" /usr/src/ace-build-tree
cd /usr/src/ace-build-tree
python3 - <<'PY'
N = 200
for idx in range(N):
    parts = ['#include <stdio.h>', '#include <math.h>', '']
    for k in range(120):
        parts.append('double g%d_%d(double x) { volatile double s=0; '
                     'for(int i=0;i<200;i++) s += sin(x*i)*cos(x+i); return s; }' % (idx, k))
    parts.append('int main(void) { volatile double t=0;')
    for k in range(120):
        parts.append('  t += g%d_%d(t);' % (idx, k))
    parts.append('  printf("%f\\n", t); return 0; }')
    open('unit_%03d.c' % idx, 'w').write('\\n'.join(parts) + '\\n')
objs = ' '.join('unit_%03d.o' % i for i in range(N))
makefile = ('CC ?= gcc\\nCFLAGS ?= -O0\\nOBJS = ' + objs +
            '\\n\\nall: $(OBJS)\\n\\n%.o: %.c\\n\\t$(CC) $(CFLAGS) -c $< -o $@\\n')
open('Makefile', 'w').write(makefile)
PY
make -j"$(nproc)"
make clean
~~~

源码树、gcc 版本和 jobs 必须在整组实验中保持一致。当前 throughput runner 默认 jobs 来自 multiprocessing.cpu_count()，不一定等于 P_CPUSET 中 CPU 数量；正式跑测前核对 stdout 中的 jobs=，不一致时先修正 runner/记录 Issue，不得把 cpuset 数量误写成 jobs。

## 4. P1-0：A3 / D7 真机前置验收

### 4.1 A3 observer

按 kernel/observer/README.md 构建、安装并启动：

~~~bash
make -C kernel/observer clean all
sudo make -C kernel/observer install
sudo systemctl daemon-reload
sudo systemctl enable --now ace-observer
sudo systemctl status ace-observer --no-pager
~~~

等待至少 30 秒后检查：

~~~bash
wc -l /var/lib/ace/observations.jsonl
tail -n 3 /var/lib/ace/observations.jsonl
python3 -m agent.cli validate observations /var/lib/ace/observations.jsonl
~~~

要求：约 30 秒新增约 30 行、window_ms=1000、ts 严格递增、校验退出码 0。cgroups 必须非空；若目标 cgroup 不可用，记录明确原因，不能写成 cgroup 观测已通过。

### 4.2 D7 真实调度器

先确认两个二进制都存在，且 /sys/kernel/sched_ext/state 初始为 disabled。不得在已有其他 scheduler owner 时接管。

~~~bash
command -v scx_simple
command -v scx_rusty
~~~

终端 A 启动真实 policy_service：

~~~bash
SCX_BIN_DIR="$(dirname "$(command -v scx_simple)")"
test -x "$SCX_BIN_DIR/scx_rusty"
sudo ACE_ENABLE_REAL_SCX=1 \
  ACE_EXPECTED_KERNEL=6.12.119 \
  SCX_BIN_DIR="$SCX_BIN_DIR" \
  bash kernel/policy_service/run-scx.sh
~~~

终端 B 执行验收：

~~~bash
SCX_BIN_DIR="$(dirname "$(command -v scx_simple)")"
sudo ACE_ENABLE_REAL_SCX=1 \
  ACE_EXPECTED_KERNEL=6.12.119 \
  SCX_BIN_DIR="$SCX_BIN_DIR" \
  bash kernel/policy_service/verify-d7-real.sh
~~~

脚本检查 /policies、apply(scx_simple)、apply(scx_rusty)、unload，并核对 /status 与 sched_ext sysfs。证据默认写入 /var/log/ace/d7-acceptance/<UTC 时间戳>/。只有脚本最后输出 PASS: D7 real sched_ext P1-0 sequence 才能标记 D7 真机 PASS。

### 4.3 Agent D7 70 窗口联调

config/profiles/l3-d7.yaml 默认 cpuset=0-15 是既有开发机配置，不保证适用于 C 的数据机。先复制到本地临时文件并把 cpuset 改为现场确认的 P_CPUSET，不要提交成全队默认值：

~~~bash
cp config/profiles/l3-d7.yaml /tmp/l3-d7-local.yaml
# 编辑临时文件中的 cpuset 为本机 P_CPUSET
mkdir -p results/p1-0
python3 -m agent.cli run \
  --profile /tmp/l3-d7-local.yaml \
  --steps 70 --interval 1 \
  --log results/p1-0/decisions.jsonl \
  --summary-json results/p1-0/agent-summary.json \
  --quiet
python3 -m agent.cli validate decisions results/p1-0/decisions.jsonl
~~~

要求：摘要 failed=0、degraded=false，决策日志校验退出码 0；核对 policy_to、apply.switch_ms 与 /status 的 ops/state/fallback。Mock/CI 不能替代真机证据。

## 5. 功能回归与三档冒烟

按 Issue #12 记录命令、退出码、关键输出和日志路径：

~~~bash
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s kernel/policy_service/tests -v
python3 -m unittest tests.contract.test_backend -v
ACE_POLICY_SOCK=/run/ace/policy.sock \
  python3 -m unittest tests.contract.test_backend -v
~~~

- L1/Docker：引用 B 已通过的结果，不重复跑完整矩阵。
- L2-vm：三类 workload 各 1 次 real smoke，仅记录趋势。
- L2-bare：P1-0 前置条件满足后执行 1 次 smoke；要求 failed=0、degraded=false。
- L2-stock：在 openEuler 原生 6.6 验证 E_NOT_SUPPORTED，l2-degraded 正常退出并记录 degraded=true；没有 6.6 环境时由 A 承接。

run_all.sh 每次都会跑 latency、throughput、mixed 三类 workload；当前不支持只选其中一类。

## 6. 正式性能矩阵（只在 L2-bare）

确认数据机指纹、P-core cpuset、governor、Turbo、Swap、内存余量和散热条件已记录。启动并检查 nginx、Redis；测试期间关闭 IDE、浏览器、VM、Docker build 等其他重负载。

每条命令都执行三类 workload；每个 rep 包含 latency、throughput、mixed。正式轮数为 5。

~~~bash
# A：原生 EEVDF；运行前确认 sched_ext state=disabled
./eval/run_all.sh --profile l2 --baseline a --mode real --reps 5 --cpuset "$P_CPUSET"

# B：固定 scx_rusty；按 kernel/policy_service/D7.md 加载并保持不切换
./eval/run_all.sh --profile l2 --baseline b --mode real --reps 5 --cpuset "$P_CPUSET"

# C：仅在 L2-stock（openEuler 原生 6.6）执行，作兼容性对照
./eval/run_all.sh --profile l2 --baseline c --mode real --reps 5 --cpuset "$P_CPUSET"
~~~

B 结束后按 D7 文档卸载本服务启动的 scheduler。C 必须在 6.6 环境执行，不得在 6.12 上用 baseline c 伪装 6.6。

### 自适应运行说明

~~~bash
ACE_POLICY_SOCK=/run/ace/policy.sock \
  ./eval/run_all.sh --profile l2 --baseline b --adaptive \
  --mode real --reps 5 --cpuset "$P_CPUSET"
~~~

当前 run_all.sh --adaptive 只检查 Unix socket，不会启动 Agent，也不会自动生成 agent-summary.json。须按 docs/interface.md §6.2 单独运行 Agent，并将摘要放在本次结果目录根部或 run-01/。若缺失，switch_count、degraded、failed 等字段为 null，不能声称自适应指标已验收。正式 adaptive 的 Agent/workload 并行时序和轮次须由团队在 Issue #12 明确；单独 70 窗口 D7 smoke 不等于完整性能矩阵。

## 7. L3 跨发行版附录（仅 1 workload × 1 次）

L3 Ubuntu 只由 B 做一个 workload 的一次 smoke，标注“L3 跨发行版附录”，不跑 45 轮矩阵、不进入主结论。以下以 latency 为例；若团队另行指定 workload，以 Issue #12 为准。

~~~bash
SMOKE_DIR="results/l3-smoke-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$SMOKE_DIR/parts"
python3 eval/summarize.py fingerprint \
  --out "$SMOKE_DIR/env-fingerprint.json" \
  --profile l3 --baseline a --reps 1 --mode real --cpuset "$P_CPUSET"
bash eval/workloads/latency.sh \
  --out "$SMOKE_DIR/parts/rep-1-latency.json" \
  --rep 1 --profile l3 --baseline a --mode real \
  --duration 60 --warmup 10 --cpuset "$P_CPUSET"
~~~

该单 workload smoke 不生成完整 raw/rep-1.json 或正式 summary.json，不得当作完整矩阵结果。

## 8. 结果回传与核对

run_all.sh 输出目录包含 env-fingerprint.json、parts/、raw/、summary.json 和实际生成的 PNG。回传前执行：

~~~bash
D="<替换为 run_all.sh 打印的本次结果目录>"
python3 - "$D" <<'PY'
import json, os, sys
d = sys.argv[1]
fp = json.load(open(os.path.join(d, "env-fingerprint.json"), encoding="utf-8"))
sm = json.load(open(os.path.join(d, "summary.json"), encoding="utf-8"))
print("kernel =", fp.get("kernel"))
print("distro =", fp.get("distro"))
print("cpuset =", fp.get("cpuset"))
print("governor(before runner) =", fp.get("cpu_governor"))
print("turbo(before runner) =", fp.get("cpu_turbo"))
print("fixed_vars =", sm.get("fixed_vars"))
print("measured/status =", sm.get("measured"), sm.get("status"))
print("reps =", sm.get("reps_found"), "/", sm.get("reps_expected"))
print("metrics =", sorted(sm.get("metrics", {})))
PY
~~~

正式五轮须 reps_found=5 且 reps_expected=5；同时手工核对 SwapUsed=0、实际 cpuset、governor、Turbo、CPU 型号和环境类型。fingerprint 在 runner 开始时采集，summary.fixed_vars 是 runner 尝试设置变量后的状态，两者要结合判断。

只提交必要 JSON 和图表；不提交 OVA/qcow2、二进制、JSONL 长日志或大体积原始日志。证据目录留在目标机，并在 Issue 记录路径。

## 9. Issue #12 状态回执模板

| 项目 | 初始状态 | 证据 |
| --- | --- | --- |
| 数据机指纹 | BLOCKED | lscpu / free / cpupower / uname -r |
| A3 observer | BLOCKED | JSONL 行数 + validate observations |
| D7 simple→rusty→unload | BLOCKED | verify-d7-real.sh 输出与 evidence 目录 |
| Agent 70 窗口 | BLOCKED | agent-summary.json + validate |
| L2-bare 三基线 | BLOCKED | 三类 workload × 5 reps |
| L2-vm 冒烟 | BLOCKED | 三类 workload × 1 rep |
| L2-stock 兼容 | BLOCKED | E_NOT_SUPPORTED + degraded 日志 |
| L3 附录 smoke | BLOCKED | 1 workload × 1 rep |

将 BLOCKED 改为 PASS 前，必须有对应机器的真实命令输出和日志。CI、mock、skeleton 均不能替代真机证据。

## 10. 当前已知限制

1. run_all.sh 的 profile 只写入结果元数据，不判断机器究竟是 L2-bare 还是 L2-vm；必须在 Issue/环境说明中另记。
2. run_all.sh --adaptive 不启动 Agent；没有 agent-summary.json 时自适应摘要字段为 null。
3. throughput runner 默认 jobs 来自 multiprocessing.cpu_count()，不保证等于 P_CPUSET 的 CPU 数；正式测试前需核对，必要时先修正代码。
4. mixed runner 实际输出 redis_p50_us，不能将其写作 p99。
5. 当前 runner 不生成 summary.csv，以 summary.json 和实际生成的 PNG 为准。
6. 仓库 results/ 当前只有 .gitkeep，尚无已提交的正式实测结果。未跑项目继续标记 BLOCKED。
