#!/usr/bin/env python3
"""环境指纹、原始数据合并与汇总。

子命令:
  fingerprint  采集本机内核 / 发行版 / BTF / sched_ext / CPU 拓扑 -> env-fingerprint.json
  merge        把一轮内三个 workload 的 parts 合成 raw/rep-N.json
  summary      跨轮次聚合 median / IQR -> summary.json

数据真实性约定:
  - 只有全部 part 均为 measured=true 时，汇总量才写入数值；否则 status=placeholder 且数值为 null。
  - 自适应运行的切换次数与退化标记取自 agent-summary.json（docs/interface.md §6.2），
    该文件缺失时字段置 null 并记录原因，不由本脚本推算或补造。

依据: 团队仓 eval/README.md 数据格式 与 docs/methodology.md v0.1 第 8 节。
"""

import argparse
import glob
import json
import os
import platform
import subprocess
import sys


def read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path, data):
    out_dir = os.path.dirname(os.path.abspath(path))
    if out_dir and not os.path.isdir(out_dir):
        os.makedirs(out_dir)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")


def probe(cmd):
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, shell=False)
        return out.decode("utf-8", "replace").strip()
    except Exception:
        return None


def percentile(values, p):
    """线性插值分位数，兼容较老的 Python（不依赖 statistics.quantiles）。"""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    k = (len(ordered) - 1) * p
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    frac = k - lo
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * frac)


def iqr(values):
    q1 = percentile(values, 0.25)
    q3 = percentile(values, 0.75)
    if q1 is None or q3 is None:
        return None
    return q3 - q1


def median(values):
    return percentile(values, 0.5)


def cpu_topology():
    """读取 lscpu 拓扑，用于报告核对绑核集合是否落在 P 核上。"""
    info = {}
    try:
        out = subprocess.check_output(["lscpu"], stderr=subprocess.DEVNULL)
        text = out.decode("utf-8", "replace")
    except Exception:
        return info
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key, val = key.strip(), val.strip()
        if key in ("Model name", "CPU(s)", "Thread(s) per core",
                   "Core(s) per socket", "Socket(s)", "NUMA node(s)"):
            info[key] = val
    return info


def cmd_fingerprint(args):
    # 评测只在 Linux 上有意义；非 Linux 运行（例如在 Windows 上校验流程）时
    # 内核版本与发行版一律置为 unsupported，避免把无关环境的值当成真实指纹。
    on_linux = sys.platform.startswith("linux")
    kernel = platform.release() if on_linux else "unsupported"
    distro = None
    if on_linux:
        try:
            with open("/etc/os-release", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("PRETTY_NAME="):
                        distro = line.split("=", 1)[1].strip().strip('"')
        except Exception:
            pass
    else:
        distro = "unsupported"

    if not on_linux:
        sys.stdout.write("  [warn] not running on Linux: fingerprint marked unsupported, "
                         "data produced here must not be reported\n")

    btf = os.path.exists("/sys/kernel/btf/vmlinux")
    scx_state_path = "/sys/kernel/sched_ext/state"
    scx_state = None
    if os.path.exists(scx_state_path):
        try:
            with open(scx_state_path, "r", encoding="utf-8") as fh:
                scx_state = fh.read().strip()
        except Exception:
            scx_state = "unreadable"

    governor = None
    gov_path = "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"
    if os.path.exists(gov_path):
        try:
            with open(gov_path, "r", encoding="utf-8") as fh:
                governor = fh.read().strip()
        except Exception:
            pass

    turbo = None
    turbo_path = "/sys/devices/system/cpu/intel_pstate/no_turbo"
    if os.path.exists(turbo_path):
        try:
            with open(turbo_path, "r", encoding="utf-8") as fh:
                turbo = "off" if fh.read().strip() == "1" else "on"
        except Exception:
            pass

    data = {
        "schema_version": "0.2",
        "kernel": kernel,
        "distro": distro,
        "arch": platform.machine(),
        "cpu_count_logical": os.cpu_count(),
        "cpu_topology": cpu_topology(),
        "btf_vmlinux": btf,
        "sched_ext_state": scx_state,
        "cpu_governor": governor,
        "cpu_turbo": turbo,
        "scx_version": probe(["scx_rusty", "--version"]) or "not-installed",
        "profile": args.profile,
        "baseline": args.baseline,
        "reps": args.reps,
        "mode": args.mode,
        "cpuset": args.cpuset,
        "methodology": "team-repo docs/methodology.md v0.1",
    }
    write_json(args.out, data)
    sys.stdout.write("  fingerprint -> %s (kernel=%s, distro=%s, sched_ext=%s, cpuset=%s)\n"
                     % (args.out, kernel, distro, scx_state, args.cpuset))
    return 0


def cmd_merge(args):
    parts = sorted(glob.glob(os.path.join(args.dir, "parts", "rep-%s-*.json" % args.rep)))
    if not parts:
        sys.stderr.write("no parts for rep %s in %s\n" % (args.rep, args.dir))
        return 2
    docs = [read_json(p) for p in parts]
    measured = all(d.get("measured") is True for d in docs)
    merged = {
        "schema_version": "0.2",
        "rep": int(args.rep),
        "profile": docs[0].get("profile"),
        "baseline": docs[0].get("baseline"),
        "mode": docs[0].get("mode"),
        "cpuset": docs[0].get("cpuset"),
        "measured": measured,
        "workloads": dict((d["workload"], d) for d in docs),
        "note": "merged from %d workload part files" % len(parts),
    }
    out = os.path.join(args.dir, "raw", "rep-%s.json" % args.rep)
    write_json(out, merged)
    sys.stdout.write("  rep %s -> %s (%d workloads, measured=%s)\n"
                     % (args.rep, out, len(parts), measured))
    return 0


def load_agent_summary(result_dir):
    """读取 B 侧 agent-summary.json（docs/interface.md §6.2）。

    返回 (doc, note)。文件不存在时返回 (None, reason)，由调用方把字段置 null，
    不推算、不猜测。
    """
    path = None
    for cand in (os.path.join(result_dir, "agent-summary.json"),
                 os.path.join(result_dir, "run-01", "agent-summary.json")):
        if os.path.exists(cand):
            path = cand
            break
    if path is None:
        return None, "agent-summary.json not found; adaptive metrics unavailable"
    try:
        return read_json(path), "read from %s" % os.path.basename(path)
    except Exception as exc:
        return None, "agent-summary.json unreadable: %s" % exc


def cmd_summary(args):
    files = sorted(glob.glob(os.path.join(args.dir, "raw", "rep-*.json")))
    if not files:
        sys.stderr.write("no raw/rep-*.json in %s\n" % args.dir)
        return 2
    docs = [read_json(p) for p in files]
    measured = all(d.get("measured") is True for d in docs)

    buckets = {}
    for doc in docs:
        for wl_name, wl in doc.get("workloads", {}).items():
            for key, val in wl.get("metrics", {}).items():
                buckets.setdefault("%s.%s" % (wl_name, key), []).append(val)

    metrics = {}
    for key, values in sorted(buckets.items()):
        numeric = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if measured and numeric:
            metrics[key] = {
                "median": median(numeric),
                "iqr": iqr(numeric),
                "n": len(numeric),
                "values": numeric,
            }
        else:
            metrics[key] = {"median": None, "iqr": None, "n": 0, "values": []}

    # 自适应指标: 只从 agent-summary.json 取，不自行推算。
    switch_count = None
    degradation_rate = None
    degraded = None
    failed = None
    agent_note = "not adaptive"
    if getattr(args, "adaptive", 0):
        doc, agent_note = load_agent_summary(args.dir)
        if doc is not None:
            decisions = doc.get("decisions")
            applied = doc.get("applied")
            failed = doc.get("failed")
            degraded = doc.get("degraded")
            switch_count = applied
            if isinstance(decisions, int) and decisions > 0 and isinstance(failed, int):
                degradation_rate = round(failed / float(decisions), 6)

    data = {
        "schema_version": "0.2",
        "status": "measured" if measured else "placeholder",
        "measured": measured,
        "profile": docs[0].get("profile"),
        "baseline": docs[0].get("baseline"),
        "cpuset": getattr(args, "cpuset", None),
        "fixed_vars": {
            "applied": getattr(args, "fixed_applied", None),
            "notes": getattr(args, "fixed_notes", None),
        },
        "reps_expected": args.reps,
        "reps_found": len(files),
        "metrics": metrics,
        "switch_count": switch_count,
        "degradation_rate": degradation_rate,
        "degraded": degraded,
        "failed": failed,
        "agent_summary_note": agent_note,
        "methodology": "team-repo docs/methodology.md v0.2 (60s steady, 10s warmup, N=5, median+IQR)",
        "note": ("placeholder values are null; never cite them as results" if not measured
                 else "produced from measured raw files"),
    }
    out = os.path.join(args.dir, "summary.json")
    write_json(out, data)
    sys.stdout.write("  summary -> %s (status=%s, reps=%d, switch_count=%s)\n"
                     % (out, data["status"], len(files), switch_count))
    return 0


def main():
    ap = argparse.ArgumentParser(description="Eval summarizer")
    sub = ap.add_subparsers(dest="cmd")

    p1 = sub.add_parser("fingerprint")
    p1.add_argument("--out", required=True)
    p1.add_argument("--profile", default="l3")
    p1.add_argument("--baseline", default="a")
    p1.add_argument("--reps", type=int, default=5)
    p1.add_argument("--mode", default="skeleton")
    p1.add_argument("--cpuset", default="")

    p2 = sub.add_parser("merge")
    p2.add_argument("--dir", required=True)
    p2.add_argument("--rep", required=True)

    p3 = sub.add_parser("summary")
    p3.add_argument("--dir", required=True)
    p3.add_argument("--reps", type=int, default=5)
    p3.add_argument("--adaptive", type=int, default=0)
    p3.add_argument("--cpuset", default=None)
    p3.add_argument("--fixed-applied", default=None)
    p3.add_argument("--fixed-notes", default=None)

    args = ap.parse_args()
    if args.cmd == "fingerprint":
        return cmd_fingerprint(args)
    if args.cmd == "merge":
        return cmd_merge(args)
    if args.cmd == "summary":
        return cmd_summary(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
