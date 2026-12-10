#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# L1 dev container: openEuler 24.03 userspace on the host's 6.12.x kernel.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"

DOCKER_BIN="${DOCKER_BIN:-docker}"
IMG="${IMG:-ace-agent:dev}"
CPUSET="${CPUSET:-0-15}"       # P cores: 8 physical cores x HT (see docs/methodology.md)
NAME="${NAME:-ace-dev}"
PRIVILEGED="${PRIVILEGED:-1}"
BUILD_IF_MISSING="${BUILD_IF_MISSING:-0}"

die() {
    echo "error: $*" >&2
    exit 1
}

command -v "$DOCKER_BIN" >/dev/null 2>&1 || die "Docker CLI not found: $DOCKER_BIN"
"$DOCKER_BIN" info >/dev/null 2>&1 || die "Docker daemon is unavailable; start Docker Desktop/service first"

if ! "$DOCKER_BIN" image inspect "$IMG" >/dev/null 2>&1; then
    if [[ "$BUILD_IF_MISSING" == "1" ]]; then
        echo "Image $IMG not found; building from $REPO_ROOT"
        "$DOCKER_BIN" build -f "$REPO_ROOT/docker/Dockerfile" -t "$IMG" "$REPO_ROOT"
    else
        die "image '$IMG' not found; run 'docker build -f docker/Dockerfile -t $IMG .' or set BUILD_IF_MISSING=1"
    fi
fi

HOST_KERNEL="$(uname -r)"
case "$HOST_KERNEL" in
    6.12.*) ;;
    *) echo "warning: L1 reference kernel is 6.12.x; host kernel is $HOST_KERNEL" >&2 ;;
esac

ARGS=("$@")
if (( ${#ARGS[@]} == 0 )); then
    ARGS=(--help)
fi
# Accept the documented form: docker/run-dev.sh agentctl run ...
if [[ "${ARGS[0]}" == "agentctl" ]]; then
    ARGS=("${ARGS[@]:1}")
fi

# Short profile aliases are resolved inside the mounted repository.
for ((i = 0; i < ${#ARGS[@]}; i++)); do
    case "${ARGS[$i]}" in
        --profile)
            if (( i + 1 < ${#ARGS[@]} )); then
                profile="${ARGS[$((i + 1))]}"
                case "$profile" in
                    l1|l1.yaml) ARGS[$((i + 1))]="config/profiles/l1.yaml" ;;
                    l3|l3.yaml) ARGS[$((i + 1))]="config/profiles/l3.yaml" ;;
                    l2-degraded|l2-degraded.yaml) ARGS[$((i + 1))]="config/profiles/l2-degraded.yaml" ;;
                esac
            fi
            ;;
        --profile=*)
            profile="${ARGS[$i]#--profile=}"
            case "$profile" in
                l1|l1.yaml) ARGS[$i]="--profile=config/profiles/l1.yaml" ;;
                l3|l3.yaml) ARGS[$i]="--profile=config/profiles/l3.yaml" ;;
                l2-degraded|l2-degraded.yaml) ARGS[$i]="--profile=config/profiles/l2-degraded.yaml" ;;
            esac
            ;;
    esac
done

RUN_ARGS=(run --rm)
TTY_ARGS=()
if [[ -t 0 && -t 1 ]]; then
    TTY_ARGS=(-it)
fi
RUN_ARGS+=("${TTY_ARGS[@]}")

if [[ "$PRIVILEGED" == "1" ]]; then
    RUN_ARGS+=(--privileged --cgroupns=host --ulimit memlock=-1)
else
    echo "info: PRIVILEGED=0; sched_ext/eBPF kernel operations are unavailable" >&2
fi

if [[ "$PRIVILEGED" == "1" && -d /sys/fs/cgroup ]]; then
    RUN_ARGS+=(-v /sys/fs/cgroup:/sys/fs/cgroup)
fi
if [[ -d /sys/kernel/sched_ext ]]; then
    if [[ "$PRIVILEGED" == "1" ]]; then
        RUN_ARGS+=(-v /sys/kernel/sched_ext:/sys/kernel/sched_ext)
    fi
else
    echo "warning: host has no /sys/kernel/sched_ext; use the L1 MockBackend path" >&2
fi
if [[ -d /sys/kernel/btf ]]; then
    if [[ "$PRIVILEGED" == "1" ]]; then
        RUN_ARGS+=(-v /sys/kernel/btf:/sys/kernel/btf:ro)
    fi
else
    echo "warning: host BTF directory unavailable; CO-RE eBPF loading will not work" >&2
fi

# Optional runtime mounts enable a containerized Agent to reach a host policy_service
# and consume host observation JSONL without changing the image.
if [[ -d /run/ace ]]; then
    RUN_ARGS+=(-v /run/ace:/run/ace)
fi
if [[ -d /var/lib/ace ]]; then
    RUN_ARGS+=(-v /var/lib/ace:/var/lib/ace)
fi

if [[ -n "$CPUSET" && "$CPUSET" != "none" ]]; then
    RUN_ARGS+=(--cpuset-cpus="$CPUSET")
fi

RUN_ARGS+=(
    -e PYTHONPATH=/ace
    -v "$REPO_ROOT:/ace"
    -w /ace
    --name "$NAME"
)

exec "$DOCKER_BIN" "${RUN_ARGS[@]}" "$IMG" "${ARGS[@]}"
