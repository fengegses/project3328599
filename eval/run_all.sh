#!/usr/bin/env bash
# 评测唯一入口
# 依据: eval/README.md 与 docs/methodology.md v0.2；profile 是环境标签，实际环境类型另记
# 参数: --profile l1|l2|l3 --baseline a|b|c --adaptive --reps 5 --mode skeleton|real
#
# skeleton  只验证参数 / 流程 / 结果目录格式；所有数据 measured=false，不进入报告。
# real      执行真实负载并采集数据；依赖缺失则失败退出，绝不产出伪数据。
#
# 固定变量（methodology v0.2 §5）: governor=performance、turbo=off、P-core cpuset、预热 10s、
# 稳态 60s。正式测试必须显式传入现场确认的 --cpuset，不要默认使用 nproc 全核。
set -euo pipefail

PROFILE="l3"
BASELINE="a"
ADAPTIVE=0
REPS=5
MODE="skeleton"
CPUSET=""
SKIP_FIXED_VARS=0
DURATION=60
WARMUP=10
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

PY="$(command -v python3 2>/dev/null || command -v python 2>/dev/null || true)"
if [[ -z "$PY" ]]; then
  echo "python3 not found" >&2
  exit 2
fi

usage() {
  cat <<'EOF'
用法: run_all.sh [选项]

  --profile l1|l2|l3     结果环境标签，默认 l3
                         l1=Docker；l2=openEuler 24.03-SP3（L2-bare/L2-vm 需另记）；l3=Ubuntu 26.04 附录
  --baseline a|b|c       a=原生 EEVDF；b=固定单策略；c=openEuler 6.6 默认内核
  --adaptive             启用自适应策略（连接 policy_service，统计切换次数）
  --reps N               重复轮次，默认 5
  --mode skeleton|real   skeleton=占位数据（默认）；real=真实测量
  --cpuset LIST          绑核列表，默认按 nproc 取 0-(n-1)
  --duration SEC         稳态时长，默认 60
  --warmup SEC           预热时长，默认 10
  --skip-fixed-vars      不改 governor / turbo（仅调试用，正式数据必须为 0）

产物目录:
  skeleton  -> results/skeleton-<profile>-b<baseline>-<timestamp>/   （.gitignore 排除）
  real      -> results/<date>-<profile>-b<baseline>-<timestamp>/

退出码: 0 成功；2 参数错误；3 real 依赖缺失；4 固定变量设置失败；5 负载失败
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile)          PROFILE="$2";  shift 2 ;;
    --baseline)         BASELINE="$2"; shift 2 ;;
    --adaptive)         ADAPTIVE=1;    shift ;;
    --reps)             REPS="$2";     shift 2 ;;
    --mode)             MODE="$2";     shift 2 ;;
    --cpuset)           CPUSET="$2";   shift 2 ;;
    --duration)         DURATION="$2"; shift 2 ;;
    --warmup)           WARMUP="$2";   shift 2 ;;
    --skip-fixed-vars)  SKIP_FIXED_VARS=1; shift ;;
    -h|--help)          usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

case "$PROFILE" in l1|l2|l3) ;; *) echo "invalid --profile: $PROFILE (expected l1|l2|l3)" >&2; exit 2 ;; esac
case "$BASELINE" in a|b|c) ;; *) echo "invalid --baseline: $BASELINE" >&2; exit 2 ;; esac
case "$MODE" in skeleton|real) ;; *) echo "invalid --mode: $MODE" >&2; exit 2 ;; esac
for v in "$REPS" "$DURATION" "$WARMUP"; do
  [[ "$v" =~ ^[0-9]+$ ]] || { echo "invalid numeric argument: $v" >&2; exit 2; }
done
[[ "$REPS" -ge 1 ]] || { echo "--reps must be >= 1" >&2; exit 2; }

# 绑核集合: 未指定时按实际核数推断，避免在核数不同的机器上绑错。
if [[ -z "$CPUSET" ]]; then
  NPROC_N="$(nproc 2>/dev/null || echo 1)"
  if [[ "$NPROC_N" -le 1 ]]; then CPUSET="0"; else CPUSET="0-$((NPROC_N - 1))"; fi
fi

TAG="$(date +%Y%m%d-%H%M%S)"
if [[ "$MODE" == "real" ]]; then
  OUT="$ROOT/results/$(date +%Y%m%d)-${PROFILE}-b${BASELINE}-${TAG}"
else
  OUT="$ROOT/results/skeleton-${PROFILE}-b${BASELINE}-${TAG}"
fi
mkdir -p "$OUT/raw" "$OUT/parts"

# ---------- 固定变量 ----------
# 只在该进程内尽力设置；失败不静默，写入 fixed_vars.applied 供报告核对。
FIXED_APPLIED="true"
FIXED_NOTES=""
apply_fixed_vars() {
  if [[ "$SKIP_FIXED_VARS" -eq 1 ]]; then
    FIXED_APPLIED="false"
    FIXED_NOTES="skipped by --skip-fixed-vars"
    echo "  [warn] --skip-fixed-vars: governor/turbo 未设置，数据不可用于正式对比" >&2
    return 0
  fi

  # governor: 虚机常无 cpufreq，缺失时记录原因而非中断
  if command -v cpupower >/dev/null 2>&1; then
    if cpupower frequency-set -g performance >/dev/null 2>&1; then
      FIXED_NOTES="governor=performance"
    else
      FIXED_APPLIED="partial"
      FIXED_NOTES="governor unchanged (no cpufreq in this environment)"
      echo "  [warn] cpupower unavailable: no cpufreq interface (typical in VM)" >&2
    fi
  else
    FIXED_APPLIED="partial"
    FIXED_NOTES="cpupower not installed"
  fi

  # turbo: intel_pstate 的 no_turbo，1=关
  if [[ -w /sys/devices/system/cpu/intel_pstate/no_turbo ]]; then
    echo 1 > /sys/devices/system/cpu/intel_pstate/no_turbo 2>/dev/null \
      && FIXED_NOTES="$FIXED_NOTES; turbo=off" \
      || FIXED_NOTES="$FIXED_NOTES; turbo=unchanged"
  else
    FIXED_NOTES="$FIXED_NOTES; turbo=n/a"
  fi
}

echo "[1/5] env-fingerprint"
"$PY" "$ROOT/eval/summarize.py" fingerprint \
  --out "$OUT/env-fingerprint.json" \
  --profile "$PROFILE" --baseline "$BASELINE" --reps "$REPS" --mode "$MODE" \
  --cpuset "$CPUSET"

echo "[2/5] 固定变量 (methodology v0.1 §5)"
echo "  cpuset=$CPUSET  warmup=${WARMUP}s  steady=${DURATION}s"
apply_fixed_vars
echo "  applied=$FIXED_APPLIED ($FIXED_NOTES)"

if [[ "$ADAPTIVE" -eq 1 ]]; then
  SOCK="${ACE_POLICY_SOCK:-/run/ace/policy.sock}"
  if [[ -S "$SOCK" ]]; then
    echo "  adaptive=1, policy_service socket found: $SOCK"
  elif [[ "$MODE" == "real" ]]; then
    echo "E_POLICY: --adaptive requires policy_service at $SOCK" >&2
    exit 3
  else
    echo "  adaptive=1 (skeleton: socket $SOCK absent, not contacted)"
  fi
fi

echo "[3/5] 预热 ${WARMUP}s"
if [[ "$MODE" == "skeleton" ]]; then
  echo "  skeleton: skipped (no measurement performed)"
fi

echo "[4/5] workloads: latency / throughput / mixed, reps=$REPS"
for REP in $(seq 1 "$REPS"); do
  for WL in latency throughput mixed; do
    bash "$ROOT/eval/workloads/$WL.sh" \
      --out "$OUT/parts/rep-${REP}-${WL}.json" \
      --rep "$REP" --profile "$PROFILE" --baseline "$BASELINE" \
      --mode "$MODE" --duration "$DURATION" --warmup "$WARMUP" \
      --cpuset "$CPUSET"
  done
  "$PY" "$ROOT/eval/summarize.py" merge --dir "$OUT" --rep "$REP"
done

echo "[5/5] summary + plots"
"$PY" "$ROOT/eval/summarize.py" summary --dir "$OUT" --reps "$REPS" \
  --adaptive "$ADAPTIVE" --cpuset "$CPUSET" --fixed-applied "$FIXED_APPLIED" \
  --fixed-notes "$FIXED_NOTES"
"$PY" "$ROOT/eval/plots/make_plots.py" --dir "$OUT"

echo
echo "结果目录: $OUT"
if [[ "$MODE" == "skeleton" ]]; then
  echo "状态: skeleton / measured=false - 全部为占位数据，不可写入报告"
else
  echo "状态: real - 请核对 env-fingerprint.json 的 applied=$FIXED_APPLIED 后再引用数据"
fi
