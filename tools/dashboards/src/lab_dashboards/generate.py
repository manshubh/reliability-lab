"""Turn the panels into Grafana's JSON, and compare it with the committed files.

The JSON is Grafana's classic dashboard format, which the lab's Grafana loads
from a ConfigMap. The SDK calls its builder for it deprecated, in favor of the
newer schema v2, whose additions (tabs, conditional panels) two dashboards
don't need.
"""

import difflib
import json
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from grafana_foundation_sdk.builders import dashboard as builders
from grafana_foundation_sdk.cog.encoder import JSONEncoder
from grafana_foundation_sdk.models import dashboard as models

from lab_dashboards import journeys, services
from lab_dashboards.panels import Panel
from lab_slos.files import Slo


def journeys_dashboard(slos: Sequence[Slo]) -> models.Dashboard:
    return _dashboard(
        "lab-journeys",
        "Journeys",
        "Are users OK? Every journey, measured at the gateway, and the orders after it.",
        journeys.panels(slos),
        link=("Services: if not, why?", "lab-services"),
    )


def services_dashboard() -> models.Dashboard:
    return _dashboard(
        "lab-services",
        "Services",
        "If users aren't OK, why? Each service, its calls, the database's connections, "
        "the job queue, the pods and the nodes.",
        services.panels(),
        link=("Journeys: are users OK?", "lab-journeys"),
    )


def dashboards(slos: Sequence[Slo]) -> dict[str, models.Dashboard]:
    """File name to dashboard: what `write` writes and `check` expects."""
    return {
        "journeys.json": journeys_dashboard(slos),
        "services.json": services_dashboard(),
    }


def _dashboard(
    uid: str, title: str, description: str, panels: Sequence[Panel], *, link: tuple[str, str]
) -> models.Dashboard:
    link_title, link_uid = link
    builder = (
        builders.Dashboard(title)
        # Fixed, so links and bookmarks survive a new cluster.
        .uid(uid)
        .description(description)
        .tags(["reliability-lab"])
        .time("now-15m", "now")
        # As often as Prometheus scrapes.
        .refresh("5s")
        # The crosshair shows on every panel at once, so an instant can be
        # followed from a symptom to its cause.
        .tooltip(models.DashboardCursorSync.CROSSHAIR)
        # Changes are made here, not in Grafana, which would lose them.
        .readonly()
        .links(
            [
                builders.DashboardLink(link_title)
                .type(models.DashboardLinkType.LINK)
                .url(f"/d/{link_uid}")
                .keep_time(True)
            ]
        )
    )
    for panel in panels:
        builder.with_panel(panel)
    dashboard = builder.build()
    for link_model in dashboard.links or []:
        # Shown above the panels. The SDK puts every link in a menu, where it is
        # easily missed, and only a link with no placement at all is taken out.
        link_model.placement = None  # type: ignore[assignment]
    # Numbered in reading order, so that a link to a single panel can be
    # written without asking Grafana for its id.
    for number, panel_model in enumerate(dashboard.panels or [], start=1):
        panel_model.id_val = number
    return dashboard


def render(dashboard: models.Dashboard) -> str:
    """The dashboard as JSON text, the same text every time."""
    text = json.dumps(dashboard, cls=JSONEncoder, indent=2, sort_keys=True, ensure_ascii=False)
    return text + "\n"


def write(directory: Path, slos: Sequence[Slo]) -> list[Path]:
    """Write every dashboard's file into directory, and return their paths."""
    paths = []
    for name, dashboard in dashboards(slos).items():
        path = directory / name
        path.write_text(render(dashboard), encoding="utf-8")
        paths.append(path)
    return paths


def check(directory: Path, slos: Sequence[Slo]) -> Iterator[str]:
    """Yield one message per file in directory that isn't what `write` would write."""
    expected = dashboards(slos)
    for name, dashboard in expected.items():
        path = directory / name
        if not path.is_file():
            yield f"{path} is missing"
            continue
        committed, generated = path.read_text(encoding="utf-8"), render(dashboard)
        if committed != generated:
            changes = _first_changes(committed, generated)
            yield f"{path} differs from what the code generates:\n{changes}"
    for path in sorted(directory.glob("*.json")):
        if path.name not in expected:
            yield f"{path} comes from no dashboard in the code: delete it, or generate it"


def _first_changes(committed: str, generated: str, limit: int = 10) -> str:
    diff = difflib.unified_diff(
        committed.splitlines(), generated.splitlines(), "committed", "generated", lineterm="", n=1
    )
    changes = list(diff)
    shown = [f"  {line}" for line in changes[:limit]]
    if len(changes) > limit:
        shown.append(f"  ... and {len(changes) - limit} more lines")
    return "\n".join(shown)


@dataclass(frozen=True)
class PanelQuery:
    """One query of one panel, for whoever wants to run it."""

    dashboard: str
    panel: str
    expr: str


def queries(slos: Sequence[Slo]) -> Iterator[PanelQuery]:
    """Yield every query of every panel, as the JSON has it."""
    for dashboard in dashboards(slos).values():
        board = json.loads(render(dashboard))
        for panel in board["panels"]:
            for target in panel["targets"]:
                yield PanelQuery(
                    dashboard=board["title"],
                    panel=panel["title"],
                    expr=target["expr"],
                )
