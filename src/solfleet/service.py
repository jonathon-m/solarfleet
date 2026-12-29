from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import httpx

from solfleet import __version__
from solfleet.balances import BalanceCache, publish_home_assistant
from solfleet.catalog import load_catalog
from solfleet.config import OrchestratorSettings, iso, utcnow
from solfleet.fixtures import garage, loft, shed
from solfleet.policy import MiningFlagPolicy, flag_from_state
from solfleet.provisioning import (
    assign_config,
    describe_setup,
    parse_devices,
    profile_from_settings,
    public_client_setup,
    restore_profile,
    update_profile,
)
from solfleet.miners import (
    ZANO_NOT_MINING,
    allocator_abort,
    routine_miner_line,
    wildrig_zano_without_share,
    zano_rate_is_real,
)
from solfleet.selection import select_workloads
from solfleet.wol import canonical_mac, send_magic_packet

WAKE_RETRY_SECONDS = 30
WAKE_TIMEOUT_SECONDS = 180

logger = logging.getLogger("solfleet.orchestrator")

MACHINE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
EARN_WINDOW_SECONDS = 24 * 3600
EARN_MAX_GAP_SECONDS = 5
HASH_SCALE = {"H/s": 1.0, "kH/s": 1e3, "MH/s": 1e6, "GH/s": 1e9, "TH/s": 1e12}
# SRBMiner reports Zano in MH/s. The dashboard adds rates only when the coin
# and the unit match, so a real Zano rate is shown in kH/s.
ZANO_KH = {"H/s": 0.001, "kH/s": 1.0, "MH/s": 1e3}


@dataclass
class Readings:
    mining_allowed: bool | None
    sensor: str | None
    state: str | None
    source: str


@dataclass
class Eval:
    allowed: bool
    reason: str
    shutdown: bool


@dataclass
class Machine:
    machine_id: str
    name: str
    mac: str | None = None
    broadcast: str = "255.255.255.255"
    port: int = 9
    priority: int = 0
    nominal_watts: float = 0
    override: str = "follow"
    wake_on_permit: bool = True
    origin: str = "client"
    force_offline: bool = False
    last_seen: object = None
    payload: dict | None = None
    projection: dict | None = None
    temps: dict | None = None
    shutdown_armed_at: float | None = None
    shutdown_forced: bool = False
    last_allowed: bool | None = None
    last_presence: str | None = None
    devices: dict | None = None
    link: str | None = None
    update_requested: bool = False
    update_requested_at: float | None = None
    reboot_requested: bool = False
    reboot_requested_at: float | None = None


class FleetService:
    def __init__(self, settings: OrchestratorSettings):
        self.settings = settings
        self.catalog = load_catalog()
        self.policy = MiningFlagPolicy()
        self.machines: dict[str, Machine] = {}
        self.removed: set[str] = set()
        self.events: list[dict] = []
        self.samples: list[dict] = []
        self.earn_samples: list[dict] = []
        self._earn_saved_at = 0.0
        self.readings = Readings(None, None, None, "unconfigured")
        self.manual_flag: bool | None = True if settings.demo_mode else None
        self._seen_policy = False
        self._last_allowed = False
        self._wol_at: dict[str, float] = {}
        self._wol_until: dict[str, float] = {}
        self._wol_operator: set[str] = set()
        self._wol_gave_up: set[str] = set()
        self._ha_cache: Readings | None = None
        self._ha_cache_at = 0.0
        self._load()
        self._load_earnings()
        if settings.demo_mode:
            self._seed_demo()
        self.log("Solfleet orchestrator is up.")
        self._balances = BalanceCache()
        self._balance_stop = threading.Event()
        if settings.start_loop:
            threading.Thread(target=self._balance_loop, name="solfleet-balances", daemon=True).start()

    def _advertise(self) -> str:
        from solfleet.flash import advertise_url

        try:
            return advertise_url(self.settings.listen_port)
        except ValueError:
            return ""

    def log(self, message: str, level: str = "info") -> None:
        self.events.append({"t": iso(utcnow()), "level": level, "message": message})
        del self.events[:-200]
        logger.info(message)

    def tick(self, now_m: float | None = None) -> None:
        now_m = time.monotonic() if now_m is None else now_m
        self._refresh_readings()
        self.policy.update(
            self.readings.mining_allowed,
            sensor=self.readings.sensor,
            state=self.readings.state,
        )
        self._mark_demo_seen()
        self._update_shutdown_timers(now_m)
        self._finish_forced_shutdowns()
        self._maybe_wake(now_m)
        self._record_sample()
        self._record_earnings()
        self._log_policy()
        self._log_presence()

    def refresh_balances(self, force: bool = False) -> None:
        self._balances.refresh(self.settings, force=force, publish=publish_home_assistant)

    def _balance_loop(self) -> None:
        while not self._balance_stop.is_set():
            try:
                self.refresh_balances(force=True)
            except Exception:
                logger.warning("balance refresh failed", exc_info=True)
            self._balance_stop.wait(120)

    def run_forever(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:
                logger.exception("orchestrator tick failed")
            time.sleep(1)

    def set_mining_allowed(self, allowed: bool) -> None:
        if not (self.settings.demo_mode or self.settings.allow_manual_readings):
            raise PermissionError("The mining flag comes from the Home Assistant sensor.")
        self.manual_flag = bool(allowed)
        self.log("Mining flag set by hand: " + ("on." if allowed else "off."))

    def update_thresholds(self, data: dict) -> None:
        settings = self.settings
        if "idle_before_shutdown_seconds" in data:
            settings.idle_before_shutdown_seconds = float(data["idle_before_shutdown_seconds"])
        if "wake_after_seconds" in data:
            seconds = int(data["wake_after_seconds"])
            if seconds < 60 or seconds > 86400:
                raise ValueError("Wake delay must be from 60 to 86400 seconds.")
            settings.wake_after_seconds = seconds
        self.log("Shutdown settings updated.")

    def update_client_setup(self, data: dict) -> None:
        update_profile(self.settings, data)
        self._save()
        self.log("Client setup updated. Discovered machines pick it up on their next check-in.")

    def register(self, machine_id: str, **fields) -> Machine:
        if MACHINE_ID.fullmatch(machine_id) is None:
            raise ValueError("Machine id must be a short lowercase name.")
        machine = self.machines.get(machine_id)
        if machine is None:
            machine = Machine(machine_id=machine_id, name=fields.get("name") or machine_id)
            self.machines[machine_id] = machine
            self.removed.discard(machine_id)
            self.log(f"Machine {machine.name} joined the fleet.")
        for key in ("name", "mac", "broadcast", "priority", "nominal_watts", "wake_on_permit", "origin"):
            if key in fields and fields[key] is not None:
                setattr(machine, key, fields[key])
        if "port" in fields and fields["port"] is not None:
            machine.port = int(fields["port"])
        self._save()
        return machine

    def allow_rejoin(self, machine_id: str) -> None:
        """Let a removed machine join again on its next check-in. Do not create the record yet."""
        if MACHINE_ID.fullmatch(machine_id) is None:
            raise ValueError("Machine id must be a short lowercase name.")
        if machine_id in self.removed:
            self.removed.discard(machine_id)
            self._save()

    def remove(self, machine_id: str) -> None:
        if MACHINE_ID.fullmatch(machine_id) is None:
            raise ValueError("Machine id must be a short lowercase name.")
        machine = self._require(machine_id)
        del self.machines[machine_id]
        self.removed.add(machine_id)
        self._save()
        self.log(f"{machine.name} was removed from the fleet.")

    def set_override(self, machine_id: str, mode: str) -> None:
        if mode not in {"follow", "allow", "deny"}:
            raise ValueError("Override must be follow, allow, or deny.")
        machine = self._require(machine_id)
        machine.override = mode
        machine.shutdown_forced = False
        self._save()
        self.log(f"{machine.name} is set to {mode}.")

    def wake(self, machine_id: str) -> None:
        machine = self._require(machine_id)
        if machine.link == "wifi":
            raise ValueError("This machine is on Wi-Fi, so Wake-on-LAN is not used.")
        if not machine.mac:
            raise ValueError("This machine has no MAC address, so it cannot be woken.")
        self._begin_wake(machine, time.monotonic(), operator=True)
        if machine.origin == "demo":
            machine.force_offline = False
            machine.last_seen = utcnow()

    def request_shutdown(self, machine_id: str) -> None:
        machine = self._require(machine_id)
        machine.override = "deny"
        machine.shutdown_forced = True
        machine.reboot_requested = False
        self._save()
        self.log(f"Shutdown requested for {machine.name}. Mining permission is held off.")

    def request_reboot(self, machine_id: str) -> None:
        machine = self._require(machine_id)
        if machine.origin == "demo":
            raise ValueError("A projected machine cannot reboot.")
        if not self._online(machine):
            raise ValueError("This PC is offline, so it cannot reboot.")
        machine.reboot_requested = True
        machine.reboot_requested_at = time.monotonic()
        self._save()
        self.log(f"Reboot requested for {machine.name}.")

    def request_update(self, machine_id: str) -> None:
        machine = self._require(machine_id)
        if machine.origin == "demo":
            raise ValueError("A projected machine has no controller to update.")
        if not self._online(machine):
            raise ValueError("This PC is offline, so it cannot update.")
        version = (machine.payload or {}).get("controller_version")
        if isinstance(version, str) and version.strip() == __version__:
            raise ValueError("This PC already has the current controller.")
        machine.update_requested = True
        machine.update_requested_at = time.monotonic()
        self._save()
        self.log(f"Controller update requested for {machine.name}.")

    def ingest_status(self, machine_id: str, payload: dict) -> None:
        if not isinstance(payload, dict):
            raise ValueError("Status must be an object.")
        if payload.get("machine_id") not in (None, machine_id):
            raise ValueError("Status machine id does not match the URL.")
        if machine_id in self.removed:
            raise ValueError("This machine was removed from the fleet.")
        machine = self.machines.get(machine_id)
        if machine is None:
            machine = self.register(machine_id, name=str(payload.get("name") or machine_id), origin="client")
        elif machine.origin == "demo":
            machine.origin = "client"
            machine.force_offline = False
            self._save()
        if not self._online(machine):
            machine.shutdown_forced = False
            machine.reboot_requested = False
            if machine.override != "follow":
                machine.override = "follow"
                self._save()
        machine.last_seen = utcnow()
        machine.payload = payload
        name = payload.get("name")
        if isinstance(name, str) and name.strip():
            machine.name = name.strip()[:60]
        nominal = payload.get("nominal_watts")
        if isinstance(nominal, (int, float)) and not isinstance(nominal, bool) and nominal > 0:
            machine.nominal_watts = float(nominal)
        reported_link = payload.get("link")
        if reported_link in {"wired", "wifi"}:
            machine.link = reported_link
        reported_wol = payload.get("wol_mac")
        reported_mac = payload.get("mac")
        if isinstance(reported_wol, str) and reported_wol.strip():
            self._remember_mac(machine, reported_wol, replace=True)
        elif machine.link == "wired" and isinstance(reported_mac, str) and reported_mac.strip():
            self._remember_mac(machine, reported_mac, replace=True)
        elif isinstance(reported_mac, str) and reported_mac.strip():
            self._remember_mac(machine, reported_mac, replace=False)
        reported_version = payload.get("controller_version")
        if isinstance(reported_version, str) and reported_version.strip() == __version__:
            if machine.update_requested:
                machine.update_requested = False
                machine.update_requested_at = None
                self._save()
            else:
                machine.update_requested = False
                machine.update_requested_at = None
        devices = parse_devices(payload)
        if devices is not None and devices != machine.devices:
            machine.devices = devices
            summary = describe_setup(self.settings, devices)["summary"]
            self.log(f"{machine.name} checked in. {summary}")

    def permission_document(self, machine_id: str) -> dict:
        if MACHINE_ID.fullmatch(machine_id) is None:
            return self._document_body(machine_id, Eval(False, "Machine id is not valid.", False))
        if machine_id in self.removed:
            return self._document_body(machine_id, Eval(False, "This machine was removed from the fleet.", False))
        if machine_id not in self.machines:
            self.register(machine_id, origin="client")
        machine = self.machines[machine_id]
        evaluation = self.evaluate(machine)
        if evaluation.allowed != machine.last_allowed:
            word = "granted" if evaluation.allowed else "withdrawn"
            self.log(f"Permission {word} for {machine.name}. {evaluation.reason}")
            machine.last_allowed = evaluation.allowed
        return self._document_body(machine_id, evaluation, machine)

    def overview(self) -> dict:
        machines = [self.present(machine) for machine in self.machines.values()]
        machines.sort(key=lambda item: item["name"].lower())
        reserved = sum(item["nominal_watts"] for item in machines if item["permission_allowed"])
        settings = self.settings
        return {
            "policy": {
                "allowed": self.policy.allowed,
                "reason": self.policy.reason,
                "arming": self.policy.arming,
                "hold_elapsed": self.policy.hold_elapsed,
                "hold_required": self.policy.hold_required,
            },
            "readings": {
                "mining_allowed": self.readings.mining_allowed,
                "sensor": self.readings.sensor,
                "state": self.readings.state,
                "source": self.readings.source,
            },
            "samples": self.samples[-180:],
            "machines": machines,
            "events": list(reversed(self.events[-40:])),
            "fleet": {
                "reserved_watts": reserved,
            },
            "controls": {
                "manual_flag": settings.demo_mode or settings.allow_manual_readings,
                "demo": settings.demo_mode,
                "thresholds": {
                    "idle_before_shutdown_seconds": settings.idle_before_shutdown_seconds,
                    "wake_after_seconds": settings.wake_after_seconds,
                },
            },
            "catalog": {
                "as_of": self.catalog.as_of,
                "note": self.catalog.note,
                "rewards": [
                    {
                        "coin": spec.coin,
                        "hashrate_unit": spec.hashrate_unit,
                        "usd_per_unit_per_day": spec.usd_per_unit_per_day,
                    }
                    for spec in self.catalog.workloads
                ],
            },
            "orchestrator_url": self._advertise(),
            "client_setup": public_client_setup(self.settings),
            "balances": self._balances.snapshot(self.settings),
            "server_time": iso(utcnow()),
            "earnings": self.earnings(),
        }

    def present(self, machine: Machine) -> dict:
        evaluation = self.evaluate(machine)
        online = self._online(machine)
        projected = machine.origin == "demo" and machine.projection is not None
        if projected and machine.projection is not None:
            hardware = machine.projection["hardware"]
            summary = machine.projection["summary"]
            notes = machine.projection["notes"]
            workloads = list(machine.projection["workloads"])
            temps = dict(machine.temps or {"cpu_c": None, "gpus": []})
            simulated = False
            error = None
            healthy = True
            if online and evaluation.allowed:
                state = "mining"
                workloads = [
                    {**item, "hashrate": None, "source": "unreported"}
                    for item in workloads
                ]
            elif online:
                state = "idle"
                workloads = []
                temps = {"cpu_c": 42, "gpus": []}
            else:
                state = "offline"
                workloads = []
            installs = {}
        elif machine.payload:
            payload = machine.payload
            hardware = payload.get("hardware_summary") or "Hardware not reported yet."
            summary = payload.get("selection_summary") or "No workload reported."
            notes = payload.get("selection_notes") or []
            installs = payload.get("installs") if isinstance(payload.get("installs"), dict) else {}
            logs = payload.get("miner_logs")
            workloads = [
                _account_for_zano(_plain_workload(item), logs)
                for item in (payload.get("workloads") or [])
            ]
            temps = payload.get("temps") or {"cpu_c": None, "gpus": []}
            simulated = bool(payload.get("simulated"))
            error = _plain_rate_error(payload.get("error"), logs)
            healthy = bool(payload.get("controller_healthy", True))
            state = payload.get("state") or "idle"
            if not online:
                state = "offline"
        else:
            hardware = "Waiting for the controller to report hardware."
            summary = "This machine has not reported in yet."
            notes = []
            installs = {}
            workloads = []
            temps = {"cpu_c": None, "gpus": []}
            simulated = False
            error = None
            healthy = True
            state = "offline" if not online else "idle"

        if not online:
            presence = "offline"
        elif state == "mining":
            presence = "mining"
        elif state in {"error", "paused"}:
            presence = state
        else:
            presence = "idle"
        reported_version = (machine.payload or {}).get("controller_version") if machine.payload else None
        if not isinstance(reported_version, str):
            reported_version = None
        if not projected and reported_version == __version__:
            installs, error = _settled_update(installs, error)
            machine.update_requested = False
            machine.update_requested_at = None
        if presence == "mining" and not projected and not error:
            error = _missing_rate_reason(workloads, reported_version)
        update_available = (
            not projected
            and online
            and reported_version != __version__
        )
        if update_available and machine.update_requested and not _says_updating(error):
            waited = time.monotonic() - (machine.update_requested_at or time.monotonic())
            if waited > 90:
                error = (
                    "This PC did not start the update. Restart it once. "
                    "After that, Update installs later versions without a restart."
                )
        age = self._age(machine)
        return {
            "machine_id": machine.machine_id,
            "name": machine.name,
            "presence": presence,
            "state": state,
            "projected": projected,
            "simulated": simulated,
            "permission_allowed": evaluation.allowed,
            "permission_reason": evaluation.reason,
            "shutdown_requested": evaluation.shutdown,
            "reboot_requested": bool(machine.reboot_requested),
            "override": machine.override,
            "mac": machine.mac,
            "link": machine.link,
            "nominal_watts": machine.nominal_watts,
            "priority": machine.priority,
            "wake_on_permit": machine.wake_on_permit,
            "hardware_summary": hardware,
            "selection_summary": summary,
            "selection_notes": notes[:40],
            "installs": installs if online else {},
            "workloads": workloads,
            "temps": temps,
            "error": error,
            "controller_version": reported_version,
            "amd_opencl_runtime": (machine.payload or {}).get("amd_opencl_runtime") if machine.payload else None,
            "update_available": update_available,
            "update_requested": bool(machine.update_requested),
            "controller_healthy": healthy,
            "last_seen_age_seconds": age,
            "planned_workloads": machine.projection["workloads"] if machine.projection else [],
            "miner_logs": [] if projected else _plain_miner_logs((machine.payload or {}).get("miner_logs")),
            "setup": describe_setup(self.settings, machine.devices),
        }

    def evaluate(self, machine: Machine) -> Eval:
        fitting = self._fitting_ids()
        if machine.override == "deny":
            wants = False
            reason = "Operator hold. This machine will not mine."
        elif machine.override == "allow":
            wants = True
            reason = "Operator override. The mining sensor is bypassed for this machine only."
        elif self.policy.allowed:
            wants = True
            reason = self.policy.reason
        else:
            wants = False
            reason = self.policy.reason
        allowed = wants and machine.machine_id in fitting
        shutdown = False
        if not allowed and self._online(machine):
            if machine.shutdown_forced:
                shutdown = True
            elif (
                machine.link == "wired"
                and machine.shutdown_armed_at is not None
                and time.monotonic() - machine.shutdown_armed_at >= self.settings.idle_before_shutdown_seconds
            ):
                shutdown = True
        return Eval(allowed, reason, shutdown)

    def _fitting_ids(self) -> set[str]:
        wanting = [
            (machine.machine_id, machine.nominal_watts or 0.0, machine.priority)
            for machine in self.machines.values()
            if self._wants(machine)
        ]
        return {machine_id for machine_id, _, _ in wanting}

    def _wants(self, machine: Machine) -> bool:
        if machine.override == "deny":
            return False
        if machine.override == "allow":
            return True
        return self.policy.allowed

    def _document_body(self, machine_id: str, evaluation: Eval, machine: Machine | None = None) -> dict:
        now = utcnow()
        lease = None
        limit = None
        if evaluation.allowed:
            lease = iso(now + timedelta(seconds=self.settings.lease_seconds))
            if machine is not None and machine.nominal_watts > 0:
                limit = machine.nominal_watts
        body = {
            "machine_id": machine_id,
            "allowed": bool(evaluation.allowed),
            "reason": evaluation.reason,
            "lease_expires_at": lease,
            "power_limit_watts": limit,
            "shutdown_requested": bool(evaluation.shutdown) and not evaluation.allowed,
            "reboot_requested": bool(machine is not None and machine.reboot_requested),
            "wake_after_seconds": int(self.settings.wake_after_seconds),
            "issued_at": iso(now),
            "controller_version": __version__,
            "update_requested": bool(machine is not None and machine.update_requested),
        }
        if machine is not None and machine.devices is not None:
            body["config"] = assign_config(self.settings, machine.devices)
        return body

    def _refresh_readings(self) -> None:
        if self.manual_flag is not None and (self.settings.demo_mode or self.settings.allow_manual_readings):
            state = "on" if self.manual_flag else "off"
            source = "demo" if self.settings.demo_mode else "manual"
            self.readings = Readings(self.manual_flag, None, state, source)
            return
        if self._ha_configured():
            self.readings = self._read_ha()
            return
        self.readings = Readings(None, self.settings.mining_allowed_sensor, None, "unconfigured")

    def _ha_configured(self) -> bool:
        return bool(
            self.settings.ha_base_url
            and self.settings.ha_token
            and self.settings.mining_allowed_sensor
        )

    def _read_ha(self) -> Readings:
        now_m = time.monotonic()
        if self._ha_cache is not None and now_m - self._ha_cache_at < 5:
            return self._ha_cache
        sensor = self.settings.mining_allowed_sensor
        try:
            payload = self._ha_state(sensor or "")
            state = payload.get("state")
            shown = None if state is None else str(state)
            readings = Readings(flag_from_state(state), sensor, shown, "home assistant")
        except Exception:
            logger.warning("mining_allowed sensor could not be read", exc_info=True)
            readings = Readings(None, sensor, None, "home assistant (unreachable)")
        self._ha_cache = readings
        self._ha_cache_at = now_m
        return readings

    def _ha_state(self, entity: str) -> dict:
        base = (self.settings.ha_base_url or "").rstrip("/")
        response = httpx.get(
            f"{base}/api/states/{entity}",
            headers={"Authorization": f"Bearer {self.settings.ha_token}"},
            timeout=4,
        )
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    def _mark_demo_seen(self) -> None:
        now = utcnow()
        for machine in self.machines.values():
            if machine.origin == "demo" and not machine.force_offline:
                machine.last_seen = now

    def _finish_forced_shutdowns(self) -> None:
        """A shut-down request ends once the machine has gone offline."""
        for machine in self.machines.values():
            if machine.shutdown_forced and not self._online(machine):
                machine.shutdown_forced = False
            if machine.reboot_requested and not self._online(machine):
                machine.reboot_requested = False
            elif (
                machine.reboot_requested
                and machine.reboot_requested_at is not None
                and time.monotonic() - machine.reboot_requested_at > 90
            ):
                machine.reboot_requested = False
                self.log(f"{machine.name} did not reboot. The request was cleared.", "error")

    def _update_shutdown_timers(self, now_m: float) -> None:
        for machine in self.machines.values():
            allowed = self._wants(machine) and machine.machine_id in self._fitting_ids()
            if (not allowed) and self._online(machine):
                if machine.shutdown_armed_at is None:
                    machine.shutdown_armed_at = now_m
            else:
                machine.shutdown_armed_at = None

    def _maybe_wake(self, now_m: float) -> None:
        for machine in self.machines.values():
            machine_id = machine.machine_id
            if self._online(machine):
                self._clear_wake(machine_id)
                continue
            until = self._wol_until.get(machine_id)
            if until is not None:
                if now_m >= until:
                    self._wol_until.pop(machine_id, None)
                    self._wol_operator.discard(machine_id)
                    self._wol_gave_up.add(machine_id)
                    self.log(
                        f"Wake-on-LAN for {machine.name} timed out. The machine did not come online."
                    )
                    continue
                if machine_id not in self._wol_operator and not (
                    machine.wake_on_permit
                    and self._wants(machine)
                    and machine_id in self._fitting_ids()
                ):
                    self._clear_wake(machine_id)
                    continue
                last = self._wol_at.get(machine_id, 0)
                if now_m - last < WAKE_RETRY_SECONDS:
                    continue
                self._send_wol(machine, operator=machine_id in self._wol_operator)
                self._wol_at[machine_id] = now_m
                continue
            if machine_id in self._wol_gave_up:
                if not (
                    machine.wake_on_permit
                    and self._wants(machine)
                    and machine_id in self._fitting_ids()
                ):
                    self._wol_gave_up.discard(machine_id)
                continue
            if machine.link == "wifi" or not machine.wake_on_permit or not machine.mac:
                continue
            if not (self._wants(machine) and machine_id in self._fitting_ids()):
                continue
            self._begin_wake(machine, now_m, operator=False)

    def _begin_wake(self, machine: Machine, now_m: float, *, operator: bool) -> None:
        self._send_wol(machine, operator=operator)
        self._wol_at[machine.machine_id] = now_m
        self._wol_until[machine.machine_id] = now_m + WAKE_TIMEOUT_SECONDS
        self._wol_gave_up.discard(machine.machine_id)
        if operator:
            self._wol_operator.add(machine.machine_id)
        else:
            self._wol_operator.discard(machine.machine_id)

    def _clear_wake(self, machine_id: str) -> None:
        self._wol_at.pop(machine_id, None)
        self._wol_until.pop(machine_id, None)
        self._wol_operator.discard(machine_id)
        self._wol_gave_up.discard(machine_id)

    def _send_wol(self, machine: Machine, *, operator: bool) -> None:
        try:
            destinations = send_magic_packet(
                machine.mac or "",
                machine.broadcast,
                machine.port,
                dry_run=self.settings.wol_dry_run,
            )
        except OSError as exc:
            self.log(f"Wake-on-LAN for {machine.name} failed. {exc}", "error")
            if operator:
                raise ValueError(str(exc)) from exc
            return
        where = ", ".join(destinations) if destinations else machine.broadcast
        if self.settings.wol_dry_run:
            message = (
                f"Recorded a Wake-on-LAN packet for {machine.name} ({machine.mac}) via {where}. "
                "It was not put on the network because wol_dry_run is on."
            )
        else:
            message = f"Sent a Wake-on-LAN packet to {machine.name} ({machine.mac}) via {where}."
            if not any("ethernet" in item for item in destinations):
                message += " No Ethernet frame was sent. A wired port on this machine was not used."
        if operator and not (self._wants(machine) and machine.machine_id in self._fitting_ids()):
            message += " Mining permission is off, so the machine should boot and stay idle."
        self.log(message)

    def _earn_path(self) -> Path:
        return Path(self.settings.state_file).expanduser().resolve().parent / "earnings.json"

    def _fleet_rates(self) -> dict[str, float]:
        totals: dict[str, float] = {}
        for machine in self.machines.values():
            view = self.present(machine)
            if view.get("presence") != "mining":
                continue
            for item in view.get("workloads") or []:
                if not isinstance(item, dict) or item.get("source") != "miner":
                    continue
                scale = HASH_SCALE.get(str(item.get("unit") or ""))
                rate = item.get("hashrate")
                coin = item.get("coin")
                if scale is None or not isinstance(coin, str) or not isinstance(rate, (int, float)):
                    continue
                totals[coin] = totals.get(coin, 0.0) + float(rate) * scale
        return totals

    def _record_earnings(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.earn_samples.append({"t": now, "rates": self._fleet_rates()})
        cutoff = now - EARN_WINDOW_SECONDS
        self.earn_samples = [sample for sample in self.earn_samples if sample["t"] >= cutoff]
        if now - self._earn_saved_at >= 30:
            self._save_earnings()

    def earnings(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        rewards = {
            spec.coin: (HASH_SCALE.get(spec.hashrate_unit), spec.usd_per_unit_per_day)
            for spec in self.catalog.workloads
        }
        samples = [sample for sample in self.earn_samples if sample["t"] >= now - EARN_WINDOW_SECONDS]
        usd = 0.0
        tracked = 0.0
        reported = False
        for index, sample in enumerate(samples):
            rates = sample.get("rates") or {}
            if rates:
                reported = True
            end = samples[index + 1]["t"] if index + 1 < len(samples) else now
            gap = end - sample["t"]
            if gap <= 0 or gap > EARN_MAX_GAP_SECONDS:
                continue
            tracked += gap
            for coin, hashes in rates.items():
                unit_hashes, daily = rewards.get(coin, (None, 0.0))
                if not unit_hashes or hashes <= 0:
                    continue
                usd += (hashes / unit_hashes) * daily * (gap / EARN_WINDOW_SECONDS)
        span = 0.0
        if samples:
            span = max(0.0, min(now, samples[-1]["t"]) - samples[0]["t"])
        return {
            "usd": usd if reported else None,
            "window_seconds": EARN_WINDOW_SECONDS,
            "tracked_seconds": tracked,
            "complete": span >= EARN_WINDOW_SECONDS - 60,
        }

    def _load_earnings(self) -> None:
        path = self._earn_path()
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        rows = raw.get("samples") if isinstance(raw, dict) else None
        if not isinstance(rows, list):
            return
        loaded = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("t"), (int, float)):
                continue
            rates = row.get("rates")
            if not isinstance(rates, dict):
                continue
            clean = {
                str(coin): float(value)
                for coin, value in rates.items()
                if isinstance(coin, str) and isinstance(value, (int, float))
            }
            loaded.append({"t": float(row["t"]), "rates": clean})
        cutoff = time.time() - EARN_WINDOW_SECONDS
        self.earn_samples = [sample for sample in loaded if sample["t"] >= cutoff]

    def _save_earnings(self) -> None:
        path = self._earn_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"samples": self.earn_samples}), encoding="utf-8")
        path.chmod(0o600)
        self._earn_saved_at = time.time()

    def _record_sample(self) -> None:
        self.samples.append(
            {
                "t": time.time(),
                "mining_allowed": self.readings.mining_allowed,
                "allowed": self.policy.allowed,
            }
        )
        del self.samples[:-180]

    def _log_policy(self) -> None:
        if self._seen_policy and self.policy.allowed == self._last_allowed:
            return
        prefix = "Fleet may mine. " if self.policy.allowed else "Fleet must not mine. "
        self.log(prefix + self.policy.reason)
        self._last_allowed = self.policy.allowed
        self._seen_policy = True

    def _log_presence(self) -> None:
        for machine in self.machines.values():
            presence = self.present(machine)["presence"]
            if machine.last_presence == presence:
                continue
            if machine.last_presence is not None:
                self.log(f"{machine.name} is {presence}.")
            machine.last_presence = presence

    def _online(self, machine: Machine) -> bool:
        if machine.force_offline:
            return False
        age = self._age(machine)
        if age is None:
            return False
        return age <= self.settings.offline_after_seconds

    def _age(self, machine: Machine) -> float | None:
        if machine.last_seen is None:
            return None
        return (utcnow() - machine.last_seen).total_seconds()  # type: ignore[operator]

    def _remember_mac(self, machine: Machine, value: str, *, replace: bool) -> None:
        try:
            mac = canonical_mac(value)
        except ValueError:
            logger.warning("Ignored a MAC address from %s.", machine.name)
            return
        if machine.mac == mac:
            return
        if machine.mac and not replace:
            return
        previous = machine.mac
        machine.mac = mac
        machine.wake_on_permit = True
        self._save()
        if previous:
            self.log(f"Wake address for {machine.name} changed from {previous} to {mac}.")

    def _require(self, machine_id: str) -> Machine:
        try:
            return self.machines[machine_id]
        except KeyError as exc:
            raise KeyError(machine_id) from exc

    def _seed_demo(self) -> None:
        specs = [
            ("rig-shed", "Shed", shed(), 90, 10, "02:00:00:00:00:01", True, False, {"cpu_c": 61, "gpus": []}, "wifi"),
            (
                "rig-garage",
                "Garage",
                garage(),
                280,
                30,
                "02:00:00:00:00:02",
                True,
                False,
                {"cpu_c": 64, "gpus": [71]},
                "wired",
            ),
            (
                "rig-loft",
                "Loft",
                loft(),
                180,
                20,
                "02:00:00:00:00:03",
                False,
                True,
                {"cpu_c": 58, "gpus": [66]},
                "wired",
            ),
        ]
        for machine_id, name, inventory, watts, priority, mac, wake, offline, temps, link in specs:
            if machine_id in self.removed:
                continue
            if machine_id in self.machines and self.machines[machine_id].origin != "demo":
                continue
            selection = select_workloads(
                inventory,
                self.catalog,
                installed_miners={"xmrig", "srbminer", "wildrig"},
                allow_concurrent=True,
                reserve_cores=1,
                power_limit_watts=watts,
            )
            projection = {
                "hardware": inventory.summary(),
                "summary": selection.summary,
                "notes": selection.notes[:40],
                "workloads": [
                    {
                        "id": choice.workload_id,
                        "coin": choice.coin,
                        "coin_name": choice.coin_name,
                        "algorithm": choice.algorithm,
                        "device": choice.device_class,
                        "label": choice.devices_label,
                        "hashrate": choice.hashrate,
                        "unit": choice.hashrate_unit,
                        "source": "estimate",
                        "draw_watts": choice.estimated_draw_watts,
                    }
                    for choice in selection.chosen
                ],
            }
            self.machines[machine_id] = Machine(
                machine_id=machine_id,
                name=name,
                mac=mac,
                priority=priority,
                nominal_watts=watts,
                wake_on_permit=wake,
                origin="demo",
                force_offline=offline,
                last_seen=None if offline else utcnow(),
                projection=projection,
                temps=temps,
                link=link,
                devices={
                    "cpu": True,
                    "gpus": [
                        {"vendor": gpu.vendor, "runtime_ok": gpu.runtime_ok}
                        for gpu in inventory.gpus
                        if gpu.vendor in {"nvidia", "amd"}
                    ],
                },
            )

    def _load(self) -> None:
        path = Path(self.settings.state_file)
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self.log(f"Could not read {path}. Starting with an empty fleet.", "error")
            return
        profile = raw.get("client_profile")
        if isinstance(profile, dict):
            try:
                restore_profile(self.settings, profile)
            except ValueError:
                self.log("Saved client setup was ignored because it was not usable.", "error")
        saved_wifi = raw.get("wifi")
        if isinstance(saved_wifi, dict) and not str(getattr(self.settings, "wifi_ssid", "") or "").strip():
            try:
                restore_profile(self.settings, saved_wifi)
            except ValueError:
                self.log("Saved Wi-Fi was ignored because it was not usable.", "error")
        removed = raw.get("removed")
        if isinstance(removed, list):
            self.removed = {
                item for item in removed if isinstance(item, str) and MACHINE_ID.fullmatch(item)
            }
        for row in raw.get("machines", []):
            if not isinstance(row, dict):
                continue
            machine_id = row.get("machine_id")
            if not isinstance(machine_id, str) or MACHINE_ID.fullmatch(machine_id) is None:
                continue
            self.machines[machine_id] = Machine(
                machine_id=machine_id,
                name=str(row.get("name") or machine_id)[:60],
                mac=row.get("mac"),
                broadcast=row.get("broadcast") or "255.255.255.255",
                port=int(row.get("port") or 9),
                priority=int(row.get("priority") or 0),
                nominal_watts=float(row.get("nominal_watts") or 0),
                override=row.get("override") if row.get("override") in {"follow", "allow", "deny"} else "follow",
                wake_on_permit=bool(row.get("wake_on_permit", True)),
                origin=row.get("origin") if row.get("origin") in {"client", "demo"} else "client",
                update_requested=row.get("update_requested") is True,
            )
            if row.get("link") in {"wired", "wifi"}:
                self.machines[machine_id].link = row["link"]
            if self.machines[machine_id].update_requested:
                self.machines[machine_id].update_requested_at = time.monotonic()
            self.removed.discard(machine_id)

    def _save(self) -> None:
        path = Path(self.settings.state_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = []
        for machine in self.machines.values():
            if machine.origin == "demo":
                continue
            rows.append(
                {
                    "machine_id": machine.machine_id,
                    "name": machine.name,
                    "mac": machine.mac,
                    "broadcast": machine.broadcast,
                    "port": machine.port,
                    "priority": machine.priority,
                    "nominal_watts": machine.nominal_watts,
                    "override": machine.override,
                    "wake_on_permit": machine.wake_on_permit,
                    "origin": machine.origin,
                    "update_requested": machine.update_requested,
                    "link": machine.link,
                }
            )
        path.write_text(
            json.dumps(
                {
                    "machines": rows,
                    "removed": sorted(self.removed),
                    "client_profile": profile_from_settings(self.settings),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        path.chmod(0o600)


def _says_updating(error: object) -> bool:
    return isinstance(error, str) and "Updating the controller" in error


def _settled_update(installs: object, error: object) -> tuple[dict, object]:
    """A controller that is already current is not still updating."""
    settled = dict(installs) if isinstance(installs, dict) else {}
    if settled.get("update") in {"running", "failed"}:
        settled["update"] = "finished"
    if error in {
        "Updating the controller.",
        "The controller update failed.",
    }:
        error = None
    return settled, error


def _plain_miner_logs(value: object) -> list[dict]:
    """Keep only the short log the controller is allowed to show."""
    if not isinstance(value, list):
        return []
    rows = []
    for item in value[:4]:
        if not isinstance(item, dict):
            continue
        raw_lines = item.get("lines")
        if not isinstance(raw_lines, list):
            continue
        lines = []
        for line in raw_lines[:120]:
            if isinstance(line, str) and line.strip():
                lines.append(line.strip()[:220])
        if not lines:
            continue
        coin_name = str(item.get("coin_name") or item.get("coin") or "Miner").strip()[:40] or "Miner"
        rows.append(
            {
                "coin": str(item.get("coin") or "")[:12],
                "coin_name": coin_name,
                "lines": lines,
            }
        )
    return rows


def _zano_khs(item: object) -> object:
    """Show a real Zano rate in kH/s so miners can be added together."""
    if not isinstance(item, dict) or item.get("coin") != "ZANO":
        return item
    rate = item.get("hashrate")
    scale = ZANO_KH.get(str(item.get("unit") or ""))
    if scale is None or not isinstance(rate, (int, float)) or isinstance(rate, bool):
        return item
    return {**item, "hashrate": float(rate) * scale, "unit": "kH/s"}


def _account_for_zano(item: object, logs: object) -> object:
    """Drop a Zano rate that is not real mining, then show a real rate in kH/s."""
    if not isinstance(item, dict) or item.get("coin") != "ZANO":
        return item
    rate = item.get("hashrate")
    unit = str(item.get("unit") or "")
    implausible = (
        isinstance(rate, (int, float))
        and not isinstance(rate, bool)
        and not zano_rate_is_real(float(rate), unit)
    )
    if implausible or wildrig_zano_without_share(logs):
        return {
            **item,
            "hashrate": None,
            "source": "unreported",
            "detail": ZANO_NOT_MINING,
        }
    return _zano_khs(item)


def _plain_workload(item: object) -> object:
    if not isinstance(item, dict):
        return item
    detail = item.get("detail")
    if isinstance(detail, str) and "share stats" in detail.lower():
        return {**item, "detail": "SRBMiner is running. The share-stats line is not a hashrate."}
    if isinstance(detail, str) and routine_miner_line(detail):
        return {**item, "detail": "Waiting for the miner to report a rate."}
    return item


def _plain_rate_error(error: object, logs: object = None) -> object:
    if not isinstance(error, str):
        return error
    if allocator_abort(error) and "miner stopped" not in error.lower():
        return f"The miner stopped. {error.strip()}"
    if "share stats" in error.lower():
        head = error.split("[", 1)[0].strip()
        note = "SRBMiner is running. The share-stats line is not a hashrate."
        return f"{head} {note}" if head else note
    marker = " has not reported a rate. "
    if marker not in error:
        return error
    head, detail = error.split(marker, 1)
    if not routine_miner_line(detail.strip()):
        return error
    if head == "Zano" and wildrig_zano_without_share(logs):
        return ZANO_NOT_MINING
    return f"{head} has not reported a rate yet."


def _missing_rate_reason(workloads: list, controller_version: object) -> str | None:
    missing = [
        item for item in workloads
        if isinstance(item, dict) and (item.get("source") != "miner" or item.get("hashrate") is None)
    ]
    if not missing:
        return None
    names = []
    for item in missing:
        name = str(item.get("coin_name") or item.get("coin") or "A miner")
        if name not in names:
            names.append(name)
    label = " and ".join(names)
    old = not controller_version or any(item.get("source") in {None, "estimate"} for item in missing)
    if old:
        return (
            f"{label} has no reported rate. This PC is still on the earlier controller, "
            "which did not read the miner. Restart the PC so it updates."
        )
    detail = next((str(item.get("detail")) for item in missing if item.get("detail")), "")
    if detail == ZANO_NOT_MINING:
        return detail
    if detail:
        return f"{label} has not reported a rate. {detail}"
    return f"{label} has not reported a rate yet."
