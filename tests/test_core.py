from datetime import datetime, timedelta, timezone

import pytest

from solfleet.catalog import load_catalog
from solfleet.fixtures import garage, loft, shed
from solfleet.models import CpuInfo, GpuInfo, Inventory
from solfleet.permission import evaluate_permission, next_action
from solfleet.policy import MiningFlagPolicy, flag_from_state
from solfleet.selection import reward_score, select_workloads
from solfleet.wol import build_magic_packet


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


def test_randomx_threads_follow_l3_cache():
    catalog = load_catalog()
    inventory = Inventory(
        cpu=CpuInfo("Intel Core i5-6500", 4, 4, l3_kb=6144),
        memory_mb=8000,
        gpus=[],
    )
    result = select_workloads(
        inventory,
        catalog,
        installed_miners={"xmrig"},
        reserve_cores=1,
        gpu_enabled=False,
    )
    assert result.chosen[0].threads == 3

    tight = Inventory(
        cpu=CpuInfo("Generic CPU", 8, 8, l3_kb=8192),
        memory_mb=16000,
        gpus=[],
    )
    capped = select_workloads(
        tight,
        catalog,
        installed_miners={"xmrig"},
        reserve_cores=1,
        gpu_enabled=False,
    )
    assert capped.chosen[0].threads == 4

    odd = Inventory(
        cpu=CpuInfo("Intel Core i5-9500", 6, 6, l3_kb=9216),
        memory_mb=16000,
        gpus=[],
    )
    rounded = select_workloads(
        odd,
        catalog,
        installed_miners={"xmrig"},
        reserve_cores=1,
        gpu_enabled=False,
    )
    assert rounded.chosen[0].threads == 4

    laptop = Inventory(
        cpu=CpuInfo("Intel(R) Core(TM) i5-6300U CPU @ 2.40GHz", 2, 4, l3_kb=3072),
        memory_mb=16000,
        gpus=[],
    )
    dual = select_workloads(
        laptop,
        catalog,
        installed_miners={"xmrig"},
        reserve_cores=1,
        gpu_enabled=False,
    )
    assert dual.chosen[0].threads == 2


def test_a_card_under_2gb_does_not_mine_a_gpu_coin():
    catalog = load_catalog()
    inventory = Inventory(
        cpu=CpuInfo("AMD Ryzen 5 5600 6-Core Processor", 6, 12),
        memory_mb=16000,
        gpus=[GpuInfo("nvidia", "NVIDIA GeForce GTX 750 Ti", 0, 1024, "580", True)],
    )
    chosen = select_workloads(
        inventory,
        catalog,
        installed_miners={"xmrig", "srbminer"},
        gpu_enabled=True,
        cpu_enabled=False,
    )
    assert chosen.chosen == []
    assert any("2048 to 7999 MiB" in note for note in chosen.notes)


def test_a_2gb_or_4gb_card_mines_zano():
    catalog = load_catalog()
    for memory_mb in (2048, 4096):
        inventory = Inventory(
            cpu=CpuInfo("Intel Core i5-6600K", 4, 4, l3_kb=6144),
            memory_mb=16000,
            gpus=[GpuInfo("nvidia", "NVIDIA GeForce GTX 1050", 0, memory_mb, "580", True)],
        )
        result = select_workloads(
            inventory,
            catalog,
            installed_miners={"srbminer", "wildrig"},
            allow_concurrent=False,
            cpu_enabled=False,
        )
        assert result.chosen[0].coin == "ZANO"
        assert result.chosen[0].algorithm == "progpow_zano"
        assert result.chosen[0].miner == "srbminer"


def test_an_r9_380_stays_idle():
    catalog = load_catalog()
    inventory = Inventory(
        cpu=CpuInfo("Intel Core i5-6600K", 4, 4, l3_kb=6144),
        memory_mb=16000,
        gpus=[GpuInfo("amd", "Radeon R9 285/380", 0, 4096, "amdgpu", True)],
    )
    idle = select_workloads(
        inventory,
        catalog,
        installed_miners={"srbminer", "wildrig"},
        allow_concurrent=False,
        cpu_enabled=False,
    )
    assert idle.chosen == []
    assert any("did not produce valid hashes" in note for note in idle.notes)

    mixed = Inventory(
        cpu=CpuInfo("AMD Ryzen 5 5600 6-Core Processor", 6, 12),
        memory_mb=16000,
        gpus=[
            GpuInfo("amd", "Radeon RX 6600", 0, 8176, "rocm", True),
            GpuInfo("amd", "Tonga PRO [Radeon R9 380]", 1, 4096, "amdgpu", True),
        ],
    )
    result = select_workloads(
        mixed,
        catalog,
        installed_miners={"srbminer", "wildrig"},
        allow_concurrent=True,
        cpu_enabled=False,
    )
    assert [item.miner for item in result.chosen] == ["srbminer"]
    assert result.chosen[0].coin == "RVN"
    assert result.chosen[0].device_indices == [0]
    assert any("did not produce valid hashes" in note for note in result.notes)


def test_a_6gb_card_mines_zano():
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
    assert result.chosen[0].coin == "ZANO"
    assert result.chosen[0].algorithm == "progpow_zano"
    assert result.chosen[0].device_indices == [0]


def test_an_8gb_card_still_mines_ravencoin():
    catalog = load_catalog()
    inventory = Inventory(
        cpu=CpuInfo("AMD Ryzen 5 5600 6-Core Processor", 6, 12),
        memory_mb=16000,
        gpus=[GpuInfo("amd", "Radeon RX 6600", 0, 8176, "rocm", True)],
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
    assert result.chosen[0].miner == "srbminer"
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
            "wake_after_seconds": 900,
        },
        machine_id="rig-a",
        now=now,
    )
    assert deny.wake_after_seconds == 900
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


def test_magic_packet_layout():
    packet = build_magic_packet("01:02:03:04:05:06")
    assert packet[:6] == b"\xff" * 6
    assert packet[6:] == bytes.fromhex("010203040506") * 16


def test_ethernet_magic_frame_is_a_broadcast():
    from solfleet.wol import ethernet_magic_frame

    frame = ethernet_magic_frame("aa:bb:cc:dd:ee:ff", "01:02:03:04:05:06")
    assert frame[:6] == b"\xff" * 6
    assert frame[6:12] == bytes.fromhex("aabbccddeeff")
    assert frame[12:14] == b"\x08\x42"
    assert frame[14:20] == b"\xff" * 6
    assert frame[20:] == bytes.fromhex("010203040506") * 16


def test_wired_interfaces_skip_virtual_and_wifi(tmp_path):
    from solfleet.wol import wired_interfaces

    net = tmp_path / "net"
    for name in ("lo", "docker0", "enp3s0", "wlp2s0"):
        iface = net / name
        iface.mkdir(parents=True)
        (iface / "address").write_text("aa:bb:cc:dd:ee:01\n", encoding="utf-8")
    (net / "enp3s0" / "device").mkdir()
    (net / "enp3s0" / "address").write_text("aa:bb:cc:dd:ee:10\n", encoding="utf-8")
    (net / "wlp2s0" / "device").mkdir()
    (net / "wlp2s0" / "wireless").mkdir()
    assert wired_interfaces(net) == [("enp3s0", "aa:bb:cc:dd:ee:10")]


def test_wake_uses_each_lan_broadcast(monkeypatch):
    from solfleet import wol

    monkeypatch.setattr(
        wol,
        "lan_broadcasts",
        lambda root=None: [("enp1s0", "192.168.1.20", "192.168.1.255")],
    )
    assert wol.wake_targets() == [("192.168.1.20", "192.168.1.255")]
    assert wol.wake_targets("10.0.0.255") == [(None, "10.0.0.255")]
    assert wol.directed_broadcast("192.168.4.20", "255.255.255.0") == "192.168.4.255"
