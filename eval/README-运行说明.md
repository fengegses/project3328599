# 评测线执行说明（L3 数据机）

本文档用于在 L3 数据机（Ubuntu 26.04 LTS + 内核 6.12.119）上采集评测数据。
按顺序执行即可，每步都有验证方法。遇到报错先查 §10 报错对照表。

**数据去向**：采到的 `results/` 目录打包回传，用于报告中的性能对比章节。
**验收门槛**：见 §9，不满足门槛的数据需重跑。

---

## 环境适用性（数据层级说明）

本手册面向 **L3 数据机**（Ubuntu 26.04 + 6.12.119）。若在没有 cpufreq 的虚机（如 VirtualBox）上跑，须在结果目录标注以下限制，此类数据**只作趋势对照，不进 L3 主数据**：

| 项 | L3 数据机要求 | 虚机实测（2026-12-10） |
|---|---|---|
| 逻辑核 | 32（P 核 0–15） | 8，只能绑 0–7 |
| 超线程 | 2 线程/核 | 1 线程/核 |
| governor | performance | 接口不存在 |
| no_turbo | 1 | 接口不存在 |
| 内核 | 6.12.119 | 6.12.119（满足） |

虚机上 `fixed_vars.applied` 恒为 `partial`，是环境限制（VirtualBox 不透传 cpufreq），不是设置失败。实测原始输出见 `docs/环境实测-虚机指纹.md`。

---

## 0. 执行前确认

```bash
uname -r                  # 期望 6.12.119
nproc                     # 记录核数，后面绑核要用
lscpu | grep -E "Model name|^CPU\(s\)"   # 记录 CPU 型号
```

三项都记下来，回传时写进回执（§9）。内核不是 6.12.119 时先切内核，不要在别的内核上跑。

---

## 1. 依赖清单

| 依赖 | 用途 | 提供方式 |
|---|---|---|
| nginx | latency 负载的服务端 | apt |
| wrk2 | latency 负载的压测端（定速） | **源码编译**（apt 无此包） |
| sysbench | mixed 负载的 CPU 压力源 | apt |
| redis-server / redis-benchmark | mixed 负载的 I/O 压力源 | apt |
| build-essential / make / gcc | throughput 负载（编译任务） | apt |
| python3 | 采集与汇总脚本 | 系统自带 |
| matplotlib | 出图 | apt |
| sysstat（mpstat / iostat） | CPU 与 I/O 采样 | apt |
| cpupower | 设置 performance governor | apt（linux-tools-common） |
| 中文字体 | 图表标题中文显示 | apt（fonts-wqy-zenhei） |

---

## 2. 安装命令

```bash
sudo apt update

sudo apt install -y build-essential make gcc git jq bc \
                    nginx sysbench redis-server redis-tools \
                    sysstat linux-tools-common linux-tools-generic \
                    python3-matplotlib fonts-wqy-zenhei
```

`python3-matplotlib` 用 apt 版即可，不要用 pip 装（Ubuntu 26.04 的 pip 受 PEP 668 限制会报错）。

### 2.1 wrk2 源码编译

apt 源里只有 `wrk`，没有 `wrk2`。wrk2 是 wrk 的定速（`--rate`）分支，latency 负载必须用它。

```bash
cd /tmp
git clone https://github.com/giltene/wrk2.git
cd wrk2
make -j"$(nproc)"
sudo cp wrk /usr/local/bin/wrk2
wrk2 --version          # 有输出即成功
```

编译报 `openssl/ssl.h: No such file` 时先补依赖再重编：

```bash
sudo apt install -y libssl-dev zlib1g-dev
cd /tmp/wrk2 && make clean && make -j"$(nproc)"
```

---

## 3. 确认全部到位

```bash
for c in nginx wrk2 sysbench redis-server redis-benchmark mpstat iostat python3 cpupower jq bc; do
  printf '%-18s' "$c"
  command -v "$c" >/dev/null 2>&1 && echo OK || echo MISSING
done
python3 -c 'import matplotlib; print("matplotlib         OK", matplotlib.__version__)'
```

**必须全部 `OK` 才开始跑数据。** 出现 `MISSING` 回到 §2 补装，不要跳过。

---

## 4. 准备编译树（throughput 负载的前提）

`throughput` 负载执行固定源码树的并行编译，用来测 CPU 吞吐。默认路径
`/usr/src/ace-build-tree`，可用环境变量 `ACE_BUILD_TREE` 覆盖。

目录不存在时脚本报 `E_SRCTREE` 并退出，不会静默跳过。

生成标准编译树（200 个 C 文件，约 2–3 秒编译耗时）：

```bash
sudo mkdir -p /usr/src/ace-build-tree && cd /usr/src/ace-build-tree
sudo python3 - <<'EOF'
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
    open('unit_%03d.c' % idx, 'w').write('\n'.join(parts) + '\n')

objs = ' '.join('unit_%03d.o' % i for i in range(N))
makefile = (
    'CC ?= gcc\n'
    'CFLAGS ?= -O0\n'
    'OBJS = ' + objs + '\n\n'
    'all: $(OBJS)\n\n'
    '%.o: %.c\n'
    '\t$(CC) $(CFLAGS) -c $< -o $@\n\n'
    'clean:\n'
    '\trm -f *.o\n'
)
open('Makefile', 'w').write(makefile)
EOF
sudo make -j"$(nproc)" && sudo make clean
```

两个参数不能改：

- `CFLAGS ?= -O0` 与函数体里的 `volatile`：去掉任何一个，编译器会把循环常量折叠，
  编译耗时掉到 1 秒以内，测量失去区分度。
- `Makefile` 只编译不链接：200 个文件各有 `main`，链接会报 `multiple definition`。

---

## 5. 三段负载与产出指标

| 负载 | 组成 | 主要指标 | 反映什么 |
|---|---|---|---|
| latency | nginx + wrk2 定速 2500 rps | p50 / p99 / p999 微秒、超时率、请求数 | 调度器对短任务响应性的影响 |
| throughput | `make -jN` 并行编译 | 编译总耗时、CPU 利用率、并行度 | 调度器对 CPU 吞吐的影响 |
| mixed | sysbench CPU + redis-benchmark 并发 | redis p50、每秒请求数、上下文切换数 | 混合负载下的干扰与切换代价 |

三段负载各自独立计时，每轮（rep）跑完整三段，跨轮取中位数与 IQR。

`mixed` 的 redis 延迟字段名为 `redis_p50_us`：`redis-benchmark -q` 只输出 p50，
拿不到 p99，字段名如实标注。

---

## 6. 固定变量（每次跑测前必须）

methodology 要求：performance governor、关 turbo、绑 P 核、预热 10s、稳态 60s。

```bash
sudo cpupower frequency-set -g performance

# Intel 机器关 turbo；AMD 无此节点，跳过即可
echo 1 | sudo tee /sys/devices/system/cpu/intel_pstate/no_turbo
```

`run_all.sh` 会自行尝试设置这两项，并写进 `env-fingerprint.json` 的 `fixed_vars.applied`。
**若最终结果是 `applied=partial`，先查 §10 再跑，不要带着 partial 跑正式数据。**

### 绑核

L3 机是 32 逻辑 CPU（P 核 0-15、E 核 16-31）。正式数据必须绑 P 核：

```bash
--cpuset 0-15
```

不指定时脚本按 `nproc` 绑全部核，会被 E 核拉低数据，只能用于冒烟。

---

## 7. 开始采数

先启动服务：

```bash
sudo systemctl start nginx redis-server
sudo systemctl is-active nginx redis-server     # 两行都应为 active
```

三档基线依次跑，每档 5 轮：

```bash
cd <仓库目录>

# 基线 A：原生 EEVDF
./eval/run_all.sh --profile l3 --baseline a --mode real --reps 5 --cpuset 0-15

# 基线 B：固定单策略（先手工加载调度器，跑测期间保持加载）
sudo scx_rusty &
./eval/run_all.sh --profile l3 --baseline b --mode real --reps 5 --cpuset 0-15
kill %1

# 自适应策略（需 policy_service 已监听 /run/ace/policy.sock）
./eval/run_all.sh --profile l3 --baseline b --adaptive --mode real --reps 5 --cpuset 0-15
```

单档预计耗时：`(10s 预热 + 60s 稳态) × 3 段 × 5 轮 ≈ 20 分钟`，三档合计约 1 小时。

跑测期间不要做其他重负载操作（不要开浏览器、不要同时编译、不要下载），否则数据作废。

---

## 8. 产物说明

```
results/<YYYYMMDD>-<profile>-b<baseline>-<timestamp>/
├── env-fingerprint.json     环境指纹（内核、CPU 型号、绑核、固定变量是否生效）
├── raw/rep-N.json           单轮三段负载的原始数据
├── summary.json             跨轮汇总（中位数 + IQR）
├── summary.csv              同上的表格版
└── *.png                    三张图（延迟、吞吐、切换次数）
```

---

## 9. 回传与验收

### 9.1 回传前自查

```bash
D=$(ls -d results/2026*-l3-* | tail -1)
echo "结果目录: $D"

# 1. 环境指纹（在 env-fingerprint.json）
python3 -c "
import json
d = json.load(open('$D/env-fingerprint.json'))
print('kernel       =', d.get('kernel'))
print('distro       =', d.get('distro'))
print('cpuset       =', d.get('cpuset'))
print('cpu_governor =', d.get('cpu_governor'))
print('cpu_turbo    =', d.get('cpu_turbo'))
print('sched_ext    =', d.get('sched_ext_state'))
"

# 2. 固定变量是否真的生效（在 summary.json）
python3 -c "
import json
d = json.load(open('$D/summary.json'))
print('fixed_vars.applied =', d.get('fixed_vars', {}).get('applied'))
print('fixed_vars.notes   =', d.get('fixed_vars', {}).get('notes'))
"

# 3. 数据是否真实测出（在 summary.json）
python3 -c "
import json
d = json.load(open('$D/summary.json'))
print('measured =', d.get('measured'))
print('status   =', d.get('status'))
print('reps     =', d.get('reps_found'), '/', d.get('reps_expected'))
"
```

两个文件的分工：`env-fingerprint.json` 记录**机器是什么样**，`summary.json` 记录**这次跑成什么样**。
验收时两个都要看。

### 9.2 验收门槛

数据必须同时满足以下 6 条，缺一条打回重跑：

| # | 条件 | 查哪个文件 | 不满足说明什么 |
|---|---|---|---|
| 1 | `env-fingerprint.json` 存在且 `kernel` 非空 | fingerprint | 缺少环境记录，数据无法归因 |
| 2 | `kernel` = `6.12.119` | fingerprint | 跑错内核，环境不对 |
| 3 | `cpuset` = `0-15` | fingerprint | 没绑 P 核，会被 E 核拉低 |
| 4 | `fixed_vars.applied` = `true` | summary | governor / turbo 没设上，数据不可比 |
| 5 | `reps_found` = `reps_expected` = 5 | summary | 轮次不全，中位数不可靠 |
| 6 | `measured` = `true` 且 `status` = `measured` | summary | 数据是占位或未测出 |

`applied` 为 `partial` 时，`fixed_vars.notes` 会写明原因（例如 `no cpufreq interface`）。
先按 §10 排查；确实改不了的，回执里注明，**不要手工修改 JSON**。

### 9.3 打包回传

```bash
tar czf "ace-l3-$(date +%Y%m%d).tar.gz" results/2026*-l3-*/
sha256sum "ace-l3-$(date +%Y%m%d).tar.gz"
```

回执需包含：

1. 压缩包与 SHA256 校验值
2. §0 记录的内核版本、核数、CPU 型号
3. §9.2 五项验收条件的实际值
4. 跑测期间是否做过其他重负载操作（如无，写「无」）

---

## 10. 报错对照表

| 报错 | 归类 | 原因与处理 |
|---|---|---|
| `E_DEPENDENCY: missing wrk2` | 依赖 | wrk2 没装到 PATH。重做 §2.1，确认 `cp` 到 `/usr/local/bin/wrk2` |
| `E_NGINX: 127.0.0.1:80 not reachable` | 服务 | nginx 没起。`sudo systemctl start nginx` |
| `E_REDIS: 127.0.0.1:6379 not reachable` | 服务 | redis 没起。`sudo systemctl start redis-server` |
| `E_SRCTREE` | 前置 | 编译树不存在。做 §4 |
| `E_PARSE: cannot find latency percentiles` | 解析 | wrk2 版本不符预期。`wrk2 --version` 确认是 wrk 4.0.0 分支版本，重编 §2.1 |
| `E_PARSE: cannot parse redis-benchmark output` | 解析 | redis 版本不符预期。`redis-benchmark --version` 记录版本后反馈 |
| `E_POLICY: --adaptive requires policy_service` | 前置 | 自适应跑测需要 policy socket。确认服务已启动，或去掉 `--adaptive` |
| `invalid --profile` | 参数 | 只接受 `l1` / `l2` / `l3`，L3 用 `l3` |
| `applied=partial` | 环境 | governor/turbo 没设上。先 `sudo cpupower frequency-set -g performance` 手工设置再重跑 |
| `nvidia`/`nouveau` 相关警告 | 忽略 | 与本次测量无关 |

报错先归类（依赖 / 服务 / 前置 / 解析 / 参数 / 环境），再看处理列。
`E_PARSE` 类不要凭经验改脚本里的正则，先记录工具版本反馈。

---

## 11. 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 2 | 参数错误 |
| 3 | real 模式依赖缺失（含 policy socket 不存在） |
| 4 | 依赖缺失 / 固定变量设置失败（含 E_SRCTREE） |
| 5 | 负载执行失败 |
| 6 | 输出解析失败（工具版本与预期不符） |

单项负载失败时该轮记为 `measured=false` 并在 stderr 写明原因，整轮不会写出伪数据。
