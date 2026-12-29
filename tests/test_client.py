import stat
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


def test_client_applies_app_setup_and_stores_it_privately(tmp_path):
    wallet = "DevSolfleetXMRWallet0001"
    binary = tmp_path / "xmrig"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    secrets = tmp_path / "secrets" / "client.yaml"
    secrets.parent.mkdir()
    secrets.write_text("token: secret\n", encoding="utf-8")
    now = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)
    payload = _allow(now)
    payload["config"] = {
        "ready": True,
        "wallets": {"XMR": wallet, "RVN": "REPLACE_ME", "NOPE": "x" * 20},
        "pools": {"XMR": "pool.supportxmr.com:3333"},
        "reserve_cores": 2,
        "allow_concurrent_cpu_gpu": False,
        "cpu_enabled": True,
        "gpu_enabled": False,
        "poll_interval_seconds": 12,
    }
    transport = Transport(payload)
    supervisor = Supervisor()
    settings = _settings()
    settings.simulate = False
    settings.wallets = {}
    settings.secrets_file = str(secrets)
    settings.miner_binaries = {"xmrig": str(binary)}
    controller = Controller(settings, transport=transport, inventory=shed(), supervisor=supervisor, clock=lambda: now)
    assert controller.step() == "start"
    assert supervisor.choices == ["monero-randomx"]
    assert settings.wallets == {"XMR": wallet}
    assert settings.reserve_cores == 2
    assert settings.poll_interval_seconds == 12
    assert settings.gpu_enabled is False
    stored = secrets.read_text(encoding="utf-8")
    assert wallet in stored
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o600
    assert all(wallet not in str(report) for report in transport.reports)
    assert "token" not in transport.reports[-1]

    foreign = dict(payload)
    foreign["machine_id"] = "someone-else"
    foreign["config"] = {"ready": True, "wallets": {"XMR": "DifferentWalletAddress01"}, "pools": {"XMR": "pool.supportxmr.com:3333"}}
    transport.payload = foreign
    controller.step()
    assert settings.wallets == {"XMR": wallet}


def test_shutdown_asks_the_pc_to_wake_on_the_schedule(monkeypatch):
    now = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)
    started = []

    def fake_popen(command, *args, **kwargs):
        started.append(command)
        return None

    monkeypatch.setattr("solfleet.client.subprocess.Popen", fake_popen)
    settings = _settings()
    settings.allow_remote_shutdown = True
    settings.shutdown_command = ["sudo", "-n", "/usr/local/sbin/solfleet-shutdown"]
    transport = Transport(
        {
            "machine_id": "rig-a",
            "allowed": False,
            "reason": "Stop.",
            "shutdown_requested": True,
            "wake_after_seconds": 600,
        }
    )
    controller = Controller(
        settings,
        transport=transport,
        inventory=shed(),
        supervisor=Supervisor(),
        clock=lambda: now,
    )
    assert controller.step() == "shutdown"
    assert started == [["sudo", "-n", "/usr/local/sbin/solfleet-shutdown", "600"]]


def test_reboot_request_restarts_the_pc(monkeypatch):
    now = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)
    started = []

    def fake_popen(command, *args, **kwargs):
        started.append(command)
        return None

    monkeypatch.setattr("solfleet.client.subprocess.Popen", fake_popen)
    settings = _settings()
    settings.allow_remote_shutdown = True
    payload = _allow(now)
    payload["reboot_requested"] = True
    transport = Transport(payload)
    supervisor = Supervisor()
    supervisor.running = True
    controller = Controller(
        settings,
        transport=transport,
        inventory=shed(),
        supervisor=supervisor,
        clock=lambda: now,
    )
    assert controller.step() == "reboot"
    assert supervisor.running is False
    assert started == [["sudo", "-n", "/usr/local/sbin/solfleet-reboot"]]


def test_reboot_request_is_ignored_when_remote_power_is_disabled():
    now = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)
    payload = _allow(now)
    payload["reboot_requested"] = True
    controller = Controller(
        _settings(),
        transport=Transport(payload),
        inventory=shed(),
        supervisor=Supervisor(),
        clock=lambda: now,
    )
    assert controller.step() == "start"
    assert "not configured to reboot" in (controller.last_error or "")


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


def test_older_machine_yaml_launches_the_installed_srbminer(tmp_path, monkeypatch):
    from solfleet import client
    from solfleet.client import installed_miners, miner_binary

    binary = tmp_path / "SRBMiner-MULTI"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setitem(client.MINER_BINARIES, "srbminer", str(binary))
    settings = _settings()
    settings.simulate = False
    settings.miner_binaries = {
        "xmrig": "/usr/local/bin/xmrig",
        "lolminer": "/usr/local/bin/lolMiner",
    }
    assert miner_binary(settings, "srbminer") == str(binary)
    assert "srbminer" in installed_miners(settings)


def test_an_older_wildrig_path_launches_wildrig_multi():
    from solfleet.client import miner_binary

    settings = _settings()
    settings.miner_binaries = {"wildrig": "/usr/local/bin/wildrig-ng"}
    assert miner_binary(settings, "wildrig") == "/usr/local/bin/wildrig-multi"


def test_an_update_request_starts_the_controller_update(monkeypatch):
    import subprocess

    started = []
    real_popen = subprocess.Popen

    def fake_popen(argv, *args, **kwargs):
        if argv and argv[0] == "sudo":
            started.append(list(argv))
            return None
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr("solfleet.client.subprocess.Popen", fake_popen)
    now = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)
    payload = _allow(now)
    payload["update_requested"] = True
    payload["controller_version"] = "0.2.99"
    settings = _settings()
    settings.simulate = False
    controller = Controller(
        settings,
        transport=Transport(payload),
        inventory=shed(),
        supervisor=Supervisor(),
        clock=lambda: now,
    )
    controller.step()
    assert started == [["sudo", "-n", "/usr/local/sbin/solfleet-client-update"]]
    assert controller.last_error == "Updating the controller."


def test_missing_miner_binary_is_reported_instead_of_crashing():
    from solfleet.miners import MinerSupervisor
    from solfleet.models import WorkloadChoice

    choice = WorkloadChoice(
        workload_id="ravencoin-kawpow",
        coin="RVN",
        coin_name="Ravencoin",
        algorithm="KawPow",
        miner="srbminer",
        device_class="nvidia",
        hashrate=1,
        hashrate_unit="MH/s",
        score_usd_per_day=1,
        estimated_draw_watts=100,
        devices_label="GPU 0",
        using_default_estimate=True,
        reason="test",
        device_indices=[0],
    )
    error = MinerSupervisor().reconcile([choice], lambda _choice: ["srbminer-not-installed"])
    assert error is not None
    assert "Could not start srbminer" in error
