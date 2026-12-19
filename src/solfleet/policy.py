from __future__ import annotations

_ON = {"on", "true", "yes", "1"}
_OFF = {"off", "false", "no", "0"}


def flag_from_state(state: object) -> bool | None:
    """Read a Home Assistant mining_allowed value. Anything unclear is unknown."""
    if isinstance(state, bool):
        return state
    if state is None:
        return None
    text = str(state).strip().lower()
    if text in _ON:
        return True
    if text in _OFF:
        return False
    return None


class MiningFlagPolicy:
    """Follow one sensor. A missing or unclear value does not permit mining."""

    def __init__(self) -> None:
        self.allowed = False
        self.reason = "Mining is not permitted until the mining_allowed sensor is on."
        self.arming = None
        self.hold_elapsed = 0.0
        self.hold_required = 0.0

    def update(self, flag: bool | None, *, sensor: str | None, state: str | None) -> bool:
        if flag is True:
            self.allowed = True
            label = sensor or "The mining flag"
            shown = state if state not in (None, "") else "on"
            self.reason = f"Mining is permitted. {label} is {shown}."
            return True
        self.allowed = False
        if flag is False:
            label = sensor or "The mining flag"
            shown = state if state not in (None, "") else "off"
            self.reason = f"Mining is not permitted. {label} is {shown}."
        elif sensor:
            self.reason = (
                f"Mining is not permitted. {sensor} is missing or unreadable. "
                "An unclear sensor is treated as no permission."
            )
        else:
            self.reason = (
                "Mining is not permitted. No mining_allowed sensor is configured. "
                "A missing sensor is treated as no permission."
            )
        return False
