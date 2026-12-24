"""Keep a laptop awake when its lid is closed."""

from __future__ import annotations

import subprocess
from pathlib import Path

# SMBIOS chassis types for portable machines.
LAPTOP_CHASSIS = {"8", "9", "10", "11", "14", "30", "31", "32"}
DROP_IN = Path("etc/systemd/logind.conf.d/10-solfleet-lid.conf")
CONFIG = """[Login]
HandleLidSwitch=ignore
HandleLidSwitchExternalPower=ignore
HandleLidSwitchDocked=ignore
"""
DCONF_PROFILE = Path("etc/dconf/profile/user")
DCONF_DB = Path("etc/dconf/db/local.d/00-solfleet-lid")
DCONF = """[org/gnome/settings-daemon/plugins/power]
lid-close-ac-action='nothing'
lid-close-battery-action='nothing'
lid-close-suspend-with-external-monitor=false
"""
PROFILE = """user-db:user
system-db:local
"""


def is_laptop(root: Path = Path("/")) -> bool:
    chassis = root / "sys/class/dmi/id/chassis_type"
    try:
        if chassis.read_text(encoding="utf-8").strip() in LAPTOP_CHASSIS:
            return True
    except OSError:
        pass
    lid = root / "proc/acpi/button/lid"
    return lid.exists()


def ignore_lid(root: Path = Path("/"), *, run=None) -> str | None:
    """On a laptop, ignore the lid switch. Desktops are left alone."""
    if not is_laptop(root):
        return None
    changed = _write_if_changed(root / DROP_IN, CONFIG)
    changed = _write_gnome(root) or changed
    if root == Path("/") and changed:
        if run is None:
            run = _run
        run(["systemctl", "restart", "systemd-logind"])
        run(["dconf", "update"])
    return "Laptop lid switch is ignored."


def _write_gnome(root: Path) -> bool:
    profile = root / DCONF_PROFILE
    profile.parent.mkdir(parents=True, exist_ok=True)
    changed = False
    if not profile.is_file():
        profile.write_text(PROFILE, encoding="utf-8")
        profile.chmod(0o644)
        changed = True
    else:
        text = profile.read_text(encoding="utf-8")
        if "system-db:local" not in text:
            profile.write_text(text.rstrip() + "\nsystem-db:local\n", encoding="utf-8")
            changed = True
    return _write_if_changed(root / DCONF_DB, DCONF) or changed


def _write_if_changed(path: Path, text: str) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = path.read_text(encoding="utf-8") if path.is_file() else None
    if previous == text:
        return False
    path.write_text(text, encoding="utf-8")
    path.chmod(0o644)
    return True


def _run(argv: list[str]) -> None:
    subprocess.run(argv, check=False, capture_output=True, text=True)


def main(argv: list[str] | None = None) -> int:
    del argv
    note = ignore_lid()
    if note:
        print(note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
