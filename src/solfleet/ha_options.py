"""Translate a Home Assistant add-on options file into orchestrator settings."""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

import yaml


def resolve_token(options: dict, data_dir: Path) -> str:
    configured = str(options.get("token") or "").strip()
    if configured:
        return configured
    path = data_dir / "solfleet-token"
    if path.exists():
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    token = secrets.token_urlsafe(24)
    path.write_text(token + "\n", encoding="utf-8")
    path.chmod(0o600)
    return token


def options_to_mapping(options: dict, *, token: str) -> dict:
    battery = options.get("min_battery_soc", 30)
    cap = options.get("fleet_power_cap_watts") or 0
    try:
        battery_value = float(battery)
    except (TypeError, ValueError):
        battery_value = 30
    try:
        cap_value = float(cap)
    except (TypeError, ValueError):
        cap_value = 0
    return {
        "listen_host": "0.0.0.0",
        "listen_port": 8741,
        "token": token,
        "lease_seconds": int(options.get("lease_seconds") or 60),
        "demo_mode": bool(options.get("demo_mode", False)),
        "assume_hold_met": False,
        "expose_demo_token": False,
        "allow_manual_readings": bool(options.get("demo_mode", False)),
        "start_surplus_watts": float(options.get("start_surplus_watts", 800)),
        "stop_surplus_watts": float(options.get("stop_surplus_watts", 300)),
        "start_delay_seconds": float(options.get("start_delay_seconds", 180)),
        "stop_delay_seconds": float(options.get("stop_delay_seconds", 120)),
        "min_battery_soc": None if battery_value < 0 else battery_value,
        "shutdown_when_revoked": bool(options.get("shutdown_when_revoked", False)),
        "idle_before_shutdown_seconds": float(options.get("idle_before_shutdown_seconds", 300)),
        "fleet_power_cap_watts": None if cap_value <= 0 else cap_value,
        "offline_after_seconds": 30,
        "state_file": "/data/fleet-state.json",
        "wol_dry_run": False,
        "start_loop": True,
        "ha_base_url": os.environ.get("HA_BASE_URL", "http://supervisor/core"),
        "ha_token": os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HA_TOKEN"),
        "solar_sensor": options.get("solar_sensor") or None,
        "house_sensor": options.get("house_sensor") or None,
        "battery_sensor": options.get("battery_sensor") or None,
        "grid_export_sensor": options.get("grid_export_sensor") or None,
        "wallets": {
            "XMR": str(options.get("wallet_xmr") or "").strip(),
            "RVN": str(options.get("wallet_rvn") or "").strip(),
            "ERG": str(options.get("wallet_erg") or "").strip(),
        },
        "pools": {
            "XMR": str(options.get("pool_xmr") or "pool.supportxmr.com:3333").strip(),
            "RVN": str(options.get("pool_rvn") or "rvn.2miners.com:6060").strip(),
            "ERG": str(options.get("pool_erg") or "erg.2miners.com:8888").strip(),
        },
        "reserve_cores": int(options.get("reserve_cores") if options.get("reserve_cores") is not None else 1),
        "cpu_temp_c": float(options.get("cpu_temp_c") or 90),
        "gpu_temp_c": float(options.get("gpu_temp_c") or 83),
        "resume_margin_c": float(options.get("resume_margin_c") or 8),
        "allow_concurrent_cpu_gpu": bool(options.get("allow_concurrent_cpu_gpu", True)),
        "cpu_enabled": bool(options.get("cpu_enabled", True)),
        "gpu_enabled": bool(options.get("gpu_enabled", True)),
        "client_poll_seconds": float(options.get("client_poll_seconds") or 15),
    }


def write_options(options_path: Path, output_path: Path, data_dir: Path) -> None:
    options = json.loads(options_path.read_text(encoding="utf-8"))
    token = resolve_token(options, data_dir)
    mapping = options_to_mapping(options, token=token)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(yaml.safe_dump(mapping, sort_keys=False), encoding="utf-8")
    output_path.chmod(0o600)


def forget_saved_client_profile(state_path: Path) -> None:
    """Addon options are the source of truth on each start. Drop a panel override."""
    if not state_path.exists():
        return
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(raw, dict) or "client_profile" not in raw:
        return
    raw.pop("client_profile", None)
    state_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    state_path.chmod(0o600)


def main() -> int:
    import sys

    if len(sys.argv) != 3:
        print("usage: python -m solfleet.ha_options OPTIONS.json OUTPUT.yaml", file=sys.stderr)
        return 2
    write_options(Path(sys.argv[1]), Path(sys.argv[2]), Path("/data"))
    forget_saved_client_profile(Path("/data/fleet-state.json"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
