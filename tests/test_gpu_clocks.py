from pathlib import Path

from solfleet.gpu_clocks import highest_level, raise_clocks, restore_clocks


def _card(root: Path, *, vendor: str = "0x1002") -> Path:
    device = root / "card0" / "device"
    device.mkdir(parents=True)
    (device / "vendor").write_text(vendor + "\n", encoding="utf-8")
    (device / "power_dpm_force_performance_level").write_text("auto\n", encoding="utf-8")
    (device / "pp_dpm_sclk").write_text("0: 300Mhz *\n1: 970Mhz\n", encoding="utf-8")
    (device / "pp_dpm_mclk").write_text("0: 150Mhz *\n1: 1425Mhz\n", encoding="utf-8")
    (root / "card0-DP-1").mkdir()
    return device


def test_highest_level_picks_the_fastest_clock():
    assert highest_level("0: 150Mhz *\n1: 1425Mhz\n") == 1
    assert highest_level("") is None


def test_raise_clocks_leaves_idle_memory_and_restore_returns_auto(tmp_path):
    device = _card(tmp_path)
    assert raise_clocks(tmp_path) == []
    assert (device / "power_dpm_force_performance_level").read_text(encoding="utf-8") == "manual\n"
    assert (device / "pp_dpm_sclk").read_text(encoding="utf-8") == "1\n"
    assert (device / "pp_dpm_mclk").read_text(encoding="utf-8") == "1\n"
    assert restore_clocks(tmp_path) == []
    assert (device / "power_dpm_force_performance_level").read_text(encoding="utf-8") == "auto\n"


def test_raise_clocks_ignores_a_card_that_is_not_amd(tmp_path):
    device = _card(tmp_path, vendor="0x10de")
    assert raise_clocks(tmp_path) == []
    assert (device / "power_dpm_force_performance_level").read_text(encoding="utf-8") == "auto\n"
