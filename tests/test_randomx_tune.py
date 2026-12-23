from solfleet.randomx_tune import tune


def test_tune_reserves_pages_and_opens_msr_on_a_fake_root(tmp_path):
    root = tmp_path / "root"
    (root / "sys/devices/system/node/node0").mkdir(parents=True)
    (root / "proc/sys/vm").mkdir(parents=True)
    (root / "proc/sys/vm/nr_hugepages").write_text("0\n", encoding="utf-8")
    grub = root / "etc/default/grub"
    grub.parent.mkdir(parents=True)
    grub.write_text('GRUB_CMDLINE_LINUX_DEFAULT="quiet splash"\n', encoding="utf-8")
    msr = root / "dev/cpu/0/msr"
    msr.parent.mkdir(parents=True)
    msr.write_text("", encoding="utf-8")
    msr.chmod(0o600)

    notes = tune(root, run=lambda _command: None)

    assert (root / "proc/sys/vm/nr_hugepages").read_text(encoding="utf-8") == "1280"
    assert "vm.nr_hugepages=1280" in (root / "etc/sysctl.d/90-solfleet-hugepages.conf").read_text(encoding="utf-8")
    assert (root / "etc/modules-load.d/solfleet-msr.conf").read_text(encoding="utf-8") == "msr\n"
    assert 'GROUP="ssmf"' in (root / "etc/udev/rules.d/20-solfleet-msr.rules").read_text(encoding="utf-8")
    assert msr.stat().st_mode & 0o777 == 0o660
    text = grub.read_text(encoding="utf-8")
    assert "hugepagesz=1G" in text
    assert "hugepages=3" in text
    assert "quiet splash" in text
    assert any("1280" in note for note in notes)
    assert any("next boot" in note for note in notes)

    again = tune(root, run=lambda _command: None)
    assert grub.read_text(encoding="utf-8").count("hugepagesz=1G") == 1
    assert not any("next boot" in note for note in again)


def test_tune_counts_each_numa_node(tmp_path):
    root = tmp_path / "root"
    (root / "sys/devices/system/node/node0").mkdir(parents=True)
    (root / "sys/devices/system/node/node1").mkdir(parents=True)
    (root / "proc/sys/vm").mkdir(parents=True)
    (root / "proc/sys/vm/nr_hugepages").write_text("0\n", encoding="utf-8")
    tune(root, run=lambda _command: None)
    assert (root / "proc/sys/vm/nr_hugepages").read_text(encoding="utf-8") == "2560"
