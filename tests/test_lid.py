from pathlib import Path

from solfleet.lid import CONFIG, ignore_lid, is_laptop


def _chassis(root: Path, value: str) -> None:
    path = root / "sys/class/dmi/id/chassis_type"
    path.parent.mkdir(parents=True)
    path.write_text(value + "\n", encoding="utf-8")


def test_laptop_chassis_ignores_the_lid(tmp_path):
    _chassis(tmp_path, "10")
    assert is_laptop(tmp_path)
    assert ignore_lid(tmp_path) == "Laptop lid switch is ignored."
    written = (tmp_path / "etc/systemd/logind.conf.d/10-solfleet-lid.conf").read_text(encoding="utf-8")
    assert written == CONFIG
    assert "HandleLidSwitch=ignore" in written
    gnome = (tmp_path / "etc/dconf/db/local.d/00-solfleet-lid").read_text(encoding="utf-8")
    assert "lid-close-ac-action='nothing'" in gnome
    assert "lid-close-battery-action='nothing'" in gnome


def test_desktop_chassis_leaves_the_lid_alone(tmp_path):
    _chassis(tmp_path, "3")
    assert not is_laptop(tmp_path)
    assert ignore_lid(tmp_path) is None
    assert not (tmp_path / "etc/systemd/logind.conf.d/10-solfleet-lid.conf").exists()
    assert not (tmp_path / "etc/dconf/db/local.d/00-solfleet-lid").exists()


def test_lid_device_counts_as_a_laptop(tmp_path):
    lid = tmp_path / "proc/acpi/button/lid"
    lid.mkdir(parents=True)
    assert is_laptop(tmp_path)
