"""The real lab, put together: what keeps each promise in seams.py. In tests, it is fakes.py."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from lab_gameday.alerts import SinkAlerts
from lab_gameday.deployments import DeploymentToggles, GatewayOutage
from lab_gameday.evidence import LabEvidence
from lab_gameday.faults import LabFaults
from lab_gameday.lab import RunningLab, sweep
from lab_gameday.metrics import LabMetrics
from lab_gameday.run import say
from lab_gameday.seams import Evidence, LabError, Seams
from lab_load import counts, lab
from lab_load.prometheus import Prometheus
from lab_load.traffic import flowing
from lab_slos import files


@contextmanager
def running_lab(
    repository: Path, slo_files: Path, evidence: Path, minutes: int
) -> Iterator[tuple[Seams, Evidence]]:
    """The running lab, swept before and after, with traffic for as long as the block runs."""
    try:
        # Before anything is asked of it. If a game day was killed while the gateway was
        # away, it still is, and no traffic could begin.
        _sweep()
        slos = files.load(slo_files)
        gateway, address = lab.gateway(), lab.prometheus()
        prometheus = Prometheus(address)
        prometheus.check()
        script, limits_ms = repository / "load/baseline.js", counts.limits_ms(slos)
        with flowing(script, gateway, prometheus, limits_ms, minutes, evidence) as traffic:
            faults = LabFaults(GatewayOutage())
            # An abort must have its answer within 10 s, and that can take four questions.
            hurried = Prometheus(address, time_limit=2.5)
            metrics = LabMetrics(hurried, slos, faults.seconds_until_ready)
            seams = Seams(
                faults=faults,
                metrics=metrics,
                toggles=DeploymentToggles(),
                alerts=SinkAlerts(repository, prometheus, time),
                lab=RunningLab(traffic, prometheus, metrics),
                clock=time,
            )
            yield seams, LabEvidence(prometheus)
        if problems := traffic.problems():
            raise LabError(f"the traffic wasn't sent as planned: {'; '.join(problems)}")
    finally:
        # Whatever happened, and once more after a repair or a first sweep that didn't work.
        _sweep()


def _sweep() -> None:
    say("Sweeping the lab: whatever is still broken there gets repaired")
    try:
        # Longer than in a run, where a step's own limit is near.
        say(sweep(within=200))
    except LabError as error:
        raise LabError(f"{error}. The lab may still be broken: run 'make sweep'") from None
