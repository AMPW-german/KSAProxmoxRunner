from __future__ import annotations

import unittest

from linux.runner.config import load_config
from linux.runner.config import Config


def make_config(**overrides):
    values = dict(
        proxmox_url="https://proxmox.invalid", proxmox_node="node", proxmox_token_file="unused",
        baseline="baseline", proxmox_ca_file=None, control_dir="unused", results_host="127.0.0.1",
        results_port=1, opening_utc="00:00", cutoff_utc="23:59", admission_budget=900,
        boot_timeout=20, power_timeout=100, job_timeout=20,
        operation_timeout=5, graceful_timeout=3, stop_timeout=5, task_settle_timeout=5,
        cleanup_budget=100, poll_interval=1,
    )
    values.update(overrides)
    return Config(**values)


class ConfigTest(unittest.TestCase):
    def test_example_config_loads(self):
        cfg = load_config("linux/runner.toml.example")
        self.assertEqual(cfg.results_host, "192.168.10.241")

    def test_admission_budget_must_cover_power_and_cleanup(self):
        cfg = make_config(admission_budget=10)
        with self.assertRaises(ValueError):
            cfg.validate()


    def test_nonfinite_budgets_invalid(self):
        for field in ("admission_budget", "power_timeout", "cleanup_budget", "poll_interval"):
            with self.subTest(field=field):
                cfg = make_config(**{field: float("nan")})
                with self.assertRaises(ValueError):
                    cfg.validate()
                cfg = make_config(**{field: float("inf")})
                with self.assertRaises(ValueError):
                    cfg.validate()

    def test_cleanup_budget_covers_operation_and_settlement_waits(self):
        minimum = (2 * 5) + (2 * 5) + 3 + 5
        cfg = make_config(cleanup_budget=minimum - 0.1)
        with self.assertRaises(ValueError):
            cfg.validate()
        make_config(cleanup_budget=minimum).validate()

    def test_url_node_and_baseline_validation(self):
        for url in (
            "https://user@proxmox.invalid",
            "https://proxmox.invalid/api",
            "https://proxmox.invalid/?x=1",
            "https://proxmox.invalid/#x",
            "http://proxmox.invalid",
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    make_config(proxmox_url=url).validate()
        with self.assertRaises(ValueError):
            make_config(proxmox_node="nódé").validate()
        with self.assertRaises(ValueError):
            make_config(baseline="current").validate()
        with self.assertRaises(ValueError):
            make_config(baseline="bad name").validate()

    def test_results_bind_must_be_ipv4(self):
        cfg = make_config(results_host="management.local")
        with self.assertRaises(ValueError):
            cfg.validate()


if __name__ == "__main__":
    unittest.main()
