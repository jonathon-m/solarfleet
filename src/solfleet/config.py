from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import yaml


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_yaml(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a mapping.")
    return data


@dataclass
class OrchestratorSettings:
    listen_host: str = "127.0.0.1"
    listen_port: int = 8741
    token: str = ""
    lease_seconds: int = 60
    demo_mode: bool = False
    assume_hold_met: bool = False
    expose_demo_token: bool = False
    allow_manual_readings: bool = False
    shutdown_when_revoked: bool = True
    idle_before_shutdown_seconds: float = 300
    wake_after_seconds: int = 900
    offline_after_seconds: float = 30
    state_file: str = "./var/fleet-state.json"
    wol_dry_run: bool = False
    start_loop: bool = True
    ha_base_url: str | None = None
    ha_token: str | None = None
    mining_allowed_sensor: str | None = None
    wallets: dict[str, str] = field(default_factory=dict)
    pools: dict[str, str] = field(default_factory=dict)
    reserve_cores: int = 1
    allow_concurrent_cpu_gpu: bool = True
    cpu_enabled: bool = True
    gpu_enabled: bool = True
    client_poll_seconds: float = 15
    wifi_ssid: str = ""
    wifi_password: str = ""
    amd_opencl_runtime: str = "19.50"

    @classmethod
    def from_mapping(cls, data: dict) -> OrchestratorSettings:
        known = {field.name for field in cls.__dataclass_fields__.values()}
        picked = {key: value for key, value in data.items() if key in known}
        sensor = picked.get("mining_allowed_sensor")
        if isinstance(sensor, str):
            picked["mining_allowed_sensor"] = sensor.strip() or None
        return cls(**picked)

    @classmethod
    def from_file(cls, path: Path) -> OrchestratorSettings:
        return cls.from_mapping(load_yaml(path))


@dataclass
class ClientSettings:
    machine_id: str
    name: str
    orchestrator_url: str
    token: str
    simulate: bool = False
    fixture: str | None = None
    poll_interval_seconds: float = 15
    allow_remote_shutdown: bool = False
    shutdown_command: list[str] | None = None
    allow_concurrent_cpu_gpu: bool = True
    reserve_cores: int = 1
    cpu_enabled: bool = True
    gpu_enabled: bool = True
    nominal_watts: float | None = None
    wallets: dict[str, str] = field(default_factory=dict)
    pools: dict[str, str] = field(default_factory=dict)
    miner_binaries: dict[str, str] = field(default_factory=dict)
    mac: str | None = None
    secrets_file: str | None = None
    wifi_ssid: str = ""
    wifi_password: str = ""
    amd_opencl_runtime: str = "19.50"

    @classmethod
    def from_file(cls, path: Path) -> ClientSettings:
        from solfleet.provisioning import load_applied_file

        data = load_yaml(path)
        secrets_path = data.pop("secrets_file", None)
        if secrets_path:
            data["secrets_file"] = str(secrets_path)
            secrets = load_yaml(Path(secrets_path))
            if secrets.get("token"):
                data["token"] = secrets["token"]
            if isinstance(secrets.get("wallets"), dict):
                data["wallets"] = secrets["wallets"]
            if isinstance(secrets.get("pools"), dict):
                data["pools"] = secrets["pools"]
            if isinstance(secrets.get("wifi_ssid"), str):
                data["wifi_ssid"] = secrets["wifi_ssid"]
            if isinstance(secrets.get("wifi_password"), str):
                data["wifi_password"] = secrets["wifi_password"]
            data.update(load_applied_file(str(secrets_path)))
        miners = data.pop("miners", None)
        if isinstance(miners, dict):
            data["miner_binaries"] = {str(key): str(value) for key, value in miners.items()}
        known = {item.name for item in cls.__dataclass_fields__.values()}
        picked = {key: value for key, value in data.items() if key in known}
        if "shutdown_command" in picked and isinstance(picked["shutdown_command"], str):
            picked["shutdown_command"] = picked["shutdown_command"].split()
        return cls(**picked)
