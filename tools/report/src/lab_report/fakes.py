"""A game day that never was: played in a lab that isn't there, and written as a real one is.

The experiments, the SLOs and the alerts are the repository's own, so that a test
notices when a report can't tell any more what they say.

It is part of the package, not of its tests, as lab_gameday.fakes is, so that every
test can import it.
"""

import gzip
import json
import math
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lab_gameday import results
from lab_gameday.evidence import SERVICES, STATE
from lab_gameday.fakes import Fakes
from lab_gameday.files import load, read_names
from lab_gameday.translate import Json, translate
from lab_gameday.verdict import decide
from lab_load import recording
from lab_slos.alerts import allowed
from lab_slos.files import Slo
from lab_slos.files import load as load_slos

FAST, SLOW = "ProcessOrderFreshnessFastBurn", "ProcessOrderFreshnessSlowBurn"

# When the fake lab's clock begins: 2026-09-21T08:00:00Z. In the past, as whoever asks
# about a time that isn't over yet has to wait for it.
BEGAN = 1_789_977_600.0

RUN: Json = {
    "commit": "0123456789abcdef0123456789abcdef01234567",
    "dirty": False,
    "environment": "local",
    "url": None,
}
MACHINE: Json = {
    "os": "macOS 27.2.1",
    "docker_os": "OrbStack",
    "architecture": "aarch64",
    "cpus": 4,
    "memory_bytes": 10_490_785_792,
    "cpu_model": "Apple M5",
    "cloud": None,
}

# How many answers the users get every 5 seconds, and how many orders fall due.
_ANSWERS = {"browse": 160, "place-order": 30, "view-order": 10}
_DUE = 30
# An order counts as late only once it is due (judged_after_seconds in its SLO's file).
_LATE_SECONDS = 40
# How many connections to the database a pod may have.
_POOL = 8


def nothing(_: Fakes) -> None:
    """The lab does all that the experiment hopes for."""


def too_many_calls(fakes: Fakes) -> None:
    """Nothing keeps the worker from calling payments, so breaker-limits-calls fails."""
    fakes.measures["payments-calls"] = (6, 9.7)


def rang(alert: str, began: float, ended: float | None) -> list[Json]:
    """The sink's records of an alert that rang from then to then, in seconds after BEGAN."""

    def at(seconds: float) -> str:
        return datetime.fromtimestamp(BEGAN + seconds, UTC).isoformat(timespec="milliseconds")

    about = {"starts_at": at(began), "fingerprint": alert, "labels": {"alertname": alert}}
    firing = {**about, "received_at": at(began + 1.5), "status": "firing", "ends_at": None}
    if ended is None:
        return [firing]
    over = {"received_at": at(ended + 1.5), "status": "resolved", "ends_at": at(ended)}
    return [firing, {**about, **over}]


class Bundle:
    """A run's folder in the making: `add` experiments to it, then `finish` it."""

    def __init__(self, folder: Path, repository: Path) -> None:
        self.folder = folder
        self.slos = repository / "reliability/slos"
        self.experiments = repository / "experiments"
        self._names = read_names(
            self.slos, repository / "reliability/alerts", repository / "app/deploy/base"
        )
        self._files = {each.id[:3]: each for each in load(self.experiments, self._names)}
        self._planned: list[str] = []
        self._now = BEGAN
        folder.mkdir()
        self.write("run.json", {"minutes": 60, "run": RUN, "machine": MACHINE})

    def write(self, name: str, content: object) -> None:
        """Write a file of JSON into the run's folder."""
        (self.folder / name).write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")

    def add(
        self,
        number: str,
        happens: Callable[[Fakes], object] = nothing,
        *,
        quiet: int | None = None,
        alerts: Iterable[Json] | None = (),
        series: Iterable[Json] | None = None,
    ) -> Path:
        """Play an experiment, one like "e03", and return the folder of its evidence.

        Its clock goes on where the last one's ended. `alerts` are what the sink got, and
        None if that wasn't kept. `series` is the recording, which is made up if left out.
        """
        experiment, fakes = self._files[number], Fakes()
        fakes._now = start = self._now
        happens(fakes)
        journal = fakes.play(translate(experiment, None, quiet))
        folder = self.folder / experiment.id
        folder.mkdir()
        (folder / "engine.log").touch()
        self.write(f"{folder.name}/journal.json", journal)
        records = None if alerts is None else list(alerts)
        if records is not None:
            self.write(f"{folder.name}/alerts.json", records)
        # The last alert has to be over before the experiment is.
        heard = [datetime.fromisoformat(each["received_at"]).timestamp() for each in records or []]
        end = max([fakes.time(), *heard])
        # Only that they are there: no report reads them.
        self.write(f"{folder.name}/{STATE}", {})
        self.write(f"{folder.name}/k8s-events.json", [])
        (folder / "logs").mkdir()
        for service in SERVICES:
            record(folder / f"logs/{service}.jsonl.gz", [])
        results.write(folder, experiment, None, journal, decide(experiment, None, journal))
        if series is None:
            # What the checks were told, or the report finds that they counted something else.
            bad = {
                slo.name: fakes.burns[slo.name] * float(allowed(slo))
                for slo in load_slos(self.slos)
                if slo.name in fakes.burns
            }
            series = self.measured(
                *(start, end, fakes.broke_at, fakes.mended_at),
                bad={"process-order-freshness": 1.0, **bad},
                measures=fakes.measures,
            )
        record(folder / recording.FILE, series)
        self._planned.append(folder.name)
        self._now = end + 60
        return folder

    def finish(self, *failures: str, never_began: Iterable[str] = ()) -> Path:
        """Write results.json, and return the run's folder."""
        planned = [*self._planned, *never_began]
        results.write_all(self.folder, planned, BEGAN, self._now, self._names.alerts, failures)
        return self.folder

    def measured(
        self,
        start: float,
        end: float,
        broke: float | None,
        mended: float | None,
        *,
        bad: Mapping[str, float] | None = None,
        gateway_sees: bool = True,
        measures: Mapping[str, tuple[float, float]] | None = None,
    ) -> Iterator[Json]:
        """What Prometheus would have of a fault: a reading every 5 s, each value as text.

        `bad` is the share of bad answers for an SLO while the lab is broken. Unless it
        says otherwise, only orders are late, and all of them. With `gateway_sees` off,
        the gateway counts nothing while the lab is broken, and its share of nothing is NaN.
        `measures` is what lab_gameday.fakes has: each one normally, and while it is broken.
        """
        shares = {"process-order-freshness": 1.0} if bad is None else bad
        lab = _Broken([start + 5 * n for n in range(int((end - start) / 5) + 1)], broke, mended)
        for slo in load_slos(self.slos):
            yield from _burning(slo, shares.get(slo.name, 0), lab, gateway_sees)
        for journey, answers in _ANSWERS.items():
            failed = shares.get(f"{journey}-availability", 0)
            for name, share in {
                "served_total": failed,
                "in_time_total": shares.get(f"{journey}-latency", 0),
            }.items():
                about = {"__name__": name, "job": "k6", "journey": journey, "scenario": journey}
                yield lab.counted(about | {"condition": "nonzero"}, answers, answers * (1 - share))
                yield lab.counted(about | {"condition": "zero"}, 0, answers * share)
            about = {
                "__name__": "traefik_router_requests_total",
                "job": "gateway/traefik",
                "journey": journey,
                "pod": "traefik-a",
            }
            seen = answers if gateway_sees else 0
            yield lab.counted(about | {"code": "200"}, answers, seen * (1 - failed))
            yield lab.counted(about | {"code": "500"}, 0, seen * failed)
        about = {"job": "app/postgres", "pod": "orders-db-1"}
        late = _DUE * shares.get("process-order-freshness", 0)
        yield lab.counted(about | {"__name__": "cnpg_orders_due_total"}, _DUE, _DUE)
        yield lab.counted(about | {"__name__": "cnpg_orders_late_total"}, 0, late, _LATE_SECONDS)
        yield from _measures(measures or Fakes().measures, lab)


class _Broken:
    """When a lab was read, and when it was broken."""

    def __init__(self, moments: list[float], broke: float | None, mended: float | None) -> None:
        self.moments = moments
        self._broke, self._mended = broke, mended

    def at(self, moment: float, late: float = 0) -> bool:
        if self._broke is None:
            return False
        return self._broke + late < moment <= (self._mended or math.inf) + late

    def counted(self, labels: Json, normal: float, broken: float, late: float = 0) -> Json:
        """A counter that climbs by so much every 5 s, normally and while the lab is broken."""
        total, values = 1000.0, []
        for moment in self.moments:
            total += broken if self.at(moment, late) else normal
            values.append([moment, repr(total)])
        return {"metric": labels, "values": values}

    def read(self, labels: Json, normal: float, broken: float) -> Json:
        """A gauge, normally and while the lab is broken."""
        values = [[at, repr(float(broken if self.at(at) else normal))] for at in self.moments]
        return {"metric": labels, "values": values}


def _burning(slo: Slo, share: float, lab: _Broken, gateway_sees: bool) -> Iterator[Json]:
    """What the SLO's rules say: its share of bad answers over three stretches of time."""
    of_orders = slo.name == "process-order-freshness"
    late = _LATE_SECONDS if of_orders else 0
    for name, window in {"rate30s": 30, "rate2m": 120, "rate12m": 720}.items():
        values: list[Any] = []
        for moment in lab.moments:
            readings = window // 5
            was = sum(lab.at(moment - 5 * n, late) for n in range(readings)) / readings
            blind = was == 1 and not gateway_sees and not of_orders
            values.append([moment, "NaN" if blind else f"{share * was:g}"])
        labels = {"__name__": f"slo:bad_ratio:{name}", "journey": slo.journey, "slo": slo.name}
        yield {"metric": labels, "values": values}


def _measures(measures: Mapping[str, tuple[float, float]], lab: _Broken) -> Iterator[Json]:
    """What the queries of lab_gameday.measures ask for, so that they find what the checks did.

    And how much memory the machine had left, which every report tells.
    """
    yield lab.read(
        {"__name__": "node_memory_MemAvailable_bytes", "node": "a"}, 5 * 2**30, 4 * 2**30
    )
    for job in ("api", "orders", "worker"):
        yield lab.read({"__name__": "up", "job": job, "pod": f"{job}-a"}, 1, 1)
        about = {"job": job, "pod": f"{job}-a"}
        yield lab.read(about | {"__name__": "db_pool_connections_max"}, _POOL, _POOL)
        used = measures["db-connections-in-use"]
        if job != "worker":
            normal, broken = measures["db-pool-in-use"]
            used = normal * _POOL, broken * _POOL
        yield lab.read(about | {"__name__": "db_pool_connections", "state": "in_use"}, *used)
    about = {"job": "worker", "pod": "worker-a", "peer": "payments-sim"}
    normal, broken = (calls * 5 for calls in measures["payments-calls"])
    yield lab.counted(about | {"__name__": "http_client_requests_total"}, normal, broken)
    about = {"job": "app/postgres", "pod": "orders-db-1"}
    pending = measures["orders-pending"]
    yield lab.read(about | {"__name__": "cnpg_orders_pending_count"}, *pending)


def record(file: Path, series: Iterable[Json]) -> None:
    """Write a recording as lab_load.recording does."""
    with gzip.open(file, "wt", encoding="utf-8") as lines:
        lines.writelines(json.dumps(each) + "\n" for each in series)
