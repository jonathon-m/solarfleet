from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from solfleet.app import create_app
from solfleet.config import OrchestratorSettings, utcnow
from solfleet.ha_options import options_to_mapping, resolve_token
from solfleet.service import FleetService


def _settings(tmp_path, **overrides):
    values = dict(
        token="fleet-token-unique",
        demo_mode=False,
        allow_manual_readings=True,
        assume_hold_met=False,
        expose_demo_token=False,
        start_loop=False,
        start_surplus_watts=800,
        stop_surplus_watts=300,
        start_delay_seconds=0,
        stop_delay_seconds=0,
        min_battery_soc=30,
        state_file=str(tmp_path / "state.json"),
        wol_dry_run=True,
        shutdown_when_revoked=False,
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
        service.set_scenario("manual", solar_watts=3200, house_watts=500, battery_soc=80)
        service.tick()
        allowed = client.get("/api/v1/permission/rig-live", headers=headers)
        assert allowed.status_code == 200
        body = allowed.json()
        assert body["allowed"] is True
        assert body["machine_id"] == "rig-live"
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
        machine = next(item for item in overview["machines"] if item["machine_id"] == "rig-live")
        assert machine["presence"] == "mining"
        assert machine["name"] == "Live"

        service.set_scenario("manual", solar_watts=0, house_watts=400, battery_soc=80)
        service.tick()
        revoked = client.get("/api/v1/permission/rig-live", headers=headers).json()
        assert revoked["allowed"] is False
        assert revoked["lease_expires_at"] is None


def test_cross_site_write_is_refused(tmp_path):
    app, _service = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(
            "/api/scenario",
            headers={
                "Authorization": "Bearer fleet-token-unique",
                "Sec-Fetch-Site": "cross-site",
            },
            json={"name": "manual", "solar_watts": 1, "house_watts": 1, "battery_soc": 50},
        )
        assert response.status_code == 403
        missing = client.post(
            "/api/scenario",
            headers={"Authorization": "Bearer fleet-token-unique"},
            json={"name": "manual", "solar_watts": 3000, "house_watts": 400, "battery_soc": 90},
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
        start_delay_seconds=5,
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


def test_operator_shutdown_sets_the_flag(tmp_path):
    _app_tuple = _app(tmp_path)
    service = _app_tuple[1]
    service.register("rig-a", name="A", nominal_watts=100, origin="client")
    service.machines["rig-a"].last_seen = utcnow()
    service.set_scenario("manual", solar_watts=3000, house_watts=400, battery_soc=80)
    service.tick()
    assert service.permission_document("rig-a")["allowed"] is True
    service.request_shutdown("rig-a")
    document = service.permission_document("rig-a")
    assert document["allowed"] is False
    assert document["shutdown_requested"] is True


def test_addon_options_disable_zero_cap_and_persist_token(tmp_path):
    mapping = options_to_mapping(
        {"fleet_power_cap_watts": 0, "min_battery_soc": -1, "solar_sensor": "sensor.pv", "house_sensor": "sensor.house"},
        token="abc",
    )
    assert mapping["fleet_power_cap_watts"] is None
    assert mapping["min_battery_soc"] is None
    assert mapping["expose_demo_token"] is False
    first = resolve_token({}, tmp_path)
    second = resolve_token({}, tmp_path)
    assert first == second
    assert len(first) > 16
