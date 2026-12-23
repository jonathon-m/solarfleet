"""Prepare a mining PC for RandomX huge pages and the MSR tweak.

The controller stays unprivileged. The miner service receives the two
capabilities XMRig needs, and this helper reserves the huge pages and
opens the MSR devices to the miner group.
"""

from __future__ import annotations

import grp
import os
import stat
import subprocess
from pathlib import Path

PAGES_PER_NODE = 1280
PAGES_1G_PER_NODE = 3
MINER_GROUP = "ssmf"
UDEV_RULE = 'SUBSYSTEM=="msr", KERNEL=="msr[0-9]*", MODE="0660", GROUP="ssmf"\n'


def numa_nodes(root: Path = Path("/")) -> int:
    node_dir = root / "sys/devices/system/node"
    if not node_dir.is_dir():
        return 1
    found = [path for path in node_dir.iterdir() if path.name.startswith("node") and path.name[4:].isdigit()]
    return max(1, len(found))


def tune(root: Path = Path("/"), *, run=None) -> list[str]:
    """Reserve huge pages, load the MSR driver, and ask for 1 GB pages on the next boot."""
    if run is None:
        run = _run
    notes: list[str] = []
    nodes = numa_nodes(root)
    pages = PAGES_PER_NODE * nodes
    sysctl = root / "etc/sysctl.d/90-solfleet-hugepages.conf"
    sysctl.parent.mkdir(parents=True, exist_ok=True)
    sysctl.write_text(f"vm.nr_hugepages={pages}\n", encoding="utf-8")
    nr_hugepages = root / "proc/sys/vm/nr_hugepages"
    if nr_hugepages.exists() or root == Path("/"):
        try:
            nr_hugepages.write_text(str(pages), encoding="utf-8")
            notes.append(f"Reserved {pages} huge pages.")
        except OSError:
            notes.append("Could not reserve huge pages.")
    modules = root / "etc/modules-load.d/solfleet-msr.conf"
    modules.parent.mkdir(parents=True, exist_ok=True)
    modules.write_text("msr\n", encoding="utf-8")
    rule = root / "etc/udev/rules.d/20-solfleet-msr.rules"
    rule.parent.mkdir(parents=True, exist_ok=True)
    rule.write_text(UDEV_RULE, encoding="utf-8")
    if root == Path("/"):
        run(["modprobe", "msr"])
        run(["udevadm", "control", "--reload-rules"])
        run(["udevadm", "trigger", "--subsystem-match=msr"])
        notes.append("Loaded the MSR driver.")
    opened = _open_msr_devices(root)
    if opened:
        notes.append(f"Opened {opened} MSR devices to {MINER_GROUP}.")
    if _enable_1gb_pages(root, nodes):
        notes.append("1 GB huge pages will be reserved on the next boot.")
        if root == Path("/"):
            run(["update-grub"])
    return notes


def _msr_devices(root: Path) -> list[Path]:
    found: list[Path] = []
    cpu = root / "dev/cpu"
    if cpu.is_dir():
        found.extend(sorted(cpu.glob("*/msr")))
    dev = root / "dev"
    if dev.is_dir():
        found.extend(sorted(path for path in dev.glob("msr[0-9]*") if path.is_char_device() or root != Path("/")))
    return found


def _open_msr_devices(root: Path) -> int:
    gid = None
    if root == Path("/"):
        try:
            gid = grp.getgrnam(MINER_GROUP).gr_gid
        except KeyError:
            return 0
    opened = 0
    for path in _msr_devices(root):
        try:
            if gid is not None:
                os.chown(path, 0, gid)
            path.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IWGRP)
            opened += 1
        except OSError:
            continue
    return opened


def _enable_1gb_pages(root: Path, nodes: int) -> bool:
    grub = root / "etc/default/grub"
    if not grub.is_file():
        return False
    text = grub.read_text(encoding="utf-8")
    flag = f"hugepagesz=1G hugepages={PAGES_1G_PER_NODE * nodes}"
    if "hugepagesz=1G" in text:
        return False
    lines = []
    changed = False
    for line in text.splitlines():
        if line.startswith("GRUB_CMDLINE_LINUX_DEFAULT=") and not changed:
            quote = '"' if '"' in line else "'"
            value = line.split("=", 1)[1].strip().strip("\"'")
            joined = (value + " " + flag).strip()
            lines.append(f"GRUB_CMDLINE_LINUX_DEFAULT={quote}{joined}{quote}")
            changed = True
        else:
            lines.append(line)
    if not changed:
        lines.append(f'GRUB_CMDLINE_LINUX_DEFAULT="{flag}"')
    grub.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def _run(command: list[str]) -> None:
    subprocess.run(command, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> int:
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        print("Tune RandomX as root.")
        return 1
    for note in tune():
        print(note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
