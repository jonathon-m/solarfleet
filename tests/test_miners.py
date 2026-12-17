import time

from solfleet.miners import ManagedMiner, build_simulated, build_xmrig, parse_hashrate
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
    finally:
        miner.stop()
    assert miner.running is False
