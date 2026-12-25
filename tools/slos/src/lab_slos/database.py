"""Check that the database judges orders by the two numbers in the SLO file.

The database counts the orders that are due and those that are late, with a query
that its exporter runs (platform/data/orders-db-queries.yaml). The query is
written by hand, so both numbers are written twice, and nothing else would notice
that they differ.
"""

import re
from collections.abc import Iterator
from pathlib import Path

import yaml

from lab_slos.files import Freshness, Slo

# The query counts orders, whatever an SLO says it is about.
JOURNEY = "process-order"
# Where the query has each number.
LATE = "completed_at - created_at > interval '"
DUE = "created_at <= now() - interval '"


def check(directory: Path, slos: list[Slo], queries: Path) -> Iterator[str]:
    """Yield one message for each way in which queries doesn't fit an SLO in directory."""
    query = _orders_query(queries)
    for slo in slos:
        if not isinstance(slo.indicator, Freshness):
            continue
        path = f"{directory / slo.name}.yaml"
        if slo.journey != JOURNEY:
            yield (
                f"{path}: the journey is {slo.journey!r}. An SLO of type freshness is about "
                f"orders that are completed, so it must be {JOURNEY!r}"
            )
        for field, seconds, before in (
            ("threshold_seconds", slo.indicator.threshold_seconds, LATE),
            ("judged_after_seconds", slo.indicator.judged_after_seconds, DUE),
        ):
            found = re.findall(re.escape(before) + "([^']*)'", query)
            if found != [f"{seconds} seconds"]:
                yield (
                    f"{path}: {field} is {seconds}, so the query 'orders' in {queries} must have "
                    f'"{before}{seconds} seconds\'" once. It has: {", ".join(found) or "none"}'
                )


def _orders_query(file: Path) -> str:
    """Return the SQL behind cnpg_orders_due_total and cnpg_orders_late_total, on one line."""
    # The ConfigMap holds the exporter's own file, as text.
    queries = yaml.safe_load(yaml.safe_load(file.read_text())["data"]["queries"])
    # Without the query, there is nothing to find in it, and `check` says so.
    return " ".join(queries.get("orders", {}).get("query", "").split())
