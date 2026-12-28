"""Install the GPU runtime a mining PC needs, without a manual driver step.

NVIDIA needs the proprietary driver and nvidia-smi. AMD needs an OpenCL
runtime that clinfo can see. The installer runs as root and reboots when a
new driver will only load after boot. A Maxwell, Pascal, or Volta card gets
the proprietary 580 driver, because a newer branch or the open module will
not attach to it. A Radeon card older than Vega gets AMD's legacy OpenCL
runtime, because the current ROCm runtime does not drive those cards. A
card older than Polaris gets the 22.40 legacy runtime. The later 23.20
runtime compiled ProgPoW kernels on an R9 380 that submitted no shares.
A working runtime is left alone.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

STAMP = Path("/var/lib/solfleet/runtime-install.json")
AMD_INDEX = "https://repo.radeon.com/amdgpu-install/"
AMD_LEGACY_INDEX = "https://repo.radeon.com/amdgpu/5.7.1/ubuntu/"
# WildRig's own Zano guide uses this legacy OpenCL release on older Radeon cards.
AMD_PRE_POLARIS_INDEX = "https://repo.radeon.com/amdgpu/5.4.6/ubuntu/"
PRE_POLARIS_OPENCL = "22.40"
AMD_LEGACY_DIR = Path("/tmp/solfleet-amd-legacy")
AMD_PRO_LIB = Path("/opt/amdgpu-pro/lib/x86_64-linux-gnu")
AMD_LIB = Path("/opt/amdgpu/lib/x86_64-linux-gnu")
LEGACY_ICD = Path("/etc/OpenCL/vendors/amdocl-orca64.icd")
LEGACY_LDCONFIG = Path("/etc/ld.so.conf.d/solfleet-amdgpu-pro.conf")
LEGACY_MODESET_RULES = (
    Path("/lib/udev/rules.d/91-amdgpu-pro-modeset.rules"),
    Path("/etc/udev/rules.d/91-amdgpu-pro-modeset.rules"),
)
# Last AMD driver that still ships the legacy OpenCL ICD. These jammy
# userspace packages install under /opt and do not replace the kernel driver.
LEGACY_AMD_PACKAGES = (
    (
        "pool/main/a/amdgpu-core/amdgpu-core_5.7.50701-1664922.22.04_all.deb",
        "959d31d673c6c632e8816fecf5a0bc6bc342cfefdbb9655cb1727cb4d6356e0c",
    ),
    (
        "pool/proprietary/a/amdgpu-pro-core/amdgpu-pro-core_23.20-1664987.22.04_all.deb",
        "b5e09509b7d7bddf3335d81ba7338cf2d86c1b76ae918e8ae7331fd407867fad",
    ),
    (
        "pool/main/libd/libdrm-amdgpu-common/libdrm-amdgpu-common_1.0.0.50701-1664922.22.04_all.deb",
        "d8430ddfa127d3137cb7e13b011589d3540bdc9ff9fe6292398ccbda17a8182c",
    ),
    (
        "pool/main/libd/libdrm-amdgpu/libdrm2-amdgpu_2.4.115.50701-1664922.22.04_amd64.deb",
        "9a2b4e84fa94e4dc3d2baf4495c14a2ef4e3df4ff3d6a6b544a8204f4f724a92",
    ),
    (
        "pool/main/libd/libdrm-amdgpu/libdrm-amdgpu-amdgpu1_2.4.115.50701-1664922.22.04_amd64.deb",
        "ea0ffb3e9c27aaaa06c327bb60b85864bf0e3cff1c081bdb1e09d30a88f3716e",
    ),
    (
        "pool/proprietary/o/opencl-legacy-amdgpu-pro/opencl-legacy-amdgpu-pro-icd_23.20-1664987.22.04_amd64.deb",
        "194bf41a21b40f8305f532818a5d2491dca0f6f0750b3d2b538c54f57dbb2dfd",
    ),
)
PRE_POLARIS_AMD_PACKAGES = (
    (
        "pool/main/a/amdgpu-core/amdgpu-core_5.4.50406-1580598.22.04_all.deb",
        "9f05d21d16610733778ed621bc0f654db2a78a67b6c03f9c7f442d278deae778",
    ),
    (
        "pool/proprietary/a/amdgpu-pro-core/amdgpu-pro-core_22.40-1580631.22.04_all.deb",
        "b2ff71c9d55e23a5a5f1682975c28e979d0a0ef16442fb51f7ecc9484cdb56e8",
    ),
    (
        "pool/main/libd/libdrm-amdgpu-common/libdrm-amdgpu-common_1.0.0.50406-1600687.22.04_all.deb",
        "a5e5d9d868e6cf856fbf0bb82ddbca4b2830b45e0204fe57964301770602f8dd",
    ),
    (
        "pool/main/libd/libdrm-amdgpu/libdrm2-amdgpu_2.4.113.50406-1580598.22.04_amd64.deb",
        "fc47865500e1de145b311cc945989159d9a26e3886b2810b7995103b9a975528",
    ),
    (
        "pool/main/libd/libdrm-amdgpu/libdrm-amdgpu-amdgpu1_2.4.113.50406-1580598.22.04_amd64.deb",
        "864469c26d1fec06fc4fe7912b92c9950d487c6af6b73aec439eab03f00815de",
    ),
    (
        "pool/proprietary/o/opencl-legacy-amdgpu-pro/opencl-legacy-amdgpu-pro-icd_22.40-1580631.22.04_amd64.deb",
        "0034e9774d0c335069ffac0a35a49c90253425fb41bc1eaa18a86837023f01dd",
    ),
)
VERSION_DIR = re.compile(r"^[0-9]+(?:\.[0-9]+)*$")
DEB_NAME = re.compile(r"^amdgpu-install_[0-9][^/]*_all\.deb$")
NVIDIA_PACKAGE = re.compile(
    r"^nvidia-(?:driver|headless(?:-no-dkms)?)-([0-9]+)(-server)?(?:-open)?$"
)
# Maxwell, Pascal, and Volta. The 580 branch is the last driver that supports
# them, and they need the proprietary module. The open module and any newer
# branch leave nvidia-smi unable to see the card.
LEGACY_NVIDIA = re.compile(
    r"\b(?:"
    r"gtx\s*10[0-8]0|gtx\s*9[0-9]0|gtx\s*750(?:\s*ti)?|"
    r"titan\s*(?:x|v|xp)|"
    r"gp10[0-9]|gm10[0-9]|gm20[0-9]|gv100|"
    r"tesla\s*[pmv][0-9]+|quadro\s*(?:gv|[pm])[0-9]+"
    r")\b",
    re.IGNORECASE,
)
LEGACY_NVIDIA_DRIVER = "nvidia:580-server"
LEGACY_NVIDIA_UTILS = "nvidia-utils-580-server"
# GCN cards before Vega. Current ROCm OpenCL starts at Vega 10.
LEGACY_AMD = re.compile(
    r"\b(?:"
    r"tonga|hawaii|bonaire|pitcairn|tahiti|cape\s*verde|oland|hainan|"
    r"polaris|ellesmere|baffin|lexa|iceland|"
    r"gfx80[0-3]|"
    r"r[579]\s*[23][0-9]{2}x?|"
    r"rx\s*[45][0-9]{2}x?|"
    r"hd\s*7[789][0-9]{2}"
    r")\b",
    re.IGNORECASE,
)
# Tonga and the other cards WildRig still mines, older than Polaris.
PRE_POLARIS_AMD = re.compile(
    r"\b(?:"
    r"tonga|hawaii|bonaire|fiji|grenada|pitcairn|tahiti|cape\s*verde|oland|hainan|"
    r"gfx80[0-2]|"
    r"r[579]\s*[23][0-9]{2}x?|"
    r"hd\s*7[789][0-9]{2}"
    r")\b",
    re.IGNORECASE,
)


class RuntimeInstallError(RuntimeError):
    pass


def vendors_in_lspci(text: str) -> set[str]:
    found: set[str] = set()
    for line in text.splitlines():
        lower = line.lower()
        if "vga compatible controller" not in lower and "3d controller" not in lower and "display controller" not in lower:
            continue
        if "nvidia" in lower:
            found.add("nvidia")
        elif "amd/ati" in lower or "advanced micro devices" in lower or " amd " in lower:
            found.add("amd")
    return found


def nvidia_runtime_ok(nvidia_smi: str) -> bool:
    for line in nvidia_smi.splitlines():
        first = line.split(",", 1)[0].strip()
        if first.isdigit():
            return True
    return False


def amd_runtime_ok(clinfo: str, rocm_smi: str = "") -> bool:
    if rocm_smi.strip():
        return True
    blocks = re.split(r"\n\s*\n", clinfo)
    for block in blocks:
        lower = block.lower()
        if "cl_device_type_gpu" not in lower and "device type:" not in lower:
            continue
        if "gpu" not in lower:
            continue
        if "advanced micro devices" in lower or "amd" in lower or "1002" in lower:
            return True
    # clinfo -l is a short list: "Platform #0: AMD Accelerated Parallel Processing"
    # followed by a device line. Treat an AMD platform with a device as enough.
    if "amd accelerated parallel processing" in clinfo.lower() and "device #" in clinfo.lower():
        return True
    return False


def nvidia_needs_legacy_driver(lspci: str) -> bool:
    return LEGACY_NVIDIA.search(lspci) is not None


def _amd_display_line(line: str) -> bool:
    lower = line.lower()
    if "vga compatible controller" not in lower and "3d controller" not in lower and "display controller" not in lower:
        return False
    return "amd/ati" in lower or "advanced micro devices" in lower


def amd_needs_legacy_opencl(lspci: str) -> bool:
    """True when an AMD card is older than the ROCm OpenCL runtime."""
    for line in lspci.splitlines():
        if _amd_display_line(line) and LEGACY_AMD.search(line):
            return True
    return False


def amd_needs_pre_polaris_opencl(lspci: str) -> bool:
    """True when an AMD card is older than Polaris."""
    for line in lspci.splitlines():
        if _amd_display_line(line) and PRE_POLARIS_AMD.search(line):
            return True
    return False


def installed_legacy_opencl_version(query: str) -> str:
    return query.strip()


def amd_runtime_ready(lspci: str, clinfo: str, rocm_smi: str = "", opencl_version: str = "") -> bool:
    # rocm-smi can answer on a card the OpenCL runtime still cannot use.
    if amd_needs_legacy_opencl(lspci):
        if not amd_runtime_ok(clinfo, ""):
            return False
        if amd_needs_pre_polaris_opencl(lspci):
            return installed_legacy_opencl_version(opencl_version).startswith(PRE_POLARIS_OPENCL)
        return True
    return amd_runtime_ok(clinfo, rocm_smi)


def nvidia_utils_package(packages: str) -> str | None:
    """Pick the nvidia-smi package that matches the installed driver branch."""
    branch = None
    server = False
    for line in packages.splitlines():
        name = line.split()[0] if line.split() else ""
        match = NVIDIA_PACKAGE.fullmatch(name)
        if match is None:
            continue
        branch = match.group(1)
        server = match.group(2) is not None or name.endswith("-server") or "-server-" in name
    if branch is None:
        return None
    if server:
        return f"nvidia-utils-{branch}-server"
    return f"nvidia-utils-{branch}"


def latest_amdgpu_deb(index_html: str, listing_html: str, version: str) -> str:
    names = re.findall(r"amdgpu-install_[0-9][^\"'\s]*_all\.deb", listing_html)
    chosen = sorted({name for name in names if DEB_NAME.fullmatch(name)})
    if not chosen:
        raise RuntimeInstallError("The AMD driver repository did not list an installer package.")
    return f"{AMD_INDEX}{version}/ubuntu/noble/{chosen[-1]}"


def newest_amd_version(index_html: str) -> str:
    versions = [item for item in re.findall(r"([0-9]+(?:\.[0-9]+)*)/", index_html) if VERSION_DIR.fullmatch(item)]
    if not versions:
        raise RuntimeInstallError("The AMD driver repository did not list a version.")
    return sorted(versions, key=lambda item: [int(part) for part in item.split(".")])[-1]


def install_runtime(
    *,
    lspci: str,
    run,
    download,
    stamp_path: Path = STAMP,
    reboot: bool = True,
) -> list[str]:
    """Install any missing GPU runtime. Returns short status lines."""
    vendors = vendors_in_lspci(lspci)
    notes: list[str] = []
    if not vendors:
        return ["No NVIDIA or AMD GPU is present."]
    stamp = _load(stamp_path)
    changed = False
    nvidia_missing = "nvidia" in vendors and not nvidia_runtime_ok(
        run(["nvidia-smi", "--query-gpu=index", "--format=csv,noheader"])
    )
    if nvidia_missing and (
        not stamp.get("reboot_requested")
        or (nvidia_needs_legacy_driver(lspci) and not stamp.get("legacy_driver_tried"))
    ):
        notes.extend(_install_nvidia(run, legacy=nvidia_needs_legacy_driver(lspci)))
        if nvidia_needs_legacy_driver(lspci):
            stamp["legacy_driver_tried"] = True
        changed = True
    opencl_version = run(["dpkg-query", "-W", "-f", "${Version}", "opencl-legacy-amdgpu-pro-icd"])
    if "amd" in vendors and not amd_runtime_ready(
        lspci,
        run(["clinfo"]),
        run(["rocm-smi", "--showproductname"]),
        opencl_version,
    ):
        notes.extend(
            _install_amd(
                run,
                download,
                legacy=amd_needs_legacy_opencl(lspci),
                pre_polaris=amd_needs_pre_polaris_opencl(lspci),
            )
        )
        changed = True
        opencl_version = run(["dpkg-query", "-W", "-f", "${Version}", "opencl-legacy-amdgpu-pro-icd"])
    nvidia_ready = "nvidia" not in vendors or nvidia_runtime_ok(
        run(["nvidia-smi", "--query-gpu=index", "--format=csv,noheader"])
    )
    amd_ready = "amd" not in vendors or amd_runtime_ready(
        lspci,
        run(["clinfo"]),
        run(["rocm-smi", "--showproductname"]),
        opencl_version,
    )
    if nvidia_ready and amd_ready:
        stamp["ready"] = True
        stamp.pop("reboot_requested", None)
        _save(stamp_path, stamp)
        notes.append("GPU runtime is ready.")
        return notes
    reboots = int(stamp.get("reboots") or 0)
    if changed and reboot and reboots < 2:
        stamp["reboot_requested"] = True
        stamp["reboots"] = reboots + 1
        stamp["ready"] = False
        _save(stamp_path, stamp)
        notes.append("Rebooting so the new GPU driver can load.")
        run(["systemctl", "reboot"])
        return notes
    stamp["ready"] = False
    _save(stamp_path, stamp)
    notes.append("The GPU runtime is still unavailable after the install attempt.")
    return notes


def _install_nvidia(run, *, legacy: bool) -> list[str]:
    run(["apt-get", "install", "-y", "ubuntu-drivers-common"])
    if legacy:
        run(["ubuntu-drivers", "install", "--gpgpu", LEGACY_NVIDIA_DRIVER])
        run(["apt-get", "install", "-y", LEGACY_NVIDIA_UTILS])
        return [f"Installed the NVIDIA 580 driver and {LEGACY_NVIDIA_UTILS}."]
    run(["ubuntu-drivers", "install", "--gpgpu"])
    package = nvidia_utils_package(run(["dpkg-query", "-W", "-f", "${Package}\n", "nvidia-*"]))
    if package is None:
        raise RuntimeInstallError("The NVIDIA driver install did not leave a driver package to match.")
    run(["apt-get", "install", "-y", package])
    return [f"Installed the NVIDIA driver and {package}."]


def _install_amd(run, download, *, legacy: bool, pre_polaris: bool = False) -> list[str]:
    run(["apt-get", "install", "-y", "clinfo", "ocl-icd-libopencl1"])
    if legacy:
        return _install_amd_legacy(run, download, pre_polaris=pre_polaris)
    if amd_runtime_ok(run(["clinfo"]), run(["rocm-smi", "--showproductname"])):
        return ["The AMD OpenCL runtime is ready."]
    index = download(AMD_INDEX).decode("utf-8", "replace")
    version = newest_amd_version(index)
    listing = download(f"{AMD_INDEX}{version}/ubuntu/noble/").decode("utf-8", "replace")
    url = latest_amdgpu_deb(index, listing, version)
    deb = Path("/tmp/solfleet-amdgpu-install.deb")
    deb.write_bytes(download(url))
    run(["apt-get", "install", "-y", str(deb)])
    run(["amdgpu-install", "-y", "--usecase=opencl", "--no-dkms"])
    run(["usermod", "-aG", "render,video", "ssmf"])
    return [f"Installed the AMD OpenCL runtime from driver package {version}."]


def _install_amd_legacy(run, download, *, pre_polaris: bool = False) -> list[str]:
    run(["apt-get", "install", "-y", "libdrm-amdgpu1"])
    AMD_LEGACY_DIR.mkdir(parents=True, exist_ok=True)
    index = AMD_PRE_POLARIS_INDEX if pre_polaris else AMD_LEGACY_INDEX
    packages = PRE_POLARIS_AMD_PACKAGES if pre_polaris else LEGACY_AMD_PACKAGES
    debs: list[str] = []
    for relative, digest in packages:
        blob = download(index + relative)
        if hashlib.sha256(blob).hexdigest() != digest:
            raise RuntimeInstallError("The AMD legacy OpenCL package did not match its checksum.")
        path = AMD_LEGACY_DIR / Path(relative).name
        path.write_bytes(blob)
        debs.append(str(path))
    run(["apt-get", "install", "-y", "--allow-downgrades", *debs])
    _finish_legacy_opencl()
    run(["ldconfig"])
    run(["usermod", "-aG", "render,video", "ssmf"])
    if pre_polaris:
        return ["Installed the AMD 22.40 legacy OpenCL runtime for this Radeon card."]
    return ["Installed the AMD legacy OpenCL runtime for this Radeon card."]


def _finish_legacy_opencl() -> None:
    """Point the OpenCL loader at the legacy ICD and keep DRM nodes usable."""
    library = AMD_PRO_LIB / "libamdocl-orca64.so"
    if library.is_file():
        LEGACY_ICD.parent.mkdir(parents=True, exist_ok=True)
        LEGACY_ICD.write_text(str(library) + "\n", encoding="utf-8")
    drm = AMD_LIB / "libdrm_amdgpu.so.1"
    link = AMD_LIB / "libdrm_amdgpu.so"
    if drm.exists() and not link.exists():
        link.symlink_to(drm.name)
    if AMD_LIB.is_dir() or AMD_PRO_LIB.is_dir():
        LEGACY_LDCONFIG.parent.mkdir(parents=True, exist_ok=True)
        LEGACY_LDCONFIG.write_text(f"{AMD_LIB}\n{AMD_PRO_LIB}\n", encoding="utf-8")
    for rule in LEGACY_MODESET_RULES:
        if rule.is_file():
            rule.unlink()


def _load(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(path: Path, stamp: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(stamp, indent=2) + "\n", encoding="utf-8")


def _run(argv: list[str]) -> str:
    probe = argv[:1] in (["nvidia-smi"], ["clinfo"], ["rocm-smi"], ["dpkg-query"])
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        if probe:
            return ""
        raise RuntimeInstallError(f"{argv[0]} is not installed.")
    if completed.returncode != 0 and not probe:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeInstallError(detail or f"{argv[0]} failed.")
    return completed.stdout or ""


def _download(url: str) -> bytes:
    if (
        not url.startswith(AMD_INDEX)
        and not url.startswith(AMD_LEGACY_INDEX)
        and not url.startswith(AMD_PRE_POLARIS_INDEX)
    ):
        raise RuntimeInstallError("Refusing to download a GPU package from outside the AMD repository.")
    request = urllib.request.Request(url, headers={"User-Agent": "solfleet"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read(80_000_000)


def main(argv: list[str] | None = None) -> int:
    del argv
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        print("Install the GPU runtime as root.", file=sys.stderr)
        return 1
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    try:
        from solfleet.client_update import ensure_login_password

        ensure_login_password()
    except (OSError, subprocess.CalledProcessError):
        pass
    try:
        subprocess.run(["apt-get", "update"], check=False)
        notes = install_runtime(
            lspci=_run(["lspci"]),
            run=_run,
            download=_download,
        )
    except (RuntimeInstallError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    for note in notes:
        print(note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
