import io
import json
import tarfile
import zipfile

import pytest
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from solfleet import __version__
from solfleet.app import create_app
from solfleet.config import OrchestratorSettings, utcnow
from solfleet.flash import advertise_url
from solfleet.ha_options import options_to_mapping, resolve_token
from solfleet.hardware import read_link, read_primary_mac
from solfleet.service import FleetService


def _settings(tmp_path, **overrides):
    values = dict(
        token="fleet-token-unique",
        demo_mode=False,
        allow_manual_readings=True,
        assume_hold_met=False,
        expose_demo_token=False,
        start_loop=False,
        state_file=str(tmp_path / "state.json"),
        wol_dry_run=True,
        shutdown_when_revoked=False,
        idle_before_shutdown_seconds=0,
    )
    values.update(overrides)
    return OrchestratorSettings(**values)


def _app(tmp_path, **overrides):
    settings = _settings(tmp_path, **overrides)
    service = FleetService(settings)
    return create_app(settings, service), service


def test_permission_and_status_round_trip(tmp_path):
    app, service = _app(tmp_path)
    with TestClient(app) as client:
        denied = client.get("/api/v1/permission/rig-live")
        assert denied.status_code == 401

        headers = {"Authorization": "Bearer fleet-token-unique"}
        service.set_mining_allowed(True)
        service.tick()
        allowed = client.get("/api/v1/permission/rig-live", headers=headers)
        assert allowed.status_code == 200
        body = allowed.json()
        assert body["allowed"] is True
        assert body["machine_id"] == "rig-live"
        assert body["wake_after_seconds"] == 900
        lease = datetime.fromisoformat(body["lease_expires_at"].replace("Z", "+00:00"))
        assert lease > utcnow()

        posted = client.post(
            "/api/v1/machines/rig-live/status",
            headers=headers,
            json={
                "machine_id": "rig-live",
                "name": "Live",
                "state": "mining",
                "controller_healthy": True,
                "hardware_summary": "Test CPU",
                "selection_summary": "Selected XMR randomx. Electricity price was not used.",
                "workloads": [{"coin": "XMR", "algorithm": "randomx", "hashrate": 1000, "unit": "H/s", "device": "cpu"}],
                "temps": {"cpu_c": 55, "gpus": []},
            },
        )
        assert posted.status_code == 200
        overview = client.get("/api/overview").json()
        rewards = {row["coin"]: row for row in overview["catalog"]["rewards"]}
        assert rewards["XMR"]["hashrate_unit"] == "H/s"
        assert rewards["XMR"]["usd_per_unit_per_day"] > 0
        machine = next(item for item in overview["machines"] if item["machine_id"] == "rig-live")
        assert machine["presence"] == "mining"
        assert machine["name"] == "Live"
        assert "no reported rate" in (machine["error"] or "")
        assert "Restart the PC" in machine["error"]

        service.set_mining_allowed(False)
        service.tick()
        revoked = client.get("/api/v1/permission/rig-live", headers=headers).json()
        assert revoked["allowed"] is False
        assert revoked["lease_expires_at"] is None


def test_cross_site_write_is_refused(tmp_path):
    app, _service = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(
            "/api/demo-permission",
            headers={
                "Authorization": "Bearer fleet-token-unique",
                "Sec-Fetch-Site": "cross-site",
            },
            json={"allowed": False},
        )
        assert response.status_code == 403
        missing = client.post(
            "/api/demo-permission",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"allowed": True},
        )
        assert missing.status_code == 200


def test_dashboard_does_not_embed_the_token(tmp_path):
    app, _service = _app(tmp_path)
    with TestClient(app) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "Solfleet" in page.text
        assert "fleet-token-unique" not in page.text
        assert client.get("/api/health").json()["ok"] is True


def test_demo_fleet_projects_three_hardware_classes(tmp_path):
    settings = _settings(
        tmp_path,
        demo_mode=True,
        assume_hold_met=True,
        expose_demo_token=True,
    )
    service = FleetService(settings)
    service.tick()
    overview = service.overview()
    by_id = {item["machine_id"]: item for item in overview["machines"]}
    assert overview["policy"]["allowed"] is True
    assert by_id["rig-shed"]["presence"] == "mining"
    assert {item["device"] for item in by_id["rig-shed"]["workloads"]} == {"cpu"}
    assert "nvidia" in {item["device"] for item in by_id["rig-garage"]["workloads"]}
    assert by_id["rig-loft"]["presence"] == "offline"
    assert any(item["device"] == "amd" for item in by_id["rig-loft"]["planned_workloads"])
    page = create_app(settings, service)
    with TestClient(page) as client:
        html = client.get("/").text
        assert "fleet-token-unique" in html


def test_machine_card_receives_a_running_install(tmp_path):
    _app_tuple = _app(tmp_path)
    service = _app_tuple[1]
    service.ingest_status(
        "rig-a",
        {
            "machine_id": "rig-a",
            "name": "A",
            "state": "idle",
            "installs": {"runtime": "running", "miners": "finished"},
        },
    )
    card = service.overview()["machines"][0]
    assert card["installs"]["runtime"] == "running"
    assert card["installs"]["miners"] == "finished"


def test_update_button_asks_an_old_controller_to_update(tmp_path):
    app, service = _app(tmp_path)
    service.register("rig-a", name="A", nominal_watts=100, origin="client")
    service.machines["rig-a"].last_seen = utcnow()
    service.ingest_status("rig-a", {
        "machine_id": "rig-a",
        "name": "A",
        "state": "idle",
        "controller_version": "0.2.31",
    })
    with TestClient(app) as client:
        overview = client.get("/api/overview").json()
        card = next(item for item in overview["machines"] if item["machine_id"] == "rig-a")
        assert card["update_available"] is True
        assert card["update_requested"] is False
        response = client.post(
            "/api/machines/rig-a/update",
            headers={"Authorization": "Bearer fleet-token-unique"},
        )
        assert response.status_code == 200
        card = next(item for item in response.json()["machines"] if item["machine_id"] == "rig-a")
        assert card["update_requested"] is True
    document = service.permission_document("rig-a")
    assert document["update_requested"] is True
    from solfleet import __version__

    assert document["controller_version"] == __version__
    service.ingest_status("rig-a", {
        "machine_id": "rig-a",
        "name": "A",
        "state": "idle",
        "controller_version": __version__,
    })
    assert service.permission_document("rig-a")["update_requested"] is False


def test_zano_rates_are_shown_in_khs_so_miners_can_be_added(tmp_path):
    _app_tuple = _app(tmp_path)
    service = _app_tuple[1]
    service.ingest_status("rig-srb", {
        "machine_id": "rig-srb",
        "name": "Srb",
        "state": "mining",
        "workloads": [{
            "coin": "ZANO",
            "coin_name": "Zano",
            "hashrate": 8.12,
            "unit": "MH/s",
            "source": "miner",
            "device": "gpu",
        }],
    })
    service.ingest_status("rig-srb-b", {
        "machine_id": "rig-srb-b",
        "name": "Srb B",
        "state": "mining",
        "workloads": [{
            "coin": "ZANO",
            "coin_name": "Zano",
            "hashrate": 8120,
            "unit": "kH/s",
            "source": "miner",
            "device": "gpu",
        }],
    })
    cards = {item["machine_id"]: item for item in service.overview()["machines"]}
    first = cards["rig-srb"]["workloads"][0]
    second = cards["rig-srb-b"]["workloads"][0]
    assert first["unit"] == "kH/s"
    assert first["hashrate"] == pytest.approx(8120)
    assert second["unit"] == "kH/s"
    assert second["hashrate"] == pytest.approx(8120)


def test_a_wildrig_zano_rate_with_no_share_is_not_mining(tmp_path):
    _app_tuple = _app(tmp_path)
    service = _app_tuple[1]
    service.ingest_status("rig-wild", {
        "machine_id": "rig-wild",
        "name": "Wild",
        "state": "mining",
        "controller_version": __version__,
        "workloads": [{
            "coin": "ZANO",
            "coin_name": "Zano",
            "hashrate": 15.10,
            "unit": "TH/s",
            "source": "miner",
            "device": "gpu",
        }],
        "miner_logs": [{
            "coin": "ZANO",
            "coin_name": "Zano",
            "lines": [
                "WildRig 1.0.16 (linux/x86_64)",
                "10s:                             15.10 Th/s          16.8W 901.5   Accepted: - [0.00%]",
            ],
        }],
    })
    card = next(item for item in service.overview()["machines"] if item["machine_id"] == "rig-wild")
    zano = card["workloads"][0]
    assert zano["hashrate"] is None
    assert zano["source"] == "unreported"
    assert zano["detail"] == "The GPU is not mining Zano. The pool has accepted no shares."
    assert card["error"] == "The GPU is not mining Zano. The pool has accepted no shares."
    assert "ZANO" not in service._fleet_rates()


def test_a_current_controller_is_not_left_updating(tmp_path):
    from solfleet import __version__

    _app_tuple = _app(tmp_path)
    service = _app_tuple[1]
    service.ingest_status("rig-a", {
        "machine_id": "rig-a",
        "name": "A",
        "state": "mining",
        "controller_version": __version__,
        "error": "Updating the controller.",
        "installs": {"runtime": "finished", "miners": "finished", "update": "running"},
    })
    service.machines["rig-a"].update_requested = True
    card = next(item for item in service.overview()["machines"] if item["machine_id"] == "rig-a")
    assert card["controller_version"] == __version__
    assert card["update_available"] is False
    assert card["update_requested"] is False
    assert card["installs"]["update"] == "finished"
    assert card["error"] is None


def test_an_old_controller_still_shows_the_update_in_progress(tmp_path):
    _app_tuple = _app(tmp_path)
    service = _app_tuple[1]
    service.ingest_status("rig-a", {
        "machine_id": "rig-a",
        "name": "A",
        "state": "idle",
        "controller_version": "0.2.31",
        "error": "Updating the controller.",
        "installs": {"update": "running"},
    })
    card = next(item for item in service.overview()["machines"] if item["machine_id"] == "rig-a")
    assert card["update_available"] is True
    assert card["installs"]["update"] == "running"
    assert card["error"] == "Updating the controller."


def test_overview_shows_a_short_miner_log(tmp_path):
    _app_tuple = _app(tmp_path)
    service = _app_tuple[1]
    service.register("rig-a", name="A", origin="client")
    service.machines["rig-a"].last_seen = utcnow()
    long_line = "x" * 400
    service.ingest_status(
        "rig-a",
        {
            "machine_id": "rig-a",
            "name": "A",
            "state": "mining",
            "miner_logs": [
                {
                    "coin": "RVN",
                    "coin_name": "Ravencoin",
                    "lines": ["Connected to rvn.2miners.com:6060", "Hashrate 0.00 H/s", long_line, ""],
                },
                {"coin": "XMR", "lines": "not a list"},
            ],
        },
    )
    logs = service.overview()["machines"][0]["miner_logs"]
    assert logs[0]["coin_name"] == "Ravencoin"
    assert logs[0]["lines"][0] == "Connected to rvn.2miners.com:6060"
    assert logs[0]["lines"][1] == "Hashrate 0.00 H/s"
    assert logs[0]["lines"][2] == "x" * 220
    assert len(logs) == 1


def test_share_stats_line_is_not_shown_as_the_ravencoin_rate(tmp_path):
    _app_tuple = _app(tmp_path)
    service = _app_tuple[1]
    service.register("rig-a", name="A", nominal_watts=200, origin="client")
    service.machines["rig-a"].last_seen = utcnow()
    share = "[2026-12-22 06:19:45] ---- Share stats [0.00% / 0.00%]"
    service.ingest_status(
        "rig-a",
        {
            "machine_id": "rig-a",
            "name": "A",
            "state": "mining",
            "controller_version": "0.2.32",
            "controller_healthy": True,
            "error": f"Ravencoin has not reported a rate. {share}",
            "workloads": [
                {
                    "coin": "RVN",
                    "coin_name": "Ravencoin",
                    "algorithm": "kawpow",
                    "device": "nvidia",
                    "hashrate": None,
                    "source": "unreported",
                    "detail": share,
                }
            ],
        },
    )
    card = service.overview()["machines"][0]
    assert "Share stats" not in (card["error"] or "")
    assert "share-stats line is not a hashrate" in (card["error"] or "")
    assert "Share stats" not in (card["workloads"][0].get("detail") or "")


def test_allocator_abort_is_shown_as_a_miner_stop(tmp_path):
    service = _app(tmp_path)[1]
    service.register("rig-a", name="A", nominal_watts=200, origin="client")
    service.machines["rig-a"].last_seen = utcnow()
    service.ingest_status(
        "rig-a",
        {
            "machine_id": "rig-a",
            "name": "A",
            "state": "mining",
            "controller_version": "0.2.73",
            "controller_healthy": True,
            "error": "free(): invalid size",
            "miner_logs": [
                {
                    "coin": "ZANO",
                    "coin_name": "Zano",
                    "lines": ["free(): invalid size"],
                }
            ],
            "workloads": [],
        },
    )
    card = service.overview()["machines"][0]
    assert card["error"] == "The miner stopped. free(): invalid size"


def test_wildrig_footer_is_not_shown_as_the_zano_error(tmp_path):
    service = _app(tmp_path)[1]
    service.register("rig-a", name="A", nominal_watts=200, origin="client")
    service.machines["rig-a"].last_seen = utcnow()
    footer = "[0 days 00:00:10]----------------------------------------------------------[ver. 0.52.3]"
    service.ingest_status(
        "rig-a",
        {
            "machine_id": "rig-a",
            "name": "A",
            "state": "mining",
            "controller_version": "0.2.71",
            "controller_healthy": True,
            "error": f"Zano has not reported a rate. {footer}",
            "miner_logs": [
                {
                    "coin": "ZANO",
                    "coin_name": "Zano",
                    "lines": [
                        "* ABOUT:    WildRig/0.52.3",
                        "10s:                            n/a MH/s Power:     54.8W            Accepted:        -",
                        footer,
                    ],
                }
            ],
            "workloads": [
                {
                    "coin": "ZANO",
                    "coin_name": "Zano",
                    "algorithm": "progpow_zano",
                    "device": "amd",
                    "hashrate": None,
                    "source": "unreported",
                    "detail": footer,
                }
            ],
        },
    )
    card = service.overview()["machines"][0]
    assert footer not in (card["error"] or "")
    assert card["error"] == "The GPU is not mining Zano. The pool has accepted no shares."
    assert footer not in (card["workloads"][0].get("detail") or "")


def test_mining_off_shuts_the_machine_down_even_if_the_old_option_is_false(tmp_path):
    app, service = _app(tmp_path, idle_before_shutdown_seconds=30)
    service.register("rig-a", name="A", nominal_watts=100, origin="client")
    service.machines["rig-a"].last_seen = utcnow()
    service.machines["rig-a"].link = "wired"
    service.set_mining_allowed(True)
    service.tick()
    assert service.permission_document("rig-a")["allowed"] is True
    assert service.permission_document("rig-a")["shutdown_requested"] is False
    service.set_mining_allowed(False)
    service.tick()
    waiting = service.permission_document("rig-a")
    assert waiting["allowed"] is False
    assert waiting["shutdown_requested"] is False
    service.machines["rig-a"].shutdown_armed_at -= 31
    service.tick()
    stopped = service.permission_document("rig-a")
    assert stopped["allowed"] is False
    assert stopped["shutdown_requested"] is True


def test_wifi_machine_stays_idle_when_mining_stops(tmp_path):
    _app_tuple = _app(tmp_path, idle_before_shutdown_seconds=30)
    service = _app_tuple[1]
    service.register("rig-wifi", name="WiFi", nominal_watts=100, origin="client")
    service.ingest_status(
        "rig-wifi",
        {"machine_id": "rig-wifi", "name": "WiFi", "state": "mining", "link": "wifi"},
    )
    service.set_mining_allowed(False)
    service.tick()
    service.machines["rig-wifi"].shutdown_armed_at -= 31
    service.tick()
    stopped = service.permission_document("rig-wifi")
    assert stopped["allowed"] is False
    assert stopped["shutdown_requested"] is False
    card = next(item for item in service.overview()["machines"] if item["machine_id"] == "rig-wifi")
    assert card["link"] == "wifi"
    assert card["shutdown_requested"] is False
    service.request_shutdown("rig-wifi")
    assert service.permission_document("rig-wifi")["shutdown_requested"] is True


def test_wired_check_in_replaces_a_wifi_wake_address(tmp_path):
    _app_tuple = _app(tmp_path)
    service = _app_tuple[1]
    service.ingest_status(
        "rig-a",
        {"machine_id": "rig-a", "name": "A", "mac": "11:22:33:44:55:66", "link": "wifi"},
    )
    assert service.machines["rig-a"].mac == "11:22:33:44:55:66"
    service.ingest_status(
        "rig-a",
        {
            "machine_id": "rig-a",
            "name": "A",
            "mac": "11:22:33:44:55:66",
            "wol_mac": "aa:bb:cc:dd:ee:ff",
            "link": "wired",
        },
    )
    assert service.machines["rig-a"].mac == "aa:bb:cc:dd:ee:ff"
    assert any("aa:bb:cc:dd:ee:ff" in event["message"] for event in service.events)


def test_operator_reboot_is_cleared_when_the_pc_returns(tmp_path):
    app, service = _app(tmp_path)
    service.register("rig-a", name="A", nominal_watts=100, origin="client")
    service.machines["rig-a"].last_seen = utcnow()
    service.set_mining_allowed(True)
    with TestClient(app) as client:
        refused = client.post("/api/machines/rig-missing/reboot", headers={"Authorization": "Bearer fleet-token-unique"})
        assert refused.status_code == 404
        saved = client.post("/api/machines/rig-a/reboot", headers={"Authorization": "Bearer fleet-token-unique"})
        assert saved.status_code == 200
    document = service.permission_document("rig-a")
    assert document["reboot_requested"] is True
    assert document["allowed"] is True
    service.machines["rig-a"].last_seen = utcnow() - timedelta(seconds=60)
    service.tick()
    service.ingest_status("rig-a", {"machine_id": "rig-a", "name": "A", "state": "idle"})
    assert service.permission_document("rig-a")["reboot_requested"] is False


def test_operator_shutdown_sets_the_flag(tmp_path):
    _app_tuple = _app(tmp_path)
    service = _app_tuple[1]
    service.register("rig-a", name="A", nominal_watts=100, origin="client")
    service.machines["rig-a"].last_seen = utcnow()
    service.set_mining_allowed(True)
    service.tick()
    assert service.permission_document("rig-a")["allowed"] is True
    service.request_shutdown("rig-a")
    document = service.permission_document("rig-a")
    assert document["allowed"] is False
    assert document["shutdown_requested"] is True
    service.machines["rig-a"].last_seen = utcnow() - timedelta(seconds=60)
    service.tick()
    service.ingest_status("rig-a", {"machine_id": "rig-a", "name": "A", "state": "idle"})
    returned = service.permission_document("rig-a")
    assert returned["shutdown_requested"] is False
    assert returned["allowed"] is True
    assert service.machines["rig-a"].override == "follow"


def test_discovered_machine_receives_only_matching_wallets(tmp_path):
    xmr = "DevSolfleetXMRWallet0001"
    rvn = "DevSolfleetRVNWallet0001"
    app, _service = _app(
        tmp_path,
        wallets={"XMR": xmr, "RVN": rvn, "OTHER": "not-a-wallet"},
        pools={"XMR": "pool.supportxmr.com:3333", "RVN": "rvn.2miners.com:6060"},
        cpu_enabled=True,
        gpu_enabled=True,
    )
    headers = {"Authorization": "Bearer fleet-token-unique"}
    with TestClient(app) as client:
        client.post(
            "/api/v1/machines/rig-cpu/status",
            headers=headers,
            json={"machine_id": "rig-cpu", "name": "CPU", "hardware": {"cpu": True, "gpus": []}},
        )
        cpu = client.get("/api/v1/permission/rig-cpu", headers=headers).json()
        assert cpu["config"]["wallets"] == {"XMR": xmr}
        assert "RVN" not in cpu["config"]["wallets"]
        assert rvn not in cpu["config"]["pools"].get("RVN", "")
        assert cpu["config"]["poll_interval_seconds"] == 15

        client.post(
            "/api/v1/machines/rig-gpu/status",
            headers=headers,
            json={
                "machine_id": "rig-gpu",
                "hardware": {
                    "cpu": True,
                    "gpus": [
                        {"vendor": "nvidia", "runtime_ok": True, "memory_mb": 12282},
                        {"vendor": "intel", "runtime_ok": True, "memory_mb": 12282},
                    ],
                },
            },
        )
        gpu = client.get("/api/v1/permission/rig-gpu", headers=headers).json()
        assert gpu["config"]["wallets"]["XMR"] == xmr
        assert gpu["config"]["wallets"]["RVN"] == rvn
        assert "ZANO" not in gpu["config"]["wallets"]
        assert "ERG" not in gpu["config"]["wallets"]
        assert "ALPH" not in gpu["config"]["missing_wallets"]
        assert gpu["config"]["missing_wallets"] == []

        client.post(
            "/api/v1/machines/rig-dark/status",
            headers=headers,
            json={
                "machine_id": "rig-dark",
                "hardware": {"cpu": False, "gpus": [{"vendor": "amd", "runtime_ok": False}]},
            },
        )
        dark = client.get("/api/v1/permission/rig-dark", headers=headers).json()
        assert dark["config"]["wallets"] == {}

        zano = "Zx" + "B" * 95
        client.post(
            "/api/client-setup",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"wallets": {"ZANO": zano}},
        )
        client.post(
            "/api/v1/machines/rig-6gb/status",
            headers=headers,
            json={
                "machine_id": "rig-6gb",
                "hardware": {
                    "cpu": True,
                    "gpus": [{"vendor": "nvidia", "runtime_ok": True, "memory_mb": 6144}],
                },
            },
        )
        six = client.get("/api/v1/permission/rig-6gb", headers=headers).json()
        assert six["config"]["wallets"]["ZANO"] == zano
        assert "RVN" not in six["config"]["wallets"]
        assert six["config"]["pools"]["ZANO"] == "au.lproute.com:8866"
        client.post(
            "/api/v1/machines/rig-2gb/status",
            headers=headers,
            json={
                "machine_id": "rig-2gb",
                "hardware": {
                    "cpu": True,
                    "gpus": [{"vendor": "amd", "runtime_ok": True, "memory_mb": 2048}],
                },
            },
        )
        two = client.get("/api/v1/permission/rig-2gb", headers=headers).json()
        assert two["config"]["wallets"]["ZANO"] == zano
        assert "RVN" not in two["config"]["wallets"]

        overview = client.get("/api/overview").json()
        encoded = str(overview)
        assert xmr not in encoded
        assert rvn not in encoded
        machine = next(item for item in overview["machines"] if item["machine_id"] == "rig-cpu")
        assert machine["setup"]["discovered"] is True
        assert machine["setup"]["coins"] == ["XMR"]
        assert "Monero" in machine["setup"]["summary"]
        assert overview["client_setup"]["wallets_set"]["XMR"] is True
        assert overview["client_setup"]["wallets_set"]["RVN"] is True
        assert "ERG" not in overview["client_setup"]["wallets_set"]
        assert "ALPH" not in overview["client_setup"]["wallets_set"]

        unknown = client.get("/api/v1/permission/rig-new", headers=headers).json()
        assert "config" not in unknown


def test_client_setup_saves_the_r9_380_opencl_runtime(tmp_path):
    app, service = _app(tmp_path)
    with TestClient(app) as client:
        refused = client.post(
            "/api/client-setup",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"amd_opencl_runtime": "22.40"},
        )
        assert refused.status_code == 400
        assert service.settings.amd_opencl_runtime == "19.50"
        saved = client.post(
            "/api/client-setup",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"amd_opencl_runtime": "21.20"},
        )
        assert saved.status_code == 200
        assert saved.json()["client_setup"]["amd_opencl_runtime"] == "21.20"
        assert service.settings.amd_opencl_runtime == "21.20"
        client.post(
            "/api/v1/machines/rig-tonga/status",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"machine_id": "rig-tonga", "hardware": {"cpu": True, "gpus": []}},
        )
        document = client.get(
            "/api/v1/permission/rig-tonga",
            headers={"Authorization": "Bearer fleet-token-unique"},
        ).json()
        assert document["config"]["amd_opencl_runtime"] == "21.20"


def test_client_setup_rejects_a_bad_wallet_and_keeps_the_old_one(tmp_path):
    app, service = _app(tmp_path, wallets={"XMR": "DevSolfleetXMRWallet0001"})
    with TestClient(app) as client:
        refused = client.post(
            "/api/client-setup",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"wallets": {"XMR": "wallet;rm"}},
        )
        assert refused.status_code == 400
        assert service.settings.wallets["XMR"] == "DevSolfleetXMRWallet0001"
        saved = client.post(
            "/api/client-setup",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"wallets": {"RVN": "DevSolfleetRVNWallet0001"}, "reserve_cores": 2},
        )
        assert saved.status_code == 200
        assert "DevSolfleetRVNWallet0001" not in saved.text
        assert service.settings.wallets["RVN"] == "DevSolfleetRVNWallet0001"
        assert service.settings.reserve_cores == 2


def test_addon_options_keep_only_the_mining_sensor(tmp_path):
    mapping = options_to_mapping(
        {
            "mining_allowed_sensor": " binary_sensor.mining_allowed ",
            "solar_sensor": "sensor.pv",
            "fleet_power_cap_watts": 0,
        },
        token="abc",
    )
    assert mapping["mining_allowed_sensor"] == "binary_sensor.mining_allowed"
    assert "solar_sensor" not in mapping
    assert "fleet_power_cap_watts" not in mapping
    assert mapping["expose_demo_token"] is False
    first = resolve_token({}, tmp_path)
    second = resolve_token({}, tmp_path)
    assert first == second
    assert len(first) > 16
    mapped = options_to_mapping(
        {"wallet_xmr": "DevSolfleetXMRWallet0001", "wallet_rvn": "", "reserve_cores": 0, "client_poll_seconds": 20},
        token="abc",
    )
    assert mapped["wallets"]["XMR"] == "DevSolfleetXMRWallet0001"
    assert mapped["wallets"]["RVN"] == ""
    assert mapped["reserve_cores"] == 0
    assert mapped["client_poll_seconds"] == 20
    assert mapped["pools"]["XMR"] == "mine.c3pool.com:13333"
    assert mapped["pools"]["RVN"] == "rvn.2miners.com:6060"
    assert mapped["wallets"]["ZANO"] == ""
    assert mapped["pools"]["ZANO"] == "au.lproute.com:8866"
    assert "ERG" not in mapped["wallets"]
    assert "ALPH" not in mapped["pools"]
    moved = options_to_mapping({"pool_xmr": "pool.supportxmr.com:3333"}, token="abc")
    assert moved["pools"]["XMR"] == "mine.c3pool.com:13333"
    kept = options_to_mapping({"pool_xmr": "pool.hashvault.pro:3333"}, token="abc")
    assert kept["pools"]["XMR"] == "pool.hashvault.pro:3333"


def test_flash_plan_downloads_a_zip_and_keeps_the_password_off_the_overview(tmp_path):
    app, service = _app(tmp_path)
    with TestClient(app) as client:
        refused = client.post(
            "/api/flash-plan",
            json={"machine_id": "rig-study", "orchestrator_url": "http://192.168.1.20:8741"},
        )
        assert refused.status_code == 401
        response = client.post(
            "/api/flash-plan",
            headers={
                "Authorization": "Bearer fleet-token-unique",
                "Sec-Fetch-Site": "same-origin",
            },
            json={
                "machine_id": "rig-study",
                "orchestrator_url": "http://192.168.1.20:8741",
                "ssh_public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey solfleet-test",
                "nominal_watts": 180,
                "mac": "02-00-00-00-00-10",
            },
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/zip")
        assert "solfleet-rig-study.zip" in response.headers["content-disposition"]
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            plan = archive.read("FLASH_PLAN.md").decode()
            secrets = archive.read("payload/secrets.yaml").decode()
            user_data = archive.read("user-data").decode()
            password_file = archive.read("initial-admin-password.txt").decode()
        assert "fleet-token-unique" not in plan
        assert "fleet-token-unique" in secrets
        assert "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey" in user_data
        assert "erases the target disk" in plan
        assert "password: solfleet" in password_file
        overview = client.get("/api/overview").json()
        dumped = json.dumps(overview)
        assert "password: solfleet" not in dumped
        assert "initial-admin-password" not in dumped
        assert "fleet-token-unique" not in dumped
        assert all(item["machine_id"] != "rig-study" for item in overview["machines"])
        assert "rig-study" not in service.machines
        blocked = client.post(
            "/api/flash-plan",
            headers={"Authorization": "Bearer fleet-token-unique", "Sec-Fetch-Site": "cross-site"},
            json={"machine_id": "rig-loft", "orchestrator_url": "http://192.168.1.20:8741"},
        )
        assert blocked.status_code == 403
        bad_key = client.post(
            "/api/flash-plan",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={
                "machine_id": "rig-garage",
                "orchestrator_url": "http://192.168.1.20:8741",
                "ssh_public_key": "not a key",
            },
        )
        assert bad_key.status_code == 400
        assert "rig-garage" not in service.machines


def test_flash_plan_generates_the_key_hostname_and_address(tmp_path):
    app, service = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(
            "/api/flash-plan",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"machine_id": "rig-study"},
        )
        assert response.status_code == 200
        address = response.headers["x-solfleet-orchestrator-url"]
        assert address == advertise_url(8741)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            private = archive.read("id_ed25519").decode()
            plan = archive.read("FLASH_PLAN.md").decode()
            user_data = archive.read("user-data").decode()
            machine = archive.read("payload/machine.yaml").decode()
        assert "OPENSSH PRIVATE KEY" in private
        assert "OPENSSH PRIVATE KEY" not in plan
        assert "ssh-ed25519" in user_data
        assert "hostname: rig-study" in user_data
        assert "username: solfleet" in user_data
        assert "username: admin" not in user_data
        assert address in machine
        overview = json.dumps(client.get("/api/overview").json())
        assert "OPENSSH PRIVATE KEY" not in overview
        assert private not in overview
        assert "rig-study" not in service.machines
        prepared = client.post(
            "/api/flash-prepare",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"machine_id": "rig-study"},
        )
        assert prepared.status_code == 200
        assert prepared.json()["install_url"].endswith("/install/rig-study/autoinstall.yaml")
        assert "rig-study" not in service.machines
        assert client.get("/install/rig-study/plan.zip").status_code == 404
        again_zip = client.post(
            "/api/flash-plan",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"machine_id": "rig-study"},
        )
        assert again_zip.status_code == 200
        with zipfile.ZipFile(io.BytesIO(again_zip.content)) as archive:
            assert archive.read("id_ed25519").decode() == private
        command = response.headers["x-solfleet-install-cmd"]
        desktop_url = response.headers["x-solfleet-install-url"]
        assert command.startswith("autoinstall ds=nocloud-net")
        assert "nocloud-net" in plan
        assert command.rstrip("/").endswith("/install/rig-study")
        assert desktop_url.endswith("/install/rig-study/autoinstall.yaml")
        assert desktop_url in plan
        install_id = "rig-study"
        overview = client.get("/api/overview")
        assert "OPENSSH PRIVATE KEY" not in overview.text
        user_data_http = client.get(f"/install/{install_id}/user-data")
        desktop_file = client.get(f"/install/{install_id}/autoinstall.yaml")
        directory = client.get(f"/install/{install_id}/")
        bare = client.get(f"/install/{install_id}")
        meta = client.get(f"/install/{install_id}/meta-data")
        payload = client.get(f"/install/{install_id}/payload.tar.gz")
        assert user_data_http.status_code == 200
        assert desktop_file.status_code == 200
        assert directory.status_code == 200
        assert bare.status_code == 200
        assert desktop_file.text == user_data_http.text
        assert directory.text == user_data_http.text
        assert bare.text == user_data_http.text
        assert "version: 1" in desktop_file.text
        assert meta.status_code == 200
        assert payload.status_code == 200
        assert "OPENSSH PRIVATE KEY" not in user_data_http.text
        assert "fleet-token-unique" not in user_data_http.text
        assert client.get("/install/not-a-real-install/").status_code == 404
        assert client.get("/install/not-a-real-install/autoinstall.yaml").status_code == 404
        with tarfile.open(fileobj=io.BytesIO(payload.content), mode="r:gz") as archive:
            assert "provision.sh" in archive.getnames()
            assert "solfleet-firstboot.service" in archive.getnames()
            assert "id_ed25519" not in archive.getnames()
            served_secrets = archive.extractfile("secrets.yaml").read().decode()
        assert "fleet-token-unique" in served_secrets
        assert client.get("/install/not-a-real-install/user-data").status_code == 404
        again = client.post(
            "/api/flash-plan",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"machine_id": "rig-again"},
        )
        assert again.status_code == 200
        assert again.headers["x-solfleet-install-cmd"].startswith("autoinstall ds=nocloud-net")
        assert "rig-again" not in service.machines
        checked = client.post(
            "/api/v1/machines/rig-again/status",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"machine_id": "rig-again", "name": "rig-again", "state": "idle"},
        )
        assert checked.status_code == 200
        assert service.machines["rig-again"].name == "rig-again"
        stale = tmp_path / "installs" / "rig-study" / "user-data"
        current = stale.read_text(encoding="utf-8")
        stale.write_text(current.replace("username: solfleet", "username: admin"), encoding="utf-8")
        rebuilt = client.post(
            "/api/flash-prepare",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"machine_id": "rig-study"},
        )
        assert rebuilt.status_code == 200
        refreshed = client.get("/install/rig-study/autoinstall.yaml")
        assert "username: solfleet" in refreshed.text
        assert "username: admin" not in refreshed.text
        marker = tmp_path / "installs" / "rig-study" / "leftover.txt"
        marker.write_text("old publish\n", encoding="utf-8")
        rewritten = client.post(
            "/api/flash-prepare",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"machine_id": "rig-study"},
        )
        assert rewritten.status_code == 200
        assert not marker.exists()
        kept = client.post(
            "/api/flash-plan",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"machine_id": "rig-study"},
        )
        assert kept.status_code == 200
        with zipfile.ZipFile(io.BytesIO(kept.content)) as archive:
            assert archive.read("id_ed25519").decode() == private
        assert client.get("/install/rig-study/autoinstall.yaml").status_code == 200


def test_check_in_records_a_mac_without_replacing_one(tmp_path):
    app, service = _app(tmp_path)
    service.register("rig-new", name="New", origin="client")
    service.register("rig-set", name="Set", mac="02:00:00:00:00:11", origin="client")
    with TestClient(app) as client:
        first = client.post(
            "/api/v1/machines/rig-new/status",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"machine_id": "rig-new", "mac": "02-00-00-00-00-22"},
        )
        second = client.post(
            "/api/v1/machines/rig-set/status",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"machine_id": "rig-set", "mac": "02:00:00:00:00:33"},
        )
        assert first.status_code == 200
        assert second.status_code == 200
    assert service.machines["rig-new"].mac == "02:00:00:00:00:22"
    assert service.machines["rig-set"].mac == "02:00:00:00:00:11"


def test_mining_allowed_sensor_is_the_only_power_input(tmp_path, monkeypatch):
    states = {
        "binary_sensor.mining_allowed": {"state": "on"},
        "binary_sensor.off": {"state": "off"},
        "sensor.unclear": {"state": "3.2", "attributes": {"unit_of_measurement": "kW"}},
    }

    class Response:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    def fake_get(url, headers, timeout):
        entity = url.rsplit("/", 1)[-1]
        if entity not in states:
            raise RuntimeError("missing")
        return Response(states[entity])

    monkeypatch.setattr("solfleet.service.httpx.get", fake_get)
    _unused, service = _app(
        tmp_path,
        ha_base_url="http://supervisor/core",
        ha_token="ha-token",
        mining_allowed_sensor="binary_sensor.mining_allowed",
    )
    service.tick()
    assert service.policy.allowed is True
    assert service.readings.state == "on"

    service.settings.mining_allowed_sensor = "binary_sensor.off"
    service._ha_cache = None
    service.tick()
    assert service.policy.allowed is False

    service.settings.mining_allowed_sensor = "sensor.unclear"
    service._ha_cache = None
    service.tick()
    assert service.policy.allowed is False

    service.settings.mining_allowed_sensor = "sensor.missing"
    service._ha_cache = None
    service.tick()
    assert service.policy.allowed is False


def test_ingress_panel_does_not_need_the_fleet_token(tmp_path):
    app, service = _app(tmp_path)
    service.register("rig-study", name="Study", origin="client")
    headers = {"X-Ingress-Path": "/api/hassio_ingress/panel"}
    with TestClient(app, client=("172.30.32.2", 40000)) as panel:
        denied = panel.post("/api/machines/rig-study/override", json={"mode": "deny"})
        assert denied.status_code == 401
        held = panel.post("/api/machines/rig-study/override", headers=headers, json={"mode": "deny"})
        assert held.status_code == 200
        assert service.machines["rig-study"].override == "deny"
        permission = panel.get("/api/v1/permission/rig-study", headers=headers)
        assert permission.status_code == 401
    with TestClient(app, client=("192.168.1.40", 40000)) as lan:
        spoofed = lan.post("/api/machines/rig-study/override", headers=headers, json={"mode": "allow"})
        assert spoofed.status_code == 401
        assert service.machines["rig-study"].override == "deny"


def test_removed_machine_stays_off_the_list(tmp_path):
    app, service = _app(tmp_path)
    service.register("rig-study", name="Study", origin="client")
    headers = {"Authorization": "Bearer fleet-token-unique"}
    with TestClient(app) as client:
        removed = client.post("/api/machines/rig-study/remove", headers=headers)
        assert removed.status_code == 200
        assert all(item["machine_id"] != "rig-study" for item in removed.json()["machines"])
        status = client.post(
            "/api/v1/machines/rig-study/status",
            headers=headers,
            json={"machine_id": "rig-study", "name": "Study", "state": "idle"},
        )
        assert status.status_code == 400
        permission = client.get("/api/v1/permission/rig-study", headers=headers)
        assert permission.status_code == 200
        assert permission.json()["allowed"] is False
        overview = client.get("/api/overview").json()
        assert all(item["machine_id"] != "rig-study" for item in overview["machines"])
        again = client.post(
            "/api/machines",
            headers=headers,
            json={"machine_id": "rig-study", "name": "Study"},
        )
        assert again.status_code == 200
        assert any(item["machine_id"] == "rig-study" for item in again.json()["machines"])
    reloaded = FleetService(_settings(tmp_path))
    assert "rig-study" in reloaded.machines
    assert "rig-study" not in reloaded.removed


def test_earnings_follow_reported_hashrate_over_the_last_day(tmp_path):
    service = FleetService(_settings(tmp_path))
    now = 1_800_000_000.0
    service.earn_samples = [
        {"t": now - 3600, "rates": {"XMR": 4250.0}},
        {"t": now - 3599, "rates": {"XMR": 4250.0}},
        {"t": now - 10, "rates": {"XMR": 4250.0}},
        {"t": now - 9, "rates": {}},
    ]
    earned = service.earnings(now)
    expected = 4250.0 * 0.000012 * (2 / 86400)
    assert earned["usd"] == expected
    assert earned["complete"] is False

    service.earn_samples = [
        {"t": now - 90000, "rates": {"XMR": 100000.0}},
        {"t": now - 89999, "rates": {"XMR": 100000.0}},
        {"t": now - 2, "rates": {"XMR": 4250.0}},
        {"t": now - 1, "rates": {"XMR": 4250.0}},
    ]
    recent = service.earnings(now)
    assert recent["usd"] == 4250.0 * 0.000012 * (2 / 86400)

    service._save_earnings()
    reloaded = FleetService(_settings(tmp_path))
    assert reloaded.earn_samples[-1]["rates"]["XMR"] == 4250.0


def test_primary_mac_prefers_an_interface_that_is_up(tmp_path):
    net = tmp_path / "net"
    for name, mac, state in (
        ("lo", "00:00:00:00:00:00", "unknown"),
        ("docker0", "02:00:00:00:00:01", "up"),
        ("eth0", "aa:bb:cc:dd:ee:ff", "up"),
        ("wlan0", "11:22:33:44:55:66", "up"),
    ):
        iface = net / name
        iface.mkdir(parents=True)
        (iface / "address").write_text(mac + "\n", encoding="utf-8")
        (iface / "operstate").write_text(state + "\n", encoding="utf-8")
    (net / "wlan0" / "wireless").mkdir()
    assert read_primary_mac(net) == "aa:bb:cc:dd:ee:ff"
    assert read_link(net) == "wired"
    (net / "eth0" / "operstate").write_text("down\n", encoding="utf-8")
    assert read_link(net) == "wifi"
