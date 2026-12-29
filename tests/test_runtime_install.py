import io
import subprocess
import tarfile
import venv

from fastapi.testclient import TestClient

from solfleet.app import create_app
from solfleet.client_update import (
    _bundle_version,
    apply_update_bundle,
    build_update_bundle,
    ensure_update_scripts,
    ensure_login_password,
    ensure_miner_paths,
)
from solfleet.config import OrchestratorSettings
import hashlib

from solfleet import runtime_install
from solfleet.runtime_install import (
    _run,
    amd_needs_legacy_opencl,
    amd_needs_pre_polaris_opencl,
    amd_runtime_ok,
    amd_runtime_ready,
    install_runtime,
    newest_amd_version,
    nvidia_runtime_ok,
    nvidia_utils_package,
    vendors_in_lspci,
)
from solfleet.service import FleetService


LSPCI = """
01:00.0 VGA compatible controller: NVIDIA Corporation AD104 [GeForce RTX 4070] (rev a1)
02:00.0 VGA compatible controller: Advanced Micro Devices, Inc. [AMD/ATI] Navi 23 [Radeon RX 6600] (rev c7)
"""


def test_runtime_checks_match_the_tools_the_miner_needs():
    assert vendors_in_lspci(LSPCI) == {"nvidia", "amd"}
    assert nvidia_runtime_ok("0\n")
    assert not nvidia_runtime_ok("")
    assert amd_runtime_ok("", "GPU[0] : Card series: Navi 23\n")
    assert amd_runtime_ok(
        "Device Type: CL_DEVICE_TYPE_GPU\nDevice Vendor: Advanced Micro Devices, Inc.\n",
        "",
    )
    assert not amd_runtime_ok("Device Type: CL_DEVICE_TYPE_CPU\nDevice Vendor: GenuineIntel\n", "")
    assert nvidia_utils_package("nvidia-headless-no-dkms-595-server-open\n") == "nvidia-utils-595-server"
    assert newest_amd_version("7.1/\n7.2.4/\n7.2.3/\n") == "7.2.4"
    tonga = "01:00.0 VGA compatible controller: Advanced Micro Devices, Inc. [AMD/ATI] Tonga PRO [Radeon R9 285/380]\n"
    polaris = "01:00.0 VGA compatible controller: Advanced Micro Devices, Inc. [AMD/ATI] Ellesmere [Radeon RX 470/480/570/580]\n"
    navi = "01:00.0 VGA compatible controller: Advanced Micro Devices, Inc. [AMD/ATI] Navi 23 [Radeon RX 6600]\n"
    vega = "01:00.0 VGA compatible controller: Advanced Micro Devices, Inc. [AMD/ATI] Vega 10 XL/XT [Radeon RX Vega 56/64]\n"
    assert amd_needs_legacy_opencl(tonga)
    assert amd_needs_legacy_opencl(polaris)
    assert amd_needs_pre_polaris_opencl(tonga)
    assert not amd_needs_pre_polaris_opencl(polaris)
    assert not amd_needs_legacy_opencl(navi)
    assert not amd_needs_legacy_opencl(vega)
    assert not amd_runtime_ready(tonga, "", "GPU[0] : Card series: Tonga\n")
    gpu = "Device Type: CL_DEVICE_TYPE_GPU\nDevice Vendor: Advanced Micro Devices, Inc.\n"
    pal = gpu + "Driver Version: 3380.4 (PAL,HSAIL)\n"
    orca = gpu + "Driver Version: 3004.6\n"
    assert not amd_runtime_ready(tonga, gpu, "", "22.40-1580631.22.04", "19.50")
    assert not amd_runtime_ready(tonga, pal, "", "19.50-967956", "19.50")
    assert not amd_runtime_ready(tonga, gpu + "Driver Version: 3224.4\n", "", "21.20-1271047", "19.50")
    assert not amd_runtime_ready(tonga, gpu + "Driver Version: 3188.4\n", "", "20.45-1188099", "19.50")
    assert amd_runtime_ready(tonga, orca, "", "19.50-967956", "19.50")
    assert amd_runtime_ready(tonga, gpu + "Driver Version: 3224.4\n", "", "21.20-1271047", "21.20")
    assert amd_runtime_ready(tonga, pal, "", "23.20-1664987.22.04", "23.20")
    assert not amd_runtime_ready(tonga, pal, "", "23.20-1664987.22.04", "19.50")
    assert amd_runtime_ready(polaris, pal, "", "")


def test_missing_nvidia_runtime_installs_the_driver_and_reboots_once(tmp_path):
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[0] == "nvidia-smi":
            return ""
        if argv[0] == "dpkg-query":
            return "nvidia-headless-no-dkms-595-server-open\n"
        return ""

    notes = install_runtime(
        lspci="01:00.0 VGA compatible controller: NVIDIA Corporation AD104 [GeForce RTX 4070]\n",
        run=run,
        download=lambda url: b"",
        stamp_path=tmp_path / "stamp.json",
    )
    assert ["ubuntu-drivers", "install", "--gpgpu"] in calls
    assert ["apt-get", "install", "-y", "nvidia-utils-595-server"] in calls
    assert ["systemctl", "reboot"] in calls
    assert any("Rebooting" in note for note in notes)

    calls.clear()
    install_runtime(
        lspci="01:00.0 VGA compatible controller: NVIDIA Corporation AD104 [GeForce RTX 4070]\n",
        run=run,
        download=lambda url: b"",
        stamp_path=tmp_path / "stamp.json",
    )
    assert ["systemctl", "reboot"] not in calls


def test_missing_nvidia_smi_does_not_stop_the_runtime_install(tmp_path, monkeypatch):
    def missing(argv, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", argv[0])

    monkeypatch.setattr("solfleet.runtime_install.subprocess.run", missing)
    assert _run(["nvidia-smi", "--query-gpu=index", "--format=csv,noheader"]) == ""
    assert _run(["clinfo"]) == ""
    assert _run(["rocm-smi", "--showproductname"]) == ""
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[0] == "nvidia-smi":
            return _run(argv)
        return ""

    install_runtime(
        lspci="01:00.0 VGA compatible controller: NVIDIA Corporation GP106 [GeForce GTX 1060 6GB] (rev a1)\n",
        run=run,
        download=lambda url: b"",
        stamp_path=tmp_path / "stamp.json",
        reboot=False,
    )
    assert ["ubuntu-drivers", "install", "--gpgpu", "nvidia:580-server"] in calls


def test_gtx_1060_gets_the_580_proprietary_driver(tmp_path):
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[0] == "nvidia-smi":
            return ""
        return ""

    install_runtime(
        lspci="01:00.0 VGA compatible controller: NVIDIA Corporation GP106 [GeForce GTX 1060 6GB] (rev a1)\n",
        run=run,
        download=lambda url: b"",
        stamp_path=tmp_path / "stamp.json",
    )
    assert ["ubuntu-drivers", "install", "--gpgpu", "nvidia:580-server"] in calls
    assert ["apt-get", "install", "-y", "nvidia-utils-580-server"] in calls
    assert ["ubuntu-drivers", "install", "--gpgpu"] not in calls


def test_pascal_card_retries_the_580_driver_after_the_first_reboot(tmp_path):
    stamp = tmp_path / "stamp.json"
    stamp.write_text('{"ready": false, "reboot_requested": true}\n', encoding="utf-8")
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[0] == "nvidia-smi":
            return ""
        return ""

    notes = install_runtime(
        lspci="01:00.0 VGA compatible controller: NVIDIA Corporation GP106 [GeForce GTX 1060 6GB] (rev a1)\n",
        run=run,
        download=lambda url: b"",
        stamp_path=stamp,
    )
    assert ["ubuntu-drivers", "install", "--gpgpu", "nvidia:580-server"] in calls
    assert ["systemctl", "reboot"] in calls
    assert any("Rebooting" in note for note in notes)

    calls.clear()
    notes = install_runtime(
        lspci="01:00.0 VGA compatible controller: NVIDIA Corporation GP106 [GeForce GTX 1060 6GB] (rev a1)\n",
        run=run,
        download=lambda url: b"",
        stamp_path=stamp,
    )
    assert ["ubuntu-drivers", "install", "--gpgpu", "nvidia:580-server"] not in calls
    assert ["systemctl", "reboot"] not in calls
    assert any("still unavailable" in note for note in notes)


def test_r9_380_gets_the_orca_amd_opencl_runtime(tmp_path, monkeypatch):
    deb = tmp_path / "debs" / "opencl-orca-amdgpu-pro-icd_19.50-967956_amd64.deb"
    monkeypatch.setattr(runtime_install, "AMD_LEGACY_DIR", tmp_path / "debs")

    def fetch(runtime=None):
        deb.parent.mkdir(parents=True, exist_ok=True)
        deb.write_bytes(b"orca-deb")
        return [deb]

    monkeypatch.setattr(runtime_install, "fetch_orca_debs", fetch)
    calls = []
    installed = {"version": ""}

    def run(argv):
        calls.append(argv)
        if argv[0] == "dpkg-query":
            return installed["version"]
        if argv[:3] == ["apt-get", "install", "-y"] and "--allow-downgrades" in argv:
            installed["version"] = "19.50-967956"
        if argv[0] == "clinfo" and installed["version"].startswith("19.50"):
            return (
                "Device Type: CL_DEVICE_TYPE_GPU\n"
                "Device Vendor: Advanced Micro Devices, Inc.\n"
                "Driver Version: 3004.6\n"
            )
        if argv[0] == "clinfo":
            return (
                "Device Type: CL_DEVICE_TYPE_GPU\n"
                "Device Vendor: Advanced Micro Devices, Inc.\n"
                "Driver Version: 3380.4 (PAL,HSAIL)\n"
            )
        return ""

    notes = install_runtime(
        lspci="01:00.0 VGA compatible controller: Advanced Micro Devices, Inc. [AMD/ATI] Tonga PRO [Radeon R9 285/380]\n",
        run=run,
        download=lambda url: b"",
        stamp_path=tmp_path / "stamp.json",
        reboot=False,
    )
    assert ["apt-get", "remove", "-y", "opencl-legacy-amdgpu-pro-icd"] in calls
    assert any(
        call[:4] == ["apt-get", "install", "-y", "--allow-downgrades"]
        and any(part.endswith("opencl-orca-amdgpu-pro-icd_19.50-967956_amd64.deb") for part in call)
        for call in calls
    )
    assert ["amdgpu-install", "-y", "--usecase=opencl", "--no-dkms"] not in calls
    assert any("19.50" in note for note in notes)
    assert any("GPU runtime is ready." in note for note in notes)


def test_r9_380_installs_the_opencl_runtime_chosen_in_the_app(tmp_path, monkeypatch):
    choice = tmp_path / "applied.yaml"
    choice.write_text("amd_opencl_runtime: '21.20'\n", encoding="utf-8")
    monkeypatch.setattr(runtime_install, "APPLIED_SETUP", choice)
    deb = tmp_path / "debs" / "opencl-orca-amdgpu-pro-icd_21.20-1271047_amd64.deb"
    monkeypatch.setattr(runtime_install, "AMD_LEGACY_DIR", tmp_path / "debs")

    def fetch(runtime=None):
        assert runtime == "21.20"
        deb.parent.mkdir(parents=True, exist_ok=True)
        deb.write_bytes(b"orca-deb")
        return [deb]

    monkeypatch.setattr(runtime_install, "fetch_orca_debs", fetch)
    installed = {"version": "19.50-967956"}

    def run(argv):
        if argv[0] == "dpkg-query":
            return installed["version"]
        if argv[:3] == ["apt-get", "install", "-y"] and "--allow-downgrades" in argv:
            installed["version"] = "21.20-1271047"
        if argv[0] == "clinfo" and installed["version"].startswith("21.20"):
            return (
                "Device Type: CL_DEVICE_TYPE_GPU\n"
                "Device Vendor: Advanced Micro Devices, Inc.\n"
                "Driver Version: 3224.4\n"
            )
        if argv[0] == "clinfo":
            return (
                "Device Type: CL_DEVICE_TYPE_GPU\n"
                "Device Vendor: Advanced Micro Devices, Inc.\n"
                "Driver Version: 3004.6\n"
            )
        return ""

    notes = install_runtime(
        lspci="01:00.0 VGA compatible controller: Advanced Micro Devices, Inc. [AMD/ATI] Tonga PRO [Radeon R9 285/380]\n",
        run=run,
        download=lambda url: b"",
        stamp_path=tmp_path / "stamp.json",
        reboot=False,
    )
    assert installed["version"] == "21.20-1271047"
    assert any("21.20" in note for note in notes)
    assert any("GPU runtime is ready." in note for note in notes)


def test_rx_580_keeps_the_23_20_legacy_opencl_runtime(tmp_path, monkeypatch):
    blob = b"legacy-deb"
    digest = hashlib.sha256(blob).hexdigest()
    monkeypatch.setattr(
        runtime_install,
        "LEGACY_AMD_PACKAGES",
        tuple((relative, digest) for relative, _digest in runtime_install.LEGACY_AMD_PACKAGES),
    )
    monkeypatch.setattr(runtime_install, "AMD_LEGACY_DIR", tmp_path / "debs")
    calls = []
    downloaded = []

    def run(argv):
        calls.append(argv)
        if argv[0] == "clinfo" and any(call[:3] == ["apt-get", "install", "-y"] and "--allow-downgrades" in call for call in calls):
            return "Device Type: CL_DEVICE_TYPE_GPU\nDevice Vendor: Advanced Micro Devices, Inc.\n"
        return ""

    def download(url):
        downloaded.append(url)
        return blob

    notes = install_runtime(
        lspci="01:00.0 VGA compatible controller: Advanced Micro Devices, Inc. [AMD/ATI] Ellesmere [Radeon RX 470/480/570/580]\n",
        run=run,
        download=download,
        stamp_path=tmp_path / "stamp.json",
        reboot=False,
    )
    assert any(
        call[:4] == ["apt-get", "install", "-y", "--allow-downgrades"]
        and any(part.endswith("opencl-legacy-amdgpu-pro-icd_23.20-1664987.22.04_amd64.deb") for part in call)
        for call in calls
    )
    assert downloaded
    assert all(url.startswith(runtime_install.AMD_LEGACY_INDEX) for url in downloaded)
    assert any("legacy OpenCL" in note for note in notes)
    assert all("22.40" not in note for note in notes)


def test_rx_6600_still_gets_the_rocm_opencl_runtime(tmp_path):
    calls = []
    downloaded = []

    def run(argv):
        calls.append(argv)
        return ""

    def download(url):
        downloaded.append(url)
        if url == runtime_install.AMD_INDEX:
            return b"7.2.4/\n"
        if url.endswith("/ubuntu/noble/"):
            return b"amdgpu-install_7.2.4.60204-1_all.deb\n"
        return b"deb"

    install_runtime(
        lspci="01:00.0 VGA compatible controller: Advanced Micro Devices, Inc. [AMD/ATI] Navi 23 [Radeon RX 6600]\n",
        run=run,
        download=download,
        stamp_path=tmp_path / "stamp.json",
        reboot=False,
    )
    assert ["amdgpu-install", "-y", "--usecase=opencl", "--no-dkms"] in calls
    assert all(not url.startswith(runtime_install.AMD_LEGACY_INDEX) for url in downloaded)


def test_ready_runtime_is_left_alone(tmp_path):
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[0] == "nvidia-smi":
            return "0\n"
        return ""

    notes = install_runtime(
        lspci="01:00.0 VGA compatible controller: NVIDIA Corporation AD104 [GeForce RTX 4070]\n",
        run=run,
        download=lambda url: b"",
        stamp_path=tmp_path / "stamp.json",
        reboot=False,
    )
    assert notes == ["GPU runtime is ready."]
    assert all(call[0] in {"nvidia-smi", "dpkg-query"} for call in calls)


def test_login_password_is_set_to_the_username_once(tmp_path):
    calls = []
    stamp = tmp_path / "login-password"

    ensure_login_password(
        stamp=stamp,
        user_exists=lambda name: name == "solfleet",
        run=calls.append,
    )
    ensure_login_password(
        stamp=stamp,
        user_exists=lambda name: name == "solfleet",
        run=calls.append,
    )
    assert calls == ["solfleet:solfleet\n"]
    assert stamp.read_text(encoding="utf-8") == "solfleet\n"


def test_client_update_requires_the_fleet_token_and_carries_the_runtime_installer(tmp_path):
    settings = OrchestratorSettings(
        token="fleet-token-unique",
        start_loop=False,
        state_file=str(tmp_path / "state.json"),
        wol_dry_run=True,
    )
    app = create_app(settings, FleetService(settings))
    with TestClient(app) as client:
        assert client.get("/api/v1/client-update").status_code == 401
        response = client.get(
            "/api/v1/client-update",
            headers={"Authorization": "Bearer fleet-token-unique"},
        )
    assert response.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
        names = archive.getnames()
    assert "solfleet/runtime_install.py" in names
    assert "solfleet/templates/solfleet-install-runtime" in names
    assert "secrets.yaml" not in names

    root = tmp_path / "root"
    bundle = build_update_bundle()
    assert _bundle_version(bundle) == "0.2.79"
    version = apply_update_bundle(bundle, root=root)
    assert version == "0.2.79"
    assert (root / "usr/local/sbin/solfleet-install-runtime").is_file()
    assert (root / "usr/local/sbin/solfleet-tune-randomx").is_file()
    assert (root / "usr/local/sbin/solfleet-ignore-lid").is_file()
    assert (root / "usr/local/sbin/solfleet-wifi").is_file()
    assert (root / "usr/local/sbin/solfleet-reboot").is_file()
    assert (root / "usr/local/sbin/solfleet-randomx-recover").is_file()
    assert (root / "usr/local/sbin/solfleet-gpu-clocks").is_file()
    (root / "usr/local/sbin/solfleet-gpu-clocks").unlink()
    ensure_update_scripts(bundle, root=root)
    assert (root / "usr/local/sbin/solfleet-gpu-clocks").is_file()
    assert (root / "etc/udev/rules.d/20-solfleet-msr.rules").is_file()
    unit = (root / "etc/systemd/system/solfleet-miner.service").read_text(encoding="utf-8")
    assert "LimitMEMLOCK=infinity" in unit
    update_unit = (root / "etc/systemd/system/solfleet-update.service").read_text(encoding="utf-8")
    assert "Before=solfleet-runtime.service" not in update_unit
    assert "solfleet-client-update" in (root / "etc/sudoers.d/solfleet").read_text(encoding="utf-8")
    assert (root / "usr/lib/systemd/system-shutdown/solfleet-wol").is_file()
    assert (root / "opt/solfleet-src/src/solfleet/runtime_install.py").is_file()
    project = (root / "opt/solfleet-src/pyproject.toml").read_text(encoding="utf-8")
    assert 'solfleet = "solfleet.cli:main"' in project

    env = tmp_path / "venv"
    venv.EnvBuilder(with_pip=True).create(env)
    subprocess.run(
        [str(env / "bin" / "pip"), "install", str(root / "opt/solfleet-src")],
        check=True,
        capture_output=True,
        text=True,
    )
    assert (env / "bin" / "solfleet").is_file()


def test_update_records_a_miner_path_missing_from_an_older_machine_file(tmp_path):
    path = tmp_path / "machine.yaml"
    path.write_text(
        "machine_id: rig-live\nminers:\n  xmrig: /usr/local/bin/xmrig\n  lolminer: /usr/local/bin/lolMiner\n",
        encoding="utf-8",
    )
    assert ensure_miner_paths(path) is True
    text = path.read_text(encoding="utf-8")
    assert "srbminer: /usr/local/bin/SRBMiner-MULTI" in text
    assert "wildrig: /usr/local/bin/wildrig-multi" in text
    assert "xmrig: /usr/local/bin/xmrig" in text
    assert ensure_miner_paths(path) is False
    path.write_text(
        "machine_id: rig-live\nminers:\n  xmrig: /usr/local/bin/xmrig\n  wildrig: /usr/local/bin/wildrig-ng\n",
        encoding="utf-8",
    )
    assert ensure_miner_paths(path) is True
    assert "wildrig: /usr/local/bin/wildrig-multi" in path.read_text(encoding="utf-8")
