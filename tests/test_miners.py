import time

from solfleet.miners import (
    LOG_HEAD_LINES,
    LOG_TAIL_LINES,
    ManagedMiner,
    MinerSupervisor,
    RecentLog,
    build_simulated,
    build_srbminer,
    build_wildrig,
    build_xmrig,
    parse_hashrate,
    parse_wildrig_accepted,
    waiting_detail,
    wildrig_zano_without_share,
    zano_rate_is_real,
    allocator_abort,
    miner_crash_reason,
)
from solfleet.models import WorkloadChoice


def _choice() -> WorkloadChoice:
    return WorkloadChoice(
        workload_id="monero-randomx",
        coin="XMR",
        coin_name="Monero",
        algorithm="randomx",
        miner="xmrig",
        device_class="cpu",
        hashrate=5100,
        hashrate_unit="H/s",
        score_usd_per_day=0.06,
        estimated_draw_watts=60,
        devices_label="Ryzen",
        using_default_estimate=False,
        reason="test",
        threads=5,
    )


def test_hashrate_line():
    parsed = parse_hashrate("miner speed 10s/60s/15m 5100.00 5100.00 5100.00 H/s")
    assert parsed is not None
    assert parsed[0] == 5100
    assert parsed[1] == "H/s"


def test_srbminer_total_line_is_the_reported_rate():
    parsed = parse_hashrate("[2026-12-22 15:31:02] Total: 11.84 MH/s")
    assert parsed == (11.84, "MH/s")
    assert parse_hashrate("[2026-12-22 15:31:02] GPU0 : [T: 67c RPM: 1362 CC: 1380MHz MC: 2000MHz]") is None


def test_srbminer_399_stats_table_is_the_reported_rate():
    line = "[2026-12-22 06:22:01]     Hashrate                  12.34 MH/s       -       -                                           0     0     0"
    assert parse_hashrate(line) == (12.34, "MH/s")
    assert parse_hashrate("[2026-12-22 06:22:01]     1 min                     12.34 MH/s") is None
    share = "[2026-12-22 06:19:45] ---------------------------------------------------------------------------------- Share stats [0.00% / 0.00%]"
    assert parse_hashrate(share) is None
    assert waiting_detail("", share) == "SRBMiner is running. The share-stats line is not a hashrate."
    footer = "[0 days 00:00:10]----------------------------------------------------------[ver. 0.52.3]"
    assert waiting_detail("", footer) == "Waiting for the miner to report a rate."
    assert waiting_detail("", "[22:45:08] Start mining") == "Waiting for the miner to report a rate."
    assert waiting_detail("", "10s:                            n/a MH/s Power:     54.8W            Accepted:        -") == (
        "Waiting for the miner to report a rate."
    )
    assert waiting_detail("OpenCL device failed.", footer) == "OpenCL device failed."


def test_srbminer_asks_for_a_short_hashrate_report():
    argv = build_srbminer(
        "/usr/local/bin/SRBMiner-MULTI",
        pool="rvn.2miners.com:6060",
        wallet="R" + "A" * 33,
        worker="shed",
        devices=[0],
    )
    assert argv[argv.index("--hashrate-report-interval") + 1] == "10"
    assert argv[argv.index("--algorithm") + 1] == "kawpow"
    zano = build_srbminer(
        "/usr/local/bin/SRBMiner-MULTI",
        pool="au.lproute.com:8866",
        wallet="Zx" + "A" * 95,
        worker="shed",
        devices=[0],
        algorithm="progpow_zano",
    )
    assert zano[zano.index("--algorithm") + 1] == "progpow_zano"
    assert zano[zano.index("--pool") + 1] == "au.lproute.com:8866"
    assert zano[zano.index("--wallet") + 1] == "Zx" + "A" * 95 + ".shed"
    long_name = build_srbminer(
        "/usr/local/bin/SRBMiner-MULTI",
        pool="rvn.2miners.com:6060",
        wallet="R" + "A" * 33,
        worker="a" * 40,
        devices=[0],
    )
    assert long_name[long_name.index("--wallet") + 1].endswith("." + "a" * 32)


def test_srbminer_is_given_a_terminal_so_it_keeps_running(tmp_path):
    script = tmp_path / "fake-srbminer"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys, time\n"
        "if not os.isatty(1):\n"
        "    sys.exit(1)\n"
        "print('[2026-12-22 06:22:01]     Hashrate                  11.84 MH/s       -', flush=True)\n"
        "print('[2026-12-22 06:22:01] ---- Share stats [0.00% / 0.00%]', flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    choice = WorkloadChoice(
        workload_id="ravencoin-kawpow",
        coin="RVN",
        coin_name="Ravencoin",
        algorithm="kawpow",
        miner="srbminer",
        device_class="nvidia",
        hashrate=12,
        hashrate_unit="MH/s",
        score_usd_per_day=0.2,
        estimated_draw_watts=90,
        devices_label="GTX 1060",
        using_default_estimate=False,
        reason="test",
        device_indices=[0],
    )
    miner = ManagedMiner(choice, [str(script)])
    try:
        for _ in range(40):
            if miner.hashrate is not None:
                break
            time.sleep(0.05)
        assert miner.running
        assert miner.hashrate == 11.84
        assert miner.hashrate_source == "miner"
    finally:
        miner.stop()
    assert miner.running is False


def test_allocator_abort_names_the_miner_and_is_not_relaunched(tmp_path):
    script = tmp_path / "abort-wildrig"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "print('free(): invalid size', flush=True)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    choice = WorkloadChoice(
        workload_id="zano-progpow",
        coin="ZANO",
        coin_name="Zano",
        algorithm="progpow_zano",
        miner="wildrig",
        device_class="amd",
        hashrate=5,
        hashrate_unit="MH/s",
        score_usd_per_day=0.1,
        estimated_draw_watts=160,
        devices_label="R9 380",
        using_default_estimate=False,
        reason="test",
        device_indices=[0],
    )
    supervisor = MinerSupervisor()
    supervisor.miners[choice.workload_id] = ManagedMiner(choice, [str(script)])
    for _ in range(40):
        miner = supervisor.miners[choice.workload_id]
        if miner.failure:
            break
        time.sleep(0.05)
    error = supervisor.reconcile([choice], lambda _choice: [str(script)])
    assert error == "The Zano miner stopped. free(): invalid size"
    assert choice.workload_id not in supervisor.miners
    assert allocator_abort("double free or corruption (out)")
    assert miner_crash_reason("Zano", "double free or corruption (out)") == (
        "The Zano miner stopped. double free or corruption (out)"
    )
    supervisor.stop_all()
    assert supervisor.reconcile([choice], lambda _choice: [str(script)]) is None
    supervisor.stop_all()


def test_a_silent_srbminer_exit_is_reported(tmp_path):
    script = tmp_path / "dead-srbminer"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "print('No GPU devices available to mine with', flush=True)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    choice = WorkloadChoice(
        workload_id="ravencoin-kawpow",
        coin="RVN",
        coin_name="Ravencoin",
        algorithm="kawpow",
        miner="srbminer",
        device_class="nvidia",
        hashrate=12,
        hashrate_unit="MH/s",
        score_usd_per_day=0.2,
        estimated_draw_watts=90,
        devices_label="GTX 1060",
        using_default_estimate=False,
        reason="test",
        device_indices=[0],
    )
    supervisor = MinerSupervisor()
    supervisor.miners[choice.workload_id] = ManagedMiner(choice, [str(script)])
    for _ in range(40):
        miner = supervisor.miners[choice.workload_id]
        if miner.failure:
            break
        time.sleep(0.05)
    error = supervisor.reconcile([choice], lambda _choice: [str(script)])
    assert error == "No GPU devices available to mine with"
    supervisor.stop_all()


def test_wildrig_starts_progpowz_on_the_selected_card():
    argv = build_wildrig(
        "/usr/local/bin/wildrig-ng",
        pool="au.lproute.com:8866",
        wallet="Zx" + "A" * 95,
        worker="shed",
        devices=[1],
        algorithm="progpow_zano",
    )
    assert argv[argv.index("--algo") + 1] == "progpowz"
    assert argv[argv.index("--url") + 1] == "stratum+tcp://au.lproute.com:8866"
    assert argv[argv.index("--user") + 1] == "Zx" + "A" * 95
    assert argv[argv.index("--pass") + 1] == "shed"
    assert "--worker" not in argv
    assert argv[argv.index("--gpu-list") + 1] == "1"
    assert "--progpow-kernel" not in argv
    assert "--no-dag-split" not in argv
    assert argv[argv.index("--gpu-intensity") + 1] == "20"
    assert "--ui-plain" in argv
    assert argv[argv.index("--ui-print-time") + 1] == "10"
    assert "--no-watchdog" in argv
    kawpow = build_wildrig(
        "/usr/local/bin/wildrig-ng",
        pool="rvn.2miners.com:6060",
        wallet="R" + "A" * 33,
        worker="shed",
        devices=[0],
        algorithm="kawpow",
    )
    assert kawpow[kawpow.index("--worker") + 1] == "shed"
    assert "--gpu-intensity" not in kawpow
    assert "--ui-plain" in kawpow
    assert parse_hashrate("10s:                  8.12 Mh/s              120 W      Accepted: 3 [100.00%]") == (
        8.12,
        "MH/s",
    )
    assert parse_hashrate("10s:                  n/a              -      Accepted: - [0.00%]") is None
    assert parse_hashrate("10s:                             15.10 Th/s          16.8W 901.5   Accepted: - [0.00%]") == (
        15.10,
        "TH/s",
    )
    assert parse_wildrig_accepted(
        "10s:                             15.10 Th/s          16.8W 901.5   Accepted: - [0.00%]"
    ) == 0
    assert parse_wildrig_accepted(
        "10s:                  8.12 Mh/s              120 W      Accepted: 3 [100.00%]"
    ) == 3
    assert parse_wildrig_accepted("[19:20:19] accepted (4/0) diff 500.0M") == 4
    assert parse_hashrate("[19:20:12] speed 10s/60s/15m 5.50 5.40 5.30 MH/s") == (5.50, "MH/s")
    assert zano_rate_is_real(15.10, "TH/s") is False
    assert zano_rate_is_real(8.12, "MH/s") is True
    assert parse_hashrate(
        "10s:                       59616.71 MH/s Power:     54.8W            Accepted:        -"
    ) == (59616.71, "MH/s")
    assert zano_rate_is_real(59616.71, "MH/s") is False
    assert parse_wildrig_accepted(
        "10s:                       59616.71 MH/s Power:     54.8W            Accepted:        -"
    ) == 0
    assert wildrig_zano_without_share([{
        "coin": "ZANO",
        "lines": [
            "WildRig 1.0.16 (linux/x86_64)",
            "10s:                             15.10 Th/s          16.8W 901.5   Accepted: - [0.00%]",
        ],
    }]) is True


def test_xmrig_asks_for_randomx_tuning():
    argv = build_xmrig(
        "/usr/local/bin/xmrig",
        pool="mine.c3pool.com:13333",
        wallet="4" + "A" * 94,
        threads=3,
        worker="ben-rig",
    )
    assert "--cpu-no-yield" in argv
    assert "--randomx-1gb-pages" in argv
    assert "--threads" in argv
    assert argv[argv.index("--threads") + 1] == "3"
    assert "--no-huge-pages" not in argv


def test_xmrig_argv_rejects_shell_metacharacters():
    try:
        build_xmrig("/usr/bin/xmrig", pool="pool.example:3333", wallet="wallet;rm", threads=2, worker="rig-a")
    except ValueError as exc:
        assert "Wallet" in str(exc)
    else:
        raise AssertionError("unsafe wallet was accepted")


def test_simulated_miner_starts_and_stops():
    choice = _choice()
    miner = ManagedMiner(choice, build_simulated(choice))
    try:
        for _ in range(40):
            if miner.hashrate is not None:
                break
            time.sleep(0.05)
        assert miner.running
        assert miner.hashrate == 5100
        snap = MinerSupervisor()
        snap.miners["monero-randomx"] = miner
        row = snap.snapshots()[0]
        assert row["source"] == "miner"
        assert row["hashrate"] == 5100
    finally:
        miner.stop()
    assert miner.running is False


def test_wildrig_zano_is_not_mining_until_a_share_is_accepted(tmp_path):
    script = tmp_path / "wildrig-ng"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import time\n"
        "print('WildRig 1.0.16 (linux/x86_64)', flush=True)\n"
        "print('10s:                             15.10 Th/s          16.8W 901.5   Accepted: - [0.00%]', flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    choice = WorkloadChoice(
        workload_id="zano-progpowz",
        coin="ZANO",
        coin_name="Zano",
        algorithm="progpow_zano",
        miner="wildrig",
        device_class="amd",
        hashrate=5.5,
        hashrate_unit="MH/s",
        score_usd_per_day=0.09,
        estimated_draw_watts=160,
        devices_label="R9 380",
        using_default_estimate=False,
        reason="test",
        device_indices=[0],
    )
    miner = ManagedMiner(choice, [str(script)])
    supervisor = MinerSupervisor()
    supervisor.miners[choice.workload_id] = miner
    try:
        for _ in range(40):
            if miner.saw_rate_line:
                break
            time.sleep(0.05)
        row = supervisor.snapshots()[0]
        assert miner.running
        assert row["hashrate"] is None
        assert row["source"] == "unreported"
        assert row["detail"] == "The GPU is not mining Zano. The pool has accepted no shares."
    finally:
        miner.stop()


def test_recent_log_keeps_the_start_and_the_latest_lines():
    log = RecentLog()
    total = LOG_HEAD_LINES + LOG_TAIL_LINES + 15
    for index in range(total):
        log.add(f"line {index}")
    lines = log.lines()
    assert lines[0] == "line 0"
    assert lines[LOG_HEAD_LINES - 1] == f"line {LOG_HEAD_LINES - 1}"
    assert lines[LOG_HEAD_LINES] == "…"
    assert lines[-1] == f"line {total - 1}"
    assert "line 50" not in lines
    assert len(lines) == LOG_HEAD_LINES + LOG_TAIL_LINES + 1


def test_miner_log_is_kept_after_the_miner_stops():
    choice = _choice()
    miner = ManagedMiner(choice, build_simulated(choice))
    supervisor = MinerSupervisor()
    supervisor.miners[choice.workload_id] = miner
    for _ in range(40):
        if miner.log.lines():
            break
        time.sleep(0.05)
    assert miner.log.lines()
    supervisor.stop_all()
    kept = supervisor.logs()
    assert kept[0]["coin"] == "XMR"
    assert kept[0]["lines"]


def test_an_unreported_miner_does_not_publish_the_estimate():
    choice = _choice()
    miner = ManagedMiner(choice, ["sleep", "30"])
    try:
        supervisor = MinerSupervisor()
        supervisor.miners[choice.workload_id] = miner
        row = supervisor.snapshots()[0]
        assert row["hashrate"] is None
        assert row["source"] == "unreported"
        assert row["hashrate"] != choice.hashrate
    finally:
        miner.stop()
