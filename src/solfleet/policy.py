from __future__ import annotations

from dataclasses import dataclass


@dataclass
class PolicyConfig:
    start_surplus_watts: float
    stop_surplus_watts: float
    start_delay_seconds: float
    stop_delay_seconds: float
    min_battery_soc: float | None

    def __post_init__(self) -> None:
        if self.start_surplus_watts < self.stop_surplus_watts:
            raise ValueError("start_surplus_watts must be greater than or equal to stop_surplus_watts")
        if self.start_delay_seconds < 0 or self.stop_delay_seconds < 0:
            raise ValueError("delays must be zero or positive")
        if self.min_battery_soc is not None and not 0 <= self.min_battery_soc <= 100:
            raise ValueError("min_battery_soc must be between 0 and 100, or unset")


class SurplusPolicy:
    """Hysteresis gate. Missing readings fail safe toward mining off."""

    def __init__(self, config: PolicyConfig):
        self.config = config
        self.allowed = False
        self.reason = (
            "Controller started. Mining is not permitted until surplus holds "
            "above the start threshold."
        )
        self.arming: str | None = None
        self.hold_elapsed = 0.0
        self.hold_required = 0.0
        self._arming_since: float | None = None

    def update(
        self,
        surplus_watts: float | None,
        battery_soc: float | None,
        now: float,
    ) -> bool:
        want = self._target(surplus_watts, battery_soc)
        if want is None:
            self._clear_arming()
            self.reason = (
                f"Surplus is {_watts(surplus_watts)}, between the "
                f"{self.config.stop_surplus_watts:.0f} W stop and "
                f"{self.config.start_surplus_watts:.0f} W start thresholds. "
                f"Holding the current decision ({'permitted' if self.allowed else 'not permitted'})."
            )
            return self.allowed

        if want == self.allowed:
            self._clear_arming()
            self.reason = self._steady(surplus_watts, battery_soc)
            return self.allowed

        kind = "start" if want else "stop"
        delay = self.config.start_delay_seconds if want else self.config.stop_delay_seconds
        if self.arming != kind or self._arming_since is None:
            self.arming = kind
            self._arming_since = now
        elapsed = max(0.0, now - self._arming_since)
        self.hold_elapsed = elapsed
        self.hold_required = delay
        if elapsed >= delay:
            self.allowed = want
            self._clear_arming()
            self.reason = self._steady(surplus_watts, battery_soc)
            return self.allowed

        remaining = max(0.0, delay - elapsed)
        verb = "Granting" if want else "Revoking"
        self.reason = f"{verb} in {remaining:.0f}s. {self._condition(surplus_watts, battery_soc)}"
        return self.allowed

    def _target(self, surplus: float | None, battery: float | None) -> bool | None:
        if surplus is None:
            return False
        if self.config.min_battery_soc is not None:
            if battery is None or battery < self.config.min_battery_soc:
                return False
        if surplus >= self.config.start_surplus_watts:
            return True
        if surplus <= self.config.stop_surplus_watts:
            return False
        return None

    def _steady(self, surplus: float | None, battery: float | None) -> str:
        if self.allowed:
            return (
                "Mining is permitted. "
                + self._condition(surplus, battery)
                + f" Start threshold is {self.config.start_surplus_watts:.0f} W."
            )
        if surplus is None:
            return (
                "Mining is not permitted. Surplus is unknown. "
                "A missing or unreadable sensor is treated as no permission."
            )
        if (
            self.config.min_battery_soc is not None
            and (battery is None or battery < self.config.min_battery_soc)
        ):
            if battery is None:
                return (
                    "Mining is not permitted. Battery state of charge is unknown, "
                    f"and the floor is {self.config.min_battery_soc:.0f}%."
                )
            return (
                f"Mining is not permitted. Battery is {battery:.0f}%, "
                f"below the {self.config.min_battery_soc:.0f}% floor."
            )
        return (
            "Mining is not permitted. "
            + self._condition(surplus, battery)
            + f" Stop threshold is {self.config.stop_surplus_watts:.0f} W."
        )

    def _condition(self, surplus: float | None, battery: float | None) -> str:
        parts = [f"Surplus is {_watts(surplus)}"]
        if self.config.min_battery_soc is not None:
            if battery is None:
                parts.append("battery state of charge is unknown")
            else:
                parts.append(f"battery is {battery:.0f}%")
        return ", ".join(parts) + "."

    def _clear_arming(self) -> None:
        self.arming = None
        self._arming_since = None
        self.hold_elapsed = 0.0
        self.hold_required = 0.0


def _watts(value: float | None) -> str:
    if value is None:
        return "unknown"
    return f"{value:.0f} W"


def allocate_power(
    wanting: list[tuple[str, float, int]],
    cap_watts: float | None,
) -> set[str]:
    """Choose which machines fit an availability cap. Watts are a budget, not a price."""
    if cap_watts is None:
        return {machine_id for machine_id, _, _ in wanting}
    ordered = sorted(wanting, key=lambda item: (-item[2], item[0]))
    remaining = cap_watts
    chosen: set[str] = set()
    for machine_id, watts, _priority in ordered:
        draw = max(0.0, watts)
        if draw <= remaining + 1e-6:
            chosen.add(machine_id)
            remaining -= draw
    return chosen
