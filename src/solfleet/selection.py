from __future__ import annotations

from solfleet.gpu_support import srbminer_supports, wildrig_card, wildrig_supports
from solfleet.models import Catalog, GpuInfo, Inventory, SelectionResult, WorkloadChoice, WorkloadSpec


def reward_score(hashrate: float, usd_per_unit_per_day: float) -> float:
    """Rank a workload by expected reward. Electricity cost is not an input."""
    return hashrate * usd_per_unit_per_day


def _lookup_row(rows: list[dict], text: str, default_key: str) -> tuple[dict, bool]:
    lowered = text.lower()
    for row in rows:
        match = str(row.get("match", ""))
        if match.startswith("default"):
            continue
        if match and match in lowered:
            return row, False
    for row in rows:
        if row.get("match") == default_key:
            return row, True
    raise KeyError(default_key)


def _usable_wallet(wallets: dict[str, str], coin: str) -> bool:
    value = wallets.get(coin, "")
    if not value or "REPLACE" in value.upper():
        return False
    return True


def _fit_power(chosen: list[WorkloadChoice], limit: float) -> tuple[list[WorkloadChoice], list[str]]:
    notes: list[str] = []
    best: list[WorkloadChoice] = []
    best_score = -1.0
    count = len(chosen)
    for mask in range(1, 1 << count):
        subset = [chosen[index] for index in range(count) if mask & (1 << index)]
        draw = sum(item.estimated_draw_watts for item in subset)
        score = sum(item.score_usd_per_day for item in subset)
        if draw <= limit + 1e-6 and score > best_score:
            best = subset
            best_score = score
    if not best:
        notes.append(f"No workload fits the {limit:.0f} W availability cap.")
        return [], notes
    kept = {item.workload_id for item in best}
    for item in chosen:
        if item.workload_id not in kept:
            notes.append(
                f"Left {item.workload_id} idle: together with the others it does not fit "
                f"the {limit:.0f} W availability cap."
            )
    return best, notes


def select_workloads(
    inventory: Inventory,
    catalog: Catalog,
    *,
    installed_miners: set[str],
    wallets: dict[str, str] | None = None,
    require_wallets: bool = False,
    allow_concurrent: bool = True,
    cpu_enabled: bool = True,
    gpu_enabled: bool = True,
    reserve_cores: int = 1,
    power_limit_watts: float | None = None,
) -> SelectionResult:
    wallets = wallets or {}
    notes: list[str] = []
    groups: dict[str, list] = {}
    if cpu_enabled and inventory.cpu.physical_cores > 0:
        groups["cpu"] = []
    if gpu_enabled:
        for gpu in inventory.gpus:
            if gpu.vendor in {"nvidia", "amd"} and gpu.runtime_ok:
                if wildrig_card(gpu):
                    notes.append(
                        f"Skipped AMD {gpu.model}: this card did not produce valid hashes."
                    )
                    continue
                groups.setdefault(gpu.vendor, []).append(gpu)
            elif gpu.vendor in {"nvidia", "amd"} and not gpu.runtime_ok:
                notes.append(
                    f"Skipped {gpu.vendor.upper()} {gpu.model}: the driver runtime is not available."
                )

    # One winner per device and miner. A vendor can run SRBMiner and WildRig
    # together when the machine has both a supported card and an older one.
    best: dict[tuple[str, str], WorkloadChoice] = {}
    for spec in catalog.workloads:
        for device in spec.devices:
            for choice in _consider(
                spec,
                device,
                inventory,
                catalog,
                groups,
                installed_miners,
                wallets,
                require_wallets,
                reserve_cores,
                notes,
            ):
                key = (choice.device_class, choice.miner)
                current = best.get(key)
                if current is None or choice.score_usd_per_day > current.score_usd_per_day:
                    best[key] = choice

    chosen = list(best.values())
    if not allow_concurrent and len(chosen) > 1:
        winner = max(chosen, key=lambda item: (item.score_usd_per_day, item.workload_id))
        for item in chosen:
            if item is not winner:
                notes.append(
                    f"Concurrent mining is off, so {item.workload_id} stays idle "
                    f"in favour of {winner.workload_id}."
                )
        chosen = [winner]

    if power_limit_watts is not None and chosen:
        chosen, dropped = _fit_power(chosen, power_limit_watts)
        notes.extend(dropped)

    chosen.sort(key=lambda item: item.device_class)
    if not chosen:
        summary = "No supported workload can run on this machine."
        if notes:
            summary = summary + " " + notes[0]
    else:
        parts = [
            (
                f"{item.coin} {item.algorithm} on {item.devices_label} "
                f"(${item.score_usd_per_day:.2f}/day)"
            )
            for item in chosen
        ]
        summary = "Selected " + " and ".join(parts) + "."
    return SelectionResult(chosen=chosen, notes=notes, summary=summary)


def _consider(
    spec: WorkloadSpec,
    device: str,
    inventory: Inventory,
    catalog: Catalog,
    groups: dict[str, list],
    installed_miners: set[str],
    wallets: dict[str, str],
    require_wallets: bool,
    reserve_cores: int,
    notes: list[str],
) -> list[WorkloadChoice]:
    if device not in groups:
        return []
    fitted: list[GpuInfo] | None = None
    if device != "cpu" and (spec.min_memory_mb is not None or spec.max_memory_mb is not None):
        fitted = [
            gpu
            for gpu in groups[device]
            if gpu.memory_mb is not None
            and (spec.min_memory_mb is None or gpu.memory_mb >= spec.min_memory_mb)
            and (spec.max_memory_mb is None or gpu.memory_mb <= spec.max_memory_mb)
        ]
        if not fitted:
            if spec.max_memory_mb is not None and spec.min_memory_mb is not None:
                notes.append(
                    f"Skipped {spec.id} on {device}: no GPU reports {spec.min_memory_mb} to {spec.max_memory_mb} MiB."
                )
            elif spec.min_memory_mb is not None:
                notes.append(
                    f"Skipped {spec.id} on {device}: no GPU reports at least {spec.min_memory_mb} MiB."
                )
            else:
                notes.append(
                    f"Skipped {spec.id} on {device}: no GPU reports at most {spec.max_memory_mb} MiB."
                )
            return []
    if require_wallets and not _usable_wallet(wallets, spec.coin):
        notes.append(f"Skipped {spec.id}: the {spec.coin} wallet is not configured.")
        return []
    if spec.usd_per_unit_per_day <= 0:
        notes.append(f"Skipped {spec.id}: the reward rate is not positive.")
        return []

    if device == "cpu":
        if spec.miner not in installed_miners:
            notes.append(f"Skipped {spec.id}: {spec.miner} is not installed.")
            return []
        choice = _choice_for(spec, device, inventory, catalog, reserve_cores, spec.miner, None, notes)
        return [] if choice is None else [choice]

    cards = fitted if fitted is not None else list(groups[device])
    srb_cards = [gpu for gpu in cards if srbminer_supports(gpu)]
    wild_cards = [gpu for gpu in cards if wildrig_supports(gpu)]
    chosen: list[WorkloadChoice] = []
    if srb_cards:
        if spec.miner not in installed_miners:
            notes.append(f"Skipped {spec.id}: {spec.miner} is not installed.")
        else:
            choice = _choice_for(
                spec, device, inventory, catalog, reserve_cores, spec.miner, srb_cards, notes
            )
            if choice is not None:
                chosen.append(choice)
    if wild_cards:
        if "wildrig" not in installed_miners:
            notes.append(f"Skipped {spec.id}: wildrig is not installed.")
        else:
            choice = _choice_for(
                spec, device, inventory, catalog, reserve_cores, "wildrig", wild_cards, notes
            )
            if choice is not None:
                chosen.append(choice)
    return chosen


def _choice_for(
    spec: WorkloadSpec,
    device: str,
    inventory: Inventory,
    catalog: Catalog,
    reserve_cores: int,
    miner: str,
    gpus: list[GpuInfo] | None,
    notes: list[str],
) -> WorkloadChoice | None:
    hashrate, draw, label, defaulted, threads, indices = _estimate(
        spec, device, inventory, catalog, reserve_cores, gpus
    )
    if hashrate <= 0:
        notes.append(f"Skipped {spec.id} on {device}: estimated hashrate is zero.")
        return None
    score = reward_score(hashrate, spec.usd_per_unit_per_day)
    reason = (
        f"{label}: {hashrate:.2f} {spec.hashrate_unit} × "
        f"${spec.usd_per_unit_per_day:.6g} = ${score:.4f}/day."
    )
    if defaulted:
        reason = "Hashrate is a default for an unrecognized model. " + reason
    notes.append(f"Candidate {spec.id} on {label}: ${score:.4f}/day.")
    workload_id = spec.id if miner == spec.miner else f"{spec.id}:{miner}"
    return WorkloadChoice(
        workload_id=workload_id,
        coin=spec.coin,
        coin_name=spec.coin_name,
        algorithm=spec.algorithm,
        miner=miner,
        device_class=device,
        hashrate=hashrate,
        hashrate_unit=spec.hashrate_unit,
        score_usd_per_day=score,
        estimated_draw_watts=draw,
        devices_label=label,
        using_default_estimate=defaulted,
        reason=reason,
        lol_algo=spec.lol_algo,
        device_indices=indices,
        threads=threads,
    )


def _estimate(
    spec: WorkloadSpec,
    device: str,
    inventory: Inventory,
    catalog: Catalog,
    reserve_cores: int,
    gpus: list[GpuInfo] | None = None,
) -> tuple[float, float, str, bool, int | None, list[int]]:
    if device == "cpu":
        cores = inventory.cpu.physical_cores
        if cores > 2:
            used = max(1, cores - max(0, reserve_cores))
        else:
            used = max(1, cores)
        # RandomX needs about 2 MB of L3 cache per mining thread.
        # A CPU with two or more cores still runs two threads when L3 is only about 3 MB.
        if inventory.cpu.l3_kb:
            cache_threads = max(1, inventory.cpu.l3_kb // 2048)
            if cores >= 2:
                cache_threads = max(2, cache_threads)
            used = min(used, cache_threads)
        row, defaulted = _lookup_row(catalog.cpu_randomx_hs_per_core, inventory.cpu.model, "default")
        per_core = float(row["hs"])
        hashrate = per_core * used
        draw = catalog.cpu_draw_watts_per_core * used
        label = f"{inventory.cpu.model} ({used} cores)"
        return hashrate, draw, label, defaulted, used, []

    if gpus is None:
        gpus = [gpu for gpu in inventory.gpus if gpu.vendor == device and gpu.runtime_ok]
        if spec.min_memory_mb is not None or spec.max_memory_mb is not None:
            gpus = [
                gpu
                for gpu in gpus
                if gpu.memory_mb is not None
                and (spec.min_memory_mb is None or gpu.memory_mb >= spec.min_memory_mb)
                and (spec.max_memory_mb is None or gpu.memory_mb <= spec.max_memory_mb)
            ]
    total_hash = 0.0
    total_draw = 0.0
    defaulted = False
    names: list[str] = []
    indices: list[int] = []
    default_key = "default_nvidia" if device == "nvidia" else "default_amd"
    for gpu in gpus:
        row, row_default = _lookup_row(catalog.gpus, gpu.model, default_key)
        defaulted = defaulted or row_default
        total_hash += float(row[spec.metric])
        total_draw += float(row["draw_watts"])
        names.append(gpu.model)
        indices.append(gpu.index)
    if len(names) == 1:
        label = names[0]
    else:
        label = f"{len(names)}× {names[0]}"
    return total_hash, total_draw, label, defaulted, None, indices
