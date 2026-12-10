#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Real-kernel P1-0 acceptance: apply(scx_simple) -> scx_rusty -> unload.
set -euo pipefail

EXPECTED_KERNEL="${ACE_EXPECTED_KERNEL:-6.12.119}"
SOCKET="${ACE_POLICY_SOCK:-/run/ace/policy.sock}"
BIN_DIR="${SCX_BIN_DIR:-/usr/bin}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
EVIDENCE_DIR="${ACE_D7_EVIDENCE_DIR:-/var/log/ace/d7-acceptance/$STAMP}"
COMPLETED=0

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

[[ "$EUID" -eq 0 ]] || fail "run as root (sudo)"
[[ "${ACE_ENABLE_REAL_SCX:-}" == "1" ]] || fail "set ACE_ENABLE_REAL_SCX=1 explicitly"
[[ "$(uname -r)" == "$EXPECTED_KERNEL"* ]] || fail "expected kernel $EXPECTED_KERNEL, found $(uname -r)"
[[ -r /sys/kernel/sched_ext/state ]] || fail "sched_ext sysfs state is missing"
[[ -r /sys/kernel/btf/vmlinux ]] || fail "kernel BTF is missing"
[[ -S "$SOCKET" ]] || fail "policy_service Unix socket is not available: $SOCKET"
command -v curl >/dev/null 2>&1 || fail "curl is required"
command -v python3 >/dev/null 2>&1 || fail "python3 is required"

for policy in scx_simple scx_rusty; do
    [[ -x "$BIN_DIR/$policy" ]] || fail "required scheduler binary is missing: $BIN_DIR/$policy"
done

[[ "$(cat /sys/kernel/sched_ext/state)" == "disabled" ]] || fail "sched_ext is not initially disabled; refusing to take over an existing scheduler"

mkdir -p "$EVIDENCE_DIR"
exec > >(tee -a "$EVIDENCE_DIR/acceptance.log") 2>&1

cleanup() {
    if [[ "$COMPLETED" -ne 1 && -S "$SOCKET" ]]; then
        echo "Cleanup: attempting policy_service unload after incomplete acceptance"
        curl --silent --show-error --max-time 4 --unix-socket "$SOCKET" \
            -H 'Content-Type: application/json' --data '{}' \
            http://localhost/unload >>"$EVIDENCE_DIR/cleanup-unload.json" 2>&1 || true
    fi
}
trap cleanup EXIT

echo "D7 real sched_ext acceptance started: $(date -Is)"
{
    echo "kernel=$(uname -r)"
    echo "expected_kernel=$EXPECTED_KERNEL"
    echo "sched_ext_initial_state=$(cat /sys/kernel/sched_ext/state)"
    echo "btf_sha256=$(sha256sum /sys/kernel/btf/vmlinux | awk '{print $1}')"
    for policy in scx_simple scx_rusty; do
        echo "$policy=$BIN_DIR/$policy"
        sha256sum "$BIN_DIR/$policy"
    done
    for file in /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor /sys/devices/system/cpu/intel_pstate/no_turbo; do
        if [[ -r "$file" ]]; then
            echo "$file=$(cat "$file")"
        else
            echo "$file=unavailable"
        fi
    done
    if command -v taskset >/dev/null 2>&1; then
        taskset -pc "$$" || true
    fi
} >"$EVIDENCE_DIR/env-fingerprint.txt"

api_get() {
    local path="$1"
    curl --silent --show-error --fail --max-time 4 --unix-socket "$SOCKET" \
        "http://localhost$path"
}

api_post() {
    local path="$1"
    local body="$2"
    curl --silent --show-error --fail --max-time 4 --unix-socket "$SOCKET" \
        -H 'Content-Type: application/json' --data "$body" \
        "http://localhost$path"
}

check_apply_response() {
    local file="$1"
    local policy="$2"
    python3 - "$file" "$policy" <<'PY'
import json, sys
path, expected = sys.argv[1:]
with open(path, encoding="utf-8") as stream:
    result = json.load(stream)
assert result.get("ok") is True, result
assert result.get("ops") == expected, result
assert result.get("state") == "enabled", result
assert isinstance(result.get("switch_ms"), int), result
assert 0 <= result["switch_ms"] <= 3000, result
PY
}

check_status() {
    local expected_state="$1"
    local expected_ops="$2"
    local file="$3"
    api_get /status >"$file"
    python3 - "$file" "$expected_state" "$expected_ops" <<'PY'
import json, sys
path, expected_state, expected_ops = sys.argv[1:]
with open(path, encoding="utf-8") as stream:
    status = json.load(stream)
assert status.get("state") == expected_state, status
if expected_ops == "none":
    assert status.get("ops") is None, status
else:
    assert status.get("ops") == expected_ops, status
assert status.get("fallback") is False, status
PY
}

api_get /policies >"$EVIDENCE_DIR/policies.json"
python3 - "$EVIDENCE_DIR/policies.json" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as stream:
    policies = json.load(stream)
names = {item.get("name") for item in policies}
required = {"scx_simple", "scx_rusty"}
assert required <= names, {"required": sorted(required), "found": sorted(names)}
PY
echo "PASS: both D7 schedulers are advertised"

api_post /apply '{"policy":"scx_simple","params":{}}' >"$EVIDENCE_DIR/apply-scx_simple.json"
cat "$EVIDENCE_DIR/apply-scx_simple.json"
check_apply_response "$EVIDENCE_DIR/apply-scx_simple.json" scx_simple
[[ "$(cat /sys/kernel/sched_ext/state)" == "enabled" ]] || fail "kernel did not enable sched_ext for scx_simple"
OPS="$(cat /sys/kernel/sched_ext/root/ops)"
[[ "$OPS" == "simple" || "$OPS" == "scx_simple" ]] || fail "expected simple ops, found $OPS"
check_status enabled scx_simple "$EVIDENCE_DIR/status-scx_simple.json"
echo "PASS: apply(scx_simple)"

api_post /apply '{"policy":"scx_rusty","params":{}}' >"$EVIDENCE_DIR/apply-scx_rusty.json"
cat "$EVIDENCE_DIR/apply-scx_rusty.json"
check_apply_response "$EVIDENCE_DIR/apply-scx_rusty.json" scx_rusty
[[ "$(cat /sys/kernel/sched_ext/state)" == "enabled" ]] || fail "kernel did not keep sched_ext enabled for scx_rusty"
OPS="$(cat /sys/kernel/sched_ext/root/ops)"
[[ "$OPS" == "rusty" || "$OPS" == "scx_rusty" ]] || fail "expected rusty ops, found $OPS"
check_status enabled scx_rusty "$EVIDENCE_DIR/status-scx_rusty.json"
echo "PASS: hot switch scx_simple -> scx_rusty"

api_post /unload '{}' >"$EVIDENCE_DIR/unload.json"
cat "$EVIDENCE_DIR/unload.json"
python3 - "$EVIDENCE_DIR/unload.json" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as stream:
    result = json.load(stream)
assert result.get("ok") is True, result
assert result.get("state") == "disabled", result
PY
[[ "$(cat /sys/kernel/sched_ext/state)" == "disabled" ]] || fail "sched_ext did not return to disabled after unload"
check_status disabled none "$EVIDENCE_DIR/status-disabled.json"
echo "PASS: unload and return to default scheduler"

dmesg --ctime 2>&1 | tail -n 300 >"$EVIDENCE_DIR/dmesg-tail.txt" || true
if [[ -d /var/log/ace/scx ]]; then
    cp -a /var/log/ace/scx "$EVIDENCE_DIR/scx-logs"
fi
COMPLETED=1
echo "PASS: D7 real sched_ext P1-0 sequence"
echo "Evidence: $EVIDENCE_DIR"
