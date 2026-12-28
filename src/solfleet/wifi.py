"""Join the saved Wi-Fi network when no Ethernet cable is up."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

import yaml

CONNECTION = "solfleet-wifi"
NETPLAN_NAME = "90-solfleet-wifi.yaml"
NM_NAME = "solfleet-wifi.nmconnection"
HEX_PSK = re.compile(r"^[0-9A-Fa-f]{64}$")
DEFAULT_SECRETS = Path("/etc/solfleet/secrets/client.yaml")


def usable_wifi(ssid: object, password: object) -> tuple[str, str] | None:
    """Return a usable SSID and password, or None when Wi-Fi is not set."""
    if not isinstance(ssid, str):
        return None
    name = ssid.strip()
    if not name:
        return None
    if len(name) > 32 or any(ord(char) < 32 for char in name):
        raise ValueError("The Wi-Fi network name must be 1 to 32 characters.")
    secret = password if isinstance(password, str) else ""
    if secret and (len(secret) < 8 or len(secret) > 63) and HEX_PSK.fullmatch(secret) is None:
        raise ValueError("The Wi-Fi password must be 8 to 63 characters, or 64 hex digits.")
    if any(ord(char) < 32 for char in secret):
        raise ValueError("The Wi-Fi password cannot contain control characters.")
    return name, secret


def wifi_fingerprint(ssid: str, password: str) -> str:
    return hashlib.sha256(f"{ssid}\n{password}".encode()).hexdigest()


def wired_up(root: Path | None = None) -> bool:
    net = root or Path("/sys/class/net")
    if not net.is_dir():
        return False
    for iface in net.iterdir():
        if iface.name == "lo" or _wireless(iface) or not (iface / "device").exists():
            continue
        carrier = iface / "carrier"
        oper = iface / "operstate"
        try:
            if carrier.is_file() and carrier.read_text(encoding="utf-8").strip() == "1":
                return True
            if oper.is_file() and oper.read_text(encoding="utf-8").strip().lower() == "up":
                return True
        except OSError:
            continue
    return False


def wifi_interfaces(root: Path | None = None) -> list[str]:
    net = root or Path("/sys/class/net")
    if not net.is_dir():
        return []
    names = [iface.name for iface in net.iterdir() if _wireless(iface)]
    return sorted(names)


def wifi_connected(root: Path | None = None) -> bool:
    net = root or Path("/sys/class/net")
    for name in wifi_interfaces(net):
        oper = net / name / "operstate"
        try:
            if oper.is_file() and oper.read_text(encoding="utf-8").strip().lower() == "up":
                return True
        except OSError:
            continue
    return False


def apply_saved(
    secrets_file: Path | None = None,
    *,
    root: Path = Path("/"),
    run=None,
    network_manager: bool | None = None,
) -> str:
    """Write the saved network and join it when Ethernet is unplugged."""
    path = secrets_file or DEFAULT_SECRETS
    ssid, password = _read_secrets(path)
    runner = run or _run
    use_nm = _network_manager_active(runner) if network_manager is None else network_manager
    net_root = root / "sys/class/net"
    if not ssid:
        _clear(root, use_nm, runner)
        return "cleared"
    if use_nm:
        _write_nm(root, ssid, password)
        runner(["nmcli", "connection", "reload"])
    else:
        interfaces = wifi_interfaces(net_root)
        if not interfaces:
            return "no-wifi"
        _write_netplan(root, interfaces, ssid, password)
    if wired_up(net_root):
        return "wired"
    if wifi_connected(net_root):
        return "wifi"
    if use_nm:
        runner(["nmcli", "connection", "up", CONNECTION])
    else:
        if not (root / "usr/sbin/wpa_supplicant").exists() and not _which("wpa_supplicant"):
            runner(["apt-get", "install", "-y", "wpasupplicant"])
        runner(["netplan", "apply"])
    return "joining"


def push_from_config(settings, payload: object, *, runner=None) -> None:
    """Save Wi-Fi from a permission document and ask the helper to apply it."""
    if not isinstance(payload, dict) or payload.get("machine_id") != settings.machine_id:
        return
    config = payload.get("config")
    if not isinstance(config, dict) or "wifi" not in config:
        return
    wifi = config.get("wifi")
    if wifi is None:
        ssid, password = "", ""
    elif isinstance(wifi, dict):
        parsed = usable_wifi(wifi.get("ssid"), wifi.get("password") or "")
        if parsed is None:
            ssid, password = "", ""
        else:
            ssid, password = parsed
    else:
        return
    changed = (getattr(settings, "wifi_ssid", "") or "") != ssid or (
        getattr(settings, "wifi_password", "") or ""
    ) != password
    settings.wifi_ssid = ssid
    settings.wifi_password = password
    _persist_client(settings)
    if changed or not wired_up():
        _call_helper(settings, runner)


def ensure_client_wifi(settings, *, runner=None) -> None:
    """Keep Wi-Fi ready after a reboot, and join it if the cable is out."""
    if getattr(settings, "simulate", False) or getattr(settings, "fixture", None):
        return
    if not getattr(settings, "wifi_ssid", ""):
        return
    if wired_up() and getattr(settings, "_wifi_written", False):
        return
    _call_helper(settings, runner)
    settings._wifi_written = True


def _call_helper(settings, runner) -> None:
    if getattr(settings, "simulate", False) or getattr(settings, "fixture", None):
        return
    command = ["sudo", "-n", "/usr/local/sbin/solfleet-wifi"]
    try:
        if runner is None:
            subprocess.run(command, check=False, timeout=90)
        else:
            runner(command)
    except (OSError, subprocess.TimeoutExpired):
        return


def _persist_client(settings) -> None:
    secrets_file = getattr(settings, "secrets_file", None)
    if not secrets_file:
        return
    path = Path(secrets_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict = {}
    if path.exists():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            existing = loaded
    if settings.wifi_ssid:
        existing["wifi_ssid"] = settings.wifi_ssid
        existing["wifi_password"] = settings.wifi_password
    else:
        existing.pop("wifi_ssid", None)
        existing.pop("wifi_password", None)
    path.write_text(yaml.safe_dump(existing, sort_keys=False), encoding="utf-8")
    path.chmod(0o600)


def _read_secrets(path: Path) -> tuple[str, str]:
    if not path.is_file():
        return "", ""
    loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(loaded, dict):
        return "", ""
    try:
        parsed = usable_wifi(loaded.get("wifi_ssid"), loaded.get("wifi_password") or "")
    except ValueError:
        return "", ""
    if parsed is None:
        return "", ""
    return parsed


def _write_netplan(root: Path, interfaces: list[str], ssid: str, password: str) -> None:
    access: dict = {}
    if password:
        access["password"] = password
    document = {
        "network": {
            "version": 2,
            "wifis": {
                name: {
                    "dhcp4": True,
                    "optional": True,
                    "access-points": {ssid: access},
                }
                for name in interfaces
            },
        }
    }
    path = root / "etc/netplan" / NETPLAN_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(document, sort_keys=False)
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def _write_nm(root: Path, ssid: str, password: str) -> None:
    lines = [
        "[connection]",
        f"id={CONNECTION}",
        "type=wifi",
        "autoconnect=true",
        "",
        "[wifi]",
        "mode=infrastructure",
        f"ssid={ssid}",
        "",
    ]
    if password:
        lines.extend(["[wifi-security]", "key-mgmt=wpa-psk", f"psk={password}", ""])
    lines.extend(["[ipv4]", "method=auto", "", "[ipv6]", "method=auto", ""])
    path = root / "etc/NetworkManager/system-connections" / NM_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(lines)
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        path.chmod(0o600)
        return
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def _clear(root: Path, use_nm: bool, runner) -> None:
    netplan = root / "etc/netplan" / NETPLAN_NAME
    keyfile = root / "etc/NetworkManager/system-connections" / NM_NAME
    removed = False
    if netplan.is_file():
        netplan.unlink()
        removed = True
    if keyfile.is_file():
        keyfile.unlink()
        removed = True
    if not removed:
        return
    if use_nm:
        runner(["nmcli", "connection", "reload"])
    elif netplan.parent.exists():
        runner(["netplan", "apply"])


def _network_manager_active(runner) -> bool:
    try:
        completed = runner(["systemctl", "is-active", "NetworkManager"])
    except OSError:
        return False
    if completed is None:
        return False
    output = getattr(completed, "stdout", "") or ""
    return str(output).strip() == "active"


def _wireless(iface: Path) -> bool:
    return (iface / "wireless").exists() or (iface / "phy80211").exists()


def _which(name: str) -> bool:
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if folder and (Path(folder) / name).is_file():
            return True
    return Path("/usr/sbin", name).is_file() or Path("/sbin", name).is_file()


def _run(argv: list[str]):
    return subprocess.run(argv, capture_output=True, text=True, timeout=90, check=False)


def main() -> int:
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        print("Apply Wi-Fi as root.")
        return 1
    apply_saved()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
