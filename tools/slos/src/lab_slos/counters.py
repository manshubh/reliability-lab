"""Which of the gateway's and the database's counters an SLO is measured by.

The alerts take their rates from these, and the verdict on a baseline run
(tools/load) adds them up one by one. So the two can't disagree about what is
bad.
"""

from dataclasses import dataclass
from typing import Literal

from lab_slos.files import Availability, Freshness, Latency, Slo


@dataclass(frozen=True)
class Counters:
    """PromQL selectors: of all that counts for an SLO, and of its bad or its good part."""

    all: str
    part: str
    part_is: Literal["bad", "good"]


def counters(slo: Slo) -> Counters:
    match slo.indicator:
        case Availability():
            requests = f'traefik_router_requests_total{{journey="{slo.journey}"'
            return Counters(f"{requests}}}", f'{requests},code=~"5.."}}', "bad")
        case Latency():
            answers = "traefik_router_request_duration_seconds"
            served = f'journey="{slo.journey}",code!~"5.."'
            fast = f'{answers}_bucket{{{served},le="{slo.indicator.bucket}"}}'
            return Counters(f"{answers}_count{{{served}}}", fast, "good")
        case Freshness():
            return Counters("cnpg_orders_due_total", "cnpg_orders_late_total", "bad")
