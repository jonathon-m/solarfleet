from __future__ import annotations

import logging
import shutil
import subprocess
import time
from pathlib import Path

import httpx

from solfleet import __version__
from solfleet.catalog import load_catalog
from solfleet.config import ClientSettings, utcnow
from solfleet.fixtures import load_fixture
from solfleet.hardware import (
    InventoryError,
    detect_hardware,
    read_cpu_temperature,
    read_gpu_temperatures,
    read_link,
    read_primary_mac,
    read_wol_mac,
)
from solfleet.miners import ZANO_NOT_MINING, MinerSupervisor, argv_for, waiting_detail
from solfleet.models import Inventory, Verdict
from solfleet.permission import evaluate_permission, next_action
from solfleet.provisioning import apply_client_setup
from solfleet.runtime_install import (
    amd_needs_pre_polaris_opencl,
    amd_runtime_ready,
    chosen_pre_polaris_runtime,
    pre_polaris_package_version,
    usable_pre_polaris_runtime,
)
from solfleet.wifi import ensure_client_wifi, push_from_config
from solfleet.randomx_pages import pages_failed
from solfleet.selection import select_workloads

logger = logging.getLogger("solfleet.client")

INSTALL_UNITS = {
    "runtime": "solfleet-runtime.service",
    "miners": "solfleet-miners.service",
    "update": "solfleet-update.service",
}


def install_states() -> dict[str, str]:
    """Report whether a boot-time install is running, failed, or finished."""
    states: dict[str, str] = {}
    for name, unit in INSTALL_UNITS.items():
        try:
            completed = subprocess.run(
                ["systemctl", "show", "-p", "ActiveState", "--value", unit],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
        active = (completed.stdout or "").strip()
        if active in {"activating", "reloading"}:
            states[name] = "running"
        elif active == "failed":
            states[name] = "failed"
        elif active:
            states[name] = "finished"
    return states


class HttpTransport:
    def __init__(self, settings: ClientSettings):
        self.settings = settings

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.settings.token}"}

    def fetch(self) -> tuple[bool, object]:
        url = self.settings.orchestrator_url.rstrip("/") + f"/api/v1/permission/{self.settings.machine_id}"
        try:
            response = httpx.get(url, headers=self._headers(), timeout=5)
        except httpx.HTTPError as exc:
            return False, exc.__class__.__name__
        if response.status_code != 200:
            return True, {
                "machine_id": self.settings.machine_id,
                "allowed": False,
                "reason": f"Orchestrator returned HTTP {response.status_code}.",
            }
        try:
            return True, response.json()
        except ValueError:
            return True, None

    def report(self, payload: dict) -> None:
        url = (
            self.settings.orchestrator_url.rstrip("/")
            + f"/api/v1/machines/{self.settings.machine_id}/status"
        )
        try:
            httpx.post(url, headers=self._headers(), json=payload, timeout=5)
        except httpx.HTTPError:
            logger.warning("status report did not reach the orchestrator")


MINER_BINARIES = {
    "xmrig": "/usr/local/bin/xmrig",
    "srbminer": "/usr/local/bin/SRBMiner-MULTI",
    "wildrig": "/usr/local/bin/wildrig-multi",
}


def miner_binary(settings: ClientSettings, name: str) -> str:
    """Return the miner path. An older machine.yaml may omit a miner added later."""
    configured = settings.miner_binaries.get(name)
    # 0.2.66 and earlier recorded WildRig NG. That build ran the R9 380 and submitted no shares.
    if name == "wildrig" and configured == "/usr/local/bin/wildrig-ng":
        configured = MINER_BINARIES["wildrig"]
    if configured:
        return configured
    default = MINER_BINARIES.get(name)
    if default and Path(default).is_file():
        return default
    found = shutil.which(Path(default).name if default else name)
    return found or default or name


def installed_miners(settings: ClientSettings) -> set[str]:
    if settings.simulate:
        return {"xmrig", "srbminer", "wildrig"}
    found: set[str] = set()
    for name in MINER_BINARIES:
        path = miner_binary(settings, name)
        if path and Path(path).exists() and os_access(path):
            found.add(name)
    return found


def os_access(path: str) -> bool:
    candidate = Path(path)
    return candidate.is_file() and os_executable(candidate)


def os_executable(path: Path) -> bool:
    return path.stat().st_mode & 0o111 != 0


class Controller:
    def __init__(
        self,
        settings: ClientSettings,
        transport: HttpTransport | None = None,
        inventory: Inventory | None = None,
        inventory_error: str | None = None,
        supervisor: MinerSupervisor | None = None,
        clock=utcnow,
    ):
        self.settings = settings
        self.transport = transport or HttpTransport(settings)
        self.clock = clock
        self.supervisor = supervisor or MinerSupervisor()
        self.catalog = load_catalog()
        self.installed = installed_miners(settings)
        self.inventory = inventory
        self.inventory_error = inventory_error
        self.selection = None
        self.verdict = Verdict.deny("No permission response yet.")
        self.state = "idle"
        self.last_error: str | None = inventory_error
        self._shutdown_sent = False
        self._reboot_sent = False
        self._pages_recovery_started = False
        self._clocks_raised = False
        self._clock_helper_repair = False
        self._update_started = False
        self._runtime_switch_for: str | None = None
        if self.inventory is None and self.inventory_error is None:
            self._load_inventory()
        self._inventory_locked = inventory is not None

    def _load_inventory(self) -> None:
        try:
            if self.settings.fixture:
                self.inventory = load_fixture(self.settings.fixture)
            else:
                self.inventory = detect_hardware()
            self.inventory_error = None
        except (InventoryError, KeyError, OSError) as exc:
            self.inventory = None
            self.inventory_error = str(exc)
            self.last_error = str(exc)

    def _refresh_inventory(self) -> None:
        previous = self.inventory
        previous_error = self.inventory_error
        self._load_inventory()
        if self.inventory is None and previous is not None:
            self.inventory = previous
            self.inventory_error = previous_error

    def _temps(self) -> tuple[float | None, list[float]]:
        if self.settings.simulate:
            cpu = 58.0
            gpus = [67.0 for gpu in (self.inventory.gpus if self.inventory else [])]
            return cpu, gpus
        try:
            return read_cpu_temperature(), read_gpu_temperatures()
        except OSError:
            logger.warning("could not read temperatures")
            return None, []

    def _argv(self, choice):
        binary = miner_binary(self.settings, choice.miner)
        return argv_for(
            choice,
            simulate=self.settings.simulate,
            binary=binary,
            pool=self.settings.pools.get(choice.coin, ""),
            wallet=self.settings.wallets.get(choice.coin, ""),
            worker=self.settings.machine_id,
        )

    def _select(self, power_limit: float | None):
        assert self.inventory is not None
        return select_workloads(
            self.inventory,
            self.catalog,
            installed_miners=self.installed,
            wallets=self.settings.wallets,
            require_wallets=not self.settings.simulate,
            allow_concurrent=self.settings.allow_concurrent_cpu_gpu,
            cpu_enabled=self.settings.cpu_enabled,
            gpu_enabled=self.settings.gpu_enabled,
            reserve_cores=self.settings.reserve_cores,
            power_limit_watts=power_limit,
        )

    def step(self) -> str:
        now = self.clock()
        if not self.settings.simulate and not self.settings.fixture:
            self.installed = installed_miners(self.settings)
            if not self._inventory_locked:
                self._refresh_inventory()
        if self.inventory is not None:
            self.transport.report(self.status())
        ok, payload = self.transport.fetch()
        if not ok:
            self.verdict = Verdict.deny(f"Lost contact with the orchestrator ({payload}).")
        else:
            self.verdict = evaluate_permission(payload, machine_id=self.settings.machine_id, now=now)
            try:
                note = apply_client_setup(self.settings, payload)
            except ValueError:
                logger.warning("orchestrator setup was rejected")
                note = None
            if note:
                logger.info(note)
            if self._maybe_switch_opencl_runtime():
                self._refresh_inventory()
            try:
                push_from_config(self.settings, payload)
            except ValueError:
                logger.warning("orchestrator Wi-Fi setup was rejected")
            if isinstance(payload, dict):
                self._maybe_update(payload)
                if payload.get("reboot_requested") is True and self.settings.allow_remote_shutdown:
                    self.supervisor.stop_all()
                    if not self.supervisor.any_running():
                        self._reboot()
                    self.state = "idle"
                    self.last_error = "Rebooting."
                    self.transport.report(self.status())
                    return "reboot"
                if payload.get("reboot_requested") is True:
                    self.last_error = "Reboot was requested. This controller is not configured to reboot."
        if not self.settings.simulate and not self.settings.fixture:
            ensure_client_wifi(self.settings)

        if self.inventory is None:
            self.supervisor.stop_all()
            self.state = "error"
            self.last_error = self.inventory_error
            self.transport.report(self.status())
            return "hold"

        self._cpu_temp, self._gpu_temps = self._temps()

        limit = self.verdict.power_limit_watts if self.verdict.allowed else None
        self.selection = self._select(limit)
        action = next_action(
            verdict=self.verdict,
            miners_running=self.supervisor.any_running(),
            now=now,
        )
        if action in {"stop", "shutdown"}:
            self.supervisor.stop_all()
            self._restore_gpu_clocks()
        if action == "shutdown" and not self.supervisor.any_running():
            self._shutdown()
            self.state = "idle"
        elif action == "start":
            clock_error = self._raise_gpu_clocks()
            launch_error = self.supervisor.reconcile(self.selection.chosen, self._argv)
            if self._recover_1gb_pages():
                launch_error = self.supervisor.reconcile(self.selection.chosen, self._argv)
            self.last_error = launch_error or clock_error or self._unreported_reason()
            self.state = "mining" if self.supervisor.any_running() else "idle"
        else:
            self.state = "idle"
            self.last_error = None
            self._restore_gpu_clocks()

        if self.inventory_error:
            self.state = "error"
            self.last_error = self.inventory_error
        if self._update_started:
            self.last_error = "Updating the controller."
        if (
            isinstance(payload, dict)
            and payload.get("reboot_requested") is True
            and not self.settings.allow_remote_shutdown
        ):
            self.last_error = "Reboot was requested. This controller is not configured to reboot."
        self.transport.report(self.status())
        return action

    def _maybe_update(self, payload: dict) -> None:
        if self.settings.simulate or self.settings.fixture or self._update_started:
            return
        if payload.get("update_requested") is not True:
            return
        remote = payload.get("controller_version")
        if not isinstance(remote, str) or remote.strip() == __version__:
            return
        self._update_started = True
        self.last_error = "Updating the controller."
        self.transport.report(self.status())
        try:
            subprocess.Popen(
                ["sudo", "-n", "/usr/local/sbin/solfleet-client-update"],
                start_new_session=True,
            )
        except OSError as exc:
            self._update_started = False
            self.last_error = f"Could not start the controller update: {exc}"
            logger.warning("controller update did not start: %s", exc)

    def _unreported_reason(self) -> str | None:
        waiting = []
        miners = getattr(self.supervisor, "miners", {})
        reported = {
            item.get("id"): item
            for item in self.supervisor.snapshots()
        }
        for miner in miners.values():
            if not miner.running:
                continue
            row = reported.get(miner.choice.workload_id) or {}
            if row.get("detail") == ZANO_NOT_MINING:
                waiting.append(ZANO_NOT_MINING)
                continue
            if row.get("hashrate") is None:
                detail = waiting_detail(miner._problem, miner._last_line)
                name = miner.choice.coin_name
                waiting.append(f"{name} has not reported a rate. {detail}")
        return " ".join(waiting) or None

    def _raise_gpu_clocks(self) -> str | None:
        if self.settings.simulate or self.settings.fixture:
            return None
        chosen = self.selection.chosen if self.selection else []
        if not any(choice.miner in {"wildrig", "srbminer"} for choice in chosen):
            return None
        missing = self._install_clock_helper()
        if missing:
            return missing
        try:
            result = subprocess.run(
                ["sudo", "-n", "/usr/local/sbin/solfleet-gpu-clocks", "raise"],
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError as exc:
            return f"Could not raise the GPU clocks: {exc}"
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "the clock helper failed").strip()
            return f"Could not raise the GPU clocks. {detail}"
        self._clocks_raised = True
        return None

    def _install_clock_helper(self) -> str | None:
        helper = Path("/usr/local/sbin/solfleet-gpu-clocks")
        if helper.is_file():
            return None
        if self._clock_helper_repair:
            return "The GPU clock helper is not installed."
        self._clock_helper_repair = True
        logger.info("GPU clock helper is missing. Installing it from the controller update.")
        try:
            subprocess.run(
                ["sudo", "-n", "/usr/local/sbin/solfleet-client-update"],
                check=False,
                timeout=180,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"Could not install the GPU clock helper: {exc}"
        if helper.is_file():
            return None
        return "The GPU clock helper is not installed."

    def _restore_gpu_clocks(self) -> None:
        if not self._clocks_raised or self.settings.simulate or self.settings.fixture:
            return
        try:
            subprocess.run(
                ["sudo", "-n", "/usr/local/sbin/solfleet-gpu-clocks", "restore"],
                check=False,
            )
        except OSError as exc:
            logger.warning("GPU clocks were not returned to automatic: %s", exc)
        self._clocks_raised = False

    def _recover_1gb_pages(self) -> bool:
        if self.settings.simulate or self.settings.fixture or self._pages_recovery_started:
            return False
        logs = self.supervisor.logs() if hasattr(self.supervisor, "logs") else []
        lines = [line for row in logs for line in row.get("lines") or []]
        if not pages_failed(lines):
            return False
        self._pages_recovery_started = True
        logger.info("RandomX 1 GB pages failed. Trying one recovery reboot.")
        self.supervisor.stop_all()
        try:
            subprocess.run(
                ["sudo", "-n", "/usr/local/sbin/solfleet-randomx-recover"],
                check=False,
            )
        except OSError as exc:
            logger.warning("RandomX page recovery did not start: %s", exc)
        return True

    def _reboot(self) -> None:
        if self._reboot_sent:
            return
        logger.info("rebooting because the dashboard asked")
        subprocess.Popen(["sudo", "-n", "/usr/local/sbin/solfleet-reboot"])
        self._reboot_sent = True

    def _shutdown(self) -> None:
        if self._shutdown_sent:
            return
        if not self.settings.allow_remote_shutdown or not self.settings.shutdown_command:
            logger.info("shutdown requested; this machine is not configured to power off")
            self.last_error = "Shutdown was requested. This controller is not configured to power off."
            return
        logger.info("powering off because mining permission was withdrawn")
        command = list(self.settings.shutdown_command)
        if command and str(command[-1]).endswith("solfleet-shutdown"):
            seconds = self.verdict.wake_after_seconds or 900
            command.append(str(int(seconds)))
        subprocess.Popen(command)
        self._shutdown_sent = True

    def status(self) -> dict:
        hardware = self.inventory.summary() if self.inventory else "unknown"
        summary = self.selection.summary if self.selection else (self.inventory_error or "No selection yet.")
        notes = self.selection.notes[:40] if self.selection else []
        healthy = self.inventory_error is None and self.state != "error"
        return {
            "machine_id": self.settings.machine_id,
            "name": self.settings.name,
            "state": self.state,
            "simulated": self.settings.simulate,
            "controller_healthy": healthy,
            "error": self.last_error,
            "controller_version": __version__,
            "hardware_summary": hardware,
            "selection_summary": summary,
            "selection_notes": notes,
            "workloads": self.supervisor.snapshots(),
            "miner_logs": self.supervisor.logs() if hasattr(self.supervisor, "logs") else [],
            "temps": {
                "cpu_c": getattr(self, "_cpu_temp", None),
                "gpus": getattr(self, "_gpu_temps", []),
            },
            "nominal_watts": self.settings.nominal_watts,
            "mac": self._reported_mac(),
            "wol_mac": self._reported_wol_mac(),
            "link": self._reported_link(),
            "hardware": self._hardware_report(),
            "amd_opencl_runtime": self._reported_opencl_runtime(),
            "permission_allowed": self.verdict.allowed,
            "permission_reason": self.verdict.reason,
            "installs": {} if self.settings.simulate or self.settings.fixture else install_states(),
        }

    def _reported_mac(self) -> str | None:
        if self.settings.mac:
            return self.settings.mac
        if self.settings.simulate or self.settings.fixture:
            return None
        return read_primary_mac()

    def _reported_wol_mac(self) -> str | None:
        if self.settings.simulate or self.settings.fixture:
            return None
        return read_wol_mac()

    def _reported_link(self) -> str | None:
        if self.settings.simulate or self.settings.fixture:
            return None
        return read_link()

    def _reported_opencl_runtime(self) -> str | None:
        if self.settings.simulate or self.settings.fixture:
            return None
        try:
            lspci = subprocess.run(["lspci"], capture_output=True, text=True, check=False, timeout=8).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        if not amd_needs_pre_polaris_opencl(lspci or ""):
            return None
        version = pre_polaris_package_version(
            lambda argv: subprocess.run(argv, capture_output=True, text=True, check=False).stdout or ""
        )
        return version.strip() or None

    def _maybe_switch_opencl_runtime(self) -> bool:
        """Install the OpenCL runtime chosen in the app when this PC has an older Radeon card."""
        if self.settings.simulate or self.settings.fixture:
            return False
        wanted = usable_pre_polaris_runtime(getattr(self.settings, "amd_opencl_runtime", "")) or chosen_pre_polaris_runtime()
        try:
            lspci = subprocess.run(["lspci"], capture_output=True, text=True, check=False, timeout=8).stdout or ""
            clinfo = subprocess.run(["clinfo"], capture_output=True, text=True, check=False, timeout=20).stdout or ""
        except (OSError, subprocess.TimeoutExpired):
            return False
        if not amd_needs_pre_polaris_opencl(lspci):
            return False
        version = pre_polaris_package_version(
            lambda argv: subprocess.run(argv, capture_output=True, text=True, check=False).stdout or "",
            wanted,
        )
        if amd_runtime_ready(lspci, clinfo, "", version, wanted):
            self._runtime_switch_for = None
            return False
        if self._runtime_switch_for == wanted:
            return False
        self._runtime_switch_for = wanted
        self.supervisor.stop_all()
        self.last_error = f"Installing the {wanted} OpenCL runtime."
        self.transport.report(self.status())
        try:
            result = subprocess.run(
                ["sudo", "-n", "/usr/local/sbin/solfleet-install-runtime"],
                check=False,
                capture_output=True,
                text=True,
                timeout=900,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.last_error = f"Could not install the {wanted} OpenCL runtime: {exc}"
            logger.warning("OpenCL runtime install did not finish: %s", exc)
            return True
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "the runtime installer failed").strip()
            self.last_error = f"Could not install the {wanted} OpenCL runtime. {detail}"
            logger.warning("OpenCL runtime install failed: %s", detail)
        return True

    def _hardware_report(self) -> dict | None:
        if self.inventory is None:
            return None
        return {
            "cpu": True,
            "gpus": [
                {"vendor": gpu.vendor, "runtime_ok": gpu.runtime_ok, "memory_mb": gpu.memory_mb}
                for gpu in self.inventory.gpus
                if gpu.vendor in {"nvidia", "amd"}
            ],
        }

    def run(self) -> None:
        logger.info("controller started for %s; mining stays off until a lease arrives", self.settings.machine_id)
        while True:
            try:
                self.step()
            except Exception:
                logger.exception("controller step failed; stopping miners")
                self.supervisor.stop_all()
                self.state = "error"
                self.last_error = "Controller step failed. Miners were stopped."
                try:
                    self.transport.report(self.status())
                except Exception:
                    logger.warning("could not report the controller error")
            wait = max(1.0, float(self.settings.poll_interval_seconds))
            deadline = self.verdict.lease_expires_at if self.verdict.allowed else None
            slept = 0.0
            while slept < wait:
                if deadline is not None and utcnow() >= deadline:
                    break
                time.sleep(min(1.0, wait - slept))
                slept += 1.0
