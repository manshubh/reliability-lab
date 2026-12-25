"""The Journeys dashboard: are users OK?

Symptoms only, measured where users are, at the gateway, plus the one thing a
user waits for afterwards: the order's completion. What causes a symptom is on
the Services dashboard.
"""

from collections.abc import Sequence

from lab_dashboards.panels import (
    A_FEW_PERCENT,
    AQUA,
    BAD,
    BLUE,
    COUNT,
    GOOD,
    ORANGE,
    REQUESTS_PER_SECOND,
    SECONDS,
    SHARE,
    VIOLET,
    Panel,
    Query,
    State,
    bands,
    dashed,
    error_ratio,
    lines,
    number,
    quantile,
    with_limit,
)
from lab_slos.alerts import BURNS, allowed
from lab_slos.files import Freshness, Latency, Slo

# In the order a user takes them, which is also the order of their lines.
COLORS = {"browse": BLUE, "view-order": AQUA, "place-order": ORANGE}

# The lowest burn rate that an alert waits for: the slow one's.
BURNS_TOO_FAST = float(min(burn.rate for burn in BURNS))

# The gateway's series for the journeys' routes, and no other route's.
OF_A_JOURNEY = 'journey!=""'

# Prometheus's own series for the alerts that fire. While none does, it has no
# such series, so both alert panels fall back to a 0. A mistake here would look
# like a healthy lab too: `make alert-test` checks the two panels while an
# alert does fire.
FIRING = 'ALERTS{alertstate="firing"}'


def panels(slos: Sequence[Slo]) -> Sequence[Panel]:
    """In reading order: left to right, then down. Widths add up to 24 per row."""
    latency = {slo.journey: slo.indicator for slo in slos if isinstance(slo.indicator, Latency)}
    (order,) = [slo.indicator for slo in slos if isinstance(slo.indicator, Freshness)]
    return [
        number(
            "Alerts now",
            "How many alerts are firing. 0 is healthy; the panel beside it names them.",
            unit=COUNT,
            query=Query(f"count({FIRING}) or vector(0)", "firing"),
            steps={None: GOOD, 1: BAD},
            width=4,
            height=5,
        ),
        bands(
            "Alerts over time",
            "Which alerts fired, and from when to when: one red band per alert. A green band "
            "is time when none did. Alerts that are only pending don't show.",
            unit=COUNT,
            queries=[
                Query(
                    f"count by (alertname) ({FIRING})"
                    ' or on () label_replace(vector(0), "alertname", "none", "", "")',
                    "{{alertname}}",
                ),
            ],
            states=[State(1, "firing", BAD), State(0, "quiet", GOOD)],
            width=20,
            height=5,
        ),
        with_limit(
            dashed(
                lines(
                    "Burn rate by SLO",
                    "How fast each promise uses up its error budget: the share of bad answers in "
                    "the last 2 minutes, divided by the share that may be bad. Near 0 is healthy. "
                    "At 1, a month's budget lasts just a month. Above the red line, "
                    f"{BURNS_TOO_FAST:g}, an alert may be on its way: both alerts look at these 2 "
                    "minutes. The latency SLOs are dashed. A gap means that there was nothing to "
                    "judge.",
                    unit=COUNT,
                    queries=[
                        Query(
                            f'slo:bad_ratio:rate2m{{slo="{slo.name}"}} / {allowed(slo)}',
                            f"{slo.journey} {slo.name.removeprefix(f'{slo.journey}-')}",
                        )
                        for slo in slos
                    ],
                    # Not in COLORS: nobody sends a request to process-order.
                    colors={**COLORS, "process-order": VIOLET},
                    axis_to=BURNS_TOO_FAST + 1,
                    width=24,
                ),
                ending="latency",
            ),
            BURNS_TOO_FAST,
        ),
        lines(
            "Requests by journey",
            "How much traffic each journey gets at the gateway. A sudden drop is as bad a "
            "sign as errors: requests that never arrive can't fail.",
            unit=REQUESTS_PER_SECOND,
            queries=[
                Query(
                    f"sum by (journey) (rate(traefik_router_requests_total{{{OF_A_JOURNEY}}}[1m]))",
                    "{{journey}}",
                ),
            ],
            colors=COLORS,
            axis_to=1,
            width=6,
        ),
        lines(
            "Errors by journey",
            "Share of each journey's requests that the gateway answered with a 5xx. 0% is "
            "healthy. A gap means no requests, so nothing to judge. A 4xx doesn't count: "
            "the request was wrong, not the system.",
            unit=SHARE,
            queries=[
                Query(
                    error_ratio(
                        "traefik_router_requests_total",
                        by="journey",
                        only=OF_A_JOURNEY,
                        errors='code=~"5.."',
                    ),
                    "{{journey}}",
                ),
            ],
            colors=COLORS,
            axis_to=A_FEW_PERCENT,
            width=6,
        ),
        dashed(
            lines(
                "Latency by journey",
                "How long the gateway took to answer: the median (p50, dashed) and the "
                "slowest 1% (p99). A p99 that rises alone hurts a few users; both rising "
                "means everything is slow. Read from histogram buckets, so an estimate.",
                unit=SECONDS,
                queries=[
                    Query(
                        quantile(
                            q,
                            "traefik_router_request_duration_seconds",
                            by="journey",
                            only=OF_A_JOURNEY,
                        ),
                        f"{{{{journey}}}} {name}",
                    )
                    for q, name in ((0.99, "p99"), (0.5, "p50"))
                ],
                colors=COLORS,
                axis_to=0.1,
                width=6,
            ),
            ending="p50",
        ),
        lines(
            "Fast enough",
            "Share of each journey's answers that came within its own threshold, named in the "
            "legend. 100% is healthy. A 5xx is left out, as in the latency SLO, because failures "
            "are often fast. A gap means that no request was served: there were none, or all of "
            'them failed (see "Errors by journey"). Exact, unlike a percentile: each threshold '
            "is a histogram bucket's edge.",
            unit=SHARE,
            queries=[
                Query(
                    "sum(rate(traefik_router_request_duration_seconds_bucket{"
                    f'journey="{journey}",code!~"5..",le="{latency[journey].bucket}"}}[1m]))'
                    " / sum(rate(traefik_router_request_duration_seconds_count{"
                    f'journey="{journey}",code!~"5.."}}[1m]))',
                    f"{journey} under {latency[journey].threshold_ms} ms",
                )
                for journey in COLORS
                if journey in latency
            ],
            colors=COLORS,
            axis_to=1,
            width=6,
        ),
        lines(
            "Late orders",
            f"Share of the orders that weren't completed within {order.threshold_seconds} s, "
            "counted in the database, so it goes on counting when no worker runs. 0% is healthy. "
            f"An order counts {order.judged_after_seconds} s after it was placed, so the line "
            "rises that much later than the trouble begins. It is back at 0% a little over a "
            "minute after the repair. A gap means that no order was due, or that the database "
            "couldn't be read.",
            unit=SHARE,
            queries=[
                Query(
                    "sum(rate(cnpg_orders_late_total[1m])) / sum(rate(cnpg_orders_due_total[1m]))",
                    "late",
                ),
            ],
            colors={"late": BLUE},
            axis_to=A_FEW_PERCENT,
            width=6,
        ),
        with_limit(
            dashed(
                lines(
                    "Order completion time",
                    "How long orders took from being placed to being completed: the median "
                    "(p50, dashed) and the slowest 1% (p99). Healthy is well under a second; "
                    f"the red line is the limit, {order.threshold_seconds} s. It only sees "
                    "orders that did complete, and says 10 minutes for any that took longer: "
                    "stuck ones show in the three panels beside it.",
                    unit=SECONDS,
                    queries=[
                        Query(quantile(q, "order_completion_seconds"), f"completion {name}")
                        for q, name in ((0.99, "p99"), (0.5, "p50"))
                    ],
                    colors={"completion": BLUE},
                    axis_to=order.threshold_seconds * 1.2,
                    width=6,
                ),
                ending="p50",
            ),
            order.threshold_seconds,
        ),
        lines(
            "Pending orders",
            "Orders placed and not completed yet, counted in the database, so it goes on "
            "counting when no worker runs. Near 0 is healthy; a line that keeps climbing "
            "means orders arrive faster than they complete.",
            unit=COUNT,
            queries=[Query("max(cnpg_orders_pending_count)", "pending")],
            colors={"pending": BLUE},
            axis_to=10,
            width=6,
        ),
        with_limit(
            lines(
                "Oldest pending order",
                "How long the order that has waited longest has been waiting. Near 0 is "
                f"healthy. Above the red line, {order.threshold_seconds} s, some user's order "
                "is late; a steady climb means one is stuck.",
                unit=SECONDS,
                queries=[Query("max(cnpg_orders_pending_oldest_age_seconds)", "oldest")],
                colors={"oldest": BLUE},
                axis_to=order.threshold_seconds * 1.2,
                width=6,
            ),
            order.threshold_seconds,
        ),
    ]
