# SPDX-License-Identifier: Apache-2.0
"""Schema checks for the kernel-side observer's JSONL contract."""

from __future__ import annotations

import unittest

from agent.validation import validate_observation_dict


class TestKernelObserverSchema(unittest.TestCase):
    def test_full_observation_with_cgroup_matches_interface_contract(self):
        record = {
            "ts": 1796000000123,
            "window_ms": 1000,
            "util": 0.72,
            "nr_running": 3.1,
            "runq_p99_us": 820,
            "wakeup_rate": 1200,
            "ctx_switch_rate": 9800,
            "psi_cpu_some": 0.34,
            "psi_io_some": 0.05,
            "cgroups": [{"name": "ace.slice", "weight": 100, "usage_us": 740000}],
        }
        self.assertEqual(validate_observation_dict(record), [])

    def test_empty_cgroup_list_is_valid_when_no_managed_cgroup_is_configured(self):
        record = {
            "ts": 1796000000123,
            "window_ms": 1000,
            "util": 0.0,
            "nr_running": 0.0,
            "runq_p99_us": 0,
            "wakeup_rate": 0,
            "ctx_switch_rate": 0,
            "psi_cpu_some": 0.0,
            "psi_io_some": 0.0,
            "cgroups": [],
        }
        self.assertEqual(validate_observation_dict(record), [])


if __name__ == "__main__":
    unittest.main()
