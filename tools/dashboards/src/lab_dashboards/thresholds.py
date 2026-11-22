"""What counts as good for each user journey, in one place.

The dashboards read these numbers and nothing else does yet. Once the lab has
SLO files, they replace this module: keep it to plain data.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Journey:
    """One user journey, as the gateway measures it."""

    # The name of its HTTPRoute (app/deploy/base/routes.yaml), which Prometheus
    # turns into the `journey` label.
    name: str
    # A response is fast enough when it takes less than this. It must be one of
    # the gateway's histogram buckets (platform/gateway/traefik-values.yaml):
    # the share of requests under a bucket's edge is exact, while under any
    # other number it could only be guessed.
    fast_seconds: float


JOURNEYS = (
    Journey("browse", fast_seconds=0.25),
    Journey("view-order", fast_seconds=0.25),
    Journey("place-order", fast_seconds=0.5),
)

# An order should be completed this soon after it is placed.
ORDER_COMPLETION_SECONDS = 30
