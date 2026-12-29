"""Fleet setup that Home Assistant owns, and each discovered PC applies."""

from __future__ import annotations

from pathlib import Path

import yaml

from solfleet.miners import POOL_RE, WALLET_RE, ZANO_WALLET_RE
from solfleet.runtime_install import (
    DEFAULT_PRE_POLARIS_RUNTIME,
    PRE_POLARIS_RUNTIME_CHOICES,
    usable_pre_polaris_runtime,
)
from solfleet.wifi import usable_wifi

COINS = ("XMR", "RVN", "ZANO")
COIN_NAMES = {"XMR": "Monero", "RVN": "Ravencoin", "ZANO": "Zano"}
DEFAULT_POOLS = {
    "XMR": "mine.c3pool.com:13333",
    "RVN": "rvn.2miners.com:6060",
    "ZANO": "au.lproute.com:8866",
}
# The previous default. A saved copy of this exact pool is moved to the new default.
PREVIOUS_XMR_POOL = "pool.supportxmr.com:3333"
# Dated 2026-12-24. A card mines a coin only when its reported memory meets the floor.
# KawPow epoch 624 needs 6016 MB, and a card reporting 6144 MiB could not allocate it.
# Ravencoin therefore starts at 8000 MiB. Zano ProgPoWZ fits a card that reports 2048 MiB.
GPU_COIN_MEMORY_MB = {"ZANO": 2048, "RVN": 8000}


def wallet_matches(coin: str, value: str) -> bool:
    pattern = ZANO_WALLET_RE if coin == "ZANO" else WALLET_RE
    return pattern.fullmatch(value) is not None


APPLIED_KEYS = (
    "reserve_cores",
    "allow_concurrent_cpu_gpu",
    "cpu_enabled",
    "gpu_enabled",
    "poll_interval_seconds",
    "amd_opencl_runtime",
)


def usable_wallets(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    wallets: dict[str, str] = {}
    for coin in COINS:
        value = raw.get(coin)
        if isinstance(value, str) and wallet_matches(coin, value.strip()):
            wallets[coin] = value.strip()
    return wallets


def usable_pools(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    pools: dict[str, str] = {}
    for coin in COINS:
        value = raw.get(coin)
        if isinstance(value, str) and POOL_RE.fullmatch(value.strip()):
            pools[coin] = value.strip()
    return pools


def replace_previous_xmr_pool(pools: dict[str, str]) -> dict[str, str]:
    updated = dict(pools)
    if updated.get("XMR") == PREVIOUS_XMR_POOL:
        updated["XMR"] = DEFAULT_POOLS["XMR"]
    return updated


def parse_devices(payload: object) -> dict | None:
    """Hardware a controller reports. None means the report did not include any."""
    if not isinstance(payload, dict):
        return None
    hardware = payload.get("hardware")
    if not isinstance(hardware, dict):
        return None
    gpus = []
    for item in hardware.get("gpus") or []:
        if not isinstance(item, dict):
            continue
        vendor = item.get("vendor")
        if vendor not in {"nvidia", "amd"}:
            continue
        memory = item.get("memory_mb")
        gpus.append(
            {
                "vendor": vendor,
                "runtime_ok": item.get("runtime_ok") is True,
                "memory_mb": memory if isinstance(memory, int) else None,
            }
        )
    return {"cpu": hardware.get("cpu") is True, "gpus": gpus}


def coins_for_devices(devices: dict, *, cpu_enabled: bool, gpu_enabled: bool) -> list[str]:
    coins: list[str] = []
    if devices.get("cpu") and cpu_enabled:
        coins.append("XMR")
    if gpu_enabled:
        ready = [
            gpu.get("memory_mb")
            for gpu in devices.get("gpus") or []
            if gpu.get("runtime_ok") and isinstance(gpu.get("memory_mb"), int)
        ]
        zano_floor = GPU_COIN_MEMORY_MB["ZANO"]
        rvn_floor = GPU_COIN_MEMORY_MB["RVN"]
        if any(memory >= rvn_floor for memory in ready):
            coins.append("RVN")
        if any(zano_floor <= memory < rvn_floor for memory in ready):
            coins.append("ZANO")
    return coins


def _pool_for(coin: str, pools: dict[str, str]) -> str | None:
    return pools.get(coin) or DEFAULT_POOLS.get(coin)


def assign_config(settings, devices: dict) -> dict:
    """Wallets and shared options for one discovered PC. Secrets stay inside this dict."""
    wallets = usable_wallets(settings.wallets)
    pools = usable_pools(settings.pools)
    chosen_wallets: dict[str, str] = {}
    chosen_pools: dict[str, str] = {}
    missing_wallet: list[str] = []
    missing_pool: list[str] = []
    for coin in coins_for_devices(
        devices,
        cpu_enabled=bool(settings.cpu_enabled),
        gpu_enabled=bool(settings.gpu_enabled),
    ):
        wallet = wallets.get(coin)
        pool = _pool_for(coin, pools)
        if not wallet:
            missing_wallet.append(coin)
            continue
        if not pool:
            missing_pool.append(coin)
            continue
        chosen_wallets[coin] = wallet
        chosen_pools[coin] = pool
    return {
        "ready": True,
        "wallets": chosen_wallets,
        "pools": chosen_pools,
        "reserve_cores": int(settings.reserve_cores),
        "allow_concurrent_cpu_gpu": bool(settings.allow_concurrent_cpu_gpu),
        "cpu_enabled": bool(settings.cpu_enabled),
        "gpu_enabled": bool(settings.gpu_enabled),
        "poll_interval_seconds": float(settings.client_poll_seconds),
        "missing_wallets": missing_wallet,
        "missing_pools": missing_pool,
        "wifi": _wifi_config(settings),
        "amd_opencl_runtime": usable_pre_polaris_runtime(getattr(settings, "amd_opencl_runtime", ""))
        or DEFAULT_PRE_POLARIS_RUNTIME,
    }


def _wifi_config(settings) -> dict | None:
    try:
        parsed = usable_wifi(getattr(settings, "wifi_ssid", ""), getattr(settings, "wifi_password", ""))
    except ValueError:
        return None
    if parsed is None:
        return None
    ssid, password = parsed
    return {"ssid": ssid, "password": password}


def describe_setup(settings, devices: dict | None) -> dict:
    """Operator-facing setup state. Wallet addresses are not included."""
    if devices is None:
        return {
            "discovered": False,
            "coins": [],
            "missing": [],
            "summary": "Waiting for this PC to report its hardware.",
        }
    wallets = usable_wallets(settings.wallets)
    pools = usable_pools(settings.pools)
    coins = coins_for_devices(
        devices,
        cpu_enabled=bool(settings.cpu_enabled),
        gpu_enabled=bool(settings.gpu_enabled),
    )
    ready = []
    missing = []
    for coin in coins:
        if wallets.get(coin) and _pool_for(coin, pools):
            ready.append(coin)
        else:
            missing.append(coin)
    dark = [gpu for gpu in devices.get("gpus") or [] if not gpu.get("runtime_ok")]
    sentences = []
    if ready:
        sentences.append("App settings applied for " + _names(ready) + ".")
    if missing:
        sentences.append("Add " + _names(missing) + " in the app to finish setup.")
    if not coins and not dark:
        sentences.append("This PC reported no CPU or GPU this app can mine with.")
    if dark:
        sentences.append("A GPU was reported without a working runtime, so no wallet was sent for it.")
    if not sentences:
        sentences.append("No setup has been applied yet.")
    return {
        "discovered": True,
        "coins": ready,
        "missing": missing,
        "summary": " ".join(sentences),
    }


def public_client_setup(settings) -> dict:
    wallets = usable_wallets(settings.wallets)
    return {
        "wallets_set": {coin: coin in wallets for coin in COINS},
        "pools": {coin: _pool_for(coin, usable_pools(settings.pools)) for coin in COINS},
        "reserve_cores": int(settings.reserve_cores),
        "allow_concurrent_cpu_gpu": bool(settings.allow_concurrent_cpu_gpu),
        "cpu_enabled": bool(settings.cpu_enabled),
        "gpu_enabled": bool(settings.gpu_enabled),
        "client_poll_seconds": float(settings.client_poll_seconds),
        "wifi_ssid": str(getattr(settings, "wifi_ssid", "") or ""),
        "wifi_set": bool(str(getattr(settings, "wifi_ssid", "") or "").strip()),
        "amd_opencl_runtime": usable_pre_polaris_runtime(getattr(settings, "amd_opencl_runtime", ""))
        or DEFAULT_PRE_POLARIS_RUNTIME,
        "amd_opencl_runtimes": [
            {"version": version, "label": label} for version, label in PRE_POLARIS_RUNTIME_CHOICES
        ],
    }


def apply_client_setup(settings, payload: object) -> str | None:
    """Copy a permission document's config onto the controller. Returns a short note."""
    if not isinstance(payload, dict) or payload.get("machine_id") != settings.machine_id:
        return None
    config = payload.get("config")
    if not isinstance(config, dict) or config.get("ready") is not True:
        return None
    settings.wallets = usable_wallets(config.get("wallets"))
    settings.pools = usable_pools(config.get("pools"))
    _apply_numbers(settings, config)
    chosen = usable_pre_polaris_runtime(config.get("amd_opencl_runtime"))
    if chosen:
        settings.amd_opencl_runtime = chosen
    _persist(settings)
    coins = list(settings.wallets)
    if coins:
        return "App settings applied for " + _names(coins) + "."
    missing = config.get("missing_wallets") or []
    if missing:
        return "App settings applied. " + _names([str(coin) for coin in missing if coin in COINS]) + " still need a wallet."
    return "App settings applied. No wallet matches this PC."


def profile_from_settings(settings) -> dict:
    return {
        "wallets": usable_wallets(settings.wallets),
        "pools": usable_pools(settings.pools),
        "reserve_cores": int(settings.reserve_cores),
        "allow_concurrent_cpu_gpu": bool(settings.allow_concurrent_cpu_gpu),
        "cpu_enabled": bool(settings.cpu_enabled),
        "gpu_enabled": bool(settings.gpu_enabled),
        "client_poll_seconds": float(settings.client_poll_seconds),
        "wifi_ssid": str(getattr(settings, "wifi_ssid", "") or ""),
        "wifi_password": str(getattr(settings, "wifi_password", "") or ""),
        "amd_opencl_runtime": usable_pre_polaris_runtime(getattr(settings, "amd_opencl_runtime", ""))
        or DEFAULT_PRE_POLARIS_RUNTIME,
    }


def restore_profile(settings, profile: dict) -> None:
    if not isinstance(profile, dict):
        return
    # A Wi-Fi-only record is restored after the add-on options load. Leave those wallets in place.
    if "wallets" in profile:
        settings.wallets = usable_wallets(profile.get("wallets"))
    pools = usable_pools(profile.get("pools"))
    if pools:
        merged = usable_pools(settings.pools)
        merged.update(pools)
        for coin, pool in DEFAULT_POOLS.items():
            merged.setdefault(coin, pool)
        settings.pools = replace_previous_xmr_pool(merged)
    update_profile(
        settings,
        {key: value for key, value in profile.items() if key not in {"wallets", "pools"}},
    )
    if "wifi_password" in profile and isinstance(profile.get("wifi_password"), str):
        settings.wifi_password = profile["wifi_password"]


def update_profile(settings, data: dict) -> None:
    if not isinstance(data, dict):
        raise ValueError("Client setup must be an object.")
    wallets = usable_wallets(settings.wallets)
    incoming = data.get("wallets")
    if incoming is not None:
        if not isinstance(incoming, dict):
            raise ValueError("Wallets must be a mapping of coin to address.")
        for coin in COINS:
            if coin not in incoming:
                continue
            value = incoming[coin]
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            if not isinstance(value, str) or not wallet_matches(coin, value.strip()):
                raise ValueError(f"The {COIN_NAMES[coin]} wallet is not a usable address.")
            wallets[coin] = value.strip()
    settings.wallets = wallets
    if "pools" in data:
        if not isinstance(data["pools"], dict):
            raise ValueError("Pools must be a mapping of coin to host:port.")
        pools = usable_pools(settings.pools)
        for coin in COINS:
            if coin not in data["pools"]:
                continue
            value = str(data["pools"][coin] or "").strip()
            if not value:
                continue
            if POOL_RE.fullmatch(value) is None:
                raise ValueError(f"The {COIN_NAMES[coin]} pool must look like host:port.")
            pools[coin] = value
        settings.pools = pools
    if "reserve_cores" in data:
        settings.reserve_cores = _bounded_int(data["reserve_cores"], "Reserve cores", 0, 64)
    if "client_poll_seconds" in data:
        settings.client_poll_seconds = _bounded_float(data["client_poll_seconds"], "Poll interval", 1, 300)
    if "allow_concurrent_cpu_gpu" in data:
        settings.allow_concurrent_cpu_gpu = bool(data["allow_concurrent_cpu_gpu"])
    if "cpu_enabled" in data:
        settings.cpu_enabled = bool(data["cpu_enabled"])
    if "gpu_enabled" in data:
        settings.gpu_enabled = bool(data["gpu_enabled"])
    if "wifi_ssid" in data or "wifi_password" in data:
        ssid = data["wifi_ssid"] if "wifi_ssid" in data else getattr(settings, "wifi_ssid", "")
        if not isinstance(ssid, str):
            raise ValueError("The Wi-Fi network name must be text.")
        if not ssid.strip():
            settings.wifi_ssid = ""
            settings.wifi_password = ""
        else:
            incoming = data.get("wifi_password")
            if isinstance(incoming, str) and incoming:
                password = incoming
            else:
                password = getattr(settings, "wifi_password", "") or ""
            parsed = usable_wifi(ssid, password)
            if parsed is None:
                raise ValueError("The Wi-Fi network name must be 1 to 32 characters.")
            settings.wifi_ssid, settings.wifi_password = parsed
    if "amd_opencl_runtime" in data:
        chosen = usable_pre_polaris_runtime(data.get("amd_opencl_runtime"))
        if chosen is None:
            raise ValueError("Choose an OpenCL runtime from the list.")
        settings.amd_opencl_runtime = chosen


def load_applied_file(secrets_file: str | None) -> dict:
    if not secrets_file:
        return {}
    path = Path(secrets_file).with_name("applied.yaml")
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return {}
    return {key: data[key] for key in APPLIED_KEYS if key in data}


def _apply_numbers(settings, config: dict) -> None:
    if "reserve_cores" in config:
        settings.reserve_cores = _bounded_int(config["reserve_cores"], "Reserve cores", 0, 64)
    if "poll_interval_seconds" in config:
        settings.poll_interval_seconds = _bounded_float(config["poll_interval_seconds"], "Poll interval", 1, 300)
    if "allow_concurrent_cpu_gpu" in config:
        settings.allow_concurrent_cpu_gpu = config["allow_concurrent_cpu_gpu"] is True
    if "cpu_enabled" in config:
        settings.cpu_enabled = config["cpu_enabled"] is True
    if "gpu_enabled" in config:
        settings.gpu_enabled = config["gpu_enabled"] is True


def _persist(settings) -> None:
    secrets_file = getattr(settings, "secrets_file", None)
    if not secrets_file:
        return
    path = Path(secrets_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict = {}
    if path.exists():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            existing = loaded
    if getattr(settings, "token", None):
        existing["token"] = settings.token
    existing["wallets"] = dict(settings.wallets)
    existing["pools"] = dict(settings.pools)
    path.write_text(yaml.safe_dump(existing, sort_keys=False), encoding="utf-8")
    path.chmod(0o600)
    applied = {
        "reserve_cores": settings.reserve_cores,
        "allow_concurrent_cpu_gpu": settings.allow_concurrent_cpu_gpu,
        "cpu_enabled": settings.cpu_enabled,
        "gpu_enabled": settings.gpu_enabled,
        "poll_interval_seconds": settings.poll_interval_seconds,
        "amd_opencl_runtime": usable_pre_polaris_runtime(getattr(settings, "amd_opencl_runtime", ""))
        or DEFAULT_PRE_POLARIS_RUNTIME,
    }
    applied_path = path.with_name("applied.yaml")
    applied_path.write_text(yaml.safe_dump(applied, sort_keys=False), encoding="utf-8")
    applied_path.chmod(0o640)


def _names(coins: list[str]) -> str:
    labels = [COIN_NAMES.get(coin, coin) for coin in coins]
    if not labels:
        return "nothing"
    if len(labels) == 1:
        return labels[0]
    return ", ".join(labels[:-1]) + " and " + labels[-1]


def _bounded_int(value: object, label: str, low: int, high: int) -> int:
    number = _bounded_float(value, label, low, high)
    return int(number)


def _bounded_float(value: object, label: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number.")
    number = float(value)
    if number < low or number > high:
        raise ValueError(f"{label} must be between {low:g} and {high:g}.")
    return number
