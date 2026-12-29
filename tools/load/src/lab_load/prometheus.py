"""Ask the lab's Prometheus."""

import http.client
import json
import time
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any

from lab_load.lab import LoadError

# How far the clocks of this machine and of the one Docker runs on, which on
# macOS is a VM, may be apart. A run's counts are found by the time on both.
CLOCKS_APART_SECONDS = 1

# A sample is a time, in seconds, and the counter's value then.
type Samples = list[tuple[float, float]]

# How long to wait for a reading that is due.
PATIENCE_SECONDS = 30
_DAY_SECONDS = 86_400


class Prometheus:
    def __init__(self, address: str, time_limit: float = 10) -> None:
        """`time_limit` is how long to wait, in seconds, whenever Prometheus says nothing."""
        self.address = address
        self.time_limit = time_limit

    def check(self) -> None:
        """Stop, with the fix, unless it answers now, and its clock shows the time it is here."""
        before = time.time()
        try:
            _, answer = self._ask("time()")
            there = float(answer)
        except TypeError, ValueError:
            raise LoadError("Prometheus answers, but doesn't say what time it is.") from None
        if not before - CLOCKS_APART_SECONDS < there < time.time() + CLOCKS_APART_SECONDS:
            raise LoadError(
                f"Prometheus's clock is {there - before:+.1f} s from this machine's, so its "
                "counts can't be matched to the run. Restart your Docker runtime."
            )

    def latest(self, query: str) -> list[float]:
        """The value of each series that a query returns now."""
        return [float(series["value"][1]) for series in self._ask(query)]

    def at(self, query: str, time: float) -> Any:
        """What a query returned at that time: each series's labels, and its value as text."""
        return self._ask(query, time=f"{time:.3f}")

    def samples(self, selector: str, since: float) -> list[Samples]:
        """Everything stored after `since` for each series that selector matches."""
        return [
            [(at, float(value)) for at, value in series["values"]]
            for series in self.series(selector, since)
        ]

    def series(self, selector: str, since: float) -> Any:
        """The same as Prometheus gives it: with each series's labels, and the values as text."""
        # A day of samples, up to a day from then: no run is that long.
        return self._ask(f"{selector}[1d]", time=f"{since + _DAY_SECONDS:.3f}")

    def names(self, selector: str, since: float) -> Any:
        """The names of the metrics that have a series which selector matches."""
        return self._get("label/__name__/values", {"match[]": selector, "start": f"{since:.3f}"})

    def wait_until(self, read: Callable[[], bool], problem: str, due: float) -> None:
        """Ask every second whether it has read what is needed, up to 30 s after it is due."""
        deadline = time.monotonic() + max(0, due - time.time()) + PATIENCE_SECONDS
        while True:
            try:
                if read():
                    return
                trouble = problem
            except LoadError as error:
                trouble = str(error)
            if time.monotonic() > deadline:
                raise LoadError(trouble)
            time.sleep(1)

    def _ask(self, query: str, **settings: str) -> Any:
        return self._get("query", {"query": query, **settings})["result"]

    def _get(self, what: str, parameters: Mapping[str, str]) -> Any:
        path = f"/api/v1/{what}?{urllib.parse.urlencode(parameters)}"
        # Not urllib.request, which would ask a proxy if one is set up.
        connection = http.client.HTTPConnection(self.address, timeout=self.time_limit)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            body = response.read()
        except (OSError, http.client.HTTPException) as error:
            raise LoadError(
                f"Prometheus doesn't answer on {self.address} ({error}). "
                "'make up' repairs it, and 'make smoke' shows what is broken."
            ) from None
        finally:
            connection.close()
        if response.status != 200:
            raise LoadError(
                f"Prometheus answers {response.status} on {self.address}: "
                f"{body.decode(errors='replace')[:200]}"
            )
        try:
            return json.loads(body)["data"]
        except ValueError, LookupError, TypeError:
            raise LoadError(
                f"Prometheus's answer on {self.address} can't be read: "
                f"{body.decode(errors='replace')[:200]!r}"
            ) from None
