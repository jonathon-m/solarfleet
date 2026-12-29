import hashlib
import io
import os
import stat
import tarfile

import pytest

from solfleet.miner_install import (
    InstallError,
    Release,
    extract_binary,
    install_miners,
    main,
    releases_for,
)


def _archive(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _release(binary: bytes, name: str = "xmrig") -> tuple[Release, bytes]:
    archive = _archive({f"miner/{name}": binary, "miner/readme.txt": b"notes"})
    spec = Release(
        miner="xmrig",
        version="9.9.9",
        url="https://example.test/xmrig.tar.gz",
        sha256=hashlib.sha256(archive).hexdigest(),
        binary_sha256=hashlib.sha256(binary).hexdigest(),
        binary_name=name,
        dest_name=name,
    )
    return spec, archive


def test_x86_64_pins_the_published_archives():
    specs = releases_for("amd64")
    assert [item.dest_name for item in specs] == ["xmrig", "SRBMiner-MULTI", "wildrig-multi"]
    assert specs[0].sha256 == "1357440946eff0ee02042473c2da96b0543f88ba4e45d9abde62ec7eb428ccdb"
    assert specs[1].sha256 == "556c3dda1d901d454683521e2a6e2ae4df4f221bf274b15e7ed5dc402cda1ede"
    assert specs[2].sha256 == "7308c95f7c8c4c0d82aade61bb4ab3366decae2b9d04ac47b8c1dc6d1bdd2c44"
    assert specs[2].binary_sha256 == "002cd29c6b890a4159b5933260e7db57d8808e540804466b3b7b80814083011b"
    assert specs[2].version == "0.52.3"
    assert releases_for("aarch64") == ()


def test_installs_once_and_skips_the_same_binary(tmp_path):
    binary = b"#!/bin/sh\necho xmrig\n"
    spec, archive = _release(binary)
    calls = []

    def download(url: str) -> bytes:
        calls.append(url)
        return archive

    dest = tmp_path / "bin"
    stamp = tmp_path / "stamp.json"
    notes = install_miners(arch="x86_64", dest_dir=dest, download=download, stamp_path=stamp, specs=(spec,))
    assert notes == ["Installed xmrig 9.9.9."]
    installed = dest / "xmrig"
    assert installed.read_bytes() == binary
    assert stat.S_IMODE(installed.stat().st_mode) == 0o755
    assert calls == [spec.url]

    again = install_miners(arch="x86_64", dest_dir=dest, download=download, stamp_path=stamp, specs=(spec,))
    assert again == ["xmrig 9.9.9 is already installed."]
    assert calls == [spec.url]


def test_rejects_a_checksum_mismatch_without_writing(tmp_path):
    spec, _archive_bytes = _release(b"real-miner")
    dest = tmp_path / "bin"

    def download(_url: str) -> bytes:
        return b"not-the-archive"

    with pytest.raises(InstallError, match="checksum"):
        install_miners(arch="x86_64", dest_dir=dest, download=download, stamp_path=tmp_path / "stamp.json", specs=(spec,))
    assert not (dest / "xmrig").exists()


def test_rejects_a_binary_that_does_not_match_the_pin(tmp_path):
    binary = b"real-miner"
    spec, archive = _release(binary)
    spec = Release(
        miner=spec.miner,
        version=spec.version,
        url=spec.url,
        sha256=spec.sha256,
        binary_sha256="0" * 64,
        binary_name=spec.binary_name,
        dest_name=spec.dest_name,
    )
    with pytest.raises(InstallError, match="binary"):
        install_miners(
            arch="x86_64",
            dest_dir=tmp_path / "bin",
            download=lambda _url: archive,
            stamp_path=tmp_path / "stamp.json",
            specs=(spec,),
        )
    assert not (tmp_path / "bin" / "xmrig").exists()


def test_extract_ignores_a_path_outside_the_archive():
    archive = _archive({"../xmrig": b"escape", "miner/xmrig": b"kept"})
    assert extract_binary(archive, "xmrig") == b"kept"


def test_unknown_architecture_does_not_download(tmp_path):
    def download(_url: str) -> bytes:
        raise AssertionError("download")

    notes = install_miners(
        arch="aarch64",
        dest_dir=tmp_path / "bin",
        download=download,
        stamp_path=tmp_path / "stamp.json",
    )
    assert "aarch64" in notes[0]


def test_cli_reports_an_architecture_without_a_build(tmp_path, capsys):
    code = main(["--dest", str(tmp_path / "bin"), "--stamp", str(tmp_path / "stamp.json"), "--arch", "aarch64"])
    assert code == 0
    assert "aarch64" in capsys.readouterr().out


def test_cli_refuses_a_directory_it_cannot_write(tmp_path, capsys):
    if os.geteuid() == 0:
        pytest.skip("root can write a mode 0555 directory")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o555)
    code = main(["--dest", str(locked), "--stamp", str(tmp_path / "stamp.json"), "--arch", "aarch64"])
    assert code == 1
    assert "root" in capsys.readouterr().err
