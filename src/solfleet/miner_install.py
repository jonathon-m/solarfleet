"""Download the pinned miner binaries onto a client machine.

XMRig, SRBMiner, and WildRig are installed under /usr/local/bin. The archive
checksum is checked before anything is written. A machine that already has that
exact file is left alone.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import sys
import tarfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

XMRIG_SHA256 = "1357440946eff0ee02042473c2da96b0543f88ba4e45d9abde62ec7eb428ccdb"
XMRIG_BINARY_SHA256 = "d4eeeea12d4c0f2e9e5c1e5421c7993f2627af00521465c9ad942457e519888c"
SRBMINER_SHA256 = "556c3dda1d901d454683521e2a6e2ae4df4f221bf274b15e7ed5dc402cda1ede"
SRBMINER_BINARY_SHA256 = "d0f3b8bf1aa20287db93fb4b34f88df7744ade0d5ec638b73aaa8bfc8806a7ea"
WILDRIG_SHA256 = "7308c95f7c8c4c0d82aade61bb4ab3366decae2b9d04ac47b8c1dc6d1bdd2c44"
WILDRIG_BINARY_SHA256 = "002cd29c6b890a4159b5933260e7db57d8808e540804466b3b7b80814083011b"
MAX_ARCHIVE_BYTES = 40_000_000
MAX_BINARY_BYTES = 80_000_000


class InstallError(RuntimeError):
    pass


@dataclass(frozen=True)
class Release:
    miner: str
    version: str
    url: str
    sha256: str
    binary_sha256: str
    binary_name: str
    dest_name: str


X86_64 = (
    Release(
        miner="xmrig",
        version="6.27.0",
        url="https://github.com/xmrig/xmrig/releases/download/v6.27.0/xmrig-6.27.0-linux-static-x64.tar.gz",
        sha256=XMRIG_SHA256,
        binary_sha256=XMRIG_BINARY_SHA256,
        binary_name="xmrig",
        dest_name="xmrig",
    ),
    Release(
        miner="srbminer",
        version="3.9.9",
        url="https://github.com/doktor83/SRBMiner-Multi/releases/download/3.9.9/SRBMiner-Multi-3-9-9-Linux.tar.gz",
        sha256=SRBMINER_SHA256,
        binary_sha256=SRBMINER_BINARY_SHA256,
        binary_name="SRBMiner-MULTI",
        dest_name="SRBMiner-MULTI",
    ),
    Release(
        miner="wildrig",
        version="0.52.3",
        url="https://github.com/andru-kun/wildrig-multi/releases/download/0.52.3/wildrig-multi-linux-0.52.3.tar.gz",
        sha256=WILDRIG_SHA256,
        binary_sha256=WILDRIG_BINARY_SHA256,
        binary_name="wildrig-multi",
        dest_name="wildrig-multi",
    ),
)


def releases_for(arch: str) -> tuple[Release, ...]:
    normalized = {"amd64": "x86_64", "x86_64": "x86_64"}.get(arch, arch)
    if normalized == "x86_64":
        return X86_64
    return ()


def extract_binary(archive: bytes, binary_name: str) -> bytes:
    """Return the single file named binary_name from a gzipped tar archive."""
    try:
        tar = tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz")
    except tarfile.TarError as exc:
        raise InstallError(f"The {binary_name} download was not a tar archive.") from exc
    chosen: tarfile.TarInfo | None = None
    with tar:
        for member in tar.getmembers():
            if not member.isfile() or member.issym() or member.islnk():
                continue
            parts = PurePosixPath(member.name).parts
            if not parts or ".." in parts or member.name.startswith("/"):
                continue
            if parts[-1] != binary_name:
                continue
            if chosen is not None:
                raise InstallError(f"The archive contains more than one {binary_name}.")
            if member.size > MAX_BINARY_BYTES:
                raise InstallError(f"{binary_name} is unexpectedly large.")
            chosen = member
        if chosen is None:
            raise InstallError(f"The archive does not contain {binary_name}.")
        handle = tar.extractfile(chosen)
        if handle is None:
            raise InstallError(f"Could not read {binary_name} from the archive.")
        data = handle.read()
    if len(data) != chosen.size:
        raise InstallError(f"{binary_name} was truncated in the archive.")
    return data


def install_miners(
    *,
    arch: str,
    dest_dir: Path,
    download,
    stamp_path: Path,
    specs: tuple[Release, ...] | None = None,
) -> list[str]:
    """Install each pinned binary. Returns a short line per miner."""
    chosen = releases_for(arch) if specs is None else specs
    if not chosen:
        return [f"No miner build is published for {arch}. CPU and GPU miners were not installed."]
    stamp = _load_stamp(stamp_path)
    notes: list[str] = []
    for spec in chosen:
        dest = dest_dir / spec.dest_name
        if _already_installed(dest, spec.binary_sha256):
            stamp[spec.miner] = _stamp_entry(spec)
            _save_stamp(stamp_path, stamp)
            notes.append(f"{spec.dest_name} {spec.version} is already installed.")
            continue
        payload = download(spec.url)
        if not isinstance(payload, (bytes, bytearray)):
            raise InstallError(f"The {spec.miner} download was empty.")
        payload = bytes(payload)
        if len(payload) > MAX_ARCHIVE_BYTES:
            raise InstallError(f"The {spec.miner} download is unexpectedly large.")
        digest = hashlib.sha256(payload).hexdigest()
        if digest != spec.sha256:
            raise InstallError(f"The {spec.miner} download did not match its checksum.")
        binary = extract_binary(payload, spec.binary_name)
        if hashlib.sha256(binary).hexdigest() != spec.binary_sha256:
            raise InstallError(f"The {spec.miner} binary did not match its checksum.")
        _write_binary(dest, binary)
        stamp[spec.miner] = _stamp_entry(spec)
        _save_stamp(stamp_path, stamp)
        notes.append(f"Installed {spec.dest_name} {spec.version}.")
    return notes


def download_url(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "solfleet", "Accept": "application/octet-stream"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read(MAX_ARCHIVE_BYTES + 1)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="solfleet.miner_install")
    parser.add_argument("--dest", default="/usr/local/bin")
    parser.add_argument("--stamp", default="/var/lib/solfleet/miner-install.json")
    parser.add_argument("--arch", default=platform.machine())
    args = parser.parse_args(argv)
    dest = Path(args.dest)
    if not os.access(dest if dest.exists() else dest.parent, os.W_OK) and hasattr(os, "geteuid") and os.geteuid() != 0:
        print("Install miners as root.", file=sys.stderr)
        return 1
    try:
        notes = install_miners(
            arch=args.arch,
            dest_dir=dest,
            download=download_url,
            stamp_path=Path(args.stamp),
        )
        if dest.resolve() == Path("/usr/local/bin") and hasattr(os, "geteuid") and os.geteuid() == 0:
            from solfleet.randomx_tune import tune

            tune()
    except (InstallError, OSError, urllib.error.URLError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    for note in notes:
        print(note)
    return 0


def _stamp_entry(spec: Release) -> dict[str, str]:
    return {"version": spec.version, "sha256": spec.sha256, "binary_sha256": spec.binary_sha256}


def _already_installed(dest: Path, binary_sha256: str) -> bool:
    if not dest.is_file() or not os.access(dest, os.X_OK):
        return False
    return hashlib.sha256(dest.read_bytes()).hexdigest() == binary_sha256


def _write_binary(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".partial")
    partial.write_bytes(data)
    partial.chmod(0o755)
    os.replace(partial, dest)


def _load_stamp(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_stamp(path: Path, stamp: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(stamp, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o644)


if __name__ == "__main__":
    raise SystemExit(main())
