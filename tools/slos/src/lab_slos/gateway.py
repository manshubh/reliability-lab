"""Check that the gateway can measure the SLOs: its routes and its histogram."""

from collections.abc import Iterator
from pathlib import Path

import yaml

from lab_slos.files import Freshness, Latency, Slo


def check(directory: Path, slos: list[Slo], routes: Path, values: Path) -> Iterator[str]:
    """Yield one message for each SLO in directory that the gateway couldn't measure."""
    journeys = _journeys(routes)
    edges = _bucket_edges(values)
    for slo in slos:
        # The database measures this one (see database.py).
        if isinstance(slo.indicator, Freshness):
            continue
        path = f"{directory / slo.name}.yaml"
        if slo.journey not in journeys:
            yield (
                f"{path}: no HTTPRoute in {routes} is named {slo.journey!r}, so no request "
                f"counts for it. The journeys are {', '.join(journeys)}"
            )
        # The share of answers under a bucket's edge is exact. Under any other
        # number it would be a guess, somewhere between the two edges around it.
        if isinstance(slo.indicator, Latency) and slo.indicator.threshold_ms / 1000 not in edges:
            yield (
                f"{path}: threshold_ms is {slo.indicator.threshold_ms}, and the gateway doesn't "
                "count how many answers are faster than that. Its histogram's edges, in ms, are "
                f"{', '.join(f'{edge * 1000:g}' for edge in edges)}. Use one of them, or add one "
                f"in {values}"
            )


def _journeys(routes: Path) -> list[str]:
    documents = yaml.safe_load_all(routes.read_text())
    return [d["metadata"]["name"] for d in documents if d and d["kind"] == "HTTPRoute"]


def _bucket_edges(values: Path) -> list[float]:
    # Traefik takes them in seconds, as one text with commas.
    buckets = yaml.safe_load(values.read_text())["metrics"]["prometheus"]["buckets"]
    return [float(edge) for edge in buckets.split(",")]
