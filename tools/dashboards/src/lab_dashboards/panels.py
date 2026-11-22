"""The parts every panel is made of: queries, colors and the shared look.

A panel is one call to `lines`, `bands` or `number`, plus any setting of the
SDK's builder that only that panel needs. To add one, copy a panel that looks
like it in journeys.py or services.py.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from grafana_foundation_sdk.builders import common, dashboard, prometheus, stat, statetimeline
from grafana_foundation_sdk.builders import timeseries as ts
from grafana_foundation_sdk.cog.builder import Builder
from grafana_foundation_sdk.cog.variants import Dataquery
from grafana_foundation_sdk.models import common as common_models
from grafana_foundation_sdk.models import dashboard as models

# Grafana's data source, by the uid set in
# platform/observability/kube-prometheus-stack-values.yaml.
PROMETHEUS = common_models.DataSourceRef(type_val="prometheus", uid="prometheus")

# Colors that stay apart for color-blind readers too, on Grafana's dark and
# light backgrounds. The pairs that come close (blue and violet, orange and
# yellow, yellow and red) are never the only thing that tells two lines apart:
# the legend and the tooltip name them.
BLUE = "#338ced"
ORANGE = "#e76624"
AQUA = "#00a888"
VIOLET = "#9887ef"
YELLOW = "#d28e05"
RED = "#eb6263"
# Grafana's own names, which it adapts to its dark and light themes. Green and
# red only ever mean good and bad.
NEUTRAL = "text"
GOOD = "green"
PARTLY = "orange"
BAD = "red"

# Units, by Grafana's names for them.
PER_SECOND = "suffix:/s"
REQUESTS_PER_SECOND = "reqps"
SECONDS = "s"
SHARE = "percentunit"  # 0 to 1, shown as 0% to 100%
COUNT = "short"

# The least an axis of error shares reaches: 5%, so that 1% is plain to see.
A_FEW_PERCENT = 0.05


type Panel = ts.Panel | statetimeline.Panel | stat.Panel


@dataclass(frozen=True)
class Query:
    """One PromQL query, and the name of each line it draws."""

    expr: str
    # {{label}} is replaced by the label's value. What a line is about comes
    # first ("browse p99", not "p99 browse"): its color is found by that name.
    legend: str


@dataclass(frozen=True)
class State:
    """What a band says, and in which color, from this value up."""

    at_least: float
    text: str
    color: str


def lines(
    title: str,
    description: str,
    *,
    unit: str,
    queries: Sequence[Query],
    colors: Mapping[str, str],
    axis_to: float,
    width: int,
    height: int = 8,
) -> ts.Panel:
    """Lines over time. `colors` maps the first word of a line's name to a color.

    Each name has its own color, rather than the next one of a palette, so a
    line keeps its color when another appears or goes.

    `axis_to` is how far the axis reaches at least; it grows when a line does.
    Left alone, Grafana fits it to the lines: noise fills the whole panel, and
    lines at 0% get an axis up to 10000%.
    """
    panel = (
        ts.Panel()
        .title(title)
        .description(description)
        .datasource(PROMETHEUS)
        .targets(_targets(queries))
        .unit(unit)
        .min(0)
        .axis_soft_max(axis_to)
        .line_width(2)
        # For a name that isn't in `colors`, such as a new service's.
        .color_scheme(dashboard.FieldColor().mode(models.FieldColorModeId.PALETTE_CLASSIC_BY_NAME))
        # Names only: with values beside them, a legend of six lines doesn't
        # fit under a narrow panel. The tooltip has the values.
        .legend(
            common.VizLegendOptions()
            .display_mode(common_models.LegendDisplayMode.LIST)
            .placement(common_models.LegendPlacement.BOTTOM)
            .show_legend(True)
        )
        .tooltip(common.VizTooltipOptions().mode(common_models.TooltipDisplayMode.MULTI))
        .span(width)
        .height(height)
    )
    for name, color in colors.items():
        panel.override_by_regexp(
            f"/^{name}( |$)/",
            [models.DynamicConfigValue("color", {"mode": "fixed", "fixedColor": color})],
        )
    return panel


def dashed(panel: ts.Panel, ending: str) -> ts.Panel:
    """Draw the lines whose name ends in `ending` thin and dashed: the second of a pair."""
    return panel.override_by_regexp(
        f"/{ending}$/",
        [
            models.DynamicConfigValue("custom.lineStyle", {"fill": "dash", "dash": [6, 4]}),
            models.DynamicConfigValue("custom.lineWidth", 1),
        ],
    )


def with_limit(panel: ts.Panel, limit: float) -> ts.Panel:
    """Draw `limit` as a dashed red line. The panel's `axis_to` should be above it."""
    return panel.thresholds(_steps({None: "transparent", limit: BAD})).thresholds_style(
        common.GraphThresholdsStyleConfig().mode(common_models.GraphThresholdsStyleMode.DASHED)
    )


def bands(
    title: str,
    description: str,
    *,
    unit: str,
    queries: Sequence[Query],
    states: Sequence[State],
    width: int,
    height: int = 8,
) -> statetimeline.Panel:
    """One horizontal band per series, which shows its state over time.

    `states` go from the highest value to the lowest: the first that a value
    reaches is the one shown.
    """
    return (
        statetimeline.Panel()
        .title(title)
        .description(description)
        .datasource(PROMETHEUS)
        .targets(_targets(queries))
        .unit(unit)
        .mappings(
            [
                models.RangeMap(
                    models.DashboardRangeMapOptions(
                        from_val=state.at_least,
                        result=models.ValueMappingResult(text=state.text, color=state.color),
                    )
                )
                for state in states
            ]
        )
        # A band is one block for as long as its state stays the same.
        .merge_values(True)
        # A page selector, even for a single page, takes the room of two bands.
        .disable_pagination()
        .legend(common.VizLegendOptions().show_legend(False))
        .span(width)
        .height(height)
    )


def number(
    title: str,
    description: str,
    *,
    unit: str,
    query: Query,
    steps: Mapping[float | None, str],
    width: int,
    height: int = 8,
) -> stat.Panel:
    """One big number, the current value.

    `steps` colors its background: each maps the lowest value of a color to it,
    and None stands for everything below the first.
    """
    return (
        stat.Panel()
        .title(title)
        .description(description)
        .datasource(PROMETHEUS)
        .targets(_targets([query]))
        .unit(unit)
        .color_scheme(dashboard.FieldColor().mode(models.FieldColorModeId.THRESHOLDS))
        .thresholds(_steps(steps))
        .color_mode(common_models.BigValueColorMode.BACKGROUND_SOLID)
        .graph_mode(common_models.BigValueGraphMode.NONE)
        .reduce_options(common.ReduceDataOptions().calcs(["last"]))
        .span(width)
        .height(height)
    )


def error_ratio(metric: str, *, by: str, errors: str, only: str = "") -> str:
    """PromQL for the share of `metric` that failed: the series matching `errors`, over all.

    Prometheus has no series for a status code that never occurred, so without
    the "or 0 * total" a system that has never failed would show no data
    instead of 0%. With no requests at all the ratio is 0/0, and the line has a
    gap: nothing was asked, so nothing can be said. A misspelt metric can't hide
    behind the 0, because every part is written from the same name.
    """
    total = f"sum by ({by}) (rate({_series(metric, only)}[1m]))"
    failed = f"sum by ({by}) (rate({_series(metric, only, errors)}[1m]))"
    return f"({failed} or 0 * {total}) / {total}"


def quantile(q: float, histogram: str, *, by: str = "", only: str = "") -> str:
    """PromQL for the time that a share `q` of a histogram's observations took at most."""
    labels = f"{by}, le" if by else "le"
    buckets = _series(f"{histogram}_bucket", only)
    return f"histogram_quantile({q}, sum by ({labels}) (rate({buckets}[1m])))"


def _series(metric: str, *matchers: str) -> str:
    selector = ",".join(m for m in matchers if m)
    return f"{metric}{{{selector}}}" if selector else metric


def _targets(queries: Sequence[Query]) -> list[Builder[Dataquery]]:
    # Grafana tells a panel's queries apart by their refId: A, B, C...
    return [
        prometheus.Dataquery()
        .expr(q.expr)
        .legend_format(q.legend)
        .ref_id(chr(ord("A") + i))
        .datasource(PROMETHEUS)
        .range()
        for i, q in enumerate(queries)
    ]


def _steps(steps: Mapping[float | None, str]) -> dashboard.ThresholdsConfig:
    return (
        dashboard.ThresholdsConfig()
        .mode(models.ThresholdsMode.ABSOLUTE)
        .steps([models.Threshold(value, color) for value, color in steps.items()])
    )
