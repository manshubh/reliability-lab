"""The arithmetic, on answers recorded from the lab's Prometheus."""

import json
from pathlib import Path
from typing import Any

import pytest

from lab_budget.lab import LabError, Sample, parse
from lab_budget.usage import at_rest, by_pod, cpu, memory

# Each query that at_rest asks for a window of 300 s, and Prometheus's answer
# to it, with only a few of the pods.
RECORDED: dict[str, Any] = json.loads(
    (Path(__file__).parent / "fixtures" / "prometheus.json").read_text()
)
MODES = {
    "user": 0.33,
    "system": 0.15,
    "softirq": 0.09,
    "irq": 0.0,
    "nice": 0.0,
    # Far too little for 4 cores, as in OrbStack's VM.
    "idle": 1.9,
    "iowait": 0.01,
    "steal": 0.0,
}


def ask(query: str) -> list[Sample]:
    return parse(json.dumps(RECORDED[query]), query)


def test_busy_is_the_sum_of_the_working_modes() -> None:
    use = cpu(MODES, 4, 0.7)
    assert use["busy_cores"] == pytest.approx(0.57)
    assert use["iowait_cores"] == 0.01
    assert use["busiest_minute_cores"] == 0.7
    # 1 - idle would say that 2.1 cores are busy, and 48% free.
    assert use["free_share"] == pytest.approx(1 - 0.57 / 4)


def test_stolen_time_is_neither_busy_nor_free() -> None:
    use = cpu({**MODES, "steal": 1.0}, 4, 0.7)
    assert use["busy_cores"] == pytest.approx(0.57)
    assert use["steal_cores"] == 1.0
    assert use["free_share"] == pytest.approx(1 - 1.57 / 4)


def test_a_missing_mode_is_an_error() -> None:
    with pytest.raises(LabError, match="mode steal"):
        cpu({mode: cores for mode, cores in MODES.items() if mode != "steal"}, 4, 0.7)


def test_memory() -> None:
    assert memory(total=1000, available=600) == {
        "total_bytes": 1000,
        "used_bytes": 400,
        "free_share": 0.6,
    }


def test_at_rest_counts_the_machine_once() -> None:
    measured = at_rest(ask, 300)
    # The recording has the same machine four times, once from each node.
    assert len(ask("node_memory_MemTotal_bytes")) == 4
    assert measured["memory"]["total_bytes"] == 10490785792
    assert measured["cpu"]["count"] == 4
    assert 0.3 < measured["cpu"]["busy_cores"] < 1
    assert measured["cpu"]["busy_cores"] <= measured["cpu"]["busiest_minute_cores"]
    assert measured["window_seconds"] == 300


def test_at_rest_adds_pods_up_by_namespace() -> None:
    measured = at_rest(ask, 300)
    pods, namespaces = measured["pods"], measured["namespaces"]
    assert {n["namespace"] for n in namespaces} == {"monitoring", "app", "kube-system"}
    monitoring = next(n for n in namespaces if n["namespace"] == "monitoring")
    members = [p for p in pods if p["namespace"] == "monitoring"]
    assert len(members) == 2
    assert monitoring["memory_bytes"] == sum(p["memory_bytes"] for p in members)
    assert monitoring["cpu_cores"] == pytest.approx(sum(p["cpu_cores"] for p in members))
    # The largest first.
    assert pods == sorted(pods, key=lambda p: -p["memory_bytes"])


def test_an_empty_answer_is_an_error_not_a_zero() -> None:
    empty = '{"status":"success","data":{"resultType":"vector","result":[]}}'
    with pytest.raises(LabError, match="no data for: some_metric"):
        parse(empty, "some_metric")


def test_a_pod_without_cpu_time_is_an_error() -> None:
    def ask_half(query: str) -> list[Sample]:
        pods = ["old", "new"] if "memory" in query else ["old"]
        return [Sample({"namespace": "app", "pod": pod}, 1.0) for pod in pods]

    with pytest.raises(LabError, match="pod new in app"):
        by_pod(ask_half, "[300s]")
