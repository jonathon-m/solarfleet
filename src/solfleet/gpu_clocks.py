"""Hold an AMD GPU at its highest stock clocks while it mines.

An R9 380 that stays at the idle memory clock of 150 MHz cannot finish
ProgPoWZ work, so the pool never sees a share. The highest level in
pp_dpm_mclk and pp_dpm_sclk is the card's own rated clock, not an overclock.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

DRM = Path("/sys/class/drm")
LEVEL = re.compile(r"^(\d+):\s*([0-9]+)\s*Mhz\b", re.IGNORECASE | re.MULTILINE)
CARD = re.compile(r"^card[0-9]+$")


def highest_level(table: str) -> int | None:
    best: tuple[int, int] | None = None
    for match in LEVEL.finditer(table):
        level = int(match.group(1))
        mhz = int(match.group(2))
        if best is None or mhz > best[1]:
            best = (level, mhz)
    return None if best is None else best[0]


def amd_cards(drm: Path = DRM) -> list[Path]:
    if not drm.is_dir():
        return []
    found = []
    for card in sorted(drm.iterdir()):
        device = card / "device"
        if not CARD.fullmatch(card.name) or not device.is_dir():
            continue
        vendor = _read(device / "vendor").lower()
        if vendor == "0x1002" and (device / "pp_dpm_mclk").is_file():
            found.append(device)
    return found


def raise_clocks(drm: Path = DRM) -> list[str]:
    notes = []
    for device in amd_cards(drm):
        note = _raise_one(device)
        if note:
            notes.append(note)
    return notes


def restore_clocks(drm: Path = DRM) -> list[str]:
    notes = []
    for device in amd_cards(drm):
        path = device / "power_dpm_force_performance_level"
        if not path.is_file():
            continue
        try:
            path.write_text("auto\n", encoding="utf-8")
        except OSError as exc:
            notes.append(f"Could not return {device} to automatic clocks: {exc}")
    return notes


def _raise_one(device: Path) -> str | None:
    mclk = highest_level(_read(device / "pp_dpm_mclk"))
    sclk = highest_level(_read(device / "pp_dpm_sclk"))
    if mclk is None:
        return f"{device} has no memory clock levels."
    try:
        (device / "power_dpm_force_performance_level").write_text("manual\n", encoding="utf-8")
        if sclk is not None and (device / "pp_dpm_sclk").is_file():
            (device / "pp_dpm_sclk").write_text(f"{sclk}\n", encoding="utf-8")
        (device / "pp_dpm_mclk").write_text(f"{mclk}\n", encoding="utf-8")
    except OSError as exc:
        return f"Could not raise the clocks on {device}: {exc}"
    return None


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    action = args[0] if args else ""
    if action == "raise":
        notes = raise_clocks()
    elif action == "restore":
        notes = restore_clocks()
    else:
        print("Use raise or restore.", file=sys.stderr)
        return 2
    for note in notes:
        print(note, file=sys.stderr)
    return 1 if notes else 0


if __name__ == "__main__":
    raise SystemExit(main())
