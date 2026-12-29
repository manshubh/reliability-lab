"""Whether the lab was clean, and measured all the time. What is missing is never good news."""

import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lab_gameday import lab, sink
from lab_gameday.fakes import Fakes
from lab_gameday.lab import RunningLab, sweep
from lab_gameday.seams import LabError
from lab_load.lab import LoadError

NOW = 1_000_000.0


class World(Fakes):
    """k6, Prometheus and this machine's clocks, as RunningLab sees them. All is well."""

    def __init__(self) -> None:
        super().__init__()
        self.now, self.awake = NOW, 5000.0
        self.trouble_with_k6: str | None = None
        self.on: list[str] = []
        self.wrong_clock = False
        # How many of the next questions get lost, and how long each of them takes to.
        self.lost, self.lost_after = 0, 0.0
        self.nodes = "node-exporter"
        # Between which times nobody read a job, and since when k6 has dropped how many.
        self.holes: dict[str, tuple[float, float]] = {}
        self.dropped: list[tuple[float, float]] = []
        self.no_burn = False

    # Traffic. Fakes has `trouble` for something else.

    @property
    def traffic(self) -> Any:
        return SimpleNamespace(trouble=lambda: self.trouble_with_k6)

    # Prometheus

    def _ask(self) -> None:
        if self.lost:
            self.lost -= 1
            self.pass_by(self.lost_after)
            raise LoadError("Prometheus doesn't answer")

    def check(self) -> None:
        self._ask()
        if self.wrong_clock:
            raise LoadError("Prometheus's clock is +7.0 s from this machine's")

    def at(self, query: str, time: float) -> Any:
        self._ask()
        return [{"metric": {"alertname": name}, "value": [time, "1"]} for name in self.on]

    def latest(self, query: str) -> list[float]:
        return [40.0]

    def series(self, selector: str, since: float) -> Any:
        self._ask()
        every = '".+"' in selector.replace("k6|", "")
        jobs = ["api", "gateway/traefik", self.nodes] if every else [self.nodes]
        found = [self._one("vus_max", "k6", since), *(self._one("up", j, since) for j in jobs)]
        dropped = [(at, n) for at, n in self.dropped if since < at <= self.now]
        if dropped:
            found.append(self._series("dropped_iterations_total", "k6", dropped))
        return [one for one in found if one["values"]]

    def _one(self, name: str, job: str, since: float) -> Any:
        first, last = self.holes.get(job, (0, 0))
        times = [t for t in range(int(NOW) - 2000, int(self.now) + 1, 5) if t > since]
        if job in ("k6", "nothing"):
            return self._series(name, job, [(t, 1) for t in times if not first < t < last])
        # Prometheus has a reading of a target that didn't answer, too.
        return self._series(name, job, [(t, 0 if first < t < last else 1) for t in times])

    def _series(self, name: str, job: str, samples: list[tuple[float, float]]) -> Any:
        values = [[at, str(value)] for at, value in samples]
        return {"metric": {"__name__": name, "job": job}, "values": values}

    # Metrics

    def burn(self, slo: str, window: float, start: float, end: float) -> list[tuple[float, float]]:
        return [] if self.no_burn else super().burn(slo, window, start, end)

    # The machine

    def pass_by(self, seconds: float, asleep: float = 0) -> None:
        self.now += seconds + asleep
        self.awake += seconds


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()
    clocks = SimpleNamespace(
        time=lambda: world.now, monotonic=lambda: world.awake, sleep=world.pass_by
    )
    monkeypatch.setattr(lab, "time", clocks)
    return world


def running(world: World) -> RunningLab:
    return RunningLab(world.traffic, world, world)  # type: ignore[arg-type]


def broken(world: World, what: str) -> None:
    """One thing that isn't as it should be, 60 s ago or now."""
    match what:
        case "k6 has ended":
            world.trouble_with_k6 = "k6 has ended, and with it the traffic: exit code 107"
        case "k6 dropped":
            world.dropped = [(world.now - 62, 0), (world.now - 57, 12)]
        case "k6 was silent":
            world.holes["k6"] = (world.now - 80, world.now - 60)
        case "k6 is new":
            world.holes["k6"] = (0, world.now - 60)
        case "a pod was silent":
            world.holes["api"] = (world.now - 80, world.now - 60)
        case "nodes silent":
            world.holes["node-exporter"] = (world.now - 13, world.now + 1)
        case "no node":
            world.nodes = "nothing"
            world.holes["nothing"] = (0, world.now + 1)
        case "wrong clock":
            world.wrong_clock = True
        case "alert":
            world.on = ["BrowseLatencyFastBurn"]
        case "burning":
            world.broke_at, world.burns = world.now - 60, {"browse-latency": 1.0}
        case "nobody asked":
            world.broke_at, world.burns = world.now - 60, {"browse-latency": float("nan")}
        case "burn unknown":
            world.no_burn = True


@pytest.mark.parametrize("seconds", [120, 720])
def test_a_healthy_lab_is_clean(world: World, seconds: float) -> None:
    assert running(world).was_clean(seconds).startswith("no SLO burned over the last")


@pytest.mark.parametrize(
    ("what", "said"),
    [
        ("k6 has ended", "exit code 107"),
        ("k6 dropped", "k6 dropped 12 requests"),
        ("k6 was silent", "nothing was read of k6 for 2"),
        ("k6 is new", "nothing was read of k6 for 7"),
        ("a pod was silent", "nothing was read of api for 2"),
        ("nodes silent", "nothing was read of node-exporter"),
        ("wrong clock", "clock is"),
        ("alert", "these alerts are on: BrowseLatencyFastBurn"),
        ("burning", "browse-latency burned at 1.0 over the last 30s"),
        ("nobody asked", "nobody knows how fast browse-latency burned"),
        ("burn unknown", "nobody knows how fast"),
    ],
)
def test_not_clean(world: World, what: str, said: str) -> None:
    broken(world, what)
    with pytest.raises(LabError, match=said):
        running(world).was_clean(120)


def test_one_missed_reading_is_no_hole(world: World) -> None:
    world.holes["api"] = (NOW - 31, NOW - 29)
    running(world).was_clean(120)


def test_a_fault_is_no_trouble_with_the_measurement(world: World) -> None:
    running_lab = running(world)
    running_lab.was_clean(120)
    # No pod of the app or the gateway answers, every SLO burns, and alerts ring.
    world.holes = {"api": (NOW, NOW + 999), "gateway/traefik": (NOW, NOW + 999)}
    broken(world, "burning")
    broken(world, "alert")
    for _ in range(60):
        world.pass_by(5)
        running_lab.still_measuring()


@pytest.mark.parametrize(
    "what",
    ["k6 has ended", "k6 dropped", "k6 was silent", "nodes silent", "no node", "wrong clock"],
)
def test_not_measuring(world: World, what: str) -> None:
    running_lab = running(world)
    running_lab.was_clean(120)
    # As long as the wait for the last alert's end, in which nobody asks.
    world.pass_by(180)
    broken(world, what)
    with pytest.raises(LabError):
        running_lab.still_measuring()


def test_what_was_not_measured_once_stays_so_until_the_next_clean_minutes(world: World) -> None:
    running_lab = running(world)
    running_lab.was_clean(120)
    world.pass_by(180)
    broken(world, "k6 was silent")
    for _ in range(3):
        world.pass_by(5)
        with pytest.raises(LabError, match="nothing was read of k6"):
            running_lab.still_measuring()
    world.pass_by(300)
    running_lab.was_clean(120)
    running_lab.still_measuring()


def test_a_lost_question_is_asked_again(world: World) -> None:
    running_lab = running(world)
    world.lost = 1
    running_lab.was_clean(120)
    world.pass_by(5)
    world.lost = 2
    running_lab.still_measuring()


@pytest.mark.parametrize("lost_after", [0, 10])
def test_a_prometheus_that_is_gone_is_soon_noticed(world: World, lost_after: float) -> None:
    running_lab = running(world)
    running_lab.was_clean(120)
    # It refuses at once, or says nothing until the client's own time limit.
    world.lost, world.lost_after = 99, lost_after
    before = world.now
    with pytest.raises(LabError, match="Prometheus doesn't answer"):
        running_lab.still_measuring()
    assert world.now - before <= 10


def test_a_short_sleep_leaves_no_hole_and_is_seen_all_the_same(world: World) -> None:
    running_lab = running(world)
    running_lab.was_clean(120)
    world.pass_by(5, asleep=3)
    with pytest.raises(LabError, match="slept for 3 s"):
        running_lab.still_measuring()


# The look


def items(**changed: Any) -> str:
    """What kubectl says of a lab that is whole, except for what is changed."""
    status = {"replicas": 2, "updatedReplicas": 2, "readyReplicas": 2, "observedGeneration": 3}

    def deployment(namespace: str, name: str, replicas: int = 2, **status_: int | None) -> Any:
        about = {"namespace": namespace, "name": name, "generation": 3}
        spec = {"replicas": replicas}
        return {
            "kind": "Deployment",
            "metadata": about,
            "spec": spec,
            "status": status | {"replicas": replicas} | status_,
        }

    about = {"namespace": "app", "name": "orders-db", "generation": 1}
    ready = {"readyInstances": changed.pop("instances", 2)}
    database = {"kind": "Cluster", "metadata": about, "spec": {"instances": 2}, "status": ready}
    elsewhere = deployment("monitoring", "grafana", readyReplicas=None)
    pairs = (("app", "api"), ("gateway", "traefik"), ("chaos-mesh", "chaos-controller-manager"))
    there = [database, elsewhere, *(deployment(*pair) for pair in pairs)]
    if changed:
        there.append(deployment("app", "worker", **changed))
    return json.dumps({"items": there})


@pytest.fixture
def swept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lab, "sweep", lambda: "No fault anywhere.")
    monkeypatch.setattr(sink, "records", lambda since: [])


@pytest.mark.usefixtures("swept")
def test_a_lab_that_becomes_whole_in_time(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # The second one got lost on the way.
    answers = iter([items(readyReplicas=1), items()[:99], items(observedGeneration=2), items()])
    monkeypatch.setattr(lab, "kubectl", lambda *_: next(answers))
    said = running(world).sweep_and_look()
    assert said == "No fault anywhere. The lab is whole, and the traffic runs."
    assert next(answers, None) is None


@pytest.mark.usefixtures("swept")
@pytest.mark.parametrize(
    ("changed", "said"),
    [
        ({"replicas": 0, "updatedReplicas": 0, "readyReplicas": 0}, "app/worker wants 0 pods"),
        ({"readyReplicas": None}, "app/worker wants 2 pods"),
        ({"instances": 1}, "app/orders-db wants 2 pods"),
    ],
)
def test_a_lab_that_stays_broken(
    world: World, monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any], said: str
) -> None:
    monkeypatch.setattr(lab, "kubectl", lambda *_: items(**changed))
    with pytest.raises(LabError, match=f"the lab isn't whole: {said}"):
        running(world).sweep_and_look()
    # The step has 180 s, and more to do than this.
    assert world.now - NOW < 130


@pytest.mark.usefixtures("swept")
def test_a_lab_with_a_part_missing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    whole = json.loads(items())["items"]
    monkeypatch.setattr(lab, "kubectl", lambda *_: json.dumps({"items": whole[1:-1]}))
    with pytest.raises(LabError, match="the cluster has no Cluster, chaos-mesh"):
        running(world).sweep_and_look()


@pytest.mark.usefixtures("swept")
def test_without_k6_there_is_nothing_to_wait_for(world: World) -> None:
    broken(world, "k6 has ended")
    with pytest.raises(LabError, match="k6 has ended"):
        running(world).sweep_and_look()
    assert world.now == NOW


# The sweep


def script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    file = tmp_path / "sweep.sh"
    file.write_text(f"#!/usr/bin/env bash\n{text}\n")
    file.chmod(0o755)
    monkeypatch.setattr(lab, "_SWEEP", file)


def test_the_sweep_says_what_it_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script(tmp_path, monkeypatch, "echo The Deployments; echo No fault anywhere.")
    assert sweep() == "No fault anywhere."
    found = "echo The Deployments; echo '    app/worker: changed by a game day'"
    script(tmp_path, monkeypatch, f"{found}; echo Everything found is removed.")
    assert sweep() == "app/worker: changed by a game day. Everything found is removed."
    script(tmp_path, monkeypatch, "echo still there after the sweep >&2; exit 1")
    with pytest.raises(LabError, match="the sweep failed: still there after the sweep"):
        sweep()


@pytest.mark.parametrize("deaf", [False, True])
def test_a_sweep_that_hangs_ends_with_everything_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deaf: bool
) -> None:
    """But first it shuts the webhooks, as sweep.sh does, while it still waits for something."""

    def hang(_: subprocess.Popen[str], timeout: float) -> None:
        while not (tmp_path / "pid").exists():
            time.sleep(0.01)
        raise subprocess.TimeoutExpired("sweep.sh", timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", hang)
    monkeypatch.setattr(lab, "_ENDS_WITHIN", 1 if deaf else 30)
    child = tmp_path / "child.sh"
    child.write_text(
        f"{'trap "" TERM' if deaf else ''}\n"
        f"echo $$ >{tmp_path}/new; mv {tmp_path}/new {tmp_path}/pid\n"
        "while :; do sleep 0.05; done\n"
    )
    script(tmp_path, monkeypatch, f"trap 'sleep 0.1; >{tmp_path}/shut' EXIT\nbash {child}")
    with pytest.raises(LabError, match="wasn't done within 7 s"):
        sweep(within=7)
    # A child that won't end may leave no time for it.
    assert deaf or (tmp_path / "shut").exists()
    pid = int((tmp_path / "pid").read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        time.sleep(0.01)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
    pytest.fail("the sweep's child is still there")
