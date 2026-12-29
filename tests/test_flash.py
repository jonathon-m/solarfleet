import stat
from pathlib import Path

from solfleet.flash import build_plan, stage_addon


def test_flash_plan_keeps_secrets_out_of_the_installer(tmp_path):
    key = tmp_path / "id.pub"
    key.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey solfleet-test\n", encoding="utf-8")
    out = tmp_path / "rig"
    token = "super-secret-fleet-token"
    build_plan(
        machine_id="rig-shed",
        hostname="rig-shed",
        orchestrator_url="http://192.168.1.20:8741",
        out=out,
        ssh_key=key,
        admin_user="solfleet",
        token=token,
        nominal_watts=180,
    )
    plan = (out / "FLASH_PLAN.md").read_text(encoding="utf-8")
    user_data = (out / "user-data").read_text(encoding="utf-8")
    secrets = (out / "payload" / "secrets.yaml").read_text(encoding="utf-8")
    password = (out / "initial-admin-password.txt").read_text(encoding="utf-8")
    assert "erases the target disk" in plan
    assert token not in plan
    assert token not in user_data
    assert token in secrets
    assert "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey" in user_data
    assert "allow-pw: false" in user_data
    assert "rig-shed" in user_data
    assert "username: solfleet" in user_data
    assert "username: admin" not in user_data
    assert "username: solfleet" in password
    assert "password: solfleet" in password
    assert "password: solfleet" not in user_data
    assert "$6$" in user_data
    assert stat.S_IMODE((out / "payload" / "secrets.yaml").stat().st_mode) == 0o600
    sudoers = (out / "payload" / "sudoers").read_text(encoding="utf-8")
    assert "solfleet-shutdown" in sudoers
    assert "solfleet-reboot" in sudoers
    assert "solfleet-randomx-recover" in sudoers
    assert "solfleet-client-update" in sudoers
    assert "solfleet-gpu-clocks" in sudoers
    assert "solfleet-install-runtime" in sudoers
    unit = (out / "payload" / "solfleet-miner.service").read_text(encoding="utf-8")
    assert "User=ssmf" in unit
    assert "Restart=always" in unit
    assert "LimitMEMLOCK=infinity" in unit
    assert "AmbientCapabilities=CAP_IPC_LOCK CAP_SYS_RAWIO" in unit
    assert "CapabilityBoundingSet" not in unit
    provision = (out / "payload" / "provision.sh").read_text(encoding="utf-8")
    installer = (out / "payload" / "solfleet-install-miners").read_text(encoding="utf-8")
    miners = (out / "payload" / "solfleet-miners.service").read_text(encoding="utf-8")
    assert "/usr/local/sbin/solfleet-install-miners" in provision
    assert "/opt/solfleet/venv/bin/solfleet" in provision
    assert "/usr/local/sbin/solfleet-install-runtime" in provision
    assert "/usr/local/sbin/solfleet-tune-randomx" in provision
    assert "/usr/local/sbin/solfleet-ignore-lid" in provision
    assert provision.index("/usr/local/sbin/solfleet-tune-randomx") < provision.index(
        "systemctl restart solfleet-miner.service"
    )
    tune = (out / "payload" / "solfleet-tune-randomx").read_text(encoding="utf-8")
    assert "solfleet.randomx_tune" in tune
    msr = (out / "payload" / "20-solfleet-msr.rules").read_text(encoding="utf-8")
    assert 'GROUP="ssmf"' in msr
    assert provision.index("systemctl restart solfleet-miner.service") < provision.index(
        "/usr/local/sbin/solfleet-install-runtime || true"
    )
    assert "solfleet.miner_install" in installer
    shutdown = (out / "payload" / "solfleet-shutdown").read_text(encoding="utf-8")
    assert "rtcwake -m no -s" in shutdown
    wol = (out / "payload" / "solfleet-wol").read_text(encoding="utf-8")
    assert "802-3-ethernet.wake-on-lan magic" in wol
    assert "nmcli" in wol
    runtime = (out / "payload" / "solfleet-install-runtime").read_text(encoding="utf-8")
    assert "solfleet.runtime_install" in runtime
    assert "Before=solfleet-miner.service" not in miners
    assert "solfleet-runtime.service" not in unit
    assert "solfleet-miners.service" not in unit
    assert "checks their checksums" in plan
    assert stat.S_IMODE((out / "payload" / "solfleet-install-miners").stat().st_mode) == 0o755


def test_flash_plan_rejects_the_reserved_admin_username(tmp_path):
    out = tmp_path / "rig"
    try:
        build_plan(
            machine_id="rig-shed",
            hostname="rig-shed",
            orchestrator_url="http://192.168.1.20:8741",
            out=out,
            ssh_key=None,
            admin_user="admin",
            token="token",
            nominal_watts=180,
        )
    except ValueError as exc:
        assert "admin" in str(exc)
    else:
        raise AssertionError("admin should be rejected")


def test_repository_is_a_home_assistant_addon():
    repo = Path(__file__).resolve().parents[1]
    configs = [
        path
        for path in repo.rglob("config.yaml")
        if not any(part in {".venv", "dist", "build"} for part in path.parts)
    ]
    assert configs == [repo / "config.yaml"]
    text = (repo / "repository.yaml").read_text(encoding="utf-8")
    assert "name:" in text
    dockerfile = (repo / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY src" in dockerfile
    assert (repo / "src" / "solfleet" / "cli.py").is_file()
    assert (repo / "run.sh").is_file()
    assert 'version: "0.2.79"' in (repo / "config.yaml").read_text(encoding="utf-8")


def test_stage_addon_is_buildable(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    out = tmp_path / "addon"
    stage_addon(repo, out)
    assert (out / "config.yaml").exists()
    assert (out / "Dockerfile").exists()
    assert (out / "src" / "solfleet" / "cli.py").exists()
    assert (out / "src" / "solfleet" / "data" / "catalog.json").exists()
    assert "Solfleet" in (out / "README.md").read_text(encoding="utf-8")
    assert "host_network: true" in (out / "config.yaml").read_text(encoding="utf-8")
