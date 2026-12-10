# SPDX-License-Identifier: Apache-2.0
"""Opt-in real sched_ext backend for the D7 policy_service.

The service owns only scheduler processes it started. It never shells out, never
accepts arbitrary executable paths from HTTP, and never unloads an unknown
scheduler. Real kernel operations require root and are enabled explicitly by
the server CLI.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

LOG = logging.getLogger("ace.policy_service.scx")

# D7 deliberately starts with the two policies named in the frozen contract.
# Do not add a policy here until its binary and kernel compatibility are tested.
_POLICY_META = {
    "scx_simple": {"version": "1.0", "switch_cost_ms": 500},
    "scx_rusty": {"version": "1.0", "switch_cost_ms": 300},
}


def _error(code: str, message: str) -> dict:
    return {"ok": False, "error": {"code": code, "message": message}}


class ScxBackend:
    """Supervise scx userspace schedulers and expose the D2 HTTP contract."""

    def __init__(
        self,
        *,
        bin_dir: str = "/usr/bin",
        sysfs_root: str = "/sys/kernel/sched_ext",
        btf_path: str = "/sys/kernel/btf/vmlinux",
        expected_kernel: str | None = "6.12.119",
        log_dir: str = "/var/log/ace/scx",
        startup_timeout: float = 2.0,
        stop_timeout: float = 0.5,
        poll_interval: float = 0.1,
        watchdog_interval: float = 0.5,
        popen_factory: Callable = subprocess.Popen,
        kernel_release: str | None = None,
        require_root: bool = True,
        start_monitor: bool = True,
    ):
        if require_root and os.geteuid() != 0:
            raise PermissionError("real sched_ext backend must run as root")
        if startup_timeout <= 0 or stop_timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeouts and poll_interval must be positive")

        self.bin_dir = Path(bin_dir) if bin_dir else None
        self.sysfs_root = Path(sysfs_root)
        self.btf_path = Path(btf_path)
        self.expected_kernel = expected_kernel
        self.kernel_release = kernel_release or os.uname().release
        self.log_dir = Path(log_dir)
        self.startup_timeout = startup_timeout
        self.stop_timeout = stop_timeout
        self.poll_interval = poll_interval
        self.watchdog_interval = watchdog_interval
        self._popen = popen_factory

        self._lock = threading.RLock()
        self._state = "disabled"
        self._proc = None
        self._log_handle = None
        self._active_policy: str | None = None
        self._active_params: dict = {}
        self._enabled_at: float | None = None
        self._fallback = False
        self._external_active = self._kernel_state() == "enabled"
        self._external_ops = self._kernel_ops() if self._external_active else None
        self._stop_monitor = threading.Event()
        self._monitor: threading.Thread | None = None

        if self._external_active:
            # Never take over or unload a scheduler started by another owner.
            LOG.warning(
                "sched_ext already enabled by external owner (ops=%s); refusing control",
                self._external_ops,
            )
        if start_monitor:
            self._monitor = threading.Thread(
                target=self._monitor_loop,
                name="ace-scx-watchdog",
                daemon=True,
            )
            self._monitor.start()

    @staticmethod
    def _read(path: Path) -> str | None:
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            return None

    def _kernel_state(self) -> str | None:
        return self._read(self.sysfs_root / "state")

    def _kernel_ops(self) -> str | None:
        raw = self._read(self.sysfs_root / "root" / "ops")
        if not raw:
            return None
        if raw.startswith("scx_"):
            return raw
        candidate = f"scx_{raw}"
        return candidate if candidate in _POLICY_META else raw

    def _support_error(self) -> str | None:
        if self.expected_kernel and not self.kernel_release.startswith(self.expected_kernel):
            return (
                f"kernel {self.kernel_release} does not match required "
                f"{self.expected_kernel}; use the project's 6.12.119 kernel"
            )
        if not (self.sysfs_root / "state").is_file():
            return f"{self.sysfs_root}/state is missing; sched_ext is not available"
        if not self.btf_path.is_file():
            return f"{self.btf_path} is missing; kernel BTF is required"
        if self._kernel_state() not in {"enabled", "disabled"}:
            return "sched_ext state is unreadable or in an unknown state"
        return None

    def _binary(self, policy: str) -> str | None:
        if policy not in _POLICY_META:
            return None
        candidate = self.bin_dir / policy if self.bin_dir else None
        found = str(candidate) if candidate and candidate.is_file() else shutil.which(policy)
        if not found:
            return None
        resolved = Path(found).resolve()
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            return None
        return str(resolved)

    def policies(self) -> list[dict]:
        result = []
        for name, meta in _POLICY_META.items():
            if self._binary(name):
                result.append(
                    {
                        "name": name,
                        "version": meta["version"],
                        "switch_cost_ms": meta["switch_cost_ms"],
                        "params_schema": {},
                    }
                )
        return result

    def _close_log(self) -> None:
        handle, self._log_handle = self._log_handle, None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def _terminate_process(self, proc, timeout: float | None = None) -> None:
        """Stop a scheduler process within one shared time budget.

        Reserve part of the budget for SIGKILL and the caller's sysfs detach
        check. A timed-out graceful wait must not consume the same timeout a
        second time after SIGKILL.
        """
        if proc is None or proc.poll() is not None:
            return
        budget = self.stop_timeout if timeout is None else max(0.0, timeout)
        deadline = time.monotonic() + budget
        try:
            proc.terminate()
        except ProcessLookupError:
            return

        remaining = max(0.0, deadline - time.monotonic())
        graceful_wait = remaining * 0.5
        if graceful_wait > 0:
            try:
                proc.wait(timeout=graceful_wait)
                return
            except subprocess.TimeoutExpired:
                pass
            except ProcessLookupError:
                return

        try:
            proc.kill()
        except ProcessLookupError:
            return

        # Do not block past the shared deadline; leave the rest to the
        # caller so it can confirm /sys/kernel/sched_ext/state == disabled.
        remaining = max(0.0, deadline - time.monotonic())
        kill_wait = remaining * 0.5
        if kill_wait > 0:
            try:
                proc.wait(timeout=kill_wait)
            except subprocess.TimeoutExpired:
                LOG.error("scheduler process remained after SIGKILL")
            except ProcessLookupError:
                pass
        if proc.poll() is None:
            LOG.error("scheduler process is still alive after SIGKILL")

    def _wait_kernel_state(self, expected: str, timeout: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if self._kernel_state() == expected:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(self.poll_interval, remaining))

    def _clear_owned(self) -> None:
        self._proc = None
        self._active_policy = None
        self._active_params = {}
        self._enabled_at = None
        self._close_log()

    def _stop_owned_locked(self, timeout: float | None = None) -> bool:
        proc = self._proc
        if proc is None:
            return self._kernel_state() == "disabled"
        budget = self.stop_timeout if timeout is None else max(0.0, timeout)
        deadline = time.monotonic() + budget
        self._state = "disabling"
        self._terminate_process(proc, timeout=max(0.0, deadline - time.monotonic()))
        stopped = self._wait_kernel_state("disabled", max(0.0, deadline - time.monotonic()))
        if not stopped:
            # Keep ownership information: never launch a second scheduler while
            # the kernel still reports the previous one as active.
            self._state = "enabled"
            LOG.error("sched_ext did not reach disabled state after stopping %s", self._active_policy)
            return False
        self._clear_owned()
        self._state = "disabled"
        return True

    def _start_locked(
        self,
        policy: str,
        *,
        startup_timeout: float | None = None,
        cleanup_timeout: float | None = None,
    ) -> tuple[bool, str | None, int]:
        binary = self._binary(policy)
        if not binary:
            self._state = "disabled"
            return False, f"{policy} executable not found or not executable", 0
        if self._kernel_state() != "disabled":
            self._state = "disabled"
            return False, "sched_ext is not disabled before scheduler launch", 0

        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            log_path = self.log_dir / f"{policy}-{int(time.time())}.log"
            self._log_handle = log_path.open("ab", buffering=0)
            proc = self._popen(
                [binary],
                stdin=subprocess.DEVNULL,
                stdout=self._log_handle,
                stderr=subprocess.STDOUT,
                close_fds=True,
            )
        except OSError as exc:
            self._close_log()
            return False, f"cannot start {policy}: {exc}", 0

        self._proc = proc
        self._active_policy = policy
        self._active_params = {}
        started = time.monotonic()
        start_budget = self.startup_timeout if startup_timeout is None else max(0.01, startup_timeout)
        cleanup_budget = self.stop_timeout if cleanup_timeout is None else max(0.01, cleanup_timeout)
        deadline = started + start_budget
        expected_ops = policy.removeprefix("scx_")

        while time.monotonic() < deadline:
            return_code = proc.poll()
            state = self._kernel_state()
            ops = self._kernel_ops()
            if state == "enabled" and ops in {policy, expected_ops}:
                self._state = "enabled"
                self._enabled_at = time.monotonic()
                self._fallback = False
                elapsed_ms = int((time.monotonic() - started) * 1000)
                LOG.info("sched_ext enabled: policy=%s switch_ms=%d", policy, elapsed_ms)
                return True, None, elapsed_ms
            if return_code is not None:
                reason = f"{policy} exited before registration (exit={return_code}, state={state}, ops={ops})"
                cleanup_deadline = time.monotonic() + cleanup_budget
                self._terminate_process(proc, timeout=max(0.0, cleanup_deadline - time.monotonic()))
                stopped = self._wait_kernel_state("disabled", max(0.0, cleanup_deadline - time.monotonic()))
                if stopped:
                    self._clear_owned()
                    self._state = "disabled"
                else:
                    self._state = "enabled"
                return False, reason, int((time.monotonic() - started) * 1000)
            if state == "enabled" and ops not in {expected_ops, policy}:
                reason = f"kernel registered unexpected sched_ext ops={ops!r} for {policy}"
                cleanup_deadline = time.monotonic() + cleanup_budget
                self._terminate_process(proc, timeout=max(0.01, cleanup_deadline - time.monotonic()))
                stopped = self._wait_kernel_state("disabled", max(0.0, cleanup_deadline - time.monotonic()))
                if stopped:
                    self._clear_owned()
                    self._state = "disabled"
                else:
                    self._state = "enabled"
                return False, reason, int((time.monotonic() - started) * 1000)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(self.poll_interval, remaining))

        reason = f"{policy} did not register within {start_budget:.1f}s"
        cleanup_deadline = time.monotonic() + cleanup_budget
        self._terminate_process(proc, timeout=max(0.01, cleanup_deadline - time.monotonic()))
        stopped = self._wait_kernel_state("disabled", max(0.0, cleanup_deadline - time.monotonic()))
        if stopped:
            self._clear_owned()
            self._state = "disabled"
        else:
            self._state = "enabled"
        return False, reason, int((time.monotonic() - started) * 1000)

    def _refresh_locked(self) -> None:
        if self._external_active:
            state = self._kernel_state()
            if state != "enabled":
                self._external_active = False
                self._external_ops = None
                self._state = "disabled"
            return
        if self._state != "enabled" or self._proc is None:
            return

        proc = self._proc
        return_code = proc.poll()
        state = self._kernel_state()
        ops = self._kernel_ops()
        expected = self._active_policy
        expected_ops = expected.removeprefix("scx_") if expected else None
        if return_code is None and state == "enabled" and ops in {expected, expected_ops}:
            return

        # Kernel watchdog / scheduler abort / unexpected process exit.
        self._fallback = True
        LOG.error(
            "sched_ext fallback detected: policy=%s exit=%s state=%s ops=%s",
            expected,
            return_code,
            state,
            ops,
        )
        self._terminate_process(proc)
        if self._wait_kernel_state("disabled", self.stop_timeout):
            self._clear_owned()
            self._state = "disabled"
        else:
            # Keep ownership information and report enabled until sysfs confirms
            # that the kernel detached; future apply calls will be rejected.
            self._state = "enabled"

    def _monitor_loop(self) -> None:
        while not self._stop_monitor.wait(self.watchdog_interval):
            try:
                with self._lock:
                    self._refresh_locked()
            except Exception:
                LOG.exception("sched_ext watchdog monitor failed")

    def status(self) -> dict:
        with self._lock:
            self._refresh_locked()
            if self._external_active:
                state = self._kernel_state() or "disabled"
                ops = self._external_ops
                uptime = 0
            else:
                state = self._state
                ops = self._active_policy if state == "enabled" else None
                uptime = (
                    max(0, int((time.monotonic() - self._enabled_at) * 1000))
                    if state == "enabled" and self._enabled_at is not None
                    else 0
                )
            return {
                "state": state,
                "ops": ops,
                "uptime_ms": uptime,
                "fallback": self._fallback,
            }

    def apply(self, policy: str, params=None) -> dict:
        if policy not in _POLICY_META:
            return _error("E_PARAM", f"unsupported D7 policy: {policy!r}; allowed: scx_simple, scx_rusty")
        if params is None:
            params = {}
        if not isinstance(params, dict) or params:
            return _error("E_PARAM", "D7 currently accepts an empty params object")

        with self._lock:
            self._refresh_locked()
            unsupported = self._support_error()
            if unsupported:
                return _error("E_NOT_SUPPORTED", unsupported)
            if self._state in {"enabling", "disabling"}:
                return _error("E_BUSY", "policy service is switching")
            if self._external_active or (
                self._proc is None and self._kernel_state() == "enabled"
            ):
                return _error("E_BUSY", "sched_ext is active but is not owned by this policy_service")
            if self._state == "enabled" and self._active_policy == policy:
                return {"ok": True, "ops": policy, "switch_ms": 0, "state": "enabled"}

            previous = self._active_policy if self._state == "enabled" else None
            started = time.monotonic()
            deadline = started + 3.0  # frozen interface contract: apply blocks at most 3 s
            if previous:
                remaining = deadline - time.monotonic()
                if remaining <= 0.02:
                    return _error("E_BUSY", "apply budget is exhausted before stopping the previous scheduler")
                stop_budget = min(self.stop_timeout, remaining)
                if not self._stop_owned_locked(timeout=stop_budget):
                    return _error("E_BUSY", "previous scheduler did not detach; refusing a second load")

            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                return _error("E_BUSY", "apply budget is exhausted before starting the target scheduler")
            cleanup_budget = min(self.stop_timeout, max(0.01, remaining * 0.2))
            startup_budget = min(self.startup_timeout, remaining - cleanup_budget)
            if startup_budget <= 0:
                return _error("E_BUSY", "no apply budget remains for scheduler startup")
            self._state = "enabling"
            ok, reason, _ = self._start_locked(
                policy,
                startup_timeout=startup_budget,
                cleanup_timeout=cleanup_budget,
            )
            if ok:
                elapsed = int((time.monotonic() - started) * 1000)
                return {"ok": True, "ops": policy, "switch_ms": elapsed, "state": "enabled"}

            rollback_message = ""
            remaining = deadline - time.monotonic()
            if previous and self._kernel_state() == "disabled" and remaining > 0.1:
                rollback_cleanup = min(self.stop_timeout, max(0.05, remaining * 0.2))
                rollback_startup = min(self.startup_timeout, remaining - rollback_cleanup)
                if rollback_startup > 0.01:
                    self._state = "enabling"
                    restored, restore_error, _ = self._start_locked(
                        previous,
                        startup_timeout=rollback_startup,
                        cleanup_timeout=rollback_cleanup,
                    )
                    if restored:
                        rollback_message = f"; previous policy {previous} restored"
                        LOG.warning("policy switch failed; rolled back to %s", previous)
                    else:
                        rollback_message = f"; rollback to {previous} also failed: {restore_error}"
                        LOG.critical("policy switch and rollback both failed: %s", rollback_message)
                else:
                    rollback_message = f"; rollback to {previous} skipped because the 3 s apply budget expired"
            code = "E_BUSY" if time.monotonic() >= deadline else "E_LOAD_FAIL"
            return _error(code, f"{reason}{rollback_message}")

    def unload(self) -> dict:
        with self._lock:
            self._refresh_locked()
            if self._state in {"enabling", "disabling"}:
                return _error("E_BUSY", "policy service is switching")
            if self._external_active:
                return _error("E_BUSY", "refusing to unload a scheduler owned by another process")
            if self._proc is None:
                self._fallback = False
                self._state = "disabled"
                return {"ok": True, "state": "disabled"}
            if not self._stop_owned_locked():
                return _error("E_BUSY", "sched_ext did not detach; scheduler remains owned")
            self._fallback = False
            return {"ok": True, "state": "disabled"}

    def close(self) -> None:
        self._stop_monitor.set()
        if self._monitor is not None and self._monitor is not threading.current_thread():
            self._monitor.join(timeout=max(1.0, self.watchdog_interval * 2))
        if self._external_active:
            return
        try:
            result = self.unload()
            if not result.get("ok"):
                LOG.error("policy_service shutdown could not unload scheduler: %s", result)
        except Exception:
            LOG.exception("policy_service shutdown cleanup failed")
