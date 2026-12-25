"""The rules say what the SLO files say, and the committed file is the one they make."""

import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from lab_slos.alerts import rules
from lab_slos.cli import main
from lab_slos.files import Availability, Freshness, Latency, Slo

FIXTURES = Path(__file__).parent / "fixtures" / "slos"


def slo(indicator: Availability | Latency | Freshness, target: float) -> Slo:
    return Slo("place-order-speed", "place-order", "It feels immediate.", indicator, target)


def alerts(of: Slo) -> list[dict[str, Any]]:
    return [rule for rule in rules(of) if "alert" in rule]


# Rules written out in full, one of each kind, so that a mistake in the code
# that writes them can't pass for what they should be.


def test_the_share_of_failed_requests() -> None:
    assert rules(slo(Availability(), 99.5))[0] == {
        "record": "slo:bad_ratio:rate30s",
        "expr": '(sum(rate(traefik_router_requests_total{journey="place-order",code=~"5.."}[30s]))'
        " or vector(0))\n"
        '  / sum(rate(traefik_router_requests_total{journey="place-order"}[30s]))',
        "labels": {"slo": "place-order-speed", "journey": "place-order"},
    }


def test_the_share_of_slow_answers() -> None:
    assert rules(slo(Latency(500), 99))[2] == {
        "record": "slo:bad_ratio:rate12m",
        "expr": "1 -\n"
        "  sum(rate(traefik_router_request_duration_seconds_bucket"
        '{journey="place-order",code!~"5..",le="0.5"}[12m]))\n'
        "  / sum(rate(traefik_router_request_duration_seconds_count"
        '{journey="place-order",code!~"5.."}[12m]))',
        "labels": {"slo": "place-order-speed", "journey": "place-order"},
    }


def test_the_share_of_late_orders() -> None:
    assert rules(slo(Freshness(30, 40), 99))[1] == {
        "record": "slo:bad_ratio:rate2m",
        "expr": "sum(rate(cnpg_orders_late_total[2m]))\n  / sum(rate(cnpg_orders_due_total[2m]))",
        "labels": {"slo": "place-order-speed", "journey": "place-order"},
    }


def test_the_alerts_for_late_orders() -> None:
    fast, slow = alerts(slo(Freshness(30, 40), 99))
    assert fast["expr"] == (
        'slo:bad_ratio:rate30s{slo="place-order-speed"} > 0.144\n'
        '  and slo:bad_ratio:rate2m{slo="place-order-speed"} > 0.144\n'
        "  and on() sum(increase(cnpg_orders_late_total[2m])) >= 10"
    )
    assert slow["expr"] == (
        'slo:bad_ratio:rate2m{slo="place-order-speed"} > 0.06\n'
        '  and slo:bad_ratio:rate12m{slo="place-order-speed"} > 0.06\n'
        "  and on() sum(increase(cnpg_orders_late_total[12m])) >= 10"
    )
    labels = {"severity": "page", "slo": "place-order-speed", "journey": "place-order"}
    assert fast["labels"] == labels | {"burn": "fast"}
    assert slow["labels"] == labels | {"burn": "slow"}
    assert fast["annotations"]["summary"] == (
        "place-order is late: more than 14.4% of the orders due in the last 2 minutes weren't "
        "completed within 30 seconds. The promise in danger: It feels immediate."
    )
    assert slow["annotations"]["summary"] == (
        "place-order is late too often: more than 6% of the orders due in the last 12 minutes "
        "weren't completed within 30 seconds. The promise in danger: It feels immediate."
    )


def test_the_fast_alert() -> None:
    fast, _ = alerts(slo(Latency(500), 99))
    assert fast == {
        "alert": "PlaceOrderSpeedFastBurn",
        "expr": 'slo:bad_ratio:rate30s{slo="place-order-speed"} > 0.144\n'
        '  and slo:bad_ratio:rate2m{slo="place-order-speed"} > 0.144\n'
        "  and on() (\n"
        "    sum(increase(traefik_router_request_duration_seconds_count"
        '{journey="place-order",code!~"5.."}[2m]))\n'
        "    - sum(increase(traefik_router_request_duration_seconds_bucket"
        '{journey="place-order",code!~"5..",le="0.5"}[2m]))\n'
        "  ) >= 10",
        "keep_firing_for": "15s",
        "labels": {
            "severity": "page",
            "slo": "place-order-speed",
            "journey": "place-order",
            "burn": "fast",
        },
        "annotations": {
            "summary": "place-order is slow: more than 14.4% of its answers took over 500 ms in "
            "the last 2 minutes. The promise in danger: It feels immediate.",
            "runbook_url": "https://github.com/manshubh/reliability-lab/blob/main/docs/runbooks/"
            "PlaceOrderSpeed.md",
            "dashboard_url": "http://localhost:3000/d/lab-journeys",
        },
    }


def test_the_slow_alert() -> None:
    _, slow = alerts(slo(Availability(), 99.5))
    assert slow == {
        "alert": "PlaceOrderSpeedSlowBurn",
        "expr": 'slo:bad_ratio:rate2m{slo="place-order-speed"} > 0.03\n'
        '  and slo:bad_ratio:rate12m{slo="place-order-speed"} > 0.03\n'
        "  and on() sum(increase(traefik_router_requests_total"
        '{journey="place-order",code=~"5.."}[12m])) >= 10',
        "keep_firing_for": "15s",
        "labels": {
            "severity": "page",
            "slo": "place-order-speed",
            "journey": "place-order",
            "burn": "slow",
        },
        "annotations": {
            "summary": "place-order fails too often: more than 3% of its requests failed in "
            "the last 12 minutes. The promise in danger: It feels immediate.",
            "runbook_url": "https://github.com/manshubh/reliability-lab/blob/main/docs/runbooks/"
            "PlaceOrderSpeed.md",
            "dashboard_url": "http://localhost:3000/d/lab-journeys",
        },
    }


@pytest.mark.parametrize(
    ("target", "fast", "slow"),
    [
        (95, ("0.72", "72%"), ("0.3", "30%")),
        (99, ("0.144", "14.4%"), ("0.06", "6%")),
        (99.5, ("0.072", "7.2%"), ("0.03", "3%")),
        (99.7, ("0.0432", "4.32%"), ("0.018", "1.8%")),
    ],
)
def test_limits_can_be_read(target: float, fast: tuple[str, str], slow: tuple[str, str]) -> None:
    for alert, (share, percent) in zip(
        alerts(slo(Availability(), target)), (fast, slow), strict=True
    ):
        # Twice: in the short window, and in the long one.
        assert re.findall(r"> (\S+)", alert["expr"]) == [share, share]
        assert f" more than {percent} of its requests failed" in alert["annotations"]["summary"]


@pytest.mark.parametrize(
    ("threshold_ms", "le"), [(5, "0.005"), (250, "0.25"), (1000, "1.0"), (2500, "2.5")]
)
def test_the_bucket_is_named_as_prometheus_names_it(threshold_ms: int, le: str) -> None:
    recorded = rules(slo(Latency(threshold_ms), 99))[0]
    assert f',le="{le}"}}' in recorded["expr"]


@pytest.fixture
def written(tmp_path: Path) -> Path:
    file = tmp_path / "alerts.yaml"
    assert main(["write-alerts", str(FIXTURES), str(file)]) == 0
    return file


def check(slos: Path, file: Path) -> int:
    folder = file.parent / "promtool"
    return main(["check-alerts", str(slos), str(file), "--promtool-files", str(folder)])


def test_what_was_written_passes_the_check(written: Path) -> None:
    assert check(FIXTURES, written) == 0


def test_the_check_shows_what_differs_and_what_to_do(
    written: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    slos = tmp_path / "slos"
    shutil.copytree(FIXTURES, slos)
    file = slos / "browse-latency.yaml"
    file.write_text(file.read_text().replace("percent: 99", "percent: 98"))
    assert check(slos, written) == 1
    message = capsys.readouterr().err
    assert f"{written} isn't what the SLO files ask for" in message
    assert '-        slo:bad_ratio:rate30s{slo="browse-latency"} > 0.144' in message
    assert '+        slo:bad_ratio:rate30s{slo="browse-latency"} > 0.288' in message
    assert "browse-availability" not in message
    assert "run 'make alerts'" in message


def test_a_missing_file_does_not_pass(tmp_path: Path) -> None:
    assert check(FIXTURES, tmp_path / "nowhere.yaml") == 1


def test_nothing_is_written_when_an_slo_file_is_wrong(written: Path, tmp_path: Path) -> None:
    before = written.read_text()
    no_slos = tmp_path / "none"
    no_slos.mkdir()
    assert main(["write-alerts", str(no_slos), str(written)]) == 1
    assert written.read_text() == before
