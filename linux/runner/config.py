"""TOML configuration for stage 1."""

from __future__ import annotations

import ipaddress
import math
import re
import tomllib
import urllib.parse
from dataclasses import dataclass
from pathlib import Path


_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]*\Z")


@dataclass(frozen=True)
class Config:
    proxmox_url: str
    proxmox_node: str
    proxmox_token_file: str
    baseline: str
    proxmox_ca_file: str | None
    control_dir: str
    results_host: str
    results_port: int
    opening_utc: str
    cutoff_utc: str
    admission_budget: float
    boot_timeout: float
    power_timeout: float
    job_timeout: float
    operation_timeout: float
    graceful_timeout: float
    stop_timeout: float
    task_settle_timeout: float
    cleanup_budget: float
    poll_interval: float
    discord_token_file: str | None = None
    discord_channel_id: str | None = None

    @property
    def minimum_admission_budget(self) -> float:
        return self.operation_timeout + self.power_timeout + self.cleanup_budget

    def validate(self) -> None:
        positive = (
            self.admission_budget,
            self.boot_timeout,
            self.power_timeout,
            self.job_timeout,
            self.operation_timeout,
            self.graceful_timeout,
            self.stop_timeout,
            self.task_settle_timeout,
            self.cleanup_budget,
            self.poll_interval,
        )
        if any(not math.isfinite(value) or value <= 0 for value in positive):
            raise ValueError("timeouts, budgets, and poll_interval must be finite positive numbers")
        if ipaddress.ip_address(self.results_host).version != 4:
            raise ValueError("results host must be an IPv4 address")
        if not 1 <= self.results_port <= 65535:
            raise ValueError("results port must be a valid TCP port")
        if not self.control_dir or not self.proxmox_node or not self.proxmox_token_file or not self.baseline:
            raise ValueError("control_dir, proxmox node, token file, and baseline are required")
        parsed = urllib.parse.urlsplit(self.proxmox_url)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("proxmox url must be a credential-free HTTPS host URL")
        if not _NAME_RE.fullmatch(self.proxmox_node):
            raise ValueError("proxmox node must be a conservative ASCII name")
        if not _NAME_RE.fullmatch(self.baseline) or self.baseline == "current":
            raise ValueError("baseline must be a conservative ASCII snapshot name and not reserved current")
        if self.power_timeout < self.boot_timeout + self.job_timeout:
            raise ValueError("power timeout must cover boot and job timeouts")
        minimum_cleanup = (2 * self.operation_timeout) + (2 * self.task_settle_timeout) + self.graceful_timeout + self.stop_timeout
        if self.cleanup_budget < minimum_cleanup:
            raise ValueError("cleanup_budget must cover shutdown, graceful wait, stop, rollback, and API overhead")
        if self.admission_budget < self.minimum_admission_budget:
            raise ValueError("admission_budget must cover initial rollback, power, and cleanup budgets")
        _minutes(self.opening_utc)
        _minutes(self.cutoff_utc)
        if _minutes(self.opening_utc) >= _minutes(self.cutoff_utc):
            raise ValueError("opening_utc must precede cutoff_utc in the same UTC day")


def _minutes(value: str) -> int:
    hour, minute = value.split(":", 1)
    h, m = int(hour), int(minute)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError("UTC time must be HH:MM")
    return h * 60 + m


def load_config(path: str | Path) -> Config:
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    p = raw.get("proxmox", {})
    r = raw.get("results", {})
    s = raw.get("schedule", {})
    t = raw.get("timeouts", {})
    d = raw.get("discord", {})
    cfg = Config(
        proxmox_url=p.get("url", "https://192.168.10.253:8006"),
        proxmox_node=p.get("node", ""),
        proxmox_token_file=p.get("token_credential_file", ""),
        baseline=p.get("baseline", "baseline"),
        proxmox_ca_file=p.get("ca_file"),
        control_dir=raw.get("control_dir", ""),
        results_host=r.get("host", "192.168.10.241"),
        results_port=int(r.get("port", 8765)),
        opening_utc=s.get("opening_utc", "00:00"),
        cutoff_utc=s.get("cutoff_utc", "23:00"),
        admission_budget=float(s.get("admission_budget", 2000)),
        boot_timeout=float(t.get("boot", 300)),
        power_timeout=float(t.get("power", 900)),
        job_timeout=float(t.get("job", 300)),
        operation_timeout=float(t.get("operation", 120)),
        graceful_timeout=float(t.get("graceful_shutdown", 120)),
        stop_timeout=float(t.get("stop", 60)),
        task_settle_timeout=float(t.get("task_settle", 180)),
        cleanup_budget=float(t.get("cleanup_budget", 900)),
        poll_interval=float(t.get("poll_interval", 1)),
        discord_token_file=d.get("token_credential_file"),
        discord_channel_id=d.get("channel_id"),
    )
    cfg.validate()
    return cfg
