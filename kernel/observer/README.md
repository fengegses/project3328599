# A3：libbpf CO-RE 观测采集器

本目录提供 A 侧真实观测源，向 Agent 的 `JsonlObserver` 只读输出 1 Hz JSON Lines。实现使用 libbpf CO-RE + BTF，不使用 BCC。

## 数据来源

- eBPF `tp_btf/sched_wakeup` / `sched_wakeup_new`：记录任务进入 runnable 队列的单调时钟时间。
- eBPF `tp_btf/sched_switch`：任务首次切入 CPU 时计算 runnable latency，并通过 ring buffer 送到用户态；用户态按 1 秒窗口计算 p99。
- eBPF per-CPU counters：统计 wakeup 与 context switch 次数。
- `/proc/stat`：CPU 利用率与 `procs_running`；每个窗口内 100 ms 采样一次并取平均。
- `/proc/pressure/cpu`、`/proc/pressure/io`：读取 some avg10。
- cgroup v2 `cpu.stat`、`cpu.weight`：读取指定受管 cgroup 的窗口 `usage_us` 与 weight。

时间戳按接口契约要求，以进程启动时记录的 `CLOCK_REALTIME - CLOCK_MONOTONIC` 偏移换算；BPF 延迟测量使用 `bpf_ktime_get_ns()`。每条记录固定包含契约字段，`cgroups` 在未配置/不可读时为空数组。

## 依赖

目标机需具备：
- clang/LLVM（支持 BPF target）
- bpftool
- libbpf 开发头文件与库
- elfutils libelf、zlib、make、gcc、pkg-config
- 已启用 BTF 的内核（`/sys/kernel/btf/vmlinux`）

openEuler 包名以目标仓库为准，通常可从 `clang`、`bpftool`、`libbpf-devel`、`elfutils-libelf-devel`、`zlib-devel`、`make`、`gcc`、`pkgconf-pkg-config` 安装。

## 构建与安装

在仓库根目录：

```bash
make -C kernel/observer clean all
sudo make -C kernel/observer install
sudo systemctl daemon-reload
sudo systemctl enable --now ace-observer
```

也可以前台运行，便于保留启动错误：

```bash
sudo /usr/local/bin/ace-observer \
  --output /var/lib/ace/observations.jsonl \
  --cgroup-root /sys/fs/cgroup/ace.slice
```

若实验环境的受管 cgroup 路径不同，替换 `--cgroup-root`。找不到该 cgroup 时仍会持续输出观测记录，但 `cgroups` 为 `[]`；这不满足需要 cgroup 数据的完整验收。

## 验收

```bash
uname -r
test -r /sys/kernel/btf/vmlinux
systemctl status ace-observer --no-pager
tail -n 3 /var/lib/ace/observations.jsonl
python3 -m agent.cli validate observations /var/lib/ace/observations.jsonl
```

预期：
- 每秒新增一行，`window_ms=1000`，`ts` 严格递增；
- 所有数值字段类型/范围符合 `docs/interface.md §2`；
- `runq_p99_us` 是由 wakeup 到首次 sched_switch 的样本分布计算，而非合成值；
- `cgroups` 每项含 `name`、`weight`、`usage_us`；
- 校验命令 exit code 为 0。

`make` 与 schema 单测不替代目标机 BPF attach 验收。请在 openEuler 24.03-LTS-SP3 / Linux 6.12.119 目标机保存 `uname -r`、BTF hash、服务日志和 JSONL 校验输出；不要把运行期 JSONL 或二进制提交到仓库。
