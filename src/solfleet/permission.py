from __future__ import annotations

from datetime import datetime, timezone

from solfleet.models import Verdict


def parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _wake_after_seconds(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 60 or value > 86400:
        return None
    return value


def evaluate_permission(payload: object, *, machine_id: str, now: datetime) -> Verdict:
    """Fail closed. Only an explicit allow with a live lease for this machine starts mining."""
    if not isinstance(payload, dict):
        return Verdict.deny("Permission response was missing or malformed.")
    if payload.get("machine_id") != machine_id:
        return Verdict.deny("Permission response was for a different machine.")
    if now.tzinfo is None:
        return Verdict.deny("Controller clock had no timezone, so the lease was rejected.")

    shutdown = payload.get("shutdown_requested") is True
    wake_after = _wake_after_seconds(payload.get("wake_after_seconds"))
    reason = payload.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        reason = "Mining is not permitted."
    reason = reason.strip()[:300]

    if payload.get("allowed") is not True:
        return Verdict.deny(reason, shutdown_requested=shutdown, wake_after_seconds=wake_after)

    expires = parse_timestamp(payload.get("lease_expires_at"))
    if expires is None:
        return Verdict.deny("Permission lease was missing or not a timestamp.")
    if expires <= now:
        return Verdict.deny("Permission lease has expired.")

    limit = payload.get("power_limit_watts", None)
    if limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit < 0:
            return Verdict.deny("Power limit was malformed.")
        limit = float(limit)

    return Verdict.allow(reason, lease_expires_at=expires, power_limit_watts=limit)


def next_action(*, verdict: Verdict, miners_running: bool, now: datetime) -> str:
    """What the controller should do after a verdict. Loss of permission always stops miners."""
    allowed = verdict.allowed
    if allowed and verdict.lease_expires_at is not None and verdict.lease_expires_at <= now:
        allowed = False
    if not allowed:
        if miners_running:
            return "stop"
        if verdict.shutdown_requested:
            return "shutdown"
        return "hold"
    return "start"
