from types import SimpleNamespace

from solfleet.balances import BalanceCache, collect_balances, publish_home_assistant
from solfleet.service import FleetService
from solfleet.config import OrchestratorSettings


XMR = "4" + "A" * 94
RVN = "R" + "A" * 33
ERG = "9" + "A" * 50
ALPH = "1" + "A" * 42


def _settings(**overrides):
    values = dict(
        wallets={"XMR": XMR, "RVN": RVN, "ERG": ERG, "ALPH": ALPH},
        pools={
            "XMR": "mine.c3pool.com:13333",
            "RVN": "rvn.2miners.com:6060",
            "ERG": "erg.2miners.com:8888",
            "ALPH": "au.alephium.herominers.com:1220",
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
        "ergoplatform.com": (200, {"nanoErgs": 1_500_000_000}),
        "c3pool.com": (200, {"amtDue": 5_000_000_000_000}),
        "rvn.2miners.com": (200, {"stats": {"balance": 80_000_000}}),
        "erg.2miners.com": (404, None),
        "alephium.org": (200, {"balance": "1500000000000000000"}),
        "herominers.com": (200, {"stats": {"balance": "500000000000000000"}}),
    })
    rows = {row["coin"]: row for row in collect_balances(_settings(), fetch)}
    assert rows["RVN"]["wallet_amount"] == 12.5
    assert rows["RVN"]["wallet_detail"] == "On the Ravencoin chain."
    assert rows["RVN"]["pool_amount"] == 0.8
    assert rows["ERG"]["wallet_amount"] == 1.5
    assert rows["ERG"]["pool_amount"] == 0.0
    assert rows["ALPH"]["wallet_amount"] == 1.5
    assert rows["ALPH"]["wallet_detail"] == "On the Alephium chain."
    assert rows["ALPH"]["pool_amount"] == 0.5
    assert rows["XMR"]["wallet_status"] == "private"
    assert rows["XMR"]["wallet_amount"] is None
    assert rows["XMR"]["pool_amount"] == 5.0
    assert rows["XMR"]["pool_detail"] == "Unpaid at mine.c3pool.com."
    blob = str(rows)
    assert XMR not in blob
    assert RVN not in blob
    assert ERG not in blob
    assert any(XMR in url and "api.c3pool.com" in url for url in fetch.calls)


def test_a_placeholder_address_is_not_looked_up():
    fetch = _fetch({})
    rows = collect_balances(_settings(wallets={"XMR": "DevSolfleetXMRWallet0001", "RVN": "", "ERG": ""}), fetch)
    by_coin = {row["coin"]: row for row in rows}
    assert by_coin["XMR"]["wallet_status"] == "invalid"
    assert by_coin["RVN"]["wallet_status"] == "unset"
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
            "ergoplatform.com": (200, {"nanoErgs": 0}),
            "c3pool.com": (200, {"amtDue": 1_000_000_000_000}),
            "rvn.2miners.com": (200, {"stats": {"balance": 0}}),
            "erg.2miners.com": (200, {"stats": {"balance": 0}}),
            "alephium.org": (200, {"balance": "0"}),
            "herominers.com": (200, {"stats": {"balance": "0"}}),
        }),
    )
    posted = []

    def post(url, token, body):
        posted.append((url, token, body))

    settings = _settings(ha_base_url="http://supervisor/core", ha_token="supervisor-token")
    publish_home_assistant(settings, rows, post=post)
    assert len(posted) == 8
    wallet = next(item for item in posted if item[0].endswith("sensor.solfleet_rvn_wallet"))
    unpaid = next(item for item in posted if item[0].endswith("sensor.solfleet_xmr_unpaid"))
    hidden = next(item for item in posted if item[0].endswith("sensor.solfleet_xmr_wallet"))
    assert wallet[2]["state"] == "2"
    assert unpaid[2]["state"] == "1"
    assert hidden[2]["state"] == "unavailable"
    blob = str(posted)
    assert XMR not in blob and RVN not in blob and ERG not in blob and ALPH not in blob
    assert all(item[1] == "supervisor-token" for item in posted)
    assert "supervisor-token" not in str(wallet[2])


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
    assert RVN not in str(overview)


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
