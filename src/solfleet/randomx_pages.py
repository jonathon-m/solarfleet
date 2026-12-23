"""Recover from a failed RandomX 1 GB page allocation with one reboot.

The stamp is written before the reboot. A later failure on the next boot
does not reboot again, so a machine that still cannot allocate the pages
keeps mining with the 2 MB pages it already has.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from solfleet.randomx_tune import tune

FAILURE = "failed to allocate RandomX dataset using 1GB pages"
STAMP = Path("/var/lib/solfleet/randomx-1gb.json")


def pages_failed(lines: list[str]) -> bool:
    return any(FAILURE in line for line in lines)


def recover(
    root: Path = Path("/"),
    *,
    stamp: Path | None = None,
    run=None,
    reboot: bool = True,
) -> str:
    """Try once to make 1 GB pages available. Returns a short result word."""
    if run is None:
        run = _run
    stamp_path = stamp or (root / "var/lib/solfleet/randomx-1gb.json" if root != Path("/") else STAMP)
    if _reboots(stamp_path) >= 1:
        return "already-tried"
    if not _supports_1gb(root):
        _write_stamp(stamp_path, "unsupported")
        return "unsupported"
    tune(root, run=run)
    cmdline = _read(root / "proc/cmdline")
    grub = _read(root / "etc/default/grub")
    if "hugepagesz=1G" not in cmdline and "hugepagesz=1G" not in grub:
        _write_stamp(stamp_path, "could-not-enable")
        return "could-not-enable"
    _write_stamp(stamp_path, "rebooted")
    if reboot and root == Path("/"):
        run(["systemctl", "reboot"])
    return "rebooting"


def _supports_1gb(root: Path) -> bool:
    text = _read(root / "proc/cpuinfo").lower()
    return "pdpe1gb" in text


def _reboots(stamp: Path) -> int:
    if not stamp.is_file():
        return 0
    try:
        raw = json.loads(stamp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(raw, dict):
        return 0
    try:
        return int(raw.get("reboots") or 0)
    except (TypeError, ValueError):
        return 0


def _write_stamp(stamp: Path, result: str) -> None:
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(json.dumps({"reboots": 1, "result": result}) + "\n", encoding="utf-8")


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _run(command: list[str]) -> None:
    subprocess.run(command, check=False)


def main() -> int:
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        print("Recover RandomX pages as root.")
        return 1
    print(recover())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
