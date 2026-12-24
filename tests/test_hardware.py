from pathlib import Path

from solfleet.hardware import (
    inventory_from_outputs,
    parse_l3_kb,
    parse_lscpu,
    parse_lspci,
    parse_nvidia_smi,
    read_cpu_temperature,
)


LSCPU = """
Architecture:                            x86_64
CPU(s):                                  12
Thread(s) per core:                      2
Core(s) per socket:                      6
Socket(s):                               1
Model name:                              AMD Ryzen 5 5600 6-Core Processor
"""

NVIDIA = "0, NVIDIA GeForce RTX 4070, 12282, 550.90.07\n"

LSPCI = """
00:02.0 VGA compatible controller: Intel Corporation Alder Lake-S GT1 [UHD Graphics 730]
01:00.0 VGA compatible controller: NVIDIA Corporation AD104 [GeForce RTX 4070] (rev a1)
02:00.0 VGA compatible controller: Advanced Micro Devices, Inc. [AMD/ATI] Navi 23 [Radeon RX 6600] (rev c7)
03:00.0 VGA compatible controller: Red Hat, Inc. Virtio 1.0 GPU (rev 01)
"""

MEMINFO = "MemTotal:       32768000 kB\n"


def test_lscpu_and_nvidia_inventory():
    cpu = parse_lscpu(LSCPU)
    assert cpu is not None
    assert cpu.physical_cores == 6
    assert cpu.logical_cores == 12
    assert cpu.l3_kb is None
    inventory = inventory_from_outputs(lscpu=LSCPU, meminfo=MEMINFO, nvidia_smi=NVIDIA, lspci=LSPCI, rocm_ok=True)
    assert inventory.memory_mb == 32000
    vendors = [(gpu.vendor, gpu.runtime_ok, gpu.model) for gpu in inventory.gpus]
    assert ("nvidia", True, "NVIDIA GeForce RTX 4070") in vendors
    assert any(vendor == "amd" and runtime for vendor, runtime, _model in vendors)
    assert all(gpu.vendor != "intel" for gpu in inventory.gpus)


def test_lscpu_reads_l3_cache():
    text = LSCPU + "L3 cache:                                6 MiB (1 instance)\n"
    cpu = parse_lscpu(text)
    assert cpu is not None
    assert cpu.l3_kb == 6144
    assert parse_l3_kb("6144 KiB") == 6144
    assert parse_l3_kb("32 MiB (1 instance)") == 32768
    assert parse_l3_kb("") is None


def test_nvidia_without_runtime_is_visible_but_not_runnable():
    inventory = inventory_from_outputs(lscpu=LSCPU, meminfo=MEMINFO, nvidia_smi="", lspci=LSPCI, rocm_ok=False)
    nvidia = [gpu for gpu in inventory.gpus if gpu.vendor == "nvidia"]
    amd = [gpu for gpu in inventory.gpus if gpu.vendor == "amd"]
    assert nvidia and nvidia[0].runtime_ok is False
    assert amd and amd[0].runtime_ok is False


def test_lspci_ignores_integrated_and_virtual_gpus():
    found = parse_lspci(LSPCI)
    assert [vendor for vendor, _model in found] == ["nvidia", "amd"]


def test_nvidia_smi_parser():
    gpus = parse_nvidia_smi(NVIDIA)
    assert gpus[0].index == 0
    assert gpus[0].memory_mb == 12282
    assert gpus[0].runtime_ok is True


def test_cpu_temperature_skips_a_zone_that_cannot_be_read(tmp_path, monkeypatch):
    good = tmp_path / "thermal_zone0"
    good.mkdir()
    (good / "temp").write_text("54000\n", encoding="utf-8")
    bad = tmp_path / "thermal_zone1"
    bad.mkdir()
    blocked = bad / "temp"
    blocked.write_text("41000\n", encoding="utf-8")
    original = Path.read_text

    def read_text(self, *args, **kwargs):
        if self == blocked:
            raise OSError(61, "No data available")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert read_cpu_temperature(tmp_path) == 54.0


def test_cpu_temperature_returns_none_when_every_zone_fails(tmp_path, monkeypatch):
    zone = tmp_path / "thermal_zone0"
    zone.mkdir()
    (zone / "temp").write_text("54000\n", encoding="utf-8")

    def read_text(self, *args, **kwargs):
        raise OSError(61, "No data available")

    monkeypatch.setattr(Path, "read_text", read_text)
    assert read_cpu_temperature(tmp_path) is None
