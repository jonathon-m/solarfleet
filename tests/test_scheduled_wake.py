import os
import stat
import subprocess
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "src/solfleet/templates/solfleet-shutdown"


def _fake(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def test_shutdown_sets_the_rtc_alarm_for_the_next_start(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    _fake(
        bindir / "rtcwake",
        "#!/bin/sh\nprintf 'rtcwake %s\\n' \"$*\" >> \"$SOLFLEET_CALL_LOG\"\n",
    )
    shutdown = tmp_path / "shutdown"
    _fake(
        shutdown,
        "#!/bin/sh\nprintf 'shutdown %s\\n' \"$*\" >> \"$SOLFLEET_CALL_LOG\"\n",
    )
    wake_at = str(int(time.time()) + 3600)
    env = os.environ.copy()
    env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
    env["SOLFLEET_CALL_LOG"] = str(log)
    env["SOLFLEET_SHUTDOWN_BIN"] = str(shutdown)
    completed = subprocess.run(
        ["bash", str(SCRIPT), wake_at],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        f"rtcwake -m no -t {wake_at}",
        "shutdown -h now Solfleet mining permission withdrawn",
    ]


def test_shutdown_rejects_a_wake_time_in_the_past():
    completed = subprocess.run(
        ["bash", str(SCRIPT), "1"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 2
    assert "Unix timestamp" in completed.stderr
