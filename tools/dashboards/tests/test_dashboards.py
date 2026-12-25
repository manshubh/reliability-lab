"""Mistakes in a panel that Grafana wouldn't report: it would only look wrong."""

import json
import re
from collections import Counter
from itertools import combinations
from pathlib import Path
from typing import Any

import pytest

from lab_dashboards.generate import dashboards, queries, render
from lab_dashboards.journeys import COLORS
from lab_slos.files import Availability, Freshness, Latency, Slo, load

REPO = Path(__file__).parents[3]

BOARDS: dict[str, dict[str, Any]] = {
    name: json.loads(render(dashboard))
    for name, dashboard in dashboards(load(REPO / "reliability/slos")).items()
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
    assert set(re.findall(r"^      - (.+\.json)$", kustomization, re.MULTILINE)) == set(BOARDS)


def test_every_journey_is_on_the_dashboard() -> None:
    # One that isn't in COLORS would get no line on the panel "Fast enough".
    routes = (REPO / "app/deploy/base/routes.yaml").read_text()
    assert set(COLORS) == set(re.findall(r"^  name: (.+)$", routes, re.MULTILINE))


# Other limits than the SLO files have, so that one that isn't read from them shows.
OTHER_SLOS = [
    Slo("place-order-latency", "place-order", "It feels immediate.", Latency(100), 99),
    Slo("browse-latency", "browse", "It is fast.", Latency(500), 99),
    Slo("process-order-freshness", "process-order", "It is soon.", Freshness(70, 90), 99),
]


def test_fast_enough_takes_its_limits_from_the_slos() -> None:
    first, second = [q.expr for q in queries(OTHER_SLOS) if q.panel == "Fast enough"]
    assert 'journey="browse",code!~"5..",le="0.5"' in first
    assert 'journey="place-order",code!~"5..",le="0.1"' in second
    # The 5xx are left out of both halves of the share, as in the latency SLO.
    assert first.count('code!~"5.."') == second.count('code!~"5.."') == 2


def test_the_panels_about_orders_take_their_limit_from_the_slo() -> None:
    board = json.loads(render(dashboards(OTHER_SLOS)["journeys.json"]))
    panels = {panel["title"]: panel for panel in board["panels"]}
    for title in ("Order completion time", "Oldest pending order"):
        steps = panels[title]["fieldConfig"]["defaults"]["thresholds"]["steps"]
        assert [step["value"] for step in steps] == [None, 70]
        assert "70 s" in panels[title]["description"]
    assert "within 70 s" in panels["Late orders"]["description"]
    assert "counts 90 s after" in panels["Late orders"]["description"]


def test_late_orders_are_a_share_of_the_orders_that_are_due() -> None:
    (late,) = [q.expr for q in queries(OTHER_SLOS) if q.panel == "Late orders"]
    assert late == ("sum(rate(cnpg_orders_late_total[1m])) / sum(rate(cnpg_orders_due_total[1m]))")


def test_the_burn_rate_is_the_share_that_is_bad_over_the_share_that_may_be() -> None:
    slos = [*OTHER_SLOS, Slo("browse-availability", "browse", "It is there.", Availability(), 99.7)]
    burning = [q.expr for q in queries(slos) if q.panel == "Burn rate by SLO"]
    assert burning == [
        'slo:bad_ratio:rate2m{slo="place-order-latency"} / 0.01',
        'slo:bad_ratio:rate2m{slo="browse-latency"} / 0.01',
        'slo:bad_ratio:rate2m{slo="process-order-freshness"} / 0.01',
        'slo:bad_ratio:rate2m{slo="browse-availability"} / 0.003',
    ]


def test_every_slo_has_a_line_of_its_own_color() -> None:
    panels = {panel["title"]: panel for panel in BOARDS["journeys.json"]["panels"]}
    burning = panels["Burn rate by SLO"]
    names = [target["legendFormat"] for target in burning["targets"]]
    assert names == [
        "browse availability",
        "browse latency",
        "place-order availability",
        "place-order latency",
        "process-order freshness",
        "view-order availability",
        "view-order latency",
    ]
    colored = {
        override["matcher"]["options"].strip("/"): override["properties"][0]["value"]["fixedColor"]
        for override in burning["fieldConfig"]["overrides"]
        if override["properties"][0]["id"] == "color"
    }
    found = [[color for name, color in colored.items() if re.search(name, n)] for n in names]
    # Only the two of a journey share one, and there the second is dashed.
    assert [len(colors) for colors in found] == [1] * 7
    assert len({color for [color] in found}) == 4
    # Above it, the slow alert may ring.
    steps = burning["fieldConfig"]["defaults"]["thresholds"]["steps"]
    assert [step["value"] for step in steps] == [None, 6]


def repeated(values: Any) -> list[Any]:
    return [value for value, count in Counter(values).items() if count > 1]
