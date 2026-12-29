"""The committed experiments: what they break is there, and what they measure can be measured."""

import re
from pathlib import Path

import pytest
import yaml

from lab_gameday.checks import PEAK_WINDOW_SECONDS, SETTLED_SECONDS
from lab_gameday.files import load, read_names
from lab_gameday.measures import FRESH_SECONDS, MEASURES
from lab_gameday.model import Crash, Delay, Experiment, spelled

REPO = Path(__file__).parents[3]
EXPERIMENTS = {
    experiment.id[:3]: experiment
    for experiment in load(
        REPO / "experiments",
        read_names(
            REPO / "reliability/slos", REPO / "reliability/alerts", REPO / "app/deploy/base"
        ),
    )
}


def replicas(service: str) -> int:
    """How many pods the service has. Fails unless exactly one Deployment is called that."""
    [found] = [
        manifest["spec"]["replicas"]
        for file in (REPO / "app/deploy/base").glob("*.yaml")
        for manifest in yaml.safe_load_all(file.read_text())
        if manifest["kind"] == "Deployment" and manifest["metadata"]["name"] == service
    ]
    assert isinstance(found, int)
    return found


def test_a_crash_leaves_another_pod() -> None:
    fault = EXPERIMENTS["e01"].fault
    assert isinstance(fault, Crash)
    assert replicas(fault.service) == 2
    # Each container three times, in turns.
    assert fault.duration / fault.every == 6


def test_the_delay_hits_everybody_who_asks_the_database() -> None:
    fault = EXPERIMENTS["e02"].fault
    assert isinstance(fault, Delay)
    assert all(replicas(service) for service in fault.to)
    database = (REPO / "platform/data/orders-db.yaml").read_text()
    assert f"kind: Cluster\nmetadata:\n  name: {fault.source}\n" in database


@pytest.mark.parametrize("experiment", EXPERIMENTS.values(), ids=EXPERIMENTS)
def test_what_a_run_keeps_of_an_experiment_can_be_read_back(experiment: Experiment) -> None:
    kept = experiment.model_dump(mode="json", by_alias=True)
    assert Experiment.model_validate(kept) == experiment


def test_prometheus_records_the_burn_rates_that_are_judged() -> None:
    rules = (REPO / "reliability/alerts/slos.yaml").read_text()
    for window in (SETTLED_SECONDS, PEAK_WINDOW_SECONDS):
        assert f"record: slo:bad_ratio:rate{spelled(window)}\n" in rules


def test_a_pool_has_as_many_connections_as_the_limits_assume() -> None:
    source = (REPO / "app/internal/database/database.go").read_text()
    assert re.findall(r'"DB_MAX_CONNS", (\d+)\)', source) == [
        str(MEASURES["db-connections-in-use"].highest)
    ]
    for file in (REPO / "app/deploy/base").glob("*.yaml"):
        assert "DB_MAX_CONNS" not in file.read_text()


@pytest.mark.parametrize("name", MEASURES)
def test_a_measure_looks_back_as_far_as_its_query(name: str) -> None:
    windows = {int(window) for window in re.findall(r"\[(\d+)s\]", MEASURES[name].query or "")}
    # That one only asks for the last reading.
    assert windows - {FRESH_SECONDS} == {MEASURES[name].looks_back} - {0}
