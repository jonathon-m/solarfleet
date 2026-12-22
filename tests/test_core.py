from datetime import datetime, timedelta, timezone

import pytest

from solfleet.catalog import load_catalog
from solfleet.fixtures import garage, loft, shed
from solfleet.models import CpuInfo, GpuInfo, Inventory
from solfleet.permission import evaluate_permission, next_action
from solfleet.policy import MiningFlagPolicy, flag_from_state
from solfleet.safety import ThermalLimits, thermal_decision
from solfleet.selection import reward_score, select_workloads
from solfleet.schedule import next_wake


def _now():
    return datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)


def test_reward_score_has_no_electricity_term():
    assert reward_score(28, 0.02) == pytest.approx(0.56)
    assert reward_score(10, 5) == 50


def test_higher_draw_wins_when_reward_is_higher():
    catalog = load_catalog()
    thirsty = Inventory(
        cpu=CpuInfo("AMD Ryzen 5 5600 6-Core Processor", 6, 12),
        memory_mb=16000,
        gpus=[GpuInfo("nvidia", "NVIDIA GeForce RTX 4090", 0, 24000, "560", True)],
    )
    small = Inventory(
        cpu=CpuInfo("AMD Ryzen 5 5600 6-Core Processor", 6, 12),
        memory_mb=16000,
        gpus=[GpuInfo("nvidia", "NVIDIA GeForce RTX 3060", 0, 12000, "550", True)],
    )
    rates = {item.id: item.usd_per_unit_per_day for item in catalog.workloads}
    common = dict(installed_miners={"xmrig", "srbminer"}, allow_concurrent=False, reserve_cores=1)
    big = select_workloads(thirsty, catalog, **common)
    little = select_workloads(small, catalog, **common)
    assert big.chosen[0].estimated_draw_watts > little.chosen[0].estimated_draw_watts
    assert big.chosen[0].score_usd_per_day > little.chosen[0].score_usd_per_day
    assert big.chosen[0].score_usd_per_day == pytest.approx(
        big.chosen[0].hashrate * rates[big.chosen[0].workload_id]
    )


def test_cpu_gpu_and_mixed_selection():
    catalog = load_catalog()
    miners = {"xmrig", "srbminer"}
    cpu = select_workloads(shed(), catalog, installed_miners=miners)
    assert [item.device_class for item in cpu.chosen] == ["cpu"]
    assert cpu.chosen[0].algorithm == "randomx"
    assert cpu.summary.startswith("Selected ")

    nvidia = select_workloads(garage(), catalog, installed_miners=miners)
    devices = {item.device_class for item in nvidia.chosen}
    assert devices == {"cpu", "nvidia"}
    rates = {item.id: item.usd_per_unit_per_day for item in catalog.workloads}
    gpu = next(item for item in nvidia.chosen if item.device_class == "nvidia")
    assert gpu.algorithm == "kawpow"
    assert gpu.score_usd_per_day == pytest.approx(gpu.hashrate * rates[gpu.workload_id])

    amd = select_workloads(loft(), catalog, installed_miners=miners)
    amd_gpu = next(item for item in amd.chosen if item.device_class == "amd")
    assert amd_gpu.algorithm == "kawpow"
    assert amd_gpu.coin == "RVN"


def test_missing_miner_and_wallet_are_explained():
    catalog = load_catalog()
    result = select_workloads(shed(), catalog, installed_miners=set())
    assert result.chosen == []
    assert any("xmrig is not installed" in note for note in result.notes)
    assert result.summary.startswith("No supported workload")

    wallet = select_workloads(
        garage(),
        catalog,
        installed_miners={"xmrig", "srbminer"},
        require_wallets=True,
        wallets={"XMR": "REPLACE_ME"},
    )
    assert all(item.coin != "RVN" for item in wallet.chosen)
    assert any("RVN wallet" in note for note in wallet.notes)


def test_power_cap_drops_the_lower_value_combination():
    catalog = load_catalog()
    limited = select_workloads(
        garage(),
        catalog,
        installed_miners={"xmrig", "srbminer"},
        power_limit_watts=200,
    )
    devices = {item.device_class for item in limited.chosen}
    assert devices == {"nvidia"}
    assert limited.chosen[0].estimated_draw_watts <= 200
    assert any("availability cap" in note for note in limited.notes)


def test_a_card_under_6gb_does_not_mine_ravencoin():
    catalog = load_catalog()
    inventory = Inventory(
        cpu=CpuInfo("AMD Ryzen 5 5600 6-Core Processor", 6, 12),
        memory_mb=16000,
        gpus=[GpuInfo("nvidia", "NVIDIA GeForce GTX 1060 6GB", 0, 4096, "580", True)],
    )
    chosen = select_workloads(
        inventory,
        catalog,
        installed_miners={"xmrig", "srbminer"},
        gpu_enabled=True,
        cpu_enabled=False,
    )
    assert chosen.chosen == []
    assert any("6144 MiB" in note for note in chosen.notes)


def test_a_6gb_card_can_mine_ravencoin():
    catalog = load_catalog()
    inventory = Inventory(
        cpu=CpuInfo("AMD Ryzen 5 5600 6-Core Processor", 6, 12),
        memory_mb=16000,
        gpus=[GpuInfo("nvidia", "NVIDIA GeForce GTX 1060 6GB", 0, 6144, "580", True)],
    )
    result = select_workloads(
        inventory,
        catalog,
        installed_miners={"srbminer"},
        allow_concurrent=False,
        cpu_enabled=False,
    )
    assert result.chosen[0].coin == "RVN"
    assert result.chosen[0].algorithm == "kawpow"


def test_unrecognized_gpu_uses_a_default_estimate():
    catalog = load_catalog()
    inventory = Inventory(
        cpu=CpuInfo("Generic CPU", 4, 4),
        memory_mb=8000,
        gpus=[GpuInfo("nvidia", "NVIDIA Mystery Card", 0, 8192, None, True)],
    )
    result = select_workloads(
        inventory,
        catalog,
        installed_miners={"srbminer"},
        allow_concurrent=False,
        cpu_enabled=False,
    )
    assert result.chosen[0].algorithm == "kawpow"
    assert result.chosen[0].using_default_estimate is True
    assert "unrecognized" in result.chosen[0].reason.lower() or "default" in result.chosen[0].reason.lower()


def test_permission_fails_closed():
    now = _now()
    future = (now + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    past = (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    valid = {
        "machine_id": "rig-a",
        "allowed": True,
        "lease_expires_at": future,
        "reason": "Surplus is available.",
        "power_limit_watts": 180,
        "electricity_price_usd_per_kwh": 0.01,
    }
    allowed = evaluate_permission(valid, machine_id="rig-a", now=now)
    assert allowed.allowed is True
    assert allowed.power_limit_watts == 180
    assert allowed.shutdown_requested is False

    cases = [
        None,
        [],
        {},
        {"allowed": "true", "machine_id": "rig-a", "lease_expires_at": future},
        {"allowed": True, "machine_id": "rig-a"},
        {"allowed": True, "machine_id": "rig-a", "lease_expires_at": past},
        {"allowed": True, "machine_id": "other", "lease_expires_at": future},
        {"allowed": True, "machine_id": "rig-a", "lease_expires_at": "tomorrow"},
        {"allowed": True, "machine_id": "rig-a", "lease_expires_at": future, "power_limit_watts": "lots"},
        {"allowed": False, "machine_id": "rig-a", "lease_expires_at": future, "reason": "Night."},
    ]
    for payload in cases:
        verdict = evaluate_permission(payload, machine_id="rig-a", now=now)
        assert verdict.allowed is False, payload


def test_shutdown_is_ignored_while_the_lease_allows_mining():
    now = _now()
    future = (now + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    verdict = evaluate_permission(
        {
            "machine_id": "rig-a",
            "allowed": True,
            "lease_expires_at": future,
            "shutdown_requested": True,
            "reason": "still mining",
        },
        machine_id="rig-a",
        now=now,
    )
    assert verdict.allowed is True
    assert verdict.shutdown_requested is False


def test_next_action_stops_and_only_then_shuts_down():
    now = _now()
    future = now + timedelta(minutes=1)
    allow = evaluate_permission(
        {"machine_id": "rig-a", "allowed": True, "lease_expires_at": future.strftime("%Y-%m-%dT%H:%M:%SZ"), "reason": "ok"},
        machine_id="rig-a",
        now=now,
    )
    deny = evaluate_permission(
        {
            "machine_id": "rig-a",
            "allowed": False,
            "reason": "no",
            "shutdown_requested": True,
            "wake_at": 1798000000,
        },
        machine_id="rig-a",
        now=now,
    )
    assert deny.wake_at == 1798000000
    assert next_action(verdict=allow, miners_running=False, now=now) == "start"
    assert next_action(verdict=deny, miners_running=True, now=now) == "stop"
    assert next_action(verdict=deny, miners_running=False, now=now) == "shutdown"


def test_mining_flag_follows_the_sensor_and_fails_closed():
    assert flag_from_state("on") is True
    assert flag_from_state("true") is True
    assert flag_from_state("1") is True
    assert flag_from_state("off") is False
    assert flag_from_state("3.2") is None
    assert flag_from_state("unavailable") is None
    policy = MiningFlagPolicy()
    assert policy.update(None, sensor="binary_sensor.mining_allowed", state=None) is False
    assert policy.update(True, sensor="binary_sensor.mining_allowed", state="on") is True
    assert policy.update(False, sensor="binary_sensor.mining_allowed", state="off") is False


def test_thermal_pause_and_resume():
    limits = ThermalLimits(90, 83, 8)
    hot = thermal_decision(cpu_temp_c=91, gpu_temps_c=[70], limits=limits, cpu_blocked=False, gpu_blocked=False)
    assert hot.block_cpu is True
    assert hot.block_gpu is False
    cooling = thermal_decision(cpu_temp_c=85, gpu_temps_c=[], limits=limits, cpu_blocked=True, gpu_blocked=False)
    assert cooling.block_cpu is True
    cooled = thermal_decision(cpu_temp_c=80, gpu_temps_c=[], limits=limits, cpu_blocked=True, gpu_blocked=False)
    assert cooled.block_cpu is False
    unknown = thermal_decision(cpu_temp_c=None, gpu_temps_c=[], limits=limits, cpu_blocked=False, gpu_blocked=False)
    assert unknown.block_cpu is False


def test_next_wake_is_half_past_from_730_sydney():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    sydney = ZoneInfo("Australia/Sydney")
    assert next_wake(datetime(2026, 12, 22, 7, 10, tzinfo=sydney)).strftime("%H:%M") == "07:30"
    assert next_wake(datetime(2026, 12, 22, 7, 30, tzinfo=sydney)).strftime("%H:%M") == "08:30"
    assert next_wake(datetime(2026, 12, 22, 8, 5, tzinfo=sydney)).strftime("%H:%M") == "08:30"
    assert next_wake(datetime(2026, 12, 22, 11, 10, tzinfo=sydney)).strftime("%H:%M") == "11:30"
    assert next_wake(datetime(2026, 12, 22, 11, 30, tzinfo=sydney)).strftime("%d %H:%M") == "23 07:30"
    assert next_wake(datetime(2026, 12, 22, 11, 40, tzinfo=sydney)).strftime("%d %H:%M") == "23 07:30"
    assert next_wake(datetime(2026, 12, 22, 23, 40, tzinfo=sydney)).strftime("%d %H:%M") == "23 07:30"
    assert next_wake(datetime(2026, 12, 23, 2, 10, tzinfo=sydney)).strftime("%H:%M") == "07:30"
