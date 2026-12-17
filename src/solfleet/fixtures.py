from __future__ import annotations

from solfleet.models import CpuInfo, GpuInfo, Inventory


def shed() -> Inventory:
    return Inventory(
        cpu=CpuInfo("AMD Ryzen 5 5600 6-Core Processor", physical_cores=6, logical_cores=12),
        memory_mb=32000,
        gpus=[],
    )


def garage() -> Inventory:
    return Inventory(
        cpu=CpuInfo("AMD Ryzen 5 5600 6-Core Processor", physical_cores=6, logical_cores=12),
        memory_mb=32000,
        gpus=[
            GpuInfo(
                vendor="nvidia",
                model="NVIDIA GeForce RTX 4070",
                index=0,
                memory_mb=12282,
                driver="550.90.07",
                runtime_ok=True,
            )
        ],
    )


def loft() -> Inventory:
    return Inventory(
        cpu=CpuInfo("AMD Ryzen 5 5600 6-Core Processor", physical_cores=6, logical_cores=12),
        memory_mb=16000,
        gpus=[
            GpuInfo(
                vendor="amd",
                model="Radeon RX 6600",
                index=0,
                memory_mb=8176,
                driver="rocm",
                runtime_ok=True,
            )
        ],
    )


FIXTURES = {
    "shed": shed,
    "garage": garage,
    "loft": loft,
}


def load_fixture(name: str) -> Inventory:
    try:
        return FIXTURES[name]()
    except KeyError as exc:
        known = ", ".join(sorted(FIXTURES))
        raise KeyError(f"Unknown hardware fixture {name!r}. Known: {known}") from exc
