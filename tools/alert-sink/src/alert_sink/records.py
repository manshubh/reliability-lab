"""Turns one Alertmanager notification into records, one per alert."""

import json
import uuid
from datetime import UTC, datetime
from typing import Any


def utc(moment: datetime) -> str:
    """Write a time as the records do: 2026-01-31T09:30:00.125Z."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_time(text: str) -> datetime:
    """Read an RFC 3339 time, or raise ValueError."""
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError(f"{text!r} has no time zone")
    return moment


def _get[T](fields: Any, name: str, kind: type[T]) -> T:
    value = fields.get(name) if isinstance(fields, dict) else None
    if not isinstance(value, kind):
        raise ValueError(f"{name} must be a {kind.__name__}, got {value!r:.80}")
    return value


def read_notification(body: bytes, received_at: datetime) -> list[dict[str, Any]]:
    """Return one record for each alert in the body of a webhook request.

    Raise ValueError, saying what is wrong, for anything that isn't version 4
    of Alertmanager's webhook payload.
    """
    payload = json.loads(body)
    if _get(payload, "version", str) != "4":
        raise ValueError(f"version must be 4, got {payload['version']:.80}")
    delivery = str(uuid.uuid4())
    records = []
    for alert in _get(payload, "alerts", list):
        # The alert's own status: a group can hold firing and resolved ones.
        status = _get(alert, "status", str)
        if status not in ("firing", "resolved"):
            raise ValueError(f"status must be firing or resolved, got {status:.80}")
        starts_at, ends_at = _get(alert, "startsAt", str), _get(alert, "endsAt", str)
        parse_time(starts_at)
        parse_time(ends_at)
        records.append(
            {
                "received_at": utc(received_at),
                "delivery": delivery,
                "status": status,
                "starts_at": starts_at,
                # While an alert fires, Alertmanager sends the year 1.
                "ends_at": ends_at if status == "resolved" else None,
                "fingerprint": _get(alert, "fingerprint", str),
                "labels": _get(alert, "labels", dict),
                "annotations": _get(alert, "annotations", dict),
                "group_key": _get(payload, "groupKey", str),
                "reason": payload.get("notification_reason"),
            }
        )
    if not records:
        raise ValueError("alerts is empty")
    return records
