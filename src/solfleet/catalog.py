from __future__ import annotations

import json
from importlib.resources import files

from solfleet.models import Catalog, WorkloadSpec


def load_catalog() -> Catalog:
    raw = json.loads(files("solfleet").joinpath("data/catalog.json").read_text())
    workloads = [
        WorkloadSpec(
            id=item["id"],
            coin=item["coin"],
            coin_name=item["coin_name"],
            algorithm=item["algorithm"],
            miner=item["miner"],
            devices=list(item["devices"]),
            hashrate_unit=item["hashrate_unit"],
            metric=item["metric"],
            usd_per_unit_per_day=float(item["usd_per_unit_per_day"]),
            lol_algo=item.get("lol_algo"),
            min_memory_mb=item.get("min_memory_mb"),
            max_memory_mb=item.get("max_memory_mb"),
        )
        for item in raw["workloads"]
    ]
    return Catalog(
        as_of=raw["as_of"],
        note=raw["note"],
        cpu_draw_watts_per_core=float(raw["cpu_draw_watts_per_core"]),
        cpu_randomx_hs_per_core=list(raw["cpu_randomx_hs_per_core"]),
        gpus=list(raw["gpus"]),
        workloads=workloads,
    )
