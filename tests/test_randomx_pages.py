from solfleet.randomx_pages import pages_failed, recover


def _root(tmp_path, *, pdpe1gb: bool = True, cmdline: str = "quiet"):
    root = tmp_path / "root"
    (root / "proc").mkdir(parents=True)
    flags = "flags : fpu pdpe1gb" if pdpe1gb else "flags : fpu"
    (root / "proc/cpuinfo").write_text(flags + "\n", encoding="utf-8")
    (root / "proc/cmdline").write_text(cmdline + "\n", encoding="utf-8")
    (root / "sys/devices/system/node/node0").mkdir(parents=True)
    (root / "proc/sys/vm").mkdir(parents=True)
    (root / "proc/sys/vm/nr_hugepages").write_text("0\n", encoding="utf-8")
    grub = root / "etc/default/grub"
    grub.parent.mkdir(parents=True)
    grub.write_text('GRUB_CMDLINE_LINUX_DEFAULT="quiet"\n', encoding="utf-8")
    return root


def test_failed_1gb_pages_are_recognised():
    assert pages_failed(["randomx  failed to allocate RandomX dataset using 1GB pages"])
    assert not pages_failed(["randomx  allocated 2336 MB huge pages 100%"])


def test_first_1gb_failure_prepares_pages_and_records_one_reboot(tmp_path):
    root = _root(tmp_path)
    stamp = root / "var/lib/solfleet/randomx-1gb.json"
    result = recover(root, stamp=stamp, run=lambda _command: None, reboot=False)
    assert result == "rebooting"
    assert "hugepagesz=1G" in (root / "etc/default/grub").read_text(encoding="utf-8")
    assert '"reboots": 1' in stamp.read_text(encoding="utf-8")


def test_a_second_1gb_failure_does_not_reboot_again(tmp_path):
    root = _root(tmp_path, cmdline="quiet hugepagesz=1G hugepages=3")
    stamp = root / "var/lib/solfleet/randomx-1gb.json"
    stamp.parent.mkdir(parents=True)
    stamp.write_text('{"reboots": 1, "result": "rebooted"}\n', encoding="utf-8")
    calls = []
    result = recover(root, stamp=stamp, run=lambda command: calls.append(command), reboot=True)
    assert result == "already-tried"
    assert calls == []


def test_a_cpu_without_1gb_pages_does_not_reboot(tmp_path):
    root = _root(tmp_path, pdpe1gb=False)
    stamp = root / "var/lib/solfleet/randomx-1gb.json"
    calls = []
    result = recover(root, stamp=stamp, run=lambda command: calls.append(command), reboot=True)
    assert result == "unsupported"
    assert calls == []
    assert recover(root, stamp=stamp, run=lambda command: calls.append(command), reboot=True) == "already-tried"
