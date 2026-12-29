"""Build and apply the controller update a mining PC pulls from the orchestrator."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import tarfile
import tempfile
from importlib.resources import files
from pathlib import Path

from solfleet import __version__
from solfleet.client import MINER_BINARIES

SCRIPTS = {
    "solfleet-install-miners": 0o755,
    "solfleet-install-runtime": 0o755,
    "solfleet-client-update": 0o755,
    "solfleet-wol": 0o755,
    "solfleet-shutdown": 0o755,
    "solfleet-reboot": 0o755,
    "solfleet-tune-randomx": 0o755,
    "solfleet-randomx-recover": 0o755,
    "solfleet-ignore-lid": 0o755,
    "solfleet-wifi": 0o755,
    "solfleet-gpu-clocks": 0o755,
}
UNITS = (
    "solfleet-miner.service",
    "solfleet-miners.service",
    "solfleet-runtime.service",
    "solfleet-update.service",
    "solfleet-wol.service",
)


def build_update_bundle() -> bytes:
    buffer = io.BytesIO()
    package = Path(str(files("solfleet")))
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        version = tarfile.TarInfo("VERSION")
        payload = (__version__ + "\n").encode()
        version.size = len(payload)
        tar.addfile(version, io.BytesIO(payload))
        project = (
            "[project]\n"
            'name = "solfleet"\n'
            f'version = "{__version__}"\n'
            'requires-python = ">=3.11"\n'
            "dependencies = [\n"
            '  "fastapi>=0.115",\n'
            '  "uvicorn>=0.32",\n'
            '  "httpx>=0.27",\n'
            '  "pyyaml>=6",\n'
            "]\n"
            "[project.scripts]\n"
            'solfleet = "solfleet.cli:main"\n'
            "[build-system]\n"
            'requires = ["setuptools>=68"]\n'
            'build-backend = "setuptools.build_meta"\n'
            "[tool.setuptools.packages.find]\n"
            'where = ["src"]\n'
            "[tool.setuptools.package-data]\n"
            'solfleet = ["web/*", "data/*", "templates/*"]\n'
        ).encode()
        project_info = tarfile.TarInfo("pyproject.toml")
        project_info.size = len(project)
        tar.addfile(project_info, io.BytesIO(project))
        for path in sorted(package.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            tar.add(path, arcname="solfleet/" + path.relative_to(package).as_posix())
    return buffer.getvalue()


def _bundle_version(blob: bytes) -> str:
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        extracted = tar.extractfile("VERSION")
        if extracted is None:
            raise RuntimeError("The controller update did not contain a version.")
        return extracted.read().decode("utf-8").strip()


def apply_update_bundle(blob: bytes, *, root: Path = Path("/")) -> str:
    with tempfile.TemporaryDirectory(prefix="solfleet-update-") as tmp:
        extracted = Path(tmp)
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            tar.extractall(extracted, filter="data")
        version = (extracted / "VERSION").read_text(encoding="utf-8").strip()
        source = extracted / "solfleet"
        if not (source / "runtime_install.py").is_file():
            raise RuntimeError("The controller update did not contain the GPU runtime installer.")
        target = root / "opt/solfleet-src/src/solfleet"
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, target)
        project = extracted / "pyproject.toml"
        if project.is_file():
            shutil.copy2(project, root / "opt/solfleet-src/pyproject.toml")
        templates = source / "templates"
        _install_scripts(templates, root)
        for name in UNITS:
            _install(templates / name, root / "etc/systemd/system" / name, 0o644)
        _install(templates / "provision.sh", root / "root/solfleet-seed/provision.sh", 0o755)
        _install(
            templates / "solfleet-wol-shutdown",
            root / "usr/lib/systemd/system-shutdown/solfleet-wol",
            0o755,
        )
        _install(templates / "sudoers", root / "etc/sudoers.d/solfleet", 0o440)
        _install(templates / "20-solfleet-msr.rules", root / "etc/udev/rules.d/20-solfleet-msr.rules", 0o644)
        _install(templates / "70-wol.rules", root / "etc/udev/rules.d/70-solfleet-wol.rules", 0o644)
    return version


def _install_scripts(templates: Path, root: Path) -> None:
    """Install every helper in the update, including one this updater did not know yet."""
    names = set(SCRIPTS)
    if templates.is_dir():
        for path in templates.iterdir():
            if path.is_file() and path.name.startswith("solfleet-") and path.suffix == "":
                names.add(path.name)
    for name in sorted(names):
        source = templates / name
        if source.is_file():
            _install(source, root / "usr/local/sbin" / name, SCRIPTS.get(name, 0o755))


def ensure_update_scripts(blob: bytes, *, root: Path = Path("/")) -> None:
    """Put helper scripts from the current update onto a PC that already has this version."""
    with tempfile.TemporaryDirectory(prefix="solfleet-scripts-") as tmp:
        extracted = Path(tmp)
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            tar.extractall(extracted, filter="data")
        templates = extracted / "solfleet" / "templates"
        _install_scripts(templates, root)
        sudoers = templates / "sudoers"
        if sudoers.is_file():
            _install(sudoers, root / "etc/sudoers.d/solfleet", 0o440)


def _install(source: Path, dest: Path, mode: int) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.chmod(0o644)
        dest.unlink()
    shutil.copy2(source, dest)
    dest.chmod(mode)


LOGIN_USER = "solfleet"
LOGIN_STAMP = Path("/var/lib/solfleet/login-password")


def ensure_login_password(
    *,
    user: str = LOGIN_USER,
    stamp: Path = LOGIN_STAMP,
    user_exists=None,
    run=None,
) -> None:
    """Set the console password to the login name, once, when that user exists."""
    if stamp.exists():
        return
    if user_exists is None:
        import pwd

        def user_exists(name: str) -> bool:
            try:
                pwd.getpwnam(name)
            except KeyError:
                return False
            return True

    if not user_exists(user):
        return
    if run is None:
        def run(password_line: str) -> None:
            subprocess.run(
                ["chpasswd"],
                input=password_line,
                text=True,
                capture_output=True,
                check=True,
            )

    run(f"{user}:{user}\n")
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(user + "\n", encoding="utf-8")
    stamp.chmod(0o600)


def ensure_miner_paths(path: Path) -> bool:
    """Record miner paths that an older machine.yaml does not list yet."""
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return False
    miners = data.get("miners")
    if not isinstance(miners, dict):
        miners = {}
    changed = False
    for name, binary in MINER_BINARIES.items():
        current = miners.get(name)
        if not current or (name == "wildrig" and current == "/usr/local/bin/wildrig-multi"):
            miners[name] = binary
            changed = True
    if not changed:
        return False
    data["miners"] = miners
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    del argv
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        print("Update the controller as root.")
        return 1
    import yaml

    machine = yaml.safe_load(Path("/etc/solfleet/machine.yaml").read_text(encoding="utf-8"))
    secrets = yaml.safe_load(Path("/etc/solfleet/secrets/client.yaml").read_text(encoding="utf-8"))
    url = str(machine["orchestrator_url"]).rstrip("/") + "/api/v1/client-update"
    token = str(secrets["token"])
    import urllib.request

    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": "solfleet"})
    with urllib.request.urlopen(request, timeout=60) as response:
        blob = response.read(40_000_000)
    version = _bundle_version(blob)
    if version == __version__:
        ensure_update_scripts(blob)
        print(f"Controller is already {version}.")
        return 0
    version = apply_update_bundle(blob)
    subprocess.run(["/opt/solfleet/venv/bin/pip", "install", "--upgrade", "/opt/solfleet-src"], check=True)
    if not Path("/opt/solfleet/venv/bin/solfleet").is_file():
        raise RuntimeError("The controller update did not install /opt/solfleet/venv/bin/solfleet.")
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    subprocess.run(
        ["systemctl", "enable", "solfleet-runtime.service", "solfleet-update.service", "solfleet-wol.service"],
        check=False,
    )
    subprocess.run(["systemctl", "restart", "solfleet-wol.service"], check=False)
    subprocess.run(["systemctl", "restart", "solfleet-runtime.service"], check=False)
    try:
        ensure_miner_paths(Path("/etc/solfleet/machine.yaml"))
    except (OSError, ValueError):
        pass
    subprocess.run(["/usr/local/sbin/solfleet-install-miners"], check=False)
    subprocess.run(["/usr/local/sbin/solfleet-tune-randomx"], check=False)
    subprocess.run(["/usr/local/sbin/solfleet-ignore-lid"], check=False)
    subprocess.run(["systemctl", "restart", "solfleet-miner.service"], check=False)
    try:
        ensure_login_password()
    except (OSError, subprocess.CalledProcessError):
        pass
    print(f"Controller updated to {version}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
