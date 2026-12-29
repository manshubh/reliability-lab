"""Read what reached the alert sink, the place where a person's phone would be."""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from lab_gameday.kubectl import service
from lab_gameday.seams import LabError
from lab_load.prometheus import CLOCKS_APART_SECONDS


def records(since: float) -> list[dict[str, Any]]:
    """Every delivery of an alert that the sink received from then on, oldest first.

    Their fields are in tools/alert-sink/src/alert_sink/records.py. None at all is an
    answer. A sink that can't be asked raises LabError: nobody knows then what rang.
    """
    # The sink goes by the clock of Docker's machine. One delivery too many can be told
    # by its time, and one that is missing can't.
    start = datetime.fromtimestamp(since - CLOCKS_APART_SECONDS, UTC)
    # With a Z. In a query, the + of +00:00 would be a space.
    path = f"/alerts?since={start.isoformat(timespec='milliseconds').replace('+00:00', 'Z')}"
    lines = service("monitoring", "alert-sink:http", path).splitlines()
    try:
        return [json.loads(line) for line in lines]
    except ValueError as error:
        raise LabError(f"the alert sink's answer can't be read: {error}") from None


@dataclass
class Ring:
    """One time that an alert rang. Its times are in seconds since 1970, by the lab's clock."""

    alert: str
    # The record of its first delivery, with the labels and annotations that it came with.
    delivery: Mapping[str, Any]
    # When it began and when it was over, by Prometheus's word. None: it is still on.
    began: float
    over: float | None
    # When the sink heard of the one and of the other.
    reached: float
    ended: float | None


def rings(records: Iterable[Mapping[str, Any]]) -> list[Ring]:
    """Each time that an alert rang, in the order in which the sink heard of them.

    An alert that ends and starts again within 10 s can be one ring here: Alertmanager
    looks only that often, and sends nothing if it sees no change.
    """
    found: list[Ring] = []
    latest: dict[str, Ring] = {}
    for record in records:
        alert, reached = record["fingerprint"], _seconds(record["received_at"])
        over = _seconds(record["ends_at"]) if record["ends_at"] else None
        ring = latest.get(alert)
        # Alertmanager sends the same thing again if it got no answer: that is no new ring.
        if ring is None or ring.over not in (None, over):
            name, began = record["labels"]["alertname"], _seconds(record["starts_at"])
            ring = Ring(name, record, began, None, reached, None)
            found.append(ring)
            latest[alert] = ring
        if ring.over is None and over is not None:
            ring.over, ring.ended = over, reached
    return found


def _seconds(time: str) -> float:
    return datetime.fromisoformat(time).timestamp()
