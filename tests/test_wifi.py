from pathlib import Path

from fastapi.testclient import TestClient

from solfleet.app import create_app
from solfleet.config import OrchestratorSettings
from solfleet.flash import build_plan
from solfleet.ha_options import forget_saved_client_profile
from solfleet.service import FleetService
from solfleet.wifi import apply_saved, usable_wifi, wired_up


def _iface(root: Path, name: str, *, wireless: bool, carrier: str, oper: str) -> None:
    iface = root / "sys/class/net" / name
    iface.mkdir(parents=True)
    (iface / "device").mkdir()
    (iface / "carrier").write_text(carrier + "\n", encoding="utf-8")
    (iface / "operstate").write_text(oper + "\n", encoding="utf-8")
    if wireless:
        (iface / "wireless").mkdir()


def test_wifi_password_rules():
    assert usable_wifi("Shed", "password1") == ("Shed", "password1")
    assert usable_wifi("Open", "") == ("Open", "")
    assert usable_wifi("  ", "password1") is None
    try:
        usable_wifi("Shed", "short")
    except ValueError as exc:
        assert "8 to 63" in str(exc)
    else:
        raise AssertionError("short password was accepted")


def test_saved_wifi_joins_only_when_ethernet_is_down(tmp_path):
    secrets = tmp_path / "client.yaml"
    secrets.write_text("wifi_ssid: Shed\nwifi_password: password1\n", encoding="utf-8")
    _iface(tmp_path, "eth0", wireless=False, carrier="1", oper="up")
    _iface(tmp_path, "wlan0", wireless=True, carrier="0", oper="down")
    calls = []

    def run(argv):
        calls.append(argv)
        return None

    assert wired_up(tmp_path / "sys/class/net") is True
    assert apply_saved(secrets, root=tmp_path, run=run, network_manager=False) == "wired"
    netplan = (tmp_path / "etc/netplan/90-solfleet-wifi.yaml").read_text(encoding="utf-8")
    assert "Shed" in netplan
    assert "password1" in netplan
    assert ["netplan", "apply"] not in calls

    (tmp_path / "sys/class/net/eth0/carrier").write_text("0\n", encoding="utf-8")
    (tmp_path / "sys/class/net/eth0/operstate").write_text("down\n", encoding="utf-8")
    assert apply_saved(secrets, root=tmp_path, run=run, network_manager=False) == "joining"
    assert ["netplan", "apply"] in calls


def test_client_setup_pushes_wifi_and_hides_the_password(tmp_path):
    settings = OrchestratorSettings(
        token="fleet-token-unique",
        demo_mode=False,
        allow_manual_readings=True,
        start_loop=False,
        state_file=str(tmp_path / "state.json"),
        wol_dry_run=True,
    )
    service = FleetService(settings)
    app = create_app(settings, service)
    headers = {"Authorization": "Bearer fleet-token-unique"}
    with TestClient(app) as client:
        saved = client.post(
            "/api/client-setup",
            headers=headers,
            json={"wifi_ssid": "Shed", "wifi_password": "password1"},
        )
        assert saved.status_code == 200
        assert "password1" not in saved.text
        assert saved.json()["client_setup"]["wifi_ssid"] == "Shed"
        assert saved.json()["client_setup"]["wifi_set"] is True
        client.post(
            "/api/v1/machines/rig-wifi/status",
            headers=headers,
            json={
                "machine_id": "rig-wifi",
                "name": "WiFi",
                "link": "wifi",
                "hardware": {"cpu": True, "gpus": []},
            },
        )
        document = client.get("/api/v1/permission/rig-wifi", headers=headers).json()
        assert document["config"]["wifi"] == {"ssid": "Shed", "password": "password1"}
        overview = client.get("/api/overview").json()
        assert "password1" not in str(overview)
        card = next(item for item in overview["machines"] if item["machine_id"] == "rig-wifi")
        assert card["link"] == "wifi"
        refused = client.post("/api/machines/rig-wifi/wake", headers=headers)
        assert refused.status_code == 400

        kept = client.post(
            "/api/client-setup",
            headers=headers,
            json={"wifi_ssid": "Shed"},
        )
        assert kept.status_code == 200
        assert service.settings.wifi_password == "password1"

    reloaded = FleetService(settings)
    assert reloaded.settings.wifi_ssid == "Shed"
    assert reloaded.settings.wifi_password == "password1"
    assert reloaded.machines["rig-wifi"].link == "wifi"


def test_saved_wifi_does_not_clear_wallets_from_the_addon_config(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(
        '{"client_profile": {"wallets": {}, "wifi_ssid": "Shed", "wifi_password": "password1"}}\n',
        encoding="utf-8",
    )
    forget_saved_client_profile(state)
    settings = OrchestratorSettings(
        token="fleet-token-unique",
        start_loop=False,
        state_file=str(state),
        wallets={
            "XMR": "4AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            "RVN": "RAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            "ZANO": "ZxD5aoLDPTdcaRx4uCpyW4XiLfEXejepAVz8cSY2fwHNEiJNu6NmpBBDLGTJzCsUvn3acCVDVDPMV8yQXdPooAp338Se7AxeH",
        },
    )
    service = FleetService(settings)
    assert service.settings.wallets["XMR"].startswith("4A")
    assert service.settings.wallets["RVN"].startswith("RA")
    assert service.settings.wallets["ZANO"].startswith("Zx")
    assert service.settings.wifi_ssid == "Shed"
    assert service.settings.wifi_password == "password1"


def test_flash_plan_includes_wifi_without_putting_it_in_the_written_plan(tmp_path):
    key = tmp_path / "id.pub"
    key.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey solfleet-test\n", encoding="utf-8")
    out = tmp_path / "rig"
    build_plan(
        machine_id="rig-shed",
        hostname="rig-shed",
        orchestrator_url="http://192.168.1.20:8741",
        out=out,
        ssh_key=key,
        admin_user="solfleet",
        token="token",
        nominal_watts=180,
        wifi_ssid="Shed",
        wifi_password="password1",
    )
    user_data = (out / "user-data").read_text(encoding="utf-8")
    plan = (out / "FLASH_PLAN.md").read_text(encoding="utf-8")
    assert "Shed" in user_data
    assert "password1" in user_data
    assert "network-manager" in user_data
    assert "password1" not in plan
    assert (out / "payload" / "solfleet-wifi").is_file()
