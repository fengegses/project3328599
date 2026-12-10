#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Explicit opt-in launcher for the real D7 sched_ext policy_service.
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "$0")/../.." && pwd)"
KERNEL="$(uname -r)"
EXPECTED="${ACE_EXPECTED_KERNEL:-6.12.119}"
SOCKET="${ACE_POLICY_SOCK:-/run/ace/policy.sock}"
BIN_DIR="${SCX_BIN_DIR:-/usr/bin}"

[[ "$EUID" -eq 0 ]] || {
    echo "error: run as root (sudo)" >&2
    exit 1
}
[[ "${ACE_ENABLE_REAL_SCX:-}" == "1" ]] || {
    echo "error: real sched_ext is opt-in; set ACE_ENABLE_REAL_SCX=1 explicitly" >&2
    exit 1
}

if [[ "${ACE_ALLOW_OTHER_KERNELS:-0}" != "1" && "$KERNEL" != "$EXPECTED"* ]]; then
    echo "error: expected kernel $EXPECTED, found $KERNEL; set ACE_ALLOW_OTHER_KERNELS=1 only for a deliberate compatibility test" >&2
    exit 1
fi
[[ -r /sys/kernel/sched_ext/state ]] || {
    echo "error: /sys/kernel/sched_ext/state missing; boot a sched_ext-enabled kernel" >&2
    exit 1
}
[[ -r /sys/kernel/btf/vmlinux ]] || {
    echo "error: kernel BTF missing at /sys/kernel/btf/vmlinux" >&2
    exit 1
}
[[ "$(cat /sys/kernel/sched_ext/state)" == "disabled" ]] || {
    echo "error: sched_ext is already enabled; refusing to take over another scheduler" >&2
    exit 1
}
for policy in scx_simple scx_rusty; do
    [[ -x "$BIN_DIR/$policy" ]] || {
        echo "error: $BIN_DIR/$policy is required for D7 P1-0 real switch acceptance" >&2
        exit 1
    }
done

mkdir -p "$(dirname -- "$SOCKET")"
cd "$ROOT"
ARGS=(
    kernel/policy_service/server.py
    --transport unix
    --socket "$SOCKET"
    --backend scx
    --enable-real-scx
    --scx-bin-dir "$BIN_DIR"
    --expected-kernel "$EXPECTED"
)
if [[ "${ACE_ALLOW_OTHER_KERNELS:-0}" == "1" ]]; then
    ARGS+=(--allow-other-kernels)
fi
exec python3 "${ARGS[@]}"
