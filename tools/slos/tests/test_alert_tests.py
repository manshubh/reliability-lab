"""The alerts' tests notice when the alerts don't work. promtool runs them, as in `make test`."""

import re
from dataclasses import replace
from pathlib import Path

import pytest

from lab_slos.alert_tests import run
from lab_slos.alerts import render
from lab_slos.files import load

SLOS = load(Path(__file__).parent / "fixtures" / "slos")


def failures(rules: str, folder: Path) -> str:
    file = folder / "alerts.yaml"
    file.write_text(rules)
    return run(SLOS, file, folder / "promtool")


@pytest.mark.parametrize("target", [95, 99.7])
def test_every_target_that_is_accepted_can_pass(tmp_path: Path, target: float) -> None:
    # On the quietest journey, where a stricter target is the hardest to judge.
    slos = [replace(slo, journey="view-order", target_percent=target) for slo in SLOS]
    file = tmp_path / "alerts.yaml"
    file.write_text(render(slos))
    assert run(slos, file, tmp_path / "promtool") == ""


def test_a_limit_that_is_too_high_is_noticed(tmp_path: Path) -> None:
    message = failures(render(SLOS).replace("> 0.072", "> 0.72"), tmp_path)
    assert "name: 20 times the allowed errors" in message
    assert "alertname: BrowseAvailabilityFastBurn" in message
    assert "BrowseLatency" not in message


def test_a_failed_expression_says_which_story_it_is_from(tmp_path: Path) -> None:
    message = failures(render(SLOS).replace(" or vector(0)", ""), tmp_path)
    assert "# browse-availability: everything fails for 5 minutes" in message


def test_a_failover_shows_that_rates_come_before_the_sum(tmp_path: Path) -> None:
    rules = re.sub(
        r"sum\(rate\((cnpg_orders_\w+)\[(\w+)\]\)\)", r"rate(sum(\1)[\2:5s])", render(SLOS)
    )
    message = failures(rules, tmp_path)
    assert "# process-order-freshness: the replica takes over from the primary" in message


def test_an_slo_without_rules_is_noticed(tmp_path: Path) -> None:
    assert "alertname: BrowseLatencyFastBurn" in failures(render(SLOS[:1]), tmp_path)
