"""Test every SLO's alerts, with promtool.

Each test is a story about one SLO: 15 minutes of traffic without a single bad
answer, and then something happens. promtool plays it to the lab's own rules,
scrape by scrape, without a cluster. The requests are whole ones and as many as
in the lab, because a journey with two of them a second is easily misjudged. For
process-order, the answers are orders, and a bad one is late.
"""

import subprocess
from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal
from math import ceil
from pathlib import Path
from typing import Any

import yaml

from lab_slos.alerts import allowed, rules
from lab_slos.files import Availability, Freshness, Latency, Slo

# As often as the lab scrapes and evaluates.
STEP = 5
# Requests a second, as load/baseline.js sends them, and the orders they place.
RATES = {"browse": 32, "place-order": 6, "view-order": 2, "process-order": 6}
# Before the trouble starts. Longer than the longest window.
CALM = 15 * 60
# With a target of 95%, the slow alert takes 3.6 minutes of a total outage.
TROUBLE = 5 * 60

# What each alert should be: how many scrapes its short and its long window
# hold, and its burn rate. Not taken from alerts.py, on purpose: a mistake there
# would be in what is expected as well, and nobody would notice.
EXPECTED = {"fast": (6, 24, Decimal("14.4")), "slow": (24, 144, Decimal(6))}
KEPT_FOR = 15

# How many answers were good and how many bad, up to each scrape.
type Counts = list[tuple[int, int]]


def run(slos: Sequence[Slo], rules_file: Path, folder: Path) -> str:
    """Test the rules in rules_file. Return promtool's words on what failed, or nothing.

    promtool can't read a PrometheusRule, only the groups of rules inside it.
    So each SLO's group is copied into folder, next to its tests, where both
    can be read, and run again by hand.
    """
    groups = yaml.safe_load(rules_file.read_text(encoding="utf-8"))["spec"]["groups"]
    folder.mkdir(parents=True, exist_ok=True)
    files = []
    for slo in slos:
        its_rules, its_tests = folder / f"{slo.name}.rules.yaml", folder / f"{slo.name}.tests.yaml"
        its_rules.write_text(
            yaml.safe_dump({"groups": [g for g in groups if g["name"] == slo.name]})
        )
        its_tests.write_text(yaml.safe_dump(tests(slo, its_rules.name), sort_keys=False))
        files.append(its_tests)
    promtool = subprocess.run(
        ["promtool", "test", "rules", *files], capture_output=True, text=True, check=False
    )
    return promtool.stdout + promtool.stderr if promtool.returncode else ""


def tests(slo: Slo, rules_file: str) -> dict[str, Any]:
    """Return promtool's test file for one SLO."""
    stories = _stories(slo)
    for name, story in stories.items():
        # When an expression isn't what it should be, promtool shows only the
        # expression. So that says which story it is from, in a comment.
        for test in story.get("promql_expr_test", []):
            test["expr"] += f" # {slo.name}: {name}"
    return {
        "rule_files": [rules_file],
        "evaluation_interval": f"{STEP}s",
        "tests": [
            {"name": name, "interval": f"{STEP}s", **story} for name, story in stories.items()
        ],
    }


def _stories(slo: Slo) -> dict[str, dict[str, Any]]:
    rate, budget = RATES[slo.journey], allowed(slo)
    stop = CALM + TROUBLE
    stories = {
        "20 times the allowed errors": {
            "input_series": _traffic(slo, _count(rate, (CALM, 0), (TROUBLE, 20 * budget))),
            "alert_rule_test": _starts(slo, "fast", 20 * budget),
        },
        "half the allowed errors": {
            "input_series": _traffic(slo, _count(rate, (CALM, 0), (CALM, budget / 2))),
            "promql_expr_test": [_quiet_until(2 * CALM)],
        },
        "everything fails for 5 minutes, for the first time ever": {
            "input_series": _traffic(slo, _count(rate, (CALM, 0), (TROUBLE, 1), (TROUBLE, 0))),
            "promql_expr_test": [_share_is_0(slo, CALM)],
            "alert_rule_test": [
                test
                for burn in EXPECTED
                for test in (*_starts(slo, burn, Decimal(1)), *_ends(slo, burn, stop))
            ],
        },
        "no traffic, after some that was half bad": {
            "input_series": _traffic(slo, _count(0, (CALM, 0), start=(1000, 1000))),
            "promql_expr_test": [_quiet_until(CALM), _no_share_at(CALM)],
        },
        # With hardly any traffic, every share is a large one. promtool scrapes
        # and evaluates in the same moment, so that increase() counts exactly.
        "one bad answer, and no other": _alone(slo, 1, fires=False),
        "nine bad answers, and no others": _alone(slo, 9, fires=False),
        "a dozen bad answers, and no others": _alone(slo, 12, fires=True),
    }
    if isinstance(slo.indicator, Freshness):
        stories["the replica takes over from the primary"] = {
            "input_series": _failover(slo, rate),
            # That no alert fires isn't enough: with a share that is wrong,
            # none does either, because there aren't ten late orders.
            "promql_expr_test": [_quiet_until(2 * CALM), _share_was_0(slo, CALM, 2 * CALM)],
        }
    else:
        stories["one of the two gateway pods is replaced"] = {
            "input_series": _replaced_pod(slo, rate // 2),
            "promql_expr_test": [
                _quiet_until(2 * CALM),
                _expect(f"max_over_time(slo:bad_ratio:rate2m[{CALM}s]) > 0.01", 2 * CALM, []),
            ],
        }
    if isinstance(slo.indicator, Latency):
        # The 503s are fast and the 504s slow, so that they would show if they
        # counted: as an alert, or as a share where there is none.
        calm = _count(rate, (CALM, 0))
        failures = [0] * (CALM // STEP) + [good for good, _ in _count(rate // 2, (TROUBLE, 0))]
        none = [0] * len(failures)
        stories["every answer is a 5xx"] = {
            "input_series": [
                *_traffic(slo, calm + [calm[-1]] * (TROUBLE // STEP)),
                *_histogram(slo, "a", "503", fast=failures, slow=none),
                *_histogram(slo, "a", "504", fast=none, slow=failures),
            ],
            "promql_expr_test": [_quiet_until(stop), _no_share_at(stop)],
        }
    return stories


def _alone(slo: Slo, bad: int, *, fires: bool) -> dict[str, Any]:
    counts = [(0, 0)] * (CALM // STEP) + [(0, bad)] * (TROUBLE // STEP)
    return {
        "input_series": _traffic(slo, counts),
        "promql_expr_test": [] if fires else [_quiet_until(CALM + TROUBLE)],
        "alert_rule_test": [_alert(slo, burn, CALM, fires=True) for burn in EXPECTED if fires],
    }


def _replaced_pod(slo: Slo, rate: int) -> list[dict[str, str]]:
    # An hour of both pods' past was half bad, and long over. The pod that goes
    # takes its counts with it. If the pods were added up before their rates
    # are taken, the sum would fall, rate() would take that for a restart, and
    # the other pod's whole past would count as new.
    past = (1800 * rate, 1800 * rate)
    return [
        *_pod(slo, "stays", _count(rate, (2 * CALM, 0), start=past)),
        *_pod(slo, "goes", _count(rate, (CALM, 0), start=past)),
        *_pod(slo, "comes", _count(0, (CALM + 30, 0)) + _count(rate, (CALM - 30, 0))),
    ]


def _failover(slo: Slo, rate: int) -> list[dict[str, str]]:
    """Return the series of two primaries, one after the other, 30 s apart.

    Half of the orders were late once, long ago. Both pods count the same table,
    so the new one starts at the old totals. If the pods were added up before
    their rates are taken, the sum would double: a series that just ends, as
    here, is still added for 5 minutes. (In the lab, Prometheus marks its end.)
    """
    counts = _count(rate, (2 * CALM, 0), start=(1800 * rate, 1800 * rate))
    ends, starts = CALM // STEP, (CALM + 30) // STEP
    return [
        *_pod(slo, "orders-db-1", counts[:ends]),
        *(
            series | {"values": f"_x{starts} {series['values']}"}
            for series in _pod(slo, "orders-db-2", counts[starts:])
        ),
    ]


def _count(
    rate: int, *phases: tuple[int, Decimal | int], start: tuple[int, int] = (0, 0)
) -> Counts:
    """Count the answers at each scrape. A phase is how long it lasts, and its share of bad ones."""
    good, bad = start
    counts, owed = [start], Decimal(0)
    for length, share in phases:
        for _ in range(length // STEP):
            # A request fails as soon as the share has added up to a whole one.
            owed += share * rate * STEP
            failed = int(owed)
            owed -= failed
            bad += failed
            good += rate * STEP - failed
            counts.append((good, bad))
    return counts


def _traffic(slo: Slo, counts: Counts) -> list[dict[str, str]]:
    """Return the gateway's series for these answers, and for what else goes on there.

    One of the two pods has all the bad answers. And another journey is down all
    the time, which is no business of this SLO.

    Orders are counted by the database instead, by one pod, and nothing else is.
    """
    if isinstance(slo.indicator, Freshness):
        return _pod(slo, "orders-db-1", counts)
    return [
        *_pod(slo, "a", [(good // 2, bad) for good, bad in counts]),
        *_pod(slo, "b", [(good - good // 2, 0) for good, _ in counts]),
        *_pod(replace(slo, journey="another"), "a", _count(10, (len(counts) * STEP, 1))),
    ]


def _pod(slo: Slo, pod: str, counts: Counts) -> list[dict[str, str]]:
    """Return a pod's series for these answers, with every kind of good and of bad ones."""
    if isinstance(slo.indicator, Freshness):
        # Both are there from the start, even at 0.
        totals = {"due": [good + bad for good, bad in counts], "late": [bad for _, bad in counts]}
        return [
            {
                "series": f'cnpg_orders_{name}_total{{pod="{pod}"}}',
                "values": " ".join(map(str, total)),
            }
            for name, total in totals.items()
        ]
    # An order that was placed is a 201, and one that nobody knows a 404.
    good = {
        code: [(good + i) // 3 for good, _ in counts]
        for i, code in enumerate(("200", "201", "404"))
    }
    bad, none = [bad for _, bad in counts], [0] * len(counts)
    match slo.indicator:
        case Availability():
            by_code = good | {"503": [(b + 1) // 2 for b in bad], "504": [b // 2 for b in bad]}
            return [
                _series(slo, pod, "traefik_router_requests_total", f'code="{code}"', count, count)
                for code, count in by_code.items()
            ]
        case Latency():
            # Only 200s are slow, so that it shows if the other codes are left out.
            return [
                series
                for code, fast in good.items()
                for series in _histogram(slo, pod, code, fast, bad if code == "200" else none)
            ]


def _histogram(
    slo: Slo, pod: str, code: str, fast: list[int], slow: list[int]
) -> list[dict[str, str]]:
    """Return the two series that the latency of the answers with one code is read from."""
    assert isinstance(slo.indicator, Latency)
    name, code = "traefik_router_request_duration_seconds", f'code="{code}"'
    every = [f + s for f, s in zip(fast, slow, strict=True)]
    return [
        _series(slo, pod, f"{name}_bucket", f'{code},le="{slo.indicator.bucket}"', fast, every),
        _series(slo, pod, f"{name}_count", code, every, every),
    ]


def _series(
    slo: Slo, pod: str, metric: str, labels: str, values: list[int], answers: list[int]
) -> dict[str, str]:
    # The gateway has no series for a code until its first answer with it. The
    # lab's Prometheus then stores a 0 for the moment before.
    shown = [
        value if now or soon else "_"
        for value, now, soon in zip(values, answers, [*answers[1:], 0], strict=True)
    ]
    return {
        "series": f'{metric}{{pod="{pod}",journey="{slo.journey}",{labels}}}',
        "values": " ".join(map(str, shown)),
    }


def _starts(slo: Slo, burn: str, share: Decimal) -> list[dict[str, Any]]:
    """Expect the alert to start when it should, if this share is bad from the end of the calm on.

    The long window fills up scrape by scrape. For 10% bad and a limit of 7.2%,
    72% of the 2 minutes have to be bad. That is 17.3 of the 24 scrapes in them,
    so the 18th fires the alert, 90 s after the trouble began.

    It is the 17th if the bad answers are counted by series that were there
    before, as the slow ones are. rate() sees the rises from one scrape to the
    next, 23 in 2 minutes, and stretches them over the whole window. It doesn't
    for a counter that starts at 0, which can't have been lower.
    """
    _, scrapes, rate = EXPECTED[burn]
    needed = allowed(slo) * rate / share
    # A failure is a whole request, so the last one needed may be due only later.
    a_request = 1 / (share * RATES[slo.journey] * STEP)
    before, at = int((scrapes - 1) * needed), int(scrapes * needed + a_request) + 1
    return [
        _alert(slo, burn, CALM + before * STEP, fires=False),
        _alert(slo, burn, CALM + at * STEP, fires=True),
    ]


def _ends(slo: Slo, burn: str, stop: int) -> list[dict[str, Any]]:
    """Expect the alert to end when it should, if everything failed until `stop`, and nothing after.

    The short window empties scrape by scrape, the fast alert's in 5 steps. Once
    its share isn't above the limit any more, the alert is kept for a moment.
    """
    scrapes, _, rate = EXPECTED[burn]
    end = stop + ceil((scrapes - 1) * (1 - allowed(slo) * rate)) * STEP + KEPT_FOR
    return [_alert(slo, burn, end - STEP, fires=True), _alert(slo, burn, end, fires=False)]


def _alert(slo: Slo, burn: str, at: int, *, fires: bool) -> dict[str, Any]:
    """Expect the alert to fire at that second, exactly as it is written, or not to."""
    (rule,) = [r for r in rules(slo) if r["labels"].get("burn") == burn]
    expected = {"exp_labels": rule["labels"], "exp_annotations": rule["annotations"]}
    return {
        "eval_time": f"{at}s",
        "alertname": rule["alert"],
        "exp_alerts": [expected] if fires else [],
    }


def _quiet_until(end: int) -> dict[str, Any]:
    """Expect that no alert fired at any time up to that second."""
    return _expect(f'count_over_time(ALERTS{{alertstate="firing"}}[{end}s])', end, [])


def _no_share_at(at: int) -> dict[str, Any]:
    """Expect no share of bad answers, not even 0%, because there was nothing to judge."""
    return _expect("slo:bad_ratio:rate30s >= 0", at, [])


def _share_is_0(slo: Slo, at: int) -> dict[str, Any]:
    """Expect the share of bad answers to be 0 in every window, which isn't the same as no data."""
    return _expect(
        '{__name__=~"slo:bad_ratio:.+"}',
        at,
        [
            {"labels": f"slo:bad_ratio:rate{window}{_labels(slo)}", "value": 0}
            for window in ("30s", "2m", "12m")
        ],
    )


def _share_was_0(slo: Slo, start: int, end: int) -> dict[str, Any]:
    """Expect the share of bad answers in 2 minutes to have been 0 from start to end."""
    return _expect(
        f"max_over_time(slo:bad_ratio:rate2m[{end - start}s])",
        end,
        [{"labels": _labels(slo), "value": 0}],
    )


def _labels(slo: Slo) -> str:
    return f'{{slo="{slo.name}",journey="{slo.journey}"}}'


def _expect(expr: str, at: int, samples: list[dict[str, Any]]) -> dict[str, Any]:
    return {"expr": expr, "eval_time": f"{at}s", "exp_samples": samples}
