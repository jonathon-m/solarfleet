from __future__ import annotations

import argparse
import io
import re
import shutil
import socket
import stat
import subprocess
import tarfile
import zipfile
from importlib.resources import files
from pathlib import Path

import yaml

MACHINE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
ADMIN_USER = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
DEFAULT_ADMIN_USER = "solfleet"
# Ubuntu's installer refuses these names. "admin" is reserved because Ubuntu
# historically used an admin group for the first sudo user.
RESERVED_USERS = frozenset(
    {
        "root",
        "daemon",
        "bin",
        "sys",
        "sync",
        "games",
        "man",
        "lp",
        "mail",
        "news",
        "uucp",
        "proxy",
        "www-data",
        "backup",
        "list",
        "irc",
        "gnats",
        "nobody",
        "adm",
        "tty",
        "disk",
        "kmem",
        "dialout",
        "fax",
        "voice",
        "cdrom",
        "floppy",
        "tape",
        "sudo",
        "audio",
        "dip",
        "operator",
        "src",
        "shadow",
        "utmp",
        "video",
        "sasl",
        "plugdev",
        "staff",
        "users",
        "nogroup",
        "netplan",
        "ftn",
        "mysql",
        "tac-plus",
        "alias",
        "qmail",
        "qmaild",
        "qmails",
        "qmailr",
        "qmailq",
        "qmaill",
        "qmailp",
        "asterisk",
        "vpopmail",
        "vchkpw",
        "slurm",
        "hacluster",
        "haclient",
        "grsec-tpe",
        "grsec-sock-all",
        "grsec-sock-clt",
        "grsec-sock-srv",
        "grsec-proc",
        "ceph",
        "opensrf",
        "libvirt-qemu",
        "admin",
        "debian-exim",
        "bind",
        "crontab",
        "cupsys",
        "dcc",
        "dhcp",
        "dictd",
        "dnsmasq",
        "dovecot",
        "fetchmail",
        "firebird",
        "ftp",
        "fuse",
        "gdm",
        "haldaemon",
        "hplilp",
        "identd",
        "input",
        "jwhois",
        "klog",
        "kvm",
        "lpadmin",
        "maas",
        "messagebus",
        "mythtv",
        "netdev",
        "powerdev",
        "radvd",
        "render",
        "saned",
        "sbuild",
        "scanner",
        "sgx",
        "slocate",
        "ssh",
        "sshd",
        "ssl-cert",
        "sslwrap",
        "statd",
        "syslog",
        "telnetd",
        "tftpd",
        "ssmf",
    }
)
URL_RE = re.compile(r"^https?://\S+$")
SSH_PUBLIC_KEY = re.compile(
    r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp256|ecdsa-sha2-nistp384|ecdsa-sha2-nistp521|"
    r"sk-ssh-ed25519@openssh.com|sk-ecdsa-sha2-nistp256@openssh.com) "
    r"[A-Za-z0-9+/]+=*(?: .*)?$"
)


def _template(name: str) -> str:
    return files("solfleet").joinpath("templates", name).read_text(encoding="utf-8")


def _password_hash(password: str) -> str:
    try:
        import crypt

        return crypt.crypt(password, crypt.mksalt(crypt.METHOD_SHA512))
    except Exception:
        completed = subprocess.run(
            ["openssl", "passwd", "-6", "-stdin"],
            input=password.encode(),
            capture_output=True,
            check=True,
        )
        return completed.stdout.decode().strip()


def _snapshot_package(dest: Path) -> None:
    package = Path(str(files("solfleet")))
    target = dest / "src" / "solfleet"
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(package, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (dest / "pyproject.toml").write_text(
        "\n".join(
            [
                "[project]",
                'name = "solfleet"',
                'version = "0.2.79"',
                'description = "Solar-surplus mining fleet controller"',
                'requires-python = ">=3.11"',
                "dependencies = [",
                '  "fastapi>=0.115",',
                '  "uvicorn>=0.32",',
                '  "httpx>=0.27",',
                '  "pyyaml>=6",',
                "]",
                "[project.scripts]",
                'solfleet = "solfleet.cli:main"',
                "[build-system]",
                'requires = ["setuptools>=68"]',
                'build-backend = "setuptools.build_meta"',
                "[tool.setuptools.packages.find]",
                'where = ["src"]',
                "[tool.setuptools.package-data]",
                'solfleet = ["web/*", "data/*", "templates/*"]',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (dest / "README.md").write_text(
        "Solfleet controller payload. Install it with the neighbouring provision.sh.\n",
        encoding="utf-8",
    )


def _write(path: Path, text: str, mode: int) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


def advertise_url(port: int) -> str:
    """Address a mining PC on the LAN can use to reach this orchestrator."""
    ip = _default_ipv4()
    if ip is None:
        raise ValueError("This machine has no network address a mining PC can reach.")
    return f"http://{ip}:{port}"


def _default_ipv4() -> str | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 9))
        ip = sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()
    if not ip or ip.startswith("127."):
        return None
    return ip


def generate_ed25519_keypair(directory: Path, comment: str) -> str:
    """Write id_ed25519 and return the public key line."""
    private = directory / "id_ed25519"
    try:
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-q", "-N", "", "-C", comment, "-f", str(private)],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError("Could not create an SSH key on this machine.") from exc
    private.chmod(0o600)
    public = private.with_name("id_ed25519.pub").read_text(encoding="utf-8").strip()
    if SSH_PUBLIC_KEY.fullmatch(public) is None:
        raise ValueError("The generated SSH key was not usable.")
    return public


def parse_authorized_keys(text: str) -> list[str]:
    """Return SSH public keys, one per non-comment line."""
    keys: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if len(stripped) > 2000 or SSH_PUBLIC_KEY.fullmatch(stripped) is None:
            raise ValueError("SSH public key must be one ssh-ed25519, ssh-rsa, or ecdsa line.")
        keys.append(stripped)
    if len(keys) > 8:
        raise ValueError("Provide at most 8 SSH public keys.")
    return keys


def _wifi_network(ssid: str, password: str) -> dict | None:
    from solfleet.wifi import usable_wifi

    try:
        parsed = usable_wifi(ssid, password)
    except ValueError:
        return None
    if parsed is None:
        return None
    name, secret = parsed
    access: dict = {}
    if secret:
        access["password"] = secret
    return {
        "version": 2,
        "renderer": "NetworkManager",
        "ethernets": {
            "all-ethernet": {"match": {"name": "e*"}, "dhcp4": True},
        },
        "wifis": {
            "all-wifi": {
                "match": {"name": "wl*"},
                "dhcp4": True,
                "access-points": {name: access},
            }
        },
    }


def _late_commands(install_url: str | None) -> list[str]:
    if not install_url:
        return ["bash -c 'mkdir -p /target/root && echo provision-from-payload > /target/root/SOLFLEET_NEXT.txt'"]
    url = install_url if install_url.endswith("/") else install_url + "/"
    payload = url + "payload.tar.gz"
    return [
        "bash -c '"
        f"if command -v curl >/dev/null; then curl -fsSL {payload} -o /target/root/solfleet-seed.tar.gz; "
        f"else wget -O /target/root/solfleet-seed.tar.gz {payload}; fi && "
        "mkdir -p /target/root/solfleet-seed && "
        "tar -xzf /target/root/solfleet-seed.tar.gz -C /target/root/solfleet-seed && "
        "cp /target/root/solfleet-seed/solfleet-firstboot.service /target/etc/systemd/system/solfleet-firstboot.service && "
        "mkdir -p /target/etc/systemd/system/multi-user.target.wants && "
        "ln -sf /etc/systemd/system/solfleet-firstboot.service "
        "/target/etc/systemd/system/multi-user.target.wants/solfleet-firstboot.service'"
    ]


def installs_dir(state_file: str) -> Path:
    return Path(state_file).expanduser().resolve().parent / "installs"


def kernel_command(install_url: str) -> str:
    url = install_url if install_url.endswith("/") else install_url + "/"
    return f"autoinstall ds=nocloud-net\\;s={url}"


def desktop_install_url(install_url: str) -> str:
    """URL the Ubuntu Desktop installer can fetch. It expects the YAML file itself."""
    url = install_url if install_url.endswith("/") else install_url + "/"
    return url + "autoinstall.yaml"


def publish_install(plan: Path, dest: Path) -> None:
    """Store the files the Ubuntu installer fetches. The SSH private key is not included."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, mode=0o700)
    for name in ("user-data", "meta-data"):
        target = dest / name
        shutil.copy2(plan / name, target)
        target.chmod(0o600)
    archive = dest / "payload.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        payload = plan / "payload"
        for path in sorted(payload.rglob("*")):
            if not path.is_file():
                continue
            arcname = path.relative_to(payload).as_posix()
            if not arcname or ".." in arcname.split("/"):
                continue
            tar.add(path, arcname=arcname)
    archive.chmod(0o600)
    from solfleet import __version__

    version = dest / "payload-version"
    version.write_text(__version__ + "\n", encoding="utf-8")
    version.chmod(0o600)
    dest.chmod(0o700)


def stored_plan_zip(state_file: str, install_id: str) -> Path | None:
    if MACHINE_ID.fullmatch(install_id) is None:
        return None
    directory = (installs_dir(state_file) / install_id).resolve()
    path = (directory / "plan.zip").resolve()
    if path.parent != directory or not path.is_file():
        return None
    return path


def store_plan_zip(dest: Path, blob: bytes) -> None:
    path = dest / "plan.zip"
    path.write_bytes(blob)
    path.chmod(0o600)


def stored_wifi_fingerprint(state_file: str, install_id: str) -> str | None:
    if MACHINE_ID.fullmatch(install_id) is None:
        return None
    directory = (installs_dir(state_file) / install_id).resolve()
    path = (directory / "wifi.sha256").resolve()
    if path.parent != directory or not path.is_file():
        return None
    return path.read_text(encoding="utf-8").strip() or None


def store_wifi_fingerprint(dest: Path, ssid: str, password: str) -> None:
    from solfleet.wifi import usable_wifi, wifi_fingerprint

    try:
        parsed = usable_wifi(ssid, password)
    except ValueError:
        parsed = None
    name, secret = parsed if parsed else ("", "")
    path = dest / "wifi.sha256"
    path.write_text(wifi_fingerprint(name, secret) + "\n", encoding="utf-8")
    path.chmod(0o600)


def stored_payload_version(state_file: str, install_id: str) -> str | None:
    if MACHINE_ID.fullmatch(install_id) is None:
        return None
    directory = (installs_dir(state_file) / install_id).resolve()
    path = (directory / "payload-version").resolve()
    if path.parent != directory or not path.is_file():
        return None
    return path.read_text(encoding="utf-8").strip() or None


def stored_admin_user(state_file: str, install_id: str) -> str | None:
    path = install_file(state_file, install_id, "user-data")
    if path is None:
        return None
    text = path.read_text(encoding="utf-8")
    if text.startswith("#cloud-config"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
    try:
        document = yaml.safe_load(text)
        username = document["autoinstall"]["identity"]["username"]
    except (yaml.YAMLError, TypeError, KeyError):
        return None
    return username if isinstance(username, str) else None


def install_file(state_file: str, install_id: str, name: str) -> Path | None:
    if MACHINE_ID.fullmatch(install_id) is None or name not in {
        "user-data",
        "meta-data",
        "payload.tar.gz",
        "autoinstall.yaml",
    }:
        return None
    # Desktop autoinstall downloads one YAML file. It is the same cloud-config as user-data.
    stored = "user-data" if name == "autoinstall.yaml" else name
    directory = (installs_dir(state_file) / install_id).resolve()
    path = (directory / stored).resolve()
    if path.parent != directory or not path.is_file():
        return None
    return path


def build_plan(
    *,
    machine_id: str,
    hostname: str,
    orchestrator_url: str,
    out: Path,
    ssh_key: Path | None,
    admin_user: str,
    token: str | None,
    nominal_watts: float,
    ssh_public_key: str | None = None,
    install_url: str | None = None,
    wifi_ssid: str = "",
    wifi_password: str = "",
) -> Path:
    if MACHINE_ID.fullmatch(machine_id) is None:
        raise ValueError("Machine id must be a short lowercase name.")
    if MACHINE_ID.fullmatch(hostname) is None:
        raise ValueError("Hostname must be a short lowercase name.")
    if URL_RE.fullmatch(orchestrator_url) is None:
        raise ValueError("Orchestrator URL must be an http or https URL without spaces.")
    if ADMIN_USER.fullmatch(admin_user) is None:
        raise ValueError("Admin user must be a short lowercase name.")
    if admin_user in RESERVED_USERS:
        raise ValueError(f"Ubuntu reserves the username {admin_user}. Use another name.")
    if nominal_watts < 0 or nominal_watts > 20000:
        raise ValueError("Nominal watts must be between 0 and 20000.")
    out.mkdir(parents=True, exist_ok=True)
    payload = out / "payload"
    payload.mkdir(exist_ok=True)
    _snapshot_package(payload / "app")

    key_text = ""
    if ssh_key is not None:
        key_text += ssh_key.read_text(encoding="utf-8") + "\n"
    if ssh_public_key:
        key_text += ssh_public_key
    generated_key = False
    if key_text.strip():
        keys = parse_authorized_keys(key_text)
    else:
        keys = [generate_ed25519_keypair(out, f"solfleet-{machine_id}")]
        generated_key = True

    password = admin_user
    password_path = out / "initial-admin-password.txt"
    _write(
        password_path,
        "Console login for the Ubuntu user on this machine.\n"
        "The password is the same as the username. SSH password login is disabled.\n"
        f"username: {admin_user}\n"
        f"password: {password}\n",
        0o600,
    )
    user_data = {
        "autoinstall": {
            "version": 1,
            "locale": "en_US.UTF-8",
            "keyboard": {"layout": "us"},
            "identity": {
                "hostname": hostname,
                "username": admin_user,
                "password": _password_hash(password),
            },
            "ssh": {
                "install-server": True,
                "allow-pw": False,
                "authorized-keys": keys,
            },
            "storage": {"layout": {"name": "direct"}},
            "packages": [
                "openssh-server",
                "python3",
                "python3-venv",
                "python3-pip",
                "ethtool",
                "pciutils",
                "curl",
                "ca-certificates",
                "wpasupplicant",
            ],
            "late-commands": _late_commands(install_url),
            "shutdown": "reboot",
        }
    }
    wifi = _wifi_network(wifi_ssid, wifi_password)
    if wifi is not None:
        user_data["autoinstall"]["network"] = wifi
        user_data["autoinstall"]["packages"].append("network-manager")
    _write(
        out / "user-data",
        "#cloud-config\n" + yaml.safe_dump(user_data, sort_keys=False),
        0o644,
    )
    _write(
        out / "meta-data",
        f"instance-id: {hostname}\nlocal-hostname: {hostname}\n",
        0o644,
    )

    machine = {
        "machine_id": machine_id,
        "name": hostname,
        "orchestrator_url": orchestrator_url,
        "secrets_file": "/etc/solfleet/secrets/client.yaml",
        "simulate": False,
        "poll_interval_seconds": 15,
        "allow_remote_shutdown": True,
        "shutdown_command": ["sudo", "-n", "/usr/local/sbin/solfleet-shutdown"],
        "allow_concurrent_cpu_gpu": True,
        "reserve_cores": 1,
        "cpu_enabled": True,
        "gpu_enabled": True,
        "nominal_watts": nominal_watts,
        "miners": {
            "xmrig": "/usr/local/bin/xmrig",
            "srbminer": "/usr/local/bin/SRBMiner-MULTI",
            "wildrig": "/usr/local/bin/wildrig-multi",
        },
    }
    secrets_doc = {
        "token": token or "REPLACE_WITH_FLEET_TOKEN",
    }
    _write(payload / "machine.yaml", yaml.safe_dump(machine, sort_keys=False), 0o640)
    _write(payload / "secrets.yaml", yaml.safe_dump(secrets_doc, sort_keys=False), 0o600)
    for name, mode in (
        ("provision.sh", 0o755),
        ("solfleet-wol", 0o755),
        ("solfleet-wol-shutdown", 0o755),
        ("solfleet-shutdown", 0o755),
        ("solfleet-reboot", 0o755),
        ("solfleet-randomx-recover", 0o755),
        ("sudoers", 0o440),
        ("solfleet-miner.service", 0o644),
        ("solfleet-miners.service", 0o644),
        ("solfleet-install-miners", 0o755),
        ("solfleet-install-runtime", 0o755),
        ("solfleet-client-update", 0o755),
        ("solfleet-tune-randomx", 0o755),
        ("solfleet-ignore-lid", 0o755),
        ("solfleet-wifi", 0o755),
        ("solfleet-gpu-clocks", 0o755),
        ("solfleet-runtime.service", 0o644),
        ("solfleet-update.service", 0o644),
        ("solfleet-wol.service", 0o644),
        ("solfleet-firstboot.service", 0o644),
        ("70-wol.rules", 0o644),
        ("20-solfleet-msr.rules", 0o644),
    ):
        _write(payload / name, _template(name), mode)

    if generated_key:
        key_note = (
            "An SSH key for this PC is `id_ed25519` in this folder. "
            "The matching public key is installed for the login user. Password login over SSH is off."
        )
    elif keys:
        key_note = "An SSH public key is in user-data. Password login over SSH is off."
    else:
        key_note = (
            "No SSH public key was supplied. SSH password login is off, so the first login is on the console "
            "with the password file. Add a key before you rely on remote access."
        )
    if install_url:
        command = kernel_command(install_url)
        desktop_url = desktop_install_url(install_url)
        install_steps = f"""### A. Boot the Ubuntu ISO and let it fetch this plan

Ubuntu Desktop and Ubuntu Server fetch the plan in different ways. Both erase the target disk.

#### Ubuntu Desktop

1. Download the Ubuntu Desktop 24.04 LTS ISO from ubuntu.com and check its published checksum.
2. Boot that ISO and start the installer.
3. On the installation type screen, choose Automated installation.
4. Enter this address and import it:

    {desktop_url}

The desktop installer downloads that YAML file. The address that ends with this PC's name also returns the same file.

#### Ubuntu Server

1. Download the Ubuntu Server 24.04 LTS ISO from ubuntu.com and check its published checksum.
2. Boot that ISO. At the GNU GRUB menu, press `e`.
3. Add this to the end of the `linux` line, before `---`:

    {command}

4. Press Ctrl-x or F10 to boot. The installer downloads `user-data` and `meta-data` from Solfleet.

On the next boot the PC downloads the controller and starts it.

### B. A machine that already has Ubuntu

Copy this directory's `payload/` folder to the machine and run `sudo bash payload/provision.sh`."""
    else:
        install_steps = f"""### A. Install Ubuntu yourself, then provision

1. Install Ubuntu Server 24.04 LTS. Hostname `{hostname}`, login user `{admin_user}`.
2. Copy this directory's `payload/` folder to the machine.
3. Run `sudo bash payload/provision.sh`.

### B. Unattended autoinstall from a local seed

`user-data` and `meta-data` are a NoCloud seed. Attach them with your usual autoinstall method (a cidata volume or the installer's autoinstall kernel argument).

The seed does not embed the controller. After the first boot, copy `payload/` onto the machine and run `sudo bash payload/provision.sh`."""
    plan = f"""# Flash plan: {hostname}

This plan installs Ubuntu Server and the Solfleet controller on one mining PC.
The controller starts on every boot and stays idle until the orchestrator grants a lease.
It does not decide that electricity is available.

## Disk warning

The generated autoinstall uses the whole first disk (`direct` layout). That erases the target disk.
Read this plan before you boot the installer. Prefer the provision path below if the machine already has an operating system you want to keep.

## 1. Firmware

On this PC, in the firmware setup:

- Enable Wake-on-LAN (sometimes called PCIE wake or power-on by LAN) for the Ethernet port.
- Enable RTC alarm wake (sometimes called Resume by Alarm or RTC Alarm Power On), so the PC can start itself on the Solfleet wake schedule.
- Restore power after an AC loss, if you want the PC to come back when the circuit returns.
- Prefer wired Ethernet. Leave the installer on a network that can reach the orchestrator at `{orchestrator_url}`.
- Boot the installer USB first, then the internal disk.

## 2. Network

Keep the mining PCs on the same LAN as Home Assistant so Wake-on-LAN broadcasts arrive.

- Give `{hostname}` a DHCP reservation so the address stays put.
- Use a gigabit Ethernet port where you have one.
- An old router can be reused as a switch. Put it in access-point or bridge mode, or turn its DHCP server and routing off, and connect the upstream network to a LAN port rather than the WAN port.
- Do not create a second subnet unless you mean to. The orchestrator has to reach each PC, and Wake-on-LAN has to be able to broadcast to it.

## 3. Install Ubuntu Server 24.04 LTS

Download the ISO from ubuntu.com and check its published checksum.

{install_steps}

{key_note}
The console password is the login username, `{admin_user}`. It is also written to `initial-admin-password.txt`.

## 4. Secrets

Edit `payload/secrets.yaml` before you provision, or edit `/etc/solfleet/secrets/client.yaml` afterwards.

- `token` must match the orchestrator token.
- Leave wallets out of this file. When the PC checks in, the Home Assistant app sends the wallets and pools that match its CPU and GPUs, plus the shared core and poll settings.
- The file is installed mode 0600 and owned by the `ssmf` service user. Do not commit it.

The controller runs as `ssmf`, not as root. It may run `/usr/local/sbin/solfleet-shutdown`, `/usr/local/sbin/solfleet-reboot`, and `/usr/local/sbin/solfleet-randomx-recover` as root. Shutdown and reboot run only when remote shutdown is enabled in `machine.yaml`.

## 5. Miners

`provision.sh` downloads the pinned miners and checks their checksums before installing them.

- CPU / RandomX: XMRig 6.27.0 at `/usr/local/bin/xmrig`.
- NVIDIA and AMD GPUs: SRBMiner-MULTI 3.9.9 at `/usr/local/bin/SRBMiner-MULTI` for Ravencoin or Zano.
- A Radeon card SRBMiner does not list, such as an R9 285 or R9 380, uses WildRig Multi 0.52.3 at `/usr/local/bin/wildrig-multi`. Zano login is the wallet, and the machine name is the password. Zano starts with --no-dag-split.
- A later boot runs the same installer only when a binary is missing or does not match the pin.
- These builds are for x86_64. Another architecture is reported and left without a miner.
- On first boot the PC installs the GPU runtime itself. NVIDIA gets the Ubuntu compute driver and `nvidia-smi`. A GTX 10-series card gets the proprietary 580 driver. AMD gets the OpenCL runtime. A card older than Polaris gets the OpenCL runtime chosen in the app. The PC reboots if the new driver needs it.
- A GPU that still has no runtime after that attempt is reported and not used.

## 6. Wake-on-LAN persistence

`provision.sh` installs a boot service, a udev rule, and a shutdown script that enable Wake-on-LAN magic packets on physical Ethernet. The service runs `ethtool -s <iface> wol g` and turns on PCI wakeup. When NetworkManager is present, it stores `802-3-ethernet.wake-on-lan magic` on each wired connection. The shutdown script runs again after NetworkManager has stopped, because that is when the card is often put back to sleep. Check after reboot:

```
sudo ethtool <interface> | grep Wake
```

You want `Wake-on: g`.

## 7. First boot checks

```
systemctl status solfleet-miner.service
/opt/solfleet/venv/bin/solfleet doctor --config /etc/solfleet/machine.yaml
```

With the orchestrator withholding permission, the doctor and the journal should show the machine idle. Grant permission from Solfleet and the service should select a workload and start a miner. Revoke it and the miner should exit. If you enabled shutdown-on-revoke, the PC powers off only after mining has stopped.

## 8. The next machine

In the Solfleet panel, open Flash a PC and use a new machine id. The same files can be written with `solfleet flash plan --machine-id`. The controller code is the same. Wallets stay in the Home Assistant app, not on each PC.
"""
    plan_path = out / "FLASH_PLAN.md"
    _write(plan_path, plan, 0o644)
    return plan_path


def archive_directory(root: Path) -> bytes:
    """Zip a plan directory. Entry names stay inside the archive."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            arcname = path.relative_to(root).as_posix()
            if not arcname or arcname.startswith("/") or ".." in arcname.split("/"):
                raise ValueError("Refusing to archive a path outside the plan.")
            info = zipfile.ZipInfo(filename=arcname)
            info.compress_type = zipfile.ZIP_DEFLATED
            mode = stat.S_IMODE(path.stat().st_mode)
            info.external_attr = (stat.S_IFREG | mode) << 16
            archive.writestr(info, path.read_bytes())
    return buffer.getvalue()


def stage_addon(root: Path, out: Path) -> Path:
    if not (root / "config.yaml").is_file() or not (root / "Dockerfile").is_file():
        raise ValueError(f"No Home Assistant add-on at {root}")
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    _snapshot_package(out)
    for name in ("config.yaml", "Dockerfile", "run.sh", "DOCS.md", "README.md", "repository.yaml"):
        source = root / name
        if source.exists():
            shutil.copy2(source, out / name)
    (out / "run.sh").chmod(0o755)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="solfleet flash")
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="Write a per-machine flash plan and provision payload")
    plan.add_argument("--machine-id", required=True)
    plan.add_argument("--hostname")
    plan.add_argument("--orchestrator-url", required=True)
    plan.add_argument("--out", required=True)
    plan.add_argument("--ssh-key")
    plan.add_argument("--admin-user", default=DEFAULT_ADMIN_USER)
    plan.add_argument("--token")
    plan.add_argument("--nominal-watts", type=float, default=200)
    stage = sub.add_parser("stage-addon", help="Write a self-contained Home Assistant add-on directory")
    stage.add_argument("--out", required=True)
    stage.add_argument("--root", default=".")
    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            path = build_plan(
                machine_id=args.machine_id,
                hostname=args.hostname or args.machine_id,
                orchestrator_url=args.orchestrator_url,
                out=Path(args.out),
                ssh_key=Path(args.ssh_key) if args.ssh_key else None,
                admin_user=args.admin_user,
                token=args.token,
                nominal_watts=args.nominal_watts,
            )
            print(f"Wrote {path}")
            print("Autoinstall erases the target disk. Read FLASH_PLAN.md before you boot it.")
        else:
            path = stage_addon(Path(args.root), Path(args.out))
            print(f"Wrote {path}")
    except (ValueError, OSError) as exc:
        print(str(exc))
        return 2
    return 0
