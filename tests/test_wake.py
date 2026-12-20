from solfleet.service import WAKE_RETRY_SECONDS, WAKE_TIMEOUT_SECONDS, FleetService
from solfleet.config import OrchestratorSettings


def _service(tmp_path):
    settings = OrchestratorSettings(
        token="fleet-token-unique",
        demo_mode=False,
        allow_manual_readings=True,
        start_loop=False,
        state_file=str(tmp_path / "state.json"),
        wol_dry_run=True,
    )
    return FleetService(settings)


def _packets(service):
    return [event for event in service.events if "Wake-on-LAN packet" in event["message"]]


def test_wake_button_retries_then_times_out(tmp_path):
    service = _service(tmp_path)
    service.register("rig-live", name="Rig", mac="02:00:00:00:00:09")
    service.set_mining_allowed(False)
    service.wake("rig-live")
    started = service._wol_at["rig-live"]
    assert len(_packets(service)) == 1

    service.tick(started + WAKE_RETRY_SECONDS - 1)
    assert len(_packets(service)) == 1

    service.tick(started + WAKE_RETRY_SECONDS)
    assert len(_packets(service)) == 2

    service.tick(started + WAKE_TIMEOUT_SECONDS)
    assert any("timed out" in event["message"] for event in service.events)
    sent = len(_packets(service))
    service.tick(started + WAKE_TIMEOUT_SECONDS + WAKE_RETRY_SECONDS)
    assert len(_packets(service)) == sent

    service.wake("rig-live")
    assert len(_packets(service)) == sent + 1


def test_automatic_wake_stops_after_the_timeout(tmp_path):
    service = _service(tmp_path)
    machine = service.register("rig-live", name="Rig", mac="02:00:00:00:00:09")
    machine.override = "allow"
    service.tick(1_000)
    assert len(_packets(service)) == 1

    service.tick(1_000 + WAKE_RETRY_SECONDS)
    assert len(_packets(service)) == 2

    service.tick(1_000 + WAKE_TIMEOUT_SECONDS)
    assert any("timed out" in event["message"] for event in service.events)
    sent = len(_packets(service))
    service.tick(1_000 + WAKE_TIMEOUT_SECONDS + 90)
    assert len(_packets(service)) == sent

    machine.override = "deny"
    service.tick(1_000 + WAKE_TIMEOUT_SECONDS + 120)
    machine.override = "allow"
    service.tick(1_000 + WAKE_TIMEOUT_SECONDS + 121)
    assert len(_packets(service)) == sent + 1
