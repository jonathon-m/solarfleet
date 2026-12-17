from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ThermalLimits:
    cpu_temp_c: float = 90
    gpu_temp_c: float = 83
    resume_margin_c: float = 8


@dataclass
class ThermalDecision:
    block_cpu: bool
    block_gpu: bool
    messages: list[str]


def _gate(current: float | None, limit: float, margin: float, already_blocked: bool) -> bool:
    if current is None:
        return False
    if already_blocked:
        return current > limit - margin
    return current >= limit


def thermal_decision(
    *,
    cpu_temp_c: float | None,
    gpu_temps_c: list[float],
    limits: ThermalLimits,
    cpu_blocked: bool,
    gpu_blocked: bool,
) -> ThermalDecision:
    messages: list[str] = []
    block_cpu = _gate(cpu_temp_c, limits.cpu_temp_c, limits.resume_margin_c, cpu_blocked)
    if block_cpu and cpu_temp_c is not None:
        messages.append(
            f"CPU temperature {cpu_temp_c:.0f}°C is at or above the {limits.cpu_temp_c:.0f}°C limit. CPU mining is paused."
        )
    hottest = max(gpu_temps_c) if gpu_temps_c else None
    block_gpu = _gate(hottest, limits.gpu_temp_c, limits.resume_margin_c, gpu_blocked)
    if block_gpu and hottest is not None:
        messages.append(
            f"GPU temperature {hottest:.0f}°C is at or above the {limits.gpu_temp_c:.0f}°C limit. GPU mining is paused."
        )
    return ThermalDecision(block_cpu=block_cpu, block_gpu=block_gpu, messages=messages)
