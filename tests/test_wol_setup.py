import os
import stat
import subprocess
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "src" / "solfleet" / "templates" / "solfleet-wol"


def _stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def test_wol_setup_asks_network_manager_for_magic_packets(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "nmcli.log"
    _stub(
        bin_dir,
        "nmcli",
        f"""
echo "$@" >> "{log}"
if [[ "$*" == *"connection show"* ]]; then
  printf '%s\\n' '11111111-1111-1111-1111-111111111111:802-3-ethernet'
  printf '%s\\n' '22222222-2222-2222-2222-222222222222:802-11-wireless'
  exit 0
fi
if [[ "$*" == *"device status"* ]]; then
  printf '%s\\n' 'enp3s0:ethernet'
  printf '%s\\n' 'wlp2s0:wifi'
  exit 0
fi
exit 0
""",
    )
    _stub(bin_dir, "ethtool", "exit 0\n")
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:/usr/bin:/bin"
    completed = subprocess.run(["bash", str(SCRIPT)], check=False, capture_output=True, text=True, env=env)
    assert completed.returncode == 0, completed.stderr
    recorded = log.read_text(encoding="utf-8")
    assert "connection modify uuid 11111111-1111-1111-1111-111111111111 802-3-ethernet.wake-on-lan magic" in recorded
    assert "22222222-2222-2222-2222-222222222222" not in recorded
    assert "device reapply enp3s0" in recorded
    assert "wlp2s0" not in recorded
