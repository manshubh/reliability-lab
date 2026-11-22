"""Mistakes in a panel that Grafana wouldn't report: it would only look wrong."""

import json
import re
from collections import Counter
from itertools import combinations
from pathlib import Path
from typing import Any

import pytest

from lab_dashboards.generate import DASHBOARDS, render
from lab_dashboards.thresholds import JOURNEYS

REPO = Path(__file__).parents[3]

BOARDS: dict[str, dict[str, Any]] = {
    name: json.loads(render(build())) for name, build in DASHBOARDS.items()
}
PANELS = [
    pytest.param(panel, id=f"{board['title']}: {panel['title']}")
    for board in BOARDS.values()
    for panel in board["panels"]
]


@pytest.mark.parametrize("panel", PANELS)
def test_every_panel_is_complete(panel: dict[str, Any]) -> None:
    assert panel["title"]
    assert panel["description"]
    assert panel["fieldConfig"]["defaults"]["unit"]
    assert panel["datasource"]["uid"] == "prometheus"
    assert panel["targets"]
    for target in panel["targets"]:
        assert target["expr"]
        assert target["legendFormat"]
        assert target["datasource"]["uid"] == "prometheus"
    # The refId is all that tells a panel's queries apart.
    assert not repeated(target["refId"] for target in panel["targets"])


@pytest.mark.parametrize("panel", PANELS)
def test_every_rate_is_over_one_minute(panel: dict[str, Any]) -> None:
    # The same window everywhere, so two panels can be compared, and a fixed
    # one, so a panel reads the same at every zoom ($__rate_interval doesn't).
    for target in panel["targets"]:
        assert set(re.findall(r"\[([^]]+)\]\)", target["expr"])) <= {"1m"}


@pytest.mark.parametrize("panel", PANELS)
def test_errors_read_0_when_nothing_failed(panel: dict[str, Any]) -> None:
    # A status code that never occurred has no series, so a query for errors
    # alone shows "No data" on a healthy system.
    for target in panel["targets"]:
        if "code=~" in target["expr"]:
            assert " or 0 * " in target["expr"]


@pytest.mark.parametrize("board", BOARDS.values(), ids=BOARDS)
def test_panels_fill_the_grid_without_overlapping(board: dict[str, Any]) -> None:
    cells = {
        panel["title"]: {
            (x, y)
            for x in range(panel["gridPos"]["x"], panel["gridPos"]["x"] + panel["gridPos"]["w"])
            for y in range(panel["gridPos"]["y"], panel["gridPos"]["y"] + panel["gridPos"]["h"])
        }
        for panel in board["panels"]
    }
    for (one, its_cells), (other, other_cells) in combinations(cells.items(), 2):
        assert not its_cells & other_cells, f"{one!r} and {other!r} overlap"
    taken = set().union(*cells.values())
    bottom = max(y for _, y in taken)
    assert taken == {(x, y) for x in range(24) for y in range(bottom + 1)}


def test_names_are_unique() -> None:
    assert not repeated(board["uid"] for board in BOARDS.values())
    assert not repeated(board["title"] for board in BOARDS.values())
    for board in BOARDS.values():
        assert not repeated(panel["title"] for panel in board["panels"])
        assert not repeated(panel["id"] for panel in board["panels"])


def test_links_lead_to_a_dashboard_that_exists() -> None:
    uids = {f"/d/{board['uid']}" for board in BOARDS.values()}
    for board in BOARDS.values():
        assert {link["url"] for link in board["links"]} == uids - {f"/d/{board['uid']}"}
        # Grafana puts a link that has a placement in a menu, or nowhere at all.
        assert not any("placement" in link for link in board["links"])


def test_dashboards_cannot_be_edited_in_grafana() -> None:
    assert not any(board["editable"] for board in BOARDS.values())


def test_every_dashboard_gets_a_configmap() -> None:
    # One that isn't listed here is generated and checked, but never loaded.
    kustomization = (REPO / "reliability/dashboards/kustomization.yaml").read_text()
    assert set(re.findall(r"^      - (.+\.json)$", kustomization, re.MULTILINE)) == set(DASHBOARDS)


def test_journeys_are_the_gateways() -> None:
    routes = (REPO / "app/deploy/base/routes.yaml").read_text()
    assert {j.name for j in JOURNEYS} == set(re.findall(r"^  name: (.+)$", routes, re.MULTILINE))

    values = (REPO / "platform/gateway/traefik-values.yaml").read_text()
    buckets = re.search(r'^ +buckets: "(.+)"$', values, re.MULTILINE)
    assert buckets
    edges = {float(edge) for edge in buckets.group(1).split(",")}
    assert {j.fast_seconds for j in JOURNEYS} <= edges


def repeated(values: Any) -> list[Any]:
    return [value for value, count in Counter(values).items() if count > 1]
