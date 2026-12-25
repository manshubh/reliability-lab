"""Turn the SLOs into Prometheus's rules, which warn when one is in danger.

An SLO of 99.5% allows 0.5% of the answers to be bad: its error budget. (For an
SLO about orders, read "order" for "answer", here and below.) The burn rate is
the share that is bad, divided by the share that is allowed. At 1, the budget
lasts exactly as long as the time it was made for. At 14.4, a month's is gone in
two days.

An alert fires while the burn rate is above its limit in two windows at once.
The long one says that it matters: a single failure hardly moves it. The short
one says that it is still happening, so the alert ends soon after the trouble.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import yaml

from lab_slos.files import Availability, Freshness, Latency, Slo


@dataclass(frozen=True)
class Burn:
    """One of an SLO's two alerts: its windows, and the burn rate it fires above."""

    name: str
    short: str
    long: str
    rate: Decimal


# In production, the long windows are usually 1 h and 6 h. An experiment here
# lasts minutes, so they are 30 times shorter: a day in the lab stands for a
# month in production. Either way, the fast alert fires when 2% of the budget
# is used within its long window, and the slow one at 5%. The short windows,
# usually 5 min and 30 min, shrink less: 10 s would hold only two scrapes.
BURNS = (
    Burn("fast", short="30s", long="2m", rate=Decimal("14.4")),
    Burn("slow", short="2m", long="12m", rate=Decimal(6)),
)
WINDOWS = ("30s", "2m", "12m")

# How long an alert goes on after its condition has ended. Alertmanager looks
# for changes every 10 s (group_interval). An alert that ends and fires again
# in between never ended, as far as it knows, and the end is lost. While the
# errors hover around a limit, 15 s makes that about a third as frequent. 30 s
# would nearly halve it again, but every alert would end 15 s later.
KEEP_FIRING_FOR = "15s"

# How many bad answers an alert's long window must hold, whatever their share:
# with hardly any traffic, a single failure is a large one. Ten, because that
# delays nothing under the baseline load, where no alert fires for fewer than 17
# (see docs/slos.md). It is a guard, not a measurement: increase() estimates, and
# can count the first failures ever as up to twice as many, for a moment.
ENOUGH = 10

RUNBOOKS = "https://github.com/manshubh/reliability-lab/blob/main/docs/runbooks"
DASHBOARD = "http://localhost:3000/d/lab-journeys"

HEADER = """\
# Written by `make alerts` from the SLO files in reliability/slos. To change an
# alert, change those, or the code in tools/slos, and run it again. What the
# windows and the limits mean: docs/slos.md, "From a promise to an alert".
"""


def render(slos: Sequence[Slo]) -> str:
    """Return the text of the rules' file: a PrometheusRule, which the cluster takes as it is."""
    manifest = {
        "apiVersion": "monitoring.coreos.com/v1",
        "kind": "PrometheusRule",
        "metadata": {"name": "slos", "namespace": "monitoring"},
        # The rules of a group run in their order, so the alerts, which come
        # last, see the shares that were recorded a moment before.
        "spec": {"groups": [{"name": slo.name, "rules": rules(slo)} for slo in slos]},
    }
    return HEADER + yaml.dump(manifest, Dumper=_Dumper, sort_keys=False, width=100)


def rules(slo: Slo) -> list[dict[str, Any]]:
    """Return an SLO's rules: its share of bad answers in each window, then its alerts."""
    recorded = [
        {
            "record": f"slo:bad_ratio:rate{window}",
            "expr": bad_ratio(slo, window),
            "labels": {"slo": slo.name, "journey": slo.journey},
        }
        for window in WINDOWS
    ]
    return recorded + [_alert(slo, burn) for burn in BURNS]


def bad_ratio(slo: Slo, window: str) -> str:
    """Return the PromQL for the share of bad answers, from 0 to 1.

    Each pod's counters get their own rate(), and only then are they added up.
    The other way round, a pod that is replaced takes its counts out of the
    sum, and rate() takes that for a restart and counts all the rest again.

    With no traffic, or no order due, the share is 0/0, which is above no limit.
    """
    match slo.indicator:
        case Availability():
            requests = f'traefik_router_requests_total{{journey="{slo.journey}"'
            # A status code that never occurred has no series. Without the 0, a
            # system that never failed would have no share, rather than 0%.
            return (
                f'(sum(rate({requests},code=~"5.."}}[{window}])) or vector(0))\n'
                f"  / sum(rate({requests}}}[{window}]))"
            )
        case Latency():
            answers = "traefik_router_request_duration_seconds"
            served = f'journey="{slo.journey}",code!~"5.."'
            return (
                "1 -\n"
                f'  sum(rate({answers}_bucket{{{served},le="{slo.indicator.bucket}"}}[{window}]))\n'
                f"  / sum(rate({answers}_count{{{served}}}[{window}]))"
            )
        case Freshness():
            # Both counts come from one query, and are there from the start, at 0.
            return (
                f"sum(rate(cnpg_orders_late_total[{window}]))\n"
                f"  / sum(rate(cnpg_orders_due_total[{window}]))"
            )


def _bad_answers(slo: Slo, window: str) -> str:
    """Return the PromQL for the number of bad answers."""
    match slo.indicator:
        case Availability():
            failed = f'traefik_router_requests_total{{journey="{slo.journey}",code=~"5.."}}'
            return f"sum(increase({failed}[{window}]))"
        case Latency():
            answers = "traefik_router_request_duration_seconds"
            served = f'journey="{slo.journey}",code!~"5.."'
            fast = f'{answers}_bucket{{{served},le="{slo.indicator.bucket}"}}'
            return (
                "(\n"
                f"    sum(increase({answers}_count{{{served}}}[{window}]))\n"
                f"    - sum(increase({fast}[{window}]))\n"
                "  )"
            )
        case Freshness():
            return f"sum(increase(cnpg_orders_late_total[{window}]))"


def allowed(slo: Slo) -> Decimal:
    """Return the share of answers that may be bad, from 0 to 1: the error budget."""
    # Decimal, because in floating point 1 - 0.995 is 0.0050000000000000044.
    return (100 - Decimal(str(slo.target_percent))) / 100


def _alert(slo: Slo, burn: Burn) -> dict[str, Any]:
    limit = allowed(slo) * burn.rate
    above = _plain(limit)
    name = _camel_case(slo.name)
    return {
        "alert": f"{name}{burn.name.capitalize()}Burn",
        "expr": (
            f'slo:bad_ratio:rate{burn.short}{{slo="{slo.name}"}} > {above}\n'
            f'  and slo:bad_ratio:rate{burn.long}{{slo="{slo.name}"}} > {above}\n'
            # on(), because a sum has no labels to match with.
            f"  and on() {_bad_answers(slo, burn.long)} >= {ENOUGH}"
        ),
        "keep_firing_for": KEEP_FIRING_FOR,
        "labels": {
            # Users feel each of these while it fires, so each is worth waking
            # somebody for. A ticket is for what nobody feels yet.
            "severity": "page",
            "slo": slo.name,
            "journey": slo.journey,
            "burn": burn.name,
        },
        "annotations": {
            "summary": _summary(slo, burn, limit),
            "runbook_url": f"{RUNBOOKS}/{name}.md",
            "dashboard_url": DASHBOARD,
        },
    }


def _summary(slo: Slo, burn: Burn, limit: Decimal) -> str:
    """Say what is wrong, first and in plain words, to somebody who was asleep."""
    lately = f"in the last {burn.long.removesuffix('m')} minutes"
    match slo.indicator:
        case Availability():
            trouble = {"fast": "is failing", "slow": "fails too often"}
            bad = f"its requests failed {lately}"
        case Latency():
            trouble = {"fast": "is slow", "slow": "is slow too often"}
            bad = f"its answers took over {slo.indicator.threshold_ms} ms {lately}"
        case Freshness():
            trouble = {"fast": "is late", "slow": "is late too often"}
            bad = (
                f"the orders due {lately} weren't completed within "
                f"{slo.indicator.threshold_seconds} seconds"
            )
    return (
        f"{slo.journey} {trouble[burn.name]}: more than {_plain(100 * limit)}% of {bad}. "
        f"The promise in danger: {slo.promise}"
    )


def _plain(number: Decimal) -> str:
    """Write 0.0720 as 0.072, and 30 as 30, which normalize() alone would make 3E+1."""
    return f"{number.normalize():f}"


def _camel_case(name: str) -> str:
    return "".join(word.capitalize() for word in name.split("-"))


class _Dumper(yaml.SafeDumper):
    """Writes text of several lines as it is, so that a long query can be read."""


def _text(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style)


_Dumper.add_representer(str, _text)
