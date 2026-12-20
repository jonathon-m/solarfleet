"""Install the GPU runtime a mining PC needs, without a manual driver step.

NVIDIA needs the proprietary driver and nvidia-smi. AMD needs an OpenCL
runtime that clinfo can see. The installer runs as root and reboots when a
new driver will only load after boot. A Maxwell, Pascal, or Volta card gets
the proprietary 580 driver, because a newer branch or the open module will
not attach to it. A working runtime is left alone.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

STAMP = Path("/var/lib/solfleet/runtime-install.json")
AMD_INDEX = "https://repo.radeon.com/amdgpu-install/"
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
    if "amd" in vendors and not amd_runtime_ok(run(["clinfo"]), run(["rocm-smi", "--showproductname"])):
        notes.extend(_install_amd(run, download))
        changed = True
    nvidia_ready = "nvidia" not in vendors or nvidia_runtime_ok(
        run(["nvidia-smi", "--query-gpu=index", "--format=csv,noheader"])
    )
    amd_ready = "amd" not in vendors or amd_runtime_ok(run(["clinfo"]), run(["rocm-smi", "--showproductname"]))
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


def _install_amd(run, download) -> list[str]:
    run(["apt-get", "install", "-y", "clinfo", "ocl-icd-libopencl1"])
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
    probe = argv[:1] in (["nvidia-smi"], ["clinfo"], ["rocm-smi"])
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
    if not url.startswith(AMD_INDEX):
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
