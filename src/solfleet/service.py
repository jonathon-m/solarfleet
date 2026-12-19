from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import httpx

from solfleet.balances import BalanceCache, publish_home_assistant
from solfleet.catalog import load_catalog
from solfleet.config import OrchestratorSettings, iso, utcnow
from solfleet.fixtures import garage, loft, shed
from solfleet.policy import PolicyConfig, SurplusPolicy, allocate_power
from solfleet.provisioning import (
    assign_config,
    describe_setup,
    parse_devices,
    profile_from_settings,
    public_client_setup,
    restore_profile,
    update_profile,
)
from solfleet.selection import select_workloads
from solfleet.wol import canonical_mac, send_magic_packet

logger = logging.getLogger("solfleet.orchestrator")

_KILOWATT_UNITS = {"kw", "kilowatt", "kilowatts"}
_WATT_UNITS = {"", "w", "watt", "watts"}


def plain_number(state: object) -> float | None:
    try:
        return float(str(state).replace(",", ""))
    except (TypeError, ValueError):
        return None


def power_to_watts(state: object, unit: object) -> float | None:
    """Convert a Home Assistant power reading to watts. Kilowatts are scaled."""
    value = plain_number(state)
    if value is None:
        return None
    key = str(unit or "").strip().lower().replace(" ", "")
    if key in _WATT_UNITS:
        return value
    if key in _KILOWATT_UNITS:
        return value * 1000.0
    return None

MACHINE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")

SCENARIOS = {
    "sunny": (3200.0, 620.0, 81.0),
    "cloudy": (1000.0, 720.0, 48.0),
    "night": (0.0, 540.0, 36.0),
    "low-battery": (3000.0, 400.0, 18.0),
}


@dataclass
class Readings:
    solar_watts: float | None
    house_watts: float | None
    battery_soc: float | None
    surplus_watts: float | None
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


class FleetService:
    def __init__(self, settings: OrchestratorSettings):
        self.settings = settings
        self.catalog = load_catalog()
        self.policy = SurplusPolicy(self._policy_config())
        self.machines: dict[str, Machine] = {}
        self.removed: set[str] = set()
        self.events: list[dict] = []
        self.samples: list[dict] = []
        self.readings = Readings(None, None, None, None, "unconfigured")
        self.scenario = "sunny" if settings.demo_mode else "sensors"
        self.manual: tuple[float, float, float] | None = None
        self._bootstrapped = False
        self._seen_policy = False
        self._last_allowed = False
        self._wol_at: dict[str, float] = {}
        self._ha_cache: Readings | None = None
        self._ha_cache_at = 0.0
        self._load()
        if settings.demo_mode:
            self._seed_demo()
        self.log("Solfleet orchestrator is up.")
        self._balances = BalanceCache()
        self._balance_stop = threading.Event()
        if settings.start_loop:
            threading.Thread(target=self._balance_loop, name="solfleet-balances", daemon=True).start()

    def _policy_config(self) -> PolicyConfig:
        return PolicyConfig(
            start_surplus_watts=self.settings.start_surplus_watts,
            stop_surplus_watts=self.settings.stop_surplus_watts,
            start_delay_seconds=self.settings.start_delay_seconds,
            stop_delay_seconds=self.settings.stop_delay_seconds,
            min_battery_soc=self.settings.min_battery_soc,
        )

    def log(self, message: str, level: str = "info") -> None:
        self.events.append({"t": iso(utcnow()), "level": level, "message": message})
        del self.events[:-200]
        logger.info(message)

    def tick(self, now_m: float | None = None) -> None:
        now_m = time.monotonic() if now_m is None else now_m
        self._refresh_readings()
        if self.settings.assume_hold_met and not self._bootstrapped:
            self.policy.update(
                self.readings.surplus_watts,
                self.readings.battery_soc,
                now_m - self.policy.config.start_delay_seconds - 1,
            )
            self._bootstrapped = True
        self.policy.update(self.readings.surplus_watts, self.readings.battery_soc, now_m)
        self._mark_demo_seen()
        self._update_shutdown_timers(now_m)
        self._maybe_wake(now_m)
        self._record_sample()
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

    def set_scenario(
        self,
        name: str,
        *,
        solar_watts: float | None = None,
        house_watts: float | None = None,
        battery_soc: float | None = None,
    ) -> None:
        if not (self.settings.demo_mode or self.settings.allow_manual_readings):
            raise PermissionError("Manual power readings are disabled.")
        if name == "manual":
            if solar_watts is None or house_watts is None or battery_soc is None:
                raise ValueError("Manual readings need solar, house, and battery.")
            self.scenario = "manual"
            self.manual = (float(solar_watts), float(house_watts), float(battery_soc))
            self.log(
                f"Power readings set by hand: solar {solar_watts:.0f} W, "
                f"house {house_watts:.0f} W, battery {battery_soc:.0f}%."
            )
            return
        if name not in SCENARIOS:
            raise ValueError("Unknown scenario.")
        self.scenario = name
        self.manual = None
        self.log(f"Power scenario is {name}.")

    def update_thresholds(self, data: dict) -> None:
        settings = self.settings
        if "start_surplus_watts" in data:
            settings.start_surplus_watts = float(data["start_surplus_watts"])
        if "stop_surplus_watts" in data:
            settings.stop_surplus_watts = float(data["stop_surplus_watts"])
        if "start_delay_seconds" in data:
            settings.start_delay_seconds = float(data["start_delay_seconds"])
        if "stop_delay_seconds" in data:
            settings.stop_delay_seconds = float(data["stop_delay_seconds"])
        if "min_battery_soc" in data:
            value = data["min_battery_soc"]
            settings.min_battery_soc = None if value is None or float(value) < 0 else float(value)
        if "fleet_power_cap_watts" in data:
            value = data["fleet_power_cap_watts"]
            settings.fleet_power_cap_watts = None if value is None or float(value) <= 0 else float(value)
        if "shutdown_when_revoked" in data:
            settings.shutdown_when_revoked = bool(data["shutdown_when_revoked"])
        if "idle_before_shutdown_seconds" in data:
            settings.idle_before_shutdown_seconds = float(data["idle_before_shutdown_seconds"])
        allowed = self.policy.allowed
        self.policy = SurplusPolicy(self._policy_config())
        self.policy.allowed = allowed
        self.log(
            "Thresholds updated: "
            f"start {settings.start_surplus_watts:.0f} W, "
            f"stop {settings.stop_surplus_watts:.0f} W."
        )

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
        if not machine.mac:
            raise ValueError("This machine has no MAC address, so it cannot be woken.")
        self._send_wol(machine, operator=True)
        if machine.origin == "demo":
            machine.force_offline = False
            machine.last_seen = utcnow()

    def request_shutdown(self, machine_id: str) -> None:
        machine = self._require(machine_id)
        machine.override = "deny"
        machine.shutdown_forced = True
        self._save()
        self.log(f"Shutdown requested for {machine.name}. Mining permission is held off.")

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
        machine.last_seen = utcnow()
        machine.payload = payload
        name = payload.get("name")
        if isinstance(name, str) and name.strip():
            machine.name = name.strip()[:60]
        nominal = payload.get("nominal_watts")
        if isinstance(nominal, (int, float)) and not isinstance(nominal, bool) and nominal > 0:
            machine.nominal_watts = float(nominal)
        reported_mac = payload.get("mac")
        if isinstance(reported_mac, str) and reported_mac.strip() and not machine.mac:
            try:
                machine.mac = canonical_mac(reported_mac)
                machine.wake_on_permit = True
            except ValueError:
                logger.warning("Ignored a MAC address from %s.", machine.name)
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
                "solar_watts": self.readings.solar_watts,
                "house_watts": self.readings.house_watts,
                "battery_soc": self.readings.battery_soc,
                "surplus_watts": self.readings.surplus_watts,
                "source": self.readings.source,
                "scenario": self.scenario,
            },
            "samples": self.samples[-180:],
            "machines": machines,
            "events": list(reversed(self.events[-40:])),
            "fleet": {
                "cap_watts": settings.fleet_power_cap_watts,
                "reserved_watts": reserved,
            },
            "controls": {
                "scenarios": settings.demo_mode or settings.allow_manual_readings,
                "demo": settings.demo_mode,
                "thresholds": {
                    "start_surplus_watts": settings.start_surplus_watts,
                    "stop_surplus_watts": settings.stop_surplus_watts,
                    "start_delay_seconds": settings.start_delay_seconds,
                    "stop_delay_seconds": settings.stop_delay_seconds,
                    "min_battery_soc": settings.min_battery_soc,
                    "fleet_power_cap_watts": settings.fleet_power_cap_watts,
                    "shutdown_when_revoked": settings.shutdown_when_revoked,
                    "idle_before_shutdown_seconds": settings.idle_before_shutdown_seconds,
                },
            },
            "catalog": {"as_of": self.catalog.as_of, "note": self.catalog.note},
            "client_setup": public_client_setup(self.settings),
            "balances": self._balances.snapshot(self.settings),
            "server_time": iso(utcnow()),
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
                workloads = [_jitter(item, machine.machine_id) for item in workloads]
            elif online:
                state = "idle"
                workloads = []
                temps = {"cpu_c": 42, "gpus": []}
            else:
                state = "offline"
                workloads = []
        elif machine.payload:
            payload = machine.payload
            hardware = payload.get("hardware_summary") or "Hardware not reported yet."
            summary = payload.get("selection_summary") or "No workload reported."
            notes = payload.get("selection_notes") or []
            workloads = payload.get("workloads") or []
            temps = payload.get("temps") or {"cpu_c": None, "gpus": []}
            simulated = bool(payload.get("simulated"))
            error = payload.get("error")
            healthy = bool(payload.get("controller_healthy", True))
            state = payload.get("state") or "idle"
            if not online:
                state = "offline"
        else:
            hardware = "Waiting for the controller to report hardware."
            summary = "This machine has not reported in yet."
            notes = []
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
            "override": machine.override,
            "mac": machine.mac,
            "nominal_watts": machine.nominal_watts,
            "priority": machine.priority,
            "wake_on_permit": machine.wake_on_permit,
            "hardware_summary": hardware,
            "selection_summary": summary,
            "selection_notes": notes[:40],
            "workloads": workloads,
            "temps": temps,
            "error": error,
            "controller_healthy": healthy,
            "last_seen_age_seconds": age,
            "planned_workloads": machine.projection["workloads"] if machine.projection else [],
            "setup": describe_setup(self.settings, machine.devices),
        }

    def evaluate(self, machine: Machine) -> Eval:
        fitting = self._fitting_ids()
        if machine.override == "deny":
            wants = False
            reason = "Operator hold. This machine will not mine."
        elif machine.override == "allow":
            wants = True
            reason = "Operator override. Solar policy is bypassed for this machine only."
        elif self.policy.allowed:
            wants = True
            reason = self.policy.reason
        else:
            wants = False
            reason = self.policy.reason
        allowed = wants and machine.machine_id in fitting
        if wants and not allowed:
            cap = self.settings.fleet_power_cap_watts or 0
            reason = (
                f"Fleet availability cap is {cap:.0f} W. "
                f"This machine's {machine.nominal_watts:.0f} W does not fit."
            )
        shutdown = False
        if not allowed and self._online(machine):
            if machine.shutdown_forced:
                shutdown = True
            elif (
                self.settings.shutdown_when_revoked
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
        return allocate_power(wanting, self.settings.fleet_power_cap_watts)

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
            "issued_at": iso(now),
        }
        if machine is not None and machine.devices is not None:
            body["config"] = assign_config(self.settings, machine.devices)
        return body

    def _refresh_readings(self) -> None:
        if self.scenario == "manual" and self.manual is not None:
            solar, house, battery = self.manual
            self.readings = Readings(solar, house, battery, solar - house, "manual")
            return
        if self.settings.demo_mode and self.scenario in SCENARIOS:
            solar, house, battery = SCENARIOS[self.scenario]
            solar = solar + 12 * math.sin(time.time() / 3)
            self.readings = Readings(solar, house, battery, solar - house, "demo")
            return
        if self._ha_configured():
            self.readings = self._read_ha()
            return
        self.readings = Readings(None, None, None, None, "unconfigured")

    def _ha_configured(self) -> bool:
        return bool(self.settings.ha_base_url and self.settings.ha_token and (
            self.settings.grid_export_sensor or (self.settings.solar_sensor and self.settings.house_sensor)
        ))

    def _read_ha(self) -> Readings:
        now_m = time.monotonic()
        if self._ha_cache is not None and now_m - self._ha_cache_at < 5:
            return self._ha_cache
        try:
            solar = self._ha_power(self.settings.solar_sensor)
            house = self._ha_power(self.settings.house_sensor)
            battery = self._ha_number(self.settings.battery_sensor)
            if self.settings.grid_export_sensor:
                surplus = self._ha_power(self.settings.grid_export_sensor)
            elif solar is not None and house is not None:
                surplus = solar - house
            else:
                surplus = None
            readings = Readings(solar, house, battery, surplus, "home assistant")
        except Exception:
            logger.warning("home assistant sensors could not be read", exc_info=True)
            readings = Readings(None, None, None, None, "home assistant (unreachable)")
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

    def _ha_power(self, entity: str | None) -> float | None:
        if not entity:
            return None
        payload = self._ha_state(entity)
        attributes = payload.get("attributes") if isinstance(payload.get("attributes"), dict) else {}
        unit = attributes.get("unit_of_measurement")
        value = power_to_watts(payload.get("state"), unit)
        if value is None and plain_number(payload.get("state")) is not None:
            logger.warning("Ignoring %s because its unit %s is not watts or kilowatts.", entity, unit or "unset")
        return value

    def _ha_number(self, entity: str | None) -> float | None:
        if not entity:
            return None
        payload = self._ha_state(entity)
        return plain_number(payload.get("state"))

    def _mark_demo_seen(self) -> None:
        now = utcnow()
        for machine in self.machines.values():
            if machine.origin == "demo" and not machine.force_offline:
                machine.last_seen = now

    def _update_shutdown_timers(self, now_m: float) -> None:
        for machine in self.machines.values():
            allowed = self._wants(machine) and machine.machine_id in self._fitting_ids()
            if (not allowed) and self.settings.shutdown_when_revoked and self._online(machine):
                if machine.shutdown_armed_at is None:
                    machine.shutdown_armed_at = now_m
            else:
                machine.shutdown_armed_at = None

    def _maybe_wake(self, now_m: float) -> None:
        for machine in self.machines.values():
            if not machine.wake_on_permit or not machine.mac:
                continue
            if not (self._wants(machine) and machine.machine_id in self._fitting_ids()):
                continue
            if self._online(machine):
                continue
            last = self._wol_at.get(machine.machine_id, 0)
            if now_m - last < 30:
                continue
            self._send_wol(machine, operator=False)
            self._wol_at[machine.machine_id] = now_m

    def _send_wol(self, machine: Machine, *, operator: bool) -> None:
        send_magic_packet(
            machine.mac or "",
            machine.broadcast,
            machine.port,
            dry_run=self.settings.wol_dry_run,
        )
        if self.settings.wol_dry_run:
            message = (
                f"Recorded a Wake-on-LAN packet for {machine.name} ({machine.mac}). "
                "It was not put on the network because wol_dry_run is on."
            )
        else:
            message = f"Sent a Wake-on-LAN packet to {machine.name} ({machine.mac})."
        if operator and not (self._wants(machine) and machine.machine_id in self._fitting_ids()):
            message += " Mining permission is off, so the machine should boot and stay idle."
        self.log(message)

    def _record_sample(self) -> None:
        self.samples.append(
            {
                "t": time.time(),
                "surplus": self.readings.surplus_watts,
                "solar": self.readings.solar_watts,
                "house": self.readings.house_watts,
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

    def _require(self, machine_id: str) -> Machine:
        try:
            return self.machines[machine_id]
        except KeyError as exc:
            raise KeyError(machine_id) from exc

    def _seed_demo(self) -> None:
        specs = [
            ("rig-shed", "Shed", shed(), 90, 10, "02:00:00:00:00:01", True, False, {"cpu_c": 61, "gpus": []}),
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
            ),
        ]
        for machine_id, name, inventory, watts, priority, mac, wake, offline, temps in specs:
            if machine_id in self.removed:
                continue
            if machine_id in self.machines and self.machines[machine_id].origin != "demo":
                continue
            selection = select_workloads(
                inventory,
                self.catalog,
                installed_miners={"xmrig", "lolminer"},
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
            )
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


def _jitter(workload: dict, machine_id: str) -> dict:
    offset = sum(ord(char) for char in machine_id)
    factor = 1 + 0.012 * math.sin(time.time() / 2 + offset)
    copied = dict(workload)
    copied["hashrate"] = float(workload["hashrate"]) * factor
    return copied
