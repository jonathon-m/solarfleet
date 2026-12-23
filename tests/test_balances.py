from types import SimpleNamespace

from solfleet.balances import BalanceCache, collect_balances, publish_home_assistant
from solfleet.service import FleetService
from solfleet.config import OrchestratorSettings


XMR = "4" + "A" * 94
RVN = "R" + "A" * 33
ZANO = "Zx" + "A" * 95


def _settings(**overrides):
    values = dict(
        wallets={"XMR": XMR, "RVN": RVN},
        pools={
            "XMR": "mine.c3pool.com:13333",
            "RVN": "rvn.2miners.com:6060",
        },
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _fetch(routes):
    calls = []

    def fetch(url):
        calls.append(url)
        for needle, result in routes.items():
            if needle in url:
                if isinstance(result, Exception):
                    raise result
                return result
        raise AssertionError(url)

    fetch.calls = calls
    return fetch


def test_chain_and_pool_balances_omit_the_address():
    fetch = _fetch({
        "ravencoinexplorer.com": (200, {"data": {"balance_rvn": "12.50000000"}}),
        "c3pool.com": (200, {"amtDue": 5_000_000_000_000}),
        "rvn.2miners.com": (200, {"stats": {"balance": 80_000_000}}),
    })
    rows = {row["coin"]: row for row in collect_balances(_settings(), fetch)}
    assert set(rows) == {"XMR", "RVN", "ZANO"}
    assert rows["ZANO"]["wallet_status"] == "unset"
    assert rows["RVN"]["wallet_amount"] == 12.5
    assert rows["RVN"]["wallet_detail"] == "On the Ravencoin chain."
    assert rows["RVN"]["pool_amount"] == 0.8
    assert rows["RVN"]["payout_at"] == 10
    assert rows["XMR"]["payout_at"] == 0.005
    assert rows["XMR"]["wallet_status"] == "private"
    assert rows["XMR"]["wallet_amount"] is None
    assert rows["XMR"]["pool_amount"] == 5.0
    assert rows["XMR"]["pool_detail"] == "Unpaid at mine.c3pool.com."
    assert rows["RVN"]["pool_page"] == "https://rvn.2miners.com/account/" + RVN
    hidden = [{key: value for key, value in row.items() if key != "pool_page"} for row in rows.values()]
    blob = str(hidden)
    assert XMR not in blob
    assert RVN not in blob
    assert any(XMR in url and "api.c3pool.com" in url for url in fetch.calls)


def test_a_placeholder_address_is_not_looked_up():
    fetch = _fetch({})
    rows = collect_balances(_settings(wallets={"XMR": "DevSolfleetXMRWallet0001", "RVN": ""}), fetch)
    by_coin = {row["coin"]: row for row in rows}
    assert by_coin["XMR"]["wallet_status"] == "invalid"
    assert by_coin["RVN"]["wallet_status"] == "unset"
    assert by_coin["RVN"]["pool_detail"] == "No wallet saved in the app."
    assert fetch.calls == []


def test_an_explorer_outage_is_unavailable():
    fetch = _fetch({"ravencoinexplorer.com": TimeoutError("slow")})
    rows = collect_balances(
        _settings(wallets={"RVN": RVN}, pools={"RVN": "pool.example.com:3333"}),
        fetch,
    )
    rvn = next(row for row in rows if row["coin"] == "RVN")
    assert rvn["wallet_status"] == "unavailable"
    assert rvn["pool_status"] == "unsupported"


def test_home_assistant_states_do_not_carry_the_address():
    rows = collect_balances(
        _settings(),
        _fetch({
            "ravencoinexplorer.com": (200, {"data": {"balance_rvn": "2"}}),
            "c3pool.com": (200, {"amtDue": 1_000_000_000_000}),
            "rvn.2miners.com": (200, {"stats": {"balance": 0}}),
        }),
    )
    posted = []

    def post(url, token, body):
        posted.append((url, token, body))

    settings = _settings(ha_base_url="http://supervisor/core", ha_token="supervisor-token")
    publish_home_assistant(settings, rows, post=post)
    assert len(posted) == 6
    wallet = next(item for item in posted if item[0].endswith("sensor.solfleet_rvn_wallet"))
    unpaid = next(item for item in posted if item[0].endswith("sensor.solfleet_xmr_unpaid"))
    hidden = next(item for item in posted if item[0].endswith("sensor.solfleet_xmr_wallet"))
    assert wallet[2]["state"] == "2"
    assert unpaid[2]["state"] == "1"
    assert hidden[2]["state"] == "unavailable"
    blob = str(posted)
    assert XMR not in blob and RVN not in blob
    assert all(item[1] == "supervisor-token" for item in posted)
    assert "supervisor-token" not in str(wallet[2])
    assert all("ergo" not in item[0] and "alph" not in item[0] for item in posted)


def test_overview_hides_the_address_after_a_refresh(tmp_path):
    settings = OrchestratorSettings(
        token="fleet-token-unique",
        start_loop=False,
        state_file=str(tmp_path / "state.json"),
        wallets={"RVN": RVN},
        pools={"RVN": "rvn.2miners.com:6060"},
    )
    service = FleetService(settings)
    service._balances.fetch = _fetch({
        "ravencoinexplorer.com": (200, {"data": {"balance_rvn": "3.25"}}),
        "2miners.com": (200, {"stats": {"balance": 100_000_000}}),
    })
    service.refresh_balances(force=True)
    overview = service.overview()
    rvn = next(row for row in overview["balances"] if row["coin"] == "RVN")
    assert rvn["wallet_amount"] == 3.25
    assert rvn["pool_amount"] == 1.0
    assert rvn["pool_page"] == "https://rvn.2miners.com/account/" + RVN
    assert {row["coin"] for row in overview["balances"]} == {"XMR", "RVN", "ZANO"}


def test_2miners_404_means_the_pool_has_seen_no_share():
    rows = collect_balances(
        _settings(wallets={"RVN": RVN}, pools={"RVN": "rvn.2miners.com:6060"}),
        _fetch({
            "ravencoinexplorer.com": (404, None),
            "2miners.com": (404, None),
        }),
    )
    rvn = next(row for row in rows if row["coin"] == "RVN")
    assert rvn["pool_status"] == "unseen"
    assert rvn["pool_amount"] is None
    assert rvn["pool_detail"] == "2Miners has not seen a share from this address."
    assert rvn["pool_page"] == "https://rvn.2miners.com/account/" + RVN


def test_the_previous_monero_pool_is_moved_to_c3pool(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(
        '{"client_profile": {"pools": {"XMR": "pool.supportxmr.com:3333", "RVN": "rvn.2miners.com:6060"}}}',
        encoding="utf-8",
    )
    settings = OrchestratorSettings(
        token="fleet-token-unique",
        start_loop=False,
        state_file=str(state),
        pools={"XMR": "mine.c3pool.com:13333", "RVN": "rvn.2miners.com:6060"},
    )
    service = FleetService(settings)
    assert service.settings.pools["XMR"] == "mine.c3pool.com:13333"
    assert service.settings.pools["RVN"] == "rvn.2miners.com:6060"
    assert service.settings.pools["ZANO"] == "au.lproute.com:8866"


def test_zano_pool_balance_is_atomic_units():
    fetch = _fetch({
        "zano.luckypool.io/api/stats_address": (
            200,
            {"stats": {"unlocked": "200000000000", "locked": "50000000000", "reserved": "0"}},
        )
    })
    rows = collect_balances(
        _settings(wallets={"ZANO": ZANO}, pools={"ZANO": "au.lproute.com:8866"}),
        fetch,
    )
    zano = next(row for row in rows if row["coin"] == "ZANO")
    assert zano["wallet_status"] == "private"
    assert zano["wallet_detail"] == "Zano does not publish a balance for an address."
    assert zano["pool_amount"] == 0.25
    assert zano["payout_at"] == 1.0
    assert zano["pool_page"] == "https://zano.luckypool.io/miner-stats"
    assert ZANO not in str({key: value for key, value in zano.items() if key != "pool_page"})
    assert any(ZANO in url for url in fetch.calls)


def test_luckypool_404_means_the_pool_has_seen_no_share():
    rows = collect_balances(
        _settings(wallets={"ZANO": ZANO}, pools={"ZANO": "au.lproute.com:8866"}),
        _fetch({"zano.luckypool.io/api/stats_address": (404, {"error": "Address not found"})}),
    )
    zano = next(row for row in rows if row["coin"] == "ZANO")
    assert zano["pool_status"] == "unseen"
    assert zano["pool_detail"] == "LuckyPool has not seen a share from this address."


def test_saved_ergo_and_alephium_wallets_are_dropped(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(
        '{"client_profile": {"wallets": {"XMR": "DevSolfleetXMRWallet0001", "ERG": "DevSolfleetERGWallet0001", "ALPH": "DevSolfleetALPHWallet001"}, "pools": {"XMR": "mine.c3pool.com:13333", "ERG": "erg.2miners.com:8888"}}}',
        encoding="utf-8",
    )
    settings = OrchestratorSettings(
        token="fleet-token-unique",
        start_loop=False,
        state_file=str(state),
    )
    service = FleetService(settings)
    assert service.settings.wallets == {"XMR": "DevSolfleetXMRWallet0001"}
    assert "ERG" not in service.settings.pools
    assert "ALPH" not in service.settings.pools
