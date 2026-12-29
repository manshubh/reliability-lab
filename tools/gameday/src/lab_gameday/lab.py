"""The running lab, and the traffic through it: `Lab` in seams.py.

Everything is read from Prometheus and Kubernetes, beside the traffic's way. So a
fault in that way, a gateway that is gone included, is never taken for trouble
with the measurement.
"""

import contextlib
import math
import os
import signal
import subprocess
import time
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path

from lab_gameday import sink
from lab_gameday.checks import HOLE_SECONDS, PEAK_WINDOW_SECONDS, SETTLED_SECONDS
from lab_gameday.kubectl import as_json, kubectl
from lab_gameday.model import spelled
from lab_gameday.seams import LabError, Metrics
from lab_load.lab import LoadError
from lab_load.prometheus import Prometheus
from lab_load.traffic import Traffic

_SWEEP = Path(__file__).parents[4] / "platform/chaos/sweep.sh"
# The step has 180 s, and the fault's probe has to become ready in it as well. A
# sweep takes some seconds, and up to a minute when it restarts pods.
_SWEPT_WITHIN, _WHOLE_WITHIN = 100, 120
# It takes a second to shut the webhooks, if the cluster answers.
_ENDS_WITHIN = 5
_LOOK_EVERY = 2
# For how long a question is asked again. A kill of a crash must not come late for it.
_LOST_SECONDS = 2
# What an experiment touches, or works with.
_NAMESPACES = ("app", "gateway", "chaos-mesh")
# How far the clock may run away from the time that this machine was awake.
_ASLEEP_SECONDS = 1
# Its targets are the nodes themselves, one on each. No fault touches those, and
# if Prometheus can't read one, it can't read the pods there either.
_NODES = "node-exporter"


def sweep(within: float = _SWEPT_WITHIN) -> str:
    """Remove every fault, and put back whatever a game day that was killed had changed."""
    with subprocess.Popen(
        [_SWEEP],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        # Out of a Ctrl-C's reach, and with what it has started, all in one hand.
        process_group=0,
    ) as process:
        try:
            said, wrong = process.communicate(timeout=within)
        except subprocess.TimeoutExpired:
            raise LabError(f"the sweep wasn't done within {within:g} s") from None
        finally:
            # Whatever ended the wait. After its own end, there is nobody left in the group.
            if process.poll() is None:
                _end(process)
    if process.returncode != 0:
        raise LabError(f"the sweep failed: {(wrong or said).strip()[-500:]}")
    *lines, last = said.splitlines()
    # What it found is indented, below where it looked.
    return ". ".join([*(line.strip() for line in lines if line.startswith("  ")), last])


def _end(sweeping: subprocess.Popen[str]) -> None:
    """End a sweep that hangs, and what it has started, but let it shut Chaos Mesh's webhooks."""
    try:
        os.killpg(sweeping.pid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            sweeping.wait(_ENDS_WITHIN)
    finally:
        # An error: nobody is left.
        with contextlib.suppress(OSError):
            os.killpg(sweeping.pid, signal.SIGKILL)


class RunningLab:
    def __init__(self, traffic: Traffic, prometheus: Prometheus, metrics: Metrics) -> None:
        self._traffic = traffic
        self._prometheus = prometheus
        self._metrics = metrics
        # Up to when everything was measured, and what the clocks said then.
        self._measured_until = time.time()
        self._asleep = _asleep()

    def sweep_and_look(self) -> str:
        give_up = time.monotonic() + _WHOLE_WITHIN
        swept = sweep()
        while True:
            # Without it, waiting is no use.
            self._need_traffic()
            try:
                self._look()
                return f"{swept} The lab is whole, and the traffic runs."
            except LabError as error:
                if time.monotonic() > give_up:
                    raise LabError(f"the lab isn't whole: {error}") from None
            time.sleep(_LOOK_EVERY)

    def was_clean(self, seconds: float) -> str:
        self._need_traffic()
        now, asleep = time.time(), _asleep()
        # Every target, as nothing is broken: a pod that can't be read isn't clean.
        self._need_readings(now - seconds, now, ".+")
        # One that is only pending counts, too. It would ring under the fault.
        if on := _ask(lambda: self._prometheus.at("ALERTS", now)):
            names = sorted({alert["metric"]["alertname"] for alert in on})
            raise LabError(f"these alerts are on: {', '.join(names)}")
        for slo in self._metrics.slos():
            for window in sorted({seconds, PEAK_WINDOW_SECONDS, SETTLED_SECONDS}):
                readings = self._metrics.burn(slo, window, now - HOLE_SECONDS, now)
                # nan: nobody asked for anything.
                burn = readings[-1][1] if readings else math.nan
                if math.isnan(burn):
                    raise LabError(f"nobody knows how fast {slo} burned over {spelled(window)}")
                if burn >= 1:
                    raise LabError(f"{slo} burned at {burn:.1f} over the last {spelled(window)}")
        self._measured_until, self._asleep = now, asleep
        return f"no SLO burned over the last {spelled(seconds)}, and no alert is on"

    def still_measuring(self) -> str:
        self._need_traffic()
        now, asleep = time.time(), _asleep()
        if abs(slept := asleep - self._asleep) > _ASLEEP_SECONDS:
            raise LabError(f"this machine slept for {slept:.0f} s, or its clock was set")
        self._need_readings(self._measured_until, now, _NODES)
        # Only now. What wasn't measured once stays so until the next clean minutes.
        self._measured_until, self._asleep = now, asleep
        return "the traffic runs, and Prometheus reads"

    def _need_traffic(self) -> None:
        if trouble := self._traffic.trouble():
            raise LabError(trouble)

    def _need_readings(self, since: float, now: float, jobs: str) -> None:
        """Raise unless k6's numbers and these targets were read all the time, and k6 kept up."""
        names = "up|vus_max|dropped_iterations_total"
        # From a little earlier: a reading that is due every 5 s may be just over.
        start = since - HOLE_SECONDS
        _ask(self._prometheus.check)
        series = _ask(
            lambda: self._prometheus.series(f'{{__name__=~"{names}",job=~"k6|{jobs}"}}', start)
        )
        found = set()
        for one in series:
            name, whose = one["metric"]["__name__"], one["metric"]["job"]
            samples = [(at, float(value)) for at, value in one["values"]]
            if name == "dropped_iterations_total":
                # k6 has this one only once it has dropped something.
                before = [value for at, value in samples if at <= since]
                if dropped := samples[-1][1] - (before[-1] if before else 0):
                    raise LabError(f"k6 dropped {dropped:.0f} requests that were due")
                continue
            found.add(name)
            # A target that didn't answer has a reading, too: up is 0.
            read = [at for at, value in samples if value]
            hole, at = max((b - a, a) for a, b in pairwise([start, *read, now]))
            if hole > HOLE_SECONDS:
                raise LabError(
                    f"nothing was read of {whose} for {hole:.0f} s, from {now - at:.0f} s ago on"
                )
        if found != {"up", "vus_max"}:
            whose = "any of these targets" if "vus_max" in found else "k6"
            raise LabError(f"Prometheus has no reading of {whose}")

    def _look(self) -> None:
        """Raise LabError unless everything that a run needs is there."""
        kinds = "deployments,clusters.postgresql.cnpg.io"
        seen = set()
        for item in as_json(kubectl("get", kinds, "--all-namespaces", "-o", "json"))["items"]:
            about, spec, status = item["metadata"], item["spec"], item["status"]
            name = f"{about['namespace']}/{about['name']}"
            seen |= {about["namespace"], item["kind"]}
            if about["namespace"] not in _NAMESPACES:
                continue
            if item["kind"] == "Cluster":
                wanted, pods = spec["instances"], {status.get("readyInstances")}
            else:
                wanted = spec["replicas"]
                counted = ("replicas", "updatedReplicas", "readyReplicas")
                pods = {status.get(count) for count in counted}
                if status.get("observedGeneration") != about["generation"]:
                    raise LabError(f"the last change of {name} hasn't begun yet")
            if not wanted or pods != {wanted}:
                raise LabError(f"{name} wants {wanted} pods, and not all are there and ready")
        if missing := {*_NAMESPACES, "Cluster"} - seen:
            raise LabError(f"the cluster has no {', '.join(sorted(missing))}")
        sink.records(time.time())
        _ask(self._prometheus.check)
        # The orders to view and a pause come first, and don't count as traffic. rate()
        # needs two readings, so it doesn't see what an earlier k6 has left.
        if not _ask(lambda: self._prometheus.latest('sum(rate(served_total{job="k6"}[15s])) > 0')):
            raise LabError("no traffic has reached the lab yet")


def _asleep() -> float:
    """How long this machine was asleep, counted from any one moment.

    The clock goes on while it sleeps, and the other one doesn't.
    """
    return time.time() - time.monotonic()


def _ask[T](question: Callable[[], T]) -> T:
    """Ask Prometheus, and once more if a question gets lost, but not for long.

    A connection that this machine couldn't make says nothing about the lab. A
    Prometheus that restarts takes longer than this, and leaves a hole as well.
    """
    give_up = time.monotonic() + _LOST_SECONDS
    while True:
        try:
            return question()
        except LoadError as error:
            if time.monotonic() >= give_up:
                raise LabError(str(error)) from None
        time.sleep(0.5)
