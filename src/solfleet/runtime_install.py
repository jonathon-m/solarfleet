"""Install the GPU runtime a mining PC needs, without a manual driver step.

NVIDIA needs the proprietary driver and nvidia-smi. AMD needs an OpenCL
runtime that clinfo can see. The installer runs as root and reboots when a
new driver will only load after boot. A Maxwell, Pascal, or Volta card gets
the proprietary 580 driver, because a newer branch or the open module will
not attach to it. A Radeon card older than Vega gets AMD's legacy OpenCL
runtime, because the current ROCm runtime does not drive those cards. A
card older than Polaris gets the OpenCL runtime chosen in the app. The
later legacy packages are the PAL driver, which WildRig reports as 3380.
A working runtime is left alone.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

import yaml

STAMP = Path("/var/lib/solfleet/runtime-install.json")
AMD_INDEX = "https://repo.radeon.com/amdgpu-install/"
AMD_LEGACY_INDEX = "https://repo.radeon.com/amdgpu/5.7.1/ubuntu/"
# OpenCL runtimes the app can choose for a card older than Polaris.
# ORCA releases report their own driver number. 23.20 is the PAL driver,
# which WildRig reports as 3380.
DEFAULT_PRE_POLARIS_RUNTIME = "19.50"
PRE_POLARIS_OPENCL = DEFAULT_PRE_POLARIS_RUNTIME
APPLIED_SETUP = Path("/etc/solfleet/secrets/applied.yaml")
ORCA_RELEASES = {
    "21.20": {
        "url": "https://drivers.amd.com/drivers/linux/amdgpu-pro-21.20-1271047-ubuntu-20.04.tar.xz",
        "referer": "https://www.amd.com/en/support/kb/release-notes/rn-amdgpu-unified-linux-21-20.html",
        "sha256": "8ea051de8c9c6814eb45ce18d102e639bb6edb5786e948b50c5105e3e21978f9",
        "directory": "amdgpu-pro-21.20-1271047-ubuntu-20.04",
        "packages": (
            ("amdgpu-core_21.20-1271047_all.deb", "9933e21ff0c42b8ef8e51dd79e7db427430e27a89572de2cf5ea50346cba0187"),
            ("amdgpu-pro-core_21.20-1271047_all.deb", "234b6fe7a6ffbaaa4ae8130308e0240582e8716345c68b0367e35592ae91b95c"),
            ("libdrm-amdgpu-common_1.0.0-1271047_all.deb", "30cb6198b8c8325390e3c52f4b7402e88bfd23f5e1605a8a1d782569c553bc86"),
            ("libdrm2-amdgpu_2.4.100-1271047_amd64.deb", "b0f89f49d32bb863c8090e617fce350331b855a6fe04b308fe7860711b618d40"),
            ("libdrm-amdgpu-amdgpu1_2.4.100-1271047_amd64.deb", "311d4e4f1c5e03594a084a4b83629e90747e43ed293cd8dcc0ceb24b13619a65"),
            ("opencl-orca-amdgpu-pro-icd_21.20-1271047_amd64.deb", "b08a01f4815bc9918ec1e62ca6e3e4b9275295dd69daec0a5204740768fc2030"),
        ),
    },
    "20.45": {
        "url": "https://drivers.amd.com/drivers/linux/amdgpu-pro-20.45-1188099-ubuntu-20.04.tar.xz",
        "referer": "https://www.amd.com/en/support/kb/release-notes/rn-amdgpu-unified-linux-20-45.html",
        "sha256": "a4040db7822cde36c0783912428e1b4897ecdacb9b3d21d716357dae6e4fc6b7",
        "directory": "amdgpu-pro-20.45-1188099-ubuntu-20.04",
        "packages": (
            ("amdgpu-core_20.45-1188099_all.deb", "e4858422f2d3532e7bc14a2316cd6a1c31b0fdb8391ea0d4642bbdc7d4196a42"),
            ("amdgpu-pro-core_20.45-1188099_all.deb", "2ca4e3c81a4c773f56175704eab2086b1b0a3d7988f3902d562e1e7a33c75ad6"),
            ("libdrm-amdgpu-common_1.0.0-1188099_all.deb", "689ecf25810a7c035b8adb8b43d2b455b3934a2ee8bbaf096575b1d33dfdbd62"),
            ("libdrm2-amdgpu_2.4.100-1188099_amd64.deb", "11773b38d047611224d3fda03ccd2e7a8022d09bc35b9c334d13cd7a1e3be0e8"),
            ("libdrm-amdgpu-amdgpu1_2.4.100-1188099_amd64.deb", "341cca0cbb7862128215c4e1f672b5492d4890baa6ac0574c566abe77cd7e11a"),
            ("opencl-orca-amdgpu-pro-icd_20.45-1188099_amd64.deb", "20a832f944fa65c2ca44402a8d07a6f9c5cffd9a8b1fa93abbfa0efa0904de59"),
        ),
    },
    "19.50": {
        "url": "https://drivers.amd.com/drivers/linux/19.50/amdgpu-pro-19.50-967956-ubuntu-18.04.tar.xz",
        "referer": "https://www.amd.com/en/support/kb/release-notes/rn-rad-lin-19-50-unified",
        "sha256": "d8bb480c72b4225ad864c60335d33254ce7d442590e8dd9c05659cc868b7be2f",
        "directory": "amdgpu-pro-19.50-967956-ubuntu-18.04",
        "packages": (
            ("amdgpu-core_19.50-967956_all.deb", "30be608110c99938bb11257c46d189312c68bb747e2671250139ce8c6ef1ffe3"),
            ("amdgpu-pro-core_19.50-967956_all.deb", "a389352b77938c4fe3c5a024b6d4d7ff33608f9ee2bce87138450c38a8a39dba"),
            ("libdrm-amdgpu-common_1.0.0-967956_all.deb", "84966218f79f580ca77a85298d3820663908688f7fefc00dca25d22aac7d239b"),
            ("libdrm2-amdgpu_2.4.99-967956_amd64.deb", "54a4f111fcb663b901289035c253b720a2c3f8f925d0867fb74f2772e0d76e04"),
            ("libdrm-amdgpu-amdgpu1_2.4.99-967956_amd64.deb", "70bf916166f4c130af2fddbf0eb50621e609d36eff9bc9d44c342c35f55b723e"),
            ("opencl-orca-amdgpu-pro-icd_19.50-967956_amd64.deb", "64d63b3b4e89751dd59a234d05bca1170fa7d8c26237b10b725769af3ecac279"),
        ),
    },
}
PRE_POLARIS_RUNTIME_CHOICES = (
    ("21.20", "21.20 ORCA, OpenCL driver 3224"),
    ("20.45", "20.45 ORCA, OpenCL driver 3188"),
    ("19.50", "19.50 ORCA, OpenCL driver 3004"),
    ("23.20", "23.20 PAL, OpenCL driver 3380"),
)
PRE_POLARIS_RUNTIMES = frozenset(version for version, _label in PRE_POLARIS_RUNTIME_CHOICES)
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
ORCA_AMD_PACKAGES = ORCA_RELEASES[DEFAULT_PRE_POLARIS_RUNTIME]["packages"]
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


def amd_opencl_is_pal(clinfo: str) -> bool:
    lower = clinfo.lower()
    return "3380" in clinfo or "(pal" in lower or "pal," in lower


def usable_pre_polaris_runtime(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    version = value.strip()
    if version in PRE_POLARIS_RUNTIMES:
        return version
    return None


def chosen_pre_polaris_runtime(path: Path | None = None) -> str:
    """Runtime saved for a card older than Polaris. Missing or unknown values use the default."""
    target = path or APPLIED_SETUP
    try:
        loaded = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return DEFAULT_PRE_POLARIS_RUNTIME
    if not isinstance(loaded, dict):
        return DEFAULT_PRE_POLARIS_RUNTIME
    return usable_pre_polaris_runtime(loaded.get("amd_opencl_runtime")) or DEFAULT_PRE_POLARIS_RUNTIME


def pre_polaris_package_name(runtime: str) -> str:
    if runtime == "23.20":
        return "opencl-legacy-amdgpu-pro-icd"
    return "opencl-orca-amdgpu-pro-icd"


def pre_polaris_package_version(run, runtime: str | None = None) -> str:
    chosen = runtime or chosen_pre_polaris_runtime()
    return run(["dpkg-query", "-W", "-f", "${Version}", pre_polaris_package_name(chosen)])


def amd_runtime_ready(
    lspci: str,
    clinfo: str,
    rocm_smi: str = "",
    opencl_version: str = "",
    wanted: str | None = None,
) -> bool:
    # rocm-smi can answer on a card the OpenCL runtime still cannot use.
    if amd_needs_legacy_opencl(lspci):
        if not amd_runtime_ok(clinfo, ""):
            return False
        if amd_needs_pre_polaris_opencl(lspci):
            choice = usable_pre_polaris_runtime(wanted) or chosen_pre_polaris_runtime()
            version = installed_legacy_opencl_version(opencl_version)
            if choice == "23.20":
                return version.startswith("23.20")
            return version.startswith(choice) and not amd_opencl_is_pal(clinfo)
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
    opencl_version = _opencl_version_for(run, lspci)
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
        opencl_version = _opencl_version_for(run, lspci)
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


def _opencl_version_for(run, lspci: str) -> str:
    if amd_needs_pre_polaris_opencl(lspci):
        return pre_polaris_package_version(run)
    return run(["dpkg-query", "-W", "-f", "${Version}", "opencl-orca-amdgpu-pro-icd"])


def _install_amd_legacy(run, download, *, pre_polaris: bool = False) -> list[str]:
    run(["apt-get", "install", "-y", "libdrm-amdgpu1"])
    if pre_polaris:
        wanted = chosen_pre_polaris_runtime()
        if wanted == "23.20":
            return _install_pre_polaris_pal(run, download)
        return _install_amd_orca(run, wanted)
    AMD_LEGACY_DIR.mkdir(parents=True, exist_ok=True)
    debs: list[str] = []
    for relative, digest in LEGACY_AMD_PACKAGES:
        blob = download(AMD_LEGACY_INDEX + relative)
        if hashlib.sha256(blob).hexdigest() != digest:
            raise RuntimeInstallError("The AMD legacy OpenCL package did not match its checksum.")
        path = AMD_LEGACY_DIR / Path(relative).name
        path.write_bytes(blob)
        debs.append(str(path))
    run(["apt-get", "install", "-y", "--allow-downgrades", *debs])
    _finish_legacy_opencl()
    run(["ldconfig"])
    run(["usermod", "-aG", "render,video", "ssmf"])
    return ["Installed the AMD legacy OpenCL runtime for this Radeon card."]


def _install_pre_polaris_pal(run, download) -> list[str]:
    AMD_LEGACY_DIR.mkdir(parents=True, exist_ok=True)
    debs: list[str] = []
    for relative, digest in LEGACY_AMD_PACKAGES:
        blob = download(AMD_LEGACY_INDEX + relative)
        if hashlib.sha256(blob).hexdigest() != digest:
            raise RuntimeInstallError("The AMD legacy OpenCL package did not match its checksum.")
        path = AMD_LEGACY_DIR / Path(relative).name
        path.write_bytes(blob)
        debs.append(str(path))
    # The ORCA package owns the same OpenCL files as this PAL package.
    run(["apt-get", "remove", "-y", "opencl-orca-amdgpu-pro-icd"])
    run(["apt-get", "install", "-y", "--allow-downgrades", *debs])
    _finish_legacy_opencl()
    run(["ldconfig"])
    run(["usermod", "-aG", "render,video", "ssmf"])
    return ["Installed the AMD 23.20 PAL OpenCL runtime for this Radeon card."]


def _install_amd_orca(run, runtime: str) -> list[str]:
    AMD_LEGACY_DIR.mkdir(parents=True, exist_ok=True)
    debs = [str(path) for path in fetch_orca_debs(runtime)]
    # The later PAL package owns the same OpenCL files as this ORCA package.
    run(["apt-get", "remove", "-y", "opencl-legacy-amdgpu-pro-icd"])
    run(["apt-get", "install", "-y", "--allow-downgrades", *debs])
    _finish_legacy_opencl()
    run(["ldconfig"])
    run(["usermod", "-aG", "render,video", "ssmf"])
    return [f"Installed the AMD {runtime} ORCA OpenCL runtime for this Radeon card."]


def fetch_orca_debs(runtime: str | None = None) -> list[Path]:
    """Download the chosen ORCA driver archive and keep only the OpenCL packages."""
    chosen = runtime or chosen_pre_polaris_runtime()
    release = ORCA_RELEASES.get(chosen)
    if release is None:
        raise RuntimeInstallError("The chosen OpenCL runtime is not an ORCA release.")
    archive = AMD_LEGACY_DIR / f"amdgpu-pro-{chosen}.tar.xz"
    _download_orca_archive(archive, release, chosen)
    found: list[Path] = []
    with tarfile.open(archive, "r:xz") as tar:
        for name, digest in release["packages"]:
            member = tar.getmember(f"{release['directory']}/{name}")
            if not member.isfile():
                raise RuntimeInstallError(f"The AMD {chosen} archive did not contain the ORCA OpenCL packages.")
            extracted = tar.extractfile(member)
            if extracted is None:
                raise RuntimeInstallError(f"The AMD {chosen} archive did not contain the ORCA OpenCL packages.")
            blob = extracted.read()
            if hashlib.sha256(blob).hexdigest() != digest:
                raise RuntimeInstallError("The AMD ORCA OpenCL package did not match its checksum.")
            path = AMD_LEGACY_DIR / name
            path.write_bytes(blob)
            found.append(path)
    archive.unlink(missing_ok=True)
    return found


def _download_orca_archive(dest: Path, release: dict, runtime: str) -> None:
    request = urllib.request.Request(
        release["url"],
        headers={"User-Agent": "solfleet", "Referer": release["referer"]},
    )
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(request, timeout=600) as response, dest.open("wb") as out:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                out.write(chunk)
    except OSError as exc:
        raise RuntimeInstallError(f"The AMD {runtime} OpenCL archive could not be downloaded.") from exc
    if digest.hexdigest() != release["sha256"]:
        dest.unlink(missing_ok=True)
        raise RuntimeInstallError(f"The AMD {runtime} OpenCL archive did not match its checksum.")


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
    if not url.startswith(AMD_INDEX) and not url.startswith(AMD_LEGACY_INDEX):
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
