from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class CpuInfo:
    model: str
    physical_cores: int
    logical_cores: int
    l3_kb: int | None = None


@dataclass
class GpuInfo:
    vendor: str
    model: str
    index: int
    memory_mb: int | None
    driver: str | None
    runtime_ok: bool


@dataclass
class Inventory:
    cpu: CpuInfo
    memory_mb: int
    gpus: list[GpuInfo]

    def summary(self) -> str:
        parts = [self.cpu.model]
        for gpu in self.gpus:
            parts.append(gpu.model)
        return " · ".join(parts)


@dataclass
class WorkloadSpec:
    id: str
    coin: str
    coin_name: str
    algorithm: str
    miner: str
    devices: list[str]
    hashrate_unit: str
    metric: str
    usd_per_unit_per_day: float
    lol_algo: str | None = None
    min_memory_mb: int | None = None
    max_memory_mb: int | None = None


@dataclass
class Catalog:
    as_of: str
    note: str
    cpu_draw_watts_per_core: float
    cpu_randomx_hs_per_core: list[dict]
    gpus: list[dict]
    workloads: list[WorkloadSpec]


@dataclass
class WorkloadChoice:
    workload_id: str
    coin: str
    coin_name: str
    algorithm: str
    miner: str
    device_class: str
    hashrate: float
    hashrate_unit: str
    score_usd_per_day: float
    estimated_draw_watts: float
    devices_label: str
    using_default_estimate: bool
    reason: str
    lol_algo: str | None = None
    device_indices: list[int] = field(default_factory=list)
    threads: int | None = None


@dataclass
class SelectionResult:
    chosen: list[WorkloadChoice]
    notes: list[str]
    summary: str


@dataclass
class Verdict:
    allowed: bool
    reason: str
    power_limit_watts: float | None = None
    shutdown_requested: bool = False
    lease_expires_at: datetime | None = None
    wake_after_seconds: int | None = None

    @classmethod
    def deny(
        cls,
        reason: str,
        *,
        shutdown_requested: bool = False,
        wake_after_seconds: int | None = None,
    ) -> Verdict:
        return cls(
            allowed=False,
            reason=reason,
            shutdown_requested=shutdown_requested,
            wake_after_seconds=wake_after_seconds,
        )

    @classmethod
    def allow(
        cls,
        reason: str,
        *,
        lease_expires_at: datetime,
        power_limit_watts: float | None,
    ) -> Verdict:
        return cls(
            allowed=True,
            reason=reason,
            lease_expires_at=lease_expires_at,
            power_limit_watts=power_limit_watts,
            shutdown_requested=False,
        )
