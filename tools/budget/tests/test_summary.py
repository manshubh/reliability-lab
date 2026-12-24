"""What a reader sees, and what a run on GitHub does with it."""

import copy
from pathlib import Path
from typing import Any

import pytest

from lab_budget import cli, lab
from lab_budget.summary import render

BUDGET: dict[str, Any] = {
    "schema_version": 1,
    "run": {
        "id": "20261224T101500Z-c787ef0",
        "started": "2026-12-24T10:15:00+00:00",
        "ended": "2026-12-24T10:21:05+00:00",
        "commit": "c787ef0b937d777cd00c41679c6ad9b1112d55dc",
        "dirty": False,
        "environment": "local",
        "url": None,
    },
    "machine": {
        "os": "Ubuntu 24.04.3 LTS",
        "docker_os": "Ubuntu 24.04.3 LTS",
        "architecture": "x86_64",
        "cpus": 4,
        "memory_bytes": 16 * 2**30,
        "cpu_model": "AMD EPYC 7763 64-Core Processor",
        "cloud": "Azure",
        "product_name": "Virtual Machine",
        "runner_image": None,
        "docker_version": "29.8.2",
        "kernel": "6.14.0-1012-azure",
    },
    "setup": {
        "started": "2026-12-24T10:00:00+00:00",
        "finished": True,
        "seconds": 338,
        "fresh_cluster": True,
        "image_cache_bytes_before_pulls": 1_000_000_000,
        "disk_free_bytes_before_pulls": 80_000_000_000,
        "steps": [
            {"script": "platform/cluster/up.sh", "name": f"step {seconds}", "seconds": seconds}
            for seconds in (5, 90, 10, 20, 61, 7)
        ],
    },
    "at_rest": {
        "window_seconds": 300,
        "memory": {
            "total_bytes": 16 * 2**30,
            "used_bytes": 4 * 2**30,
            "free_share": 0.75,
        },
        "cpu": {
            "count": 4,
            "busy_cores": 0.55,
            "steal_cores": 0.02,
            "iowait_cores": 0.01,
            "busiest_minute_cores": 0.71,
            "free_share": 0.8575,
        },
        "namespaces": [
            {"namespace": "monitoring", "memory_bytes": 1024 * 2**20, "cpu_cores": 0.136},
            {"namespace": "app", "memory_bytes": 256 * 2**20, "cpu_cores": 0.046},
        ],
        "pods": [],
        "prometheus": {"samples_per_second": 6171.1, "grafana_samples_per_second": 1023.6},
    },
    "images": {"running": [], "unpinned": [], "bytes_per_node": {}},
    "disk": {
        "free_bytes": 70_000_000_000,
        "total_bytes": 145_000_000_000,
        "nodes_bytes": {"lab-control-plane": 2_000_000_000, "lab-worker": 2_500_000_000},
        "caches_bytes": {"lab-cache-docker": 500_000_000, "lab-cache-quay": 400_000_000},
        "registry_bytes": 100_000_000,
    },
}
BUDGET["targets"] = cli.targets(BUDGET["at_rest"])


def changed(**sections: dict[str, Any] | None) -> dict[str, Any]:
    """BUDGET with the keys of some sections replaced, or whole sections by None."""
    budget = copy.deepcopy(BUDGET)
    for name, values in sections.items():
        budget[name] = None if values is None else {**budget[name], **values}
    budget["targets"] = cli.targets(budget["at_rest"])
    return budget


def test_the_summary_of_a_healthy_run() -> None:
    text = render(BUDGET)
    assert "Measured on this machine at commit `c787ef0b937d`, 2026-12-24 10:15 UTC." in text
    assert "AMD EPYC 7763 64-Core Processor (x86_64), Ubuntu 24.04.3 LTS, Azure" in text
    assert "has 4 CPUs and 16.0 GiB of memory" in text
    assert "| Memory free | at least 30.0% | 75.0% | met | 4.0 GiB of 16.0 GiB used |" in text
    assert "| CPU free | at least 20.0% | 85.8% | met | 0.55 of 4 cores busy" in text
    assert "`make up` took **5 min 38 s** for a new cluster" in text
    assert "The image caches held 1.0 GB" in text
    assert "| monitoring | 1,024 MiB | 0.136 |" in text
    assert "| **All containers** | **1,280 MiB** | **0.182** |" in text
    assert "6,171 samples a second, 1,024 of them Grafana's own" in text
    assert "The 2 nodes take 4.5 GB, the image caches 0.9 GB" in text
    assert "Every image that isn't part of the kind node image runs by digest." in text
    # Someone reads it in 30 seconds.
    assert len(text.splitlines()) < 50


def test_the_summary_lists_the_slowest_steps_first() -> None:
    rows = [line for line in render(BUDGET).splitlines() if line.startswith("| step")]
    assert [row.split(" | ")[2] for row in rows] == [
        "1 min 30 s |",
        "1 min 1 s |",
        "20 s |",
        "10 s |",
        "7 s |",
    ]


def test_a_missed_target_stands_out() -> None:
    memory = {"total_bytes": 10 * 2**30, "used_bytes": 7.5 * 2**30, "free_share": 0.25}
    text = render(changed(at_rest={"memory": memory}))
    assert "| Memory free | at least 30.0% | 25.0% | **missed** |" in text
    assert "| CPU free | at least 20.0% | 85.8% | met |" in text


def test_a_rerun_on_an_existing_cluster_has_no_setup_time() -> None:
    text = render(changed(setup={"fresh_cluster": False, "seconds": 45}))
    assert "**Not a setup time.** The last `make up` found a cluster" in text
    assert "for a new cluster" not in text


def test_an_unfinished_setup_says_where_it_stopped() -> None:
    steps = [{"script": "platform/data/up.sh", "name": "install the operator", "seconds": None}]
    text = render(changed(setup={"finished": False, "steps": steps}))
    assert 'It stopped in `platform/data/up.sh`, in the step "install the operator".' in text


def test_no_record_of_the_setup() -> None:
    assert "the last `make up` left no record" in render(changed(setup=None))


def test_an_image_without_a_digest_is_named() -> None:
    text = render(changed(images={"unpinned": ["example.com/api:1"]}))
    assert "**Running without a digest:** `example.com/api:1`." in text


def test_a_run_on_github_warns_and_adds_to_its_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    page = tmp_path / "page.md"
    page.write_text("from an earlier step\n")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(page))
    cpu = {**BUDGET["at_rest"]["cpu"], "free_share": 0.15}
    budget = changed(
        run={"environment": "ci", "url": "https://example.com/runs/1"}, at_rest={"cpu": cpu}
    )

    cli.write(budget, tmp_path / "evidence" / "1")

    assert page.read_text().startswith("from an earlier step\n# What the lab needs")
    assert "[in GitHub Actions](https://example.com/runs/1)" in page.read_text()
    assert {f.name for f in (tmp_path / "evidence" / "1").iterdir()} == {
        "budget.json",
        "summary.md",
    }
    warnings = [line for line in capsys.readouterr().out.splitlines() if "::warning::" in line]
    assert warnings == ["::warning::CPU free: 15.0%, the target is at least 20.0%"]


def test_a_run_on_a_laptop_prints_no_warning_for_github(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.write(BUDGET, tmp_path)
    assert "::" not in capsys.readouterr().out


def test_without_a_lab_it_says_what_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refused(*command: str) -> str:
        if command[0] == "kubectl":
            raise lab.LabError("connection refused")
        return ""

    monkeypatch.setattr(lab, "output", refused)
    out = tmp_path / "run"
    assert cli.main([str(out), "--steps", "steps.tsv"]) == 1
    assert "Run 'make up' first." in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize("value", ["59", "a minute", "-60", "1.5"])
def test_a_watch_too_short_or_no_number(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAB_BUDGET_SECONDS", value)
    with pytest.raises(lab.LabError, match="LAB_BUDGET_SECONDS"):
        cli.watch_seconds()


def test_the_watch_lasts_five_minutes_unless_told_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LAB_BUDGET_SECONDS", raising=False)
    assert cli.watch_seconds() == 300
    monkeypatch.setenv("LAB_BUDGET_SECONDS", "90")
    assert cli.watch_seconds() == 90
