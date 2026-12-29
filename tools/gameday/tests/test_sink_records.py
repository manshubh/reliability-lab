"""The alert sink's record is read whole, and each time that an alert rang is told from the next."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from lab_gameday import sink
from lab_gameday.seams import LabError

LINES = (Path(__file__).parent / "fixtures" / "sink-e03.jsonl").read_text()
START = datetime(2027, 1, 15, 8, tzinfo=UTC).timestamp()


def at(seconds: float) -> str:
    return datetime.fromtimestamp(START + seconds, UTC).isoformat().replace("+00:00", "Z")


def delivery(received: float, began: float, over: float | None, alert: str = "A") -> dict[str, Any]:
    return {
        "received_at": at(received),
        "starts_at": at(began),
        "ends_at": None if over is None else at(over),
        "fingerprint": alert,
        "labels": {"alertname": alert},
        "annotations": {},
    }


def test_it_asks_a_second_sooner_by_the_sinks_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = []

    def service(*question: str) -> str:
        asked.append(question)
        return LINES

    monkeypatch.setattr(sink, "service", service)
    assert sink.records(START + 0.25) == [json.loads(line) for line in LINES.splitlines()]
    since = "/alerts?since=2027-01-15T07:59:59.250Z"
    assert asked == [("monitoring", "alert-sink:http", since)]


def test_no_delivery_is_an_answer_and_half_a_line_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sink, "service", lambda *_: "")
    assert sink.records(START) == []
    monkeypatch.setattr(sink, "service", lambda *_: LINES[:-40])
    with pytest.raises(LabError, match="can't be read"):
        sink.records(START)


@pytest.mark.parametrize(
    ("deliveries", "rings"),
    [
        ([delivery(75, 70, None)], [(75, None)]),
        ([delivery(75, 70, None), delivery(130, 70, 125)], [(75, 130)]),
        # Sent again: after 12 hours, or because Alertmanager was started again
        ([delivery(75, 70, None), delivery(90, 70, None)], [(75, None)]),
        # The end sent again: the first time counts, and it isn't on again
        (
            [delivery(75, 70, None), delivery(130, 70, 125), delivery(140, 70, 125)],
            [(75, 130)],
        ),
        # It ends and rings again
        (
            [delivery(75, 70, None), delivery(130, 70, 125), delivery(160, 155, None)],
            [(75, 130), (160, None)],
        ),
        # It ended and began again between two of Alertmanager's looks: only the end tells
        ([delivery(75, 70, None), delivery(190, 128, 185)], [(75, 190)]),
        # Only the end was delivered since then
        ([delivery(5, -300, -2)], [(5, 5)]),
        # Two alerts at once
        ([delivery(75, 70, None), delivery(76, 71, None, "B")], [(75, None), (76, None)]),
    ],
)
def test_rings(deliveries: list[dict[str, Any]], rings: list[tuple[float, float | None]]) -> None:
    found = [
        (ring.reached - START, None if ring.ended is None else ring.ended - START)
        for ring in sink.rings(deliveries)
    ]
    assert found == rings
