from __future__ import annotations

import csv
import io
import subprocess
from pathlib import Path

from solfleet.models import CpuInfo, GpuInfo, Inventory
from solfleet.runtime_install import (
    amd_needs_pre_polaris_opencl,
    amd_runtime_ready,
    pre_polaris_package_version,
)


class InventoryError(RuntimeError):
    pass


def _physical_interfaces(root: Path | None = None) -> list[tuple[str, str, bool]]:
    """MAC, operstate, and whether the interface is wireless, for each physical NIC."""
    net = root or Path("/sys/class/net")
    if not net.is_dir():
        return []
    found: list[tuple[str, str, bool]] = []
    for iface in net.iterdir():
        name = iface.name
        if name == "lo" or name.startswith(("docker", "veth", "br-", "virbr", "hassio", "zt")):
            continue
        address = iface / "address"
        if not address.is_file():
            continue
        mac = address.read_text(encoding="utf-8").strip().lower()
        if not mac or mac == "00:00:00:00:00:00":
            continue
        oper = ""
        operstate = iface / "operstate"
        if operstate.is_file():
            oper = operstate.read_text(encoding="utf-8").strip().lower()
        wireless = (iface / "wireless").exists() or (iface / "phy80211").exists()
        found.append((mac, oper, wireless))
    return found


def read_primary_mac(root: Path | None = None) -> str | None:
    """MAC of the first physical interface that is up, otherwise any physical interface."""
    ranked: list[tuple[int, str]] = []
    for mac, oper, wireless in _physical_interfaces(root):
        rank = 0 if oper == "up" and not wireless else 1 if oper == "up" else 2
        ranked.append((rank, mac))
    if not ranked:
        return None
    ranked.sort()
    return ranked[0][1]


def read_wol_mac(root: Path | None = None) -> str | None:
    """MAC of a physical Ethernet port. An up port wins. Wi-Fi is ignored."""
    net = root or Path("/sys/class/net")
    if not net.is_dir():
        return None
    ranked: list[tuple[int, str]] = []
    for iface in net.iterdir():
        name = iface.name
        if name == "lo" or name.startswith(("docker", "veth", "br-", "virbr", "hassio", "zt")):
            continue
        if not (iface / "device").exists():
            continue
        if (iface / "wireless").exists() or (iface / "phy80211").exists():
            continue
        address = iface / "address"
        if not address.is_file():
            continue
        mac = address.read_text(encoding="utf-8").strip().lower()
        if not mac or mac == "00:00:00:00:00:00":
            continue
        oper = ""
        operstate = iface / "operstate"
        if operstate.is_file():
            oper = operstate.read_text(encoding="utf-8").strip().lower()
        ranked.append((0 if oper == "up" else 1, mac))
    if not ranked:
        return None
    ranked.sort()
    return ranked[0][1]


def read_link(root: Path | None = None) -> str | None:
    """wired if a cable link is up, wifi if only a wireless link is up."""
    wired_up = False
    wifi_up = False
    for _mac, oper, wireless in _physical_interfaces(root):
        if oper != "up":
            continue
        if wireless:
            wifi_up = True
        else:
            wired_up = True
    if wired_up:
        return "wired"
    if wifi_up:
        return "wifi"
    return None


def _run(argv: list[str], timeout: float = 8) -> str:
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return ""
    return completed.stdout or ""


def parse_lscpu(text: str) -> CpuInfo | None:
    values: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        values[key.strip().lower()] = value.strip()
    model = values.get("model name")
    if not model:
        return None
    try:
        logical = int(values.get("cpu(s)", "0"))
        cores_per_socket = int(values.get("core(s) per socket", "0"))
        sockets = int(values.get("socket(s)", "1") or "1")
    except ValueError:
        return None
    physical = cores_per_socket * sockets
    if physical <= 0:
        physical = logical
    if logical <= 0:
        logical = physical
    if physical <= 0:
        return None
    return CpuInfo(
        model=model,
        physical_cores=physical,
        logical_cores=logical,
        l3_kb=parse_l3_kb(values.get("l3 cache", "")),
    )


def parse_l3_kb(text: str) -> int | None:
    """L3 size from an lscpu value such as '6 MiB (1 instance)'."""
    parts = text.strip().split()
    if len(parts) < 2:
        return None
    try:
        amount = float(parts[0].replace(",", ""))
    except ValueError:
        return None
    unit = parts[1].lower()
    if unit.startswith("kib") or unit == "kb":
        size = amount
    elif unit.startswith("mib") or unit == "mb":
        size = amount * 1024
    elif unit.startswith("gib") or unit == "gb":
        size = amount * 1024 * 1024
    else:
        return None
    if size <= 0:
        return None
    return int(size)


def parse_cpuinfo(text: str) -> CpuInfo | None:
    blocks = [block for block in text.split("\n\n") if block.strip()]
    model = ""
    pairs: set[tuple[str, str]] = set()
    logical = 0
    for block in blocks:
        fields: dict[str, str] = {}
        for line in block.splitlines():
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            fields[key.strip().lower()] = value.strip()
        if "processor" not in fields:
            continue
        logical += 1
        model = model or fields.get("model name", "unknown cpu")
        physical_id = fields.get("physical id", "0")
        core_id = fields.get("core id")
        if core_id is not None:
            pairs.add((physical_id, core_id))
    if logical <= 0:
        return None
    physical = len(pairs) if pairs else logical
    return CpuInfo(model=model or "unknown cpu", physical_cores=physical, logical_cores=logical)


def parse_meminfo(text: str) -> int:
    for line in text.splitlines():
        if line.lower().startswith("memtotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) // 1024
    return 0


def parse_nvidia_smi(text: str) -> list[GpuInfo]:
    gpus: list[GpuInfo] = []
    reader = csv.reader(io.StringIO(text.strip()))
    for row in reader:
        cells = [cell.strip() for cell in row]
        if len(cells) < 2 or not cells[0].isdigit():
            continue
        memory = None
        if len(cells) >= 3 and cells[2].isdigit():
            memory = int(cells[2])
        driver = cells[3] if len(cells) >= 4 and cells[3] else None
        gpus.append(
            GpuInfo(
                vendor="nvidia",
                model=cells[1],
                index=int(cells[0]),
                memory_mb=memory,
                driver=driver,
                runtime_ok=True,
            )
        )
    return gpus


def parse_lspci(text: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for line in text.splitlines():
        lower = line.lower()
        if "vga compatible controller" not in lower and "3d controller" not in lower and "display controller" not in lower:
            continue
        if ":" not in line:
            continue
        description = line.split(":", 1)[1].strip()
        # lspci lines look like "01:00.0 VGA compatible controller: NVIDIA ..."
        if "controller:" in description:
            description = description.split("controller:", 1)[1].strip()
        vendor = _vendor_of(description)
        if vendor is None:
            continue
        found.append((vendor, description))
    return found


def _vendor_of(description: str) -> str | None:
    lower = description.lower()
    if "nvidia" in lower:
        return "nvidia"
    if "advanced micro devices" in lower or "amd/ati" in lower or lower.startswith("amd "):
        return "amd"
    return None


def inventory_from_outputs(
    *,
    lscpu: str = "",
    cpuinfo: str = "",
    meminfo: str = "",
    nvidia_smi: str = "",
    lspci: str = "",
    rocm_ok: bool = False,
    amd_memory_mb: list[int] | None = None,
) -> Inventory:
    cpu = parse_lscpu(lscpu) or parse_cpuinfo(cpuinfo)
    if cpu is None:
        raise InventoryError("Could not read the CPU from lscpu or /proc/cpuinfo.")
    gpus = parse_nvidia_smi(nvidia_smi)
    nvidia_indexes = {gpu.index for gpu in gpus}
    amd_from_lspci = 0
    amd_memory_mb = list(amd_memory_mb or [])
    for vendor, model in parse_lspci(lspci):
        if vendor == "nvidia":
            if gpus:
                continue
            gpus.append(
                GpuInfo(
                    vendor="nvidia",
                    model=_short_gpu_name(model),
                    index=len(nvidia_indexes),
                    memory_mb=None,
                    driver=None,
                    runtime_ok=False,
                )
            )
            nvidia_indexes.add(gpus[-1].index)
            continue
        if vendor == "amd":
            memory = None
            if amd_from_lspci < len(amd_memory_mb):
                memory = amd_memory_mb[amd_from_lspci]
            gpus.append(
                GpuInfo(
                    vendor="amd",
                    model=_short_gpu_name(model),
                    index=amd_from_lspci,
                    memory_mb=memory,
                    driver=None,
                    runtime_ok=rocm_ok,
                )
            )
            amd_from_lspci += 1
    return Inventory(cpu=cpu, memory_mb=parse_meminfo(meminfo), gpus=gpus)


def _short_gpu_name(description: str) -> str:
    text = description
    if "[" in text and "]" in text:
        inner = text[text.find("[") + 1 : text.rfind("]")]
        if inner and "rev " not in inner.lower():
            return inner
    return text


def detect_hardware() -> Inventory:
    meminfo = ""
    mem_path = Path("/proc/meminfo")
    if mem_path.exists():
        meminfo = mem_path.read_text(encoding="utf-8", errors="replace")
    cpuinfo = ""
    cpu_path = Path("/proc/cpuinfo")
    if cpu_path.exists():
        cpuinfo = cpu_path.read_text(encoding="utf-8", errors="replace")
    nvidia = _run(
        [
            "nvidia-smi",
            "--query-gpu=index,name,memory.total,driver_version",
            "--format=csv,noheader,nounits",
        ]
    )
    lspci = _run(["lspci"])
    rocm = _run(["rocm-smi", "--showproductname"])
    clinfo = _run(["clinfo"], timeout=20)
    if amd_needs_pre_polaris_opencl(lspci):
        opencl_version = pre_polaris_package_version(_run)
    else:
        opencl_version = _run(["dpkg-query", "-W", "-f", "${Version}", "opencl-orca-amdgpu-pro-icd"])
    return inventory_from_outputs(
        lscpu=_run(["lscpu"]),
        cpuinfo=cpuinfo,
        meminfo=meminfo,
        nvidia_smi=nvidia,
        lspci=lspci,
        rocm_ok=amd_runtime_ready(
            lspci,
            clinfo,
            rocm,
            opencl_version,
        ),
        amd_memory_mb=read_amd_memory_mb(),
    )


def read_amd_memory_mb(root: Path | None = None) -> list[int]:
    """VRAM of each AMD card, in drm card order. Missing readings are left out."""
    drm = root or Path("/sys/class/drm")
    if not drm.is_dir():
        return []
    found: list[int] = []
    for card in sorted(drm.glob("card[0-9]*"), key=lambda path: path.name):
        if "-" in card.name:
            continue
        vendor = card / "device" / "vendor"
        memory = card / "device" / "mem_info_vram_total"
        if not vendor.is_file() or not memory.is_file():
            continue
        if vendor.read_text(encoding="utf-8", errors="replace").strip().lower() != "0x1002":
            continue
        raw = memory.read_text(encoding="utf-8", errors="replace").strip()
        if raw.isdigit():
            found.append(int(raw) // (1024 * 1024))
    return found


def read_cpu_temperature(root: Path | None = None) -> float | None:
    thermal = root or Path("/sys/class/thermal")
    try:
        if not thermal.exists():
            return None
        zones = list(thermal.glob("thermal_zone*"))
    except OSError:
        return None
    readings: list[float] = []
    for zone in zones:
        temp_file = zone / "temp"
        try:
            if not temp_file.exists():
                continue
            raw = temp_file.read_text(encoding="utf-8", errors="replace").strip()
            value = float(raw)
        except (OSError, ValueError):
            continue
        if value > 1000:
            value = value / 1000.0
        if 1 < value < 150:
            readings.append(value)
    if not readings:
        return None
    return max(readings)


def read_gpu_temperatures() -> list[float]:
    text = _run(
        [
            "nvidia-smi",
            "--query-gpu=temperature.gpu",
            "--format=csv,noheader,nounits",
        ]
    )
    temps: list[float] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            temps.append(float(line))
        except ValueError:
            continue
    return temps
