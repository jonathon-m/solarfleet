import time

from solfleet.miners import (
    ManagedMiner,
    MinerSupervisor,
    build_simulated,
    build_srbminer,
    build_xmrig,
    parse_hashrate,
    waiting_detail,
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


def test_srbminer_asks_for_a_short_hashrate_report():
    argv = build_srbminer(
        "/usr/local/bin/SRBMiner-MULTI",
        pool="rvn.2miners.com:6060",
        wallet="R" + "A" * 33,
        worker="shed",
        devices=[0],
    )
    assert argv[argv.index("--hashrate-report-interval") + 1] == "10"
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
