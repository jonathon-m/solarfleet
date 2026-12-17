from datetime import datetime, timedelta, timezone

from solfleet.client import Controller
from solfleet.config import ClientSettings
from solfleet.fixtures import shed


class Transport:
    def __init__(self, payload):
        self.payload = payload
        self.reports = []
        self.ok = True

    def fetch(self):
        if not self.ok:
            return False, "ConnectError"
        return True, self.payload

    def report(self, payload):
        self.reports.append(payload)


class Supervisor:
    def __init__(self):
        self.running = False
        self.choices = []
        self.stops = 0

    def any_running(self):
        return self.running

    def stop_all(self):
        self.running = False
        self.stops += 1

    def reconcile(self, choices, _builder):
        self.choices = [choice.workload_id for choice in choices]
        self.running = bool(choices)
        return None

    def snapshots(self):
        return []


def _settings():
    return ClientSettings(
        machine_id="rig-a",
        name="A",
        orchestrator_url="http://127.0.0.1:8741",
        token="secret",
        simulate=True,
        allow_remote_shutdown=False,
    )


def _allow(now):
    return {
        "machine_id": "rig-a",
        "allowed": True,
        "lease_expires_at": (now + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reason": "Surplus is available.",
        "power_limit_watts": 200,
    }


def test_client_mines_only_with_a_lease_and_stops_when_contact_is_lost():
    now = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)
    transport = Transport(_allow(now))
    supervisor = Supervisor()
    controller = Controller(
        _settings(),
        transport=transport,
        inventory=shed(),
        supervisor=supervisor,
        clock=lambda: now,
    )
    assert controller.step() == "start"
    assert "monero-randomx" in supervisor.choices
    assert supervisor.running is True
    assert transport.reports[-1]["state"] == "mining"
    assert "token" not in transport.reports[-1]
    assert "wallet" not in transport.reports[-1]

    transport.payload = {"machine_id": "rig-a", "allowed": False, "reason": "Night."}
    assert controller.step() == "stop"
    assert supervisor.running is False

    supervisor.running = True
    transport.ok = False
    assert controller.step() == "stop"
    assert supervisor.running is False
    assert "Lost contact" in controller.verdict.reason


def test_client_does_not_power_off_when_shutdown_is_disabled():
    now = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)
    transport = Transport(
        {"machine_id": "rig-a", "allowed": False, "reason": "Stop.", "shutdown_requested": True}
    )
    controller = Controller(
        _settings(),
        transport=transport,
        inventory=shed(),
        supervisor=Supervisor(),
        clock=lambda: now,
    )
    assert controller.step() == "shutdown"
    assert "not configured to power off" in (controller.last_error or "")
