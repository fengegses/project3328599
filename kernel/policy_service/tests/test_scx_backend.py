# SPDX-License-Identifier: Apache-2.0
"""D7 real-backend tests using fake sched_ext sysfs and fake child processes.

These tests never load a real BPF scheduler and do not require root.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scx_backend import ScxBackend


class FakeProcess:
    def __init__(self, state_file: Path, ops_file: Path, policy: str, *, fail=False):
        self.state_file = state_file
        self.ops_file = ops_file
        self.policy = policy
        self.returncode = 1 if fail else None
        if not fail:
            self.state_file.write_text("enabled\n", encoding="utf-8")
            self.ops_file.write_text(policy.removeprefix("scx_") + "\n", encoding="utf-8")

    def poll(self):
        return self.returncode

    def terminate(self):
        self.state_file.write_text("disabled\n", encoding="utf-8")
        self.returncode = 0

    def kill(self):
        self.state_file.write_text("disabled\n", encoding="utf-8")
        self.returncode = -9

    def wait(self, timeout=None):
        if self.returncode is None:
            self.terminate()
        return self.returncode

    def crash(self):
        self.state_file.write_text("disabled\n", encoding="utf-8")
        self.returncode = 137


class FakePopenFactory:
    def __init__(self, state_file: Path, ops_file: Path, fail_policies=()):
        self.state_file = state_file
        self.ops_file = ops_file
        self.fail_policies = set(fail_policies)
        self.processes = []

    def __call__(self, command, **kwargs):
        policy = Path(command[0]).name
        proc = FakeProcess(
            self.state_file,
            self.ops_file,
            policy,
            fail=policy in self.fail_policies,
        )
        self.processes.append(proc)
        return proc


class ScxBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir()
        for name in ("scx_simple", "scx_rusty"):
            path = self.bin_dir / name
            path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            path.chmod(0o755)
        self.sysfs = root / "sched_ext"
        (self.sysfs / "root").mkdir(parents=True)
        self.state_file = self.sysfs / "state"
        self.ops_file = self.sysfs / "root" / "ops"
        self.state_file.write_text("disabled\n", encoding="utf-8")
        self.ops_file.write_text("", encoding="utf-8")
        self.btf = root / "btf" / "vmlinux"
        self.btf.parent.mkdir()
        self.btf.write_text("fake-btf", encoding="utf-8")
        self.factory = FakePopenFactory(self.state_file, self.ops_file)
        self.backend = self.make_backend()

    def make_backend(self, **kwargs):
        options = {
            "bin_dir": str(self.bin_dir),
            "sysfs_root": str(self.sysfs),
            "btf_path": str(self.btf),
            "expected_kernel": "6.12.119",
            "kernel_release": "6.12.119-test",
            "log_dir": str(Path(self.tmp.name) / "logs"),
            "startup_timeout": 0.05,
            "stop_timeout": 0.05,
            "poll_interval": 0.001,
            "popen_factory": self.factory,
            "require_root": False,
            "start_monitor": False,
        }
        options.update(kwargs)
        return ScxBackend(**options)

    def tearDown(self):
        self.backend.close()
        self.tmp.cleanup()

    def test_policy_catalog_only_advertises_installed_d7_binaries(self):
        self.assertEqual([p["name"] for p in self.backend.policies()], ["scx_simple", "scx_rusty"])
        (self.bin_dir / "scx_rusty").unlink()
        self.assertEqual([p["name"] for p in self.backend.policies()], ["scx_simple"])

    def test_apply_idempotency_status_and_unload(self):
        first = self.backend.apply("scx_simple", {})
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["ops"], "scx_simple")
        self.assertEqual(self.backend.apply("scx_simple", {})["switch_ms"], 0)
        self.assertEqual(self.backend.status()["state"], "enabled")
        self.assertEqual(self.backend.unload(), {"ok": True, "state": "disabled"})
        self.assertEqual(self.backend.status()["state"], "disabled")

    def test_hot_switch_between_simple_and_rusty(self):
        self.assertTrue(self.backend.apply("scx_simple", {})["ok"])
        first_proc = self.factory.processes[-1]
        result = self.backend.apply("scx_rusty", {})
        self.assertTrue(result["ok"], result)
        self.assertEqual(first_proc.poll(), 0)
        self.assertEqual(self.backend.status()["ops"], "scx_rusty")

    def test_failed_switch_rolls_back_previous_scheduler(self):
        self.assertTrue(self.backend.apply("scx_simple", {})["ok"])
        self.factory.fail_policies.add("scx_rusty")
        result = self.backend.apply("scx_rusty", {})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "E_LOAD_FAIL")
        self.assertIn("scx_simple restored", result["error"]["message"])
        self.assertEqual(self.backend.status()["state"], "enabled")
        self.assertEqual(self.backend.status()["ops"], "scx_simple")

    def test_watchdog_fallback_is_detected_and_reported(self):
        self.assertTrue(self.backend.apply("scx_simple", {})["ok"])
        proc = self.factory.processes[-1]
        proc.crash()
        status = self.backend.status()
        self.assertTrue(status["fallback"])
        self.assertEqual(status["state"], "disabled")
        self.assertIsNone(status["ops"])

    def test_unsupported_kernel_and_missing_btf_are_structured(self):
        wrong_kernel = self.make_backend(kernel_release="7.0.0")
        try:
            result = wrong_kernel.apply("scx_simple", {})
            self.assertEqual(result["error"]["code"], "E_NOT_SUPPORTED")
        finally:
            wrong_kernel.close()
        self.btf.unlink()
        result = self.backend.apply("scx_simple", {})
        self.assertEqual(result["error"]["code"], "E_NOT_SUPPORTED")

    def test_non_empty_params_and_unknown_policy_are_rejected(self):
        self.assertEqual(self.backend.apply("scx_simple", {"arbitrary": "value"})["error"]["code"], "E_PARAM")
        self.assertEqual(self.backend.apply("scx_lavd", {})["error"]["code"], "E_PARAM")

    def test_process_termination_shares_one_deadline_for_term_and_kill(self):
        import subprocess

        class StubbornProcess:
            def __init__(self):
                self.killed = False
                self.wait_timeouts = []

            def poll(self):
                return -9 if self.killed else None

            def terminate(self):
                pass

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.wait_timeouts.append(timeout)
                if not self.killed:
                    raise subprocess.TimeoutExpired("scx_simple", timeout)
                return -9

        proc = StubbornProcess()
        budget = 0.05
        self.backend._terminate_process(proc, timeout=budget)
        self.assertTrue(proc.killed)
        self.assertEqual(len(proc.wait_timeouts), 2)
        self.assertLessEqual(sum(proc.wait_timeouts), budget + 1e-9)

    def test_d7_shell_launchers_pass_bash_syntax_check(self):
        repo_root = Path(__file__).resolve().parents[3]
        for relative in (
            "kernel/policy_service/run-scx.sh",
            "kernel/policy_service/verify-d7-real.sh",
        ):
            script = repo_root / relative
            result = subprocess.run(
                ["bash", "-n", str(script)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, f"{relative}: {result.stderr}")

    def test_unknown_external_scheduler_is_never_unloaded_or_replaced(self):
        self.state_file.write_text("enabled\n", encoding="utf-8")
        self.ops_file.write_text("foreign\n", encoding="utf-8")
        other = self.make_backend()
        try:
            self.assertEqual(other.apply("scx_simple", {})["error"]["code"], "E_BUSY")
            self.assertEqual(other.unload()["error"]["code"], "E_BUSY")
            self.assertEqual(self.state_file.read_text(encoding="utf-8").strip(), "enabled")
        finally:
            other.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
