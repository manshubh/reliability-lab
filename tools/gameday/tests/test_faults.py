"""Crashes, delays and partitions, in a cluster that isn't there."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import TypeAdapter

from lab_gameday import faults
from lab_gameday.faults import LabFaults
from lab_gameday.model import Fault
from lab_gameday.seams import LabError

type Json = dict[str, Any]


def fault(**fields: Any) -> Fault:
    made: Fault = TypeAdapter(Fault).validate_python(fields)
    return made


CRASH = fault(type="crash", service="api", every="30s", duration="3m")
DATABASE = {"type": "delay", "from": "orders-db", "to": ["api", "worker"]}
DELAY = fault(**DATABASE, latency="150ms", jitter="30ms", duration="3m")
PARTITION = fault(type="partition", between=["worker", "payments-sim"], duration="3m")


def at(seconds: float) -> str:
    return datetime.fromtimestamp(int(seconds), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Pod:
    """One container in it, which comes back `away` seconds after it was killed."""

    def __init__(self, name: str, labels: Json, made: float) -> None:
        self.name, self.labels, self.away = name, labels, 2.0
        self.uid = f"{name} of {made:.0f}"
        # When each of its containers was killed, and when the next one was ready.
        self.crashes: list[tuple[float, float]] = []
        self.made = made

    def as_json(self, now: float) -> Json:
        died, back = self.crashes[-1] if self.crashes else (0, self.made)
        old, new = f"containerd://{len(self.crashes) - 1}", f"containerd://{len(self.crashes)}"
        ended = {"terminated": {"containerID": old, "finishedAt": at(died)}} if died else {}
        state = {"state": {"running": {}}, "lastState": ended, "containerID": new}
        if now < back:
            waiting = {"waiting": {"reason": "CrashLoopBackOff"}}
            state = {"state": waiting, "lastState": ended, "containerID": old}
        ready = {"type": "Ready", "status": str(now >= back)}
        return {
            "metadata": {"name": self.name, "uid": self.uid, "labels": self.labels},
            "status": {
                "containerStatuses": [{"name": self.name[:-2], **state}],
                "conditions": [ready | {"lastTransitionTime": at(back if now >= back else died)}],
            },
        }


class Cluster:
    """Takes kubectl's place, and the clock's."""

    def __init__(self) -> None:
        self.now = 1_800_000_000.0
        self.pods: dict[str, Pod] = {}
        for service in ("api", "worker", "payments-sim"):
            for n in (2, 1):
                self.start(f"{service}-{n}", {"app.kubernetes.io/name": service})
        primary = {"cnpg.io/cluster": "orders-db", "cnpg.io/instanceRole": "primary"}
        self.start("postgres-1", primary)
        self.start("postgres-2", primary | {"cnpg.io/instanceRole": "replica"})
        self.probe: Json | None = None
        self.chaos: dict[str, Json] = {}
        # What the probe says about each of its connections, whatever the faults are.
        self.says: dict[str, str] | None = None
        # The faults do nothing, or stay on after their object is gone.
        self.works, self.stuck = True, ""
        # Without it, a deleted object stays, too.
        self.controller = True
        self.cut_off = False
        # Whether Chaos Mesh says that it has reached every pod, and from when on.
        self.reached, self.reached_at = True, 0.0
        # What comes instead of the next answers in JSON.
        self.instead: list[str] = []

    def start(self, name: str, labels: Json) -> None:
        self.pods[name] = Pod(name, labels, self.now)

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float, /) -> None:
        self.now += seconds

    def kubectl(self, *arguments: str, stdin: str = "", time_limit: float = 10) -> str:
        _, namespace, verb, what, *rest = arguments
        if "json" in rest and self.instead:
            return self.instead.pop()
        match verb, what:
            case "get", "pods" if "json" in rest:
                return json.dumps({"items": [p.as_json(self.now) for p in self.pods.values()]})
            case "get", "networkchaos":
                return json.dumps(self.chaos[rest[0]] | self.status())
            case "get", "pods" | "deployment":
                return f"the image in {namespace}"
            case "get", _ if "json" in rest:
                return json.dumps({"items": list(self.chaos.values())})
            case "get", _:
                return f"Selected=True AllInjected={self.reached}"
            case "logs", _:
                if not self.probe:
                    raise LabError("pods gameday-probe not found")
                says = self.says or self.network()
                # The first lines are from before it was as it is now.
                before = "open 0.1\nnew 0.1\n" * 2
                return before + "".join(f"{kind} {took}\n" for kind, took in says.items()) * 3
            case "delete", "pod":
                self.probe = None
            case "delete", _:
                if not self.controller:
                    raise LabError("timed out waiting for the condition")
                self.chaos = {}
            case "create", _:
                self.create(json.loads(stdin))
        return ""

    def status(self) -> Json:
        # There is none at all until its controller has seen it.
        if self.now < self.reached_at:
            return {}
        injected = {"type": "AllInjected", "status": str(self.reached)}
        return {"status": {"conditions": [{"type": "Selected", "status": "True"}, injected]}}

    def create(self, made: Json) -> None:
        if made["kind"] == "Pod":
            self.probe = made
            return
        self.chaos[made["metadata"]["name"]] = made
        if self.cut_off:
            raise LabError("not done within 60 s")
        if made["kind"] == "PodChaos" and self.works:
            pod = self.pods[made["spec"]["selector"]["pods"]["app"][0]]
            pod.crashes.append((self.now, self.now + pod.away))

    def network(self) -> dict[str, str]:
        actions = [chaos["spec"]["action"] for chaos in self.chaos.values() if self.works]
        if "delay" in [*actions, self.stuck]:
            return {"open": "151.2"}
        silent = "partition" in [*actions, self.stuck]
        return dict.fromkeys(("open", "new"), "none" if silent else "0.4")


class Elsewhere:
    """Does the outages."""

    def __getattr__(self, method: str) -> Any:
        return lambda *arguments: f"{method} of {arguments[0].type}"


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> Cluster:
    cluster = Cluster()
    monkeypatch.setattr(faults, "kubectl", cluster.kubectl)
    return cluster


@pytest.fixture
def lab(cluster: Cluster) -> LabFaults:
    return LabFaults(Elsewhere(), cluster)


network = pytest.mark.parametrize("what", [DELAY, PARTITION], ids=["delay", "partition"])
every = pytest.mark.parametrize("what", [CRASH, DELAY, PARTITION], ids=lambda what: what.type)


@every
def test_a_fault_comes_and_goes(cluster: Cluster, lab: LabFaults, what: Fault) -> None:
    lab.get_ready(what)
    lab.apply(what, 0)
    lab.took_effect(what, 0)
    lab.still_on(what)
    assert cluster.chaos
    lab.remove(what)
    assert not cluster.chaos
    assert "ready" in lab.is_gone(what)
    # A run ends with both once more.
    assert lab.remove(what) == "there was no fault to remove"
    assert "ready" in lab.is_gone(what)


@network
def test_the_probe_is_hit_like_the_app(cluster: Cluster, lab: LabFaults, what: Fault) -> None:
    lab.get_ready(what)
    assert cluster.probe
    name = cluster.probe["metadata"]["labels"]["app.kubernetes.io/name"]
    assert cluster.probe["spec"]["containers"][0]["image"].startswith("the image in ")
    lab.apply(what, 0)
    [chaos] = cluster.chaos.values()
    spec = chaos["spec"]
    clients = spec["target"] if what is DELAY else spec
    [selected] = clients["selector"]["expressionSelectors"]
    assert selected["values"] == [*(["api"] if what is DELAY else []), "worker", name]
    # When nobody lives to end it, it ends by itself, but not before its time.
    assert spec["duration"] == "4m"


@every
def test_what_chaos_mesh_says_doesnt_count(cluster: Cluster, lab: LabFaults, what: Fault) -> None:
    cluster.works = False
    lab.get_ready(what)
    lab.apply(what, 0)
    with pytest.raises(LabError, match=r"after 15 s\. Chaos Mesh says: .*AllInjected=True"):
        lab.took_effect(what, 0)


@network
def test_the_probe_doesnt_speak_for_every_pod(
    cluster: Cluster, lab: LabFaults, what: Fault
) -> None:
    lab.get_ready(what)
    lab.apply(what, 0)
    # The probe is hit at once, and the last pod a little later.
    cluster.reached_at = cluster.now + 3
    lab.took_effect(what, 0)
    cluster.reached = False
    with pytest.raises(LabError, match=r"every pod, after 15 s\. .*AllInjected=False"):
        lab.took_effect(what, 0)


@every
@pytest.mark.parametrize("answer", ["", '{"items": [', "<html>"])
def test_an_answer_that_got_lost_is_asked_for_again(
    cluster: Cluster, lab: LabFaults, what: Fault, answer: str
) -> None:
    lab.get_ready(what)
    lab.apply(what, 0)
    cluster.instead = [answer]
    lab.took_effect(what, 0)
    # Nothing isn't "no fault".
    cluster.instead = [answer]
    with pytest.raises(LabError, match="an answer that can't be read"):
        lab.remove(what)
    lab.remove(what)
    cluster.instead = [answer]
    assert "ready" in lab.is_gone(what)
    cluster.instead = [answer] * 999
    with pytest.raises(LabError, match="can't be read"):
        lab.is_gone(what)


def test_a_delay_is_one_from_two_thirds_of_its_latency_on(cluster: Cluster, lab: LabFaults) -> None:
    short = fault(**DATABASE, latency="60ms", jitter="5ms", duration="3m")
    cluster.says = {"open": "20.0"}
    lab.get_ready(short)
    lab.apply(short, 0)
    cluster.says = {"open": "59.0"}
    with pytest.raises(LabError, match="takes 59"):
        lab.still_on(short)
    cluster.says = {"open": "61.0"}
    assert "61 ms" in lab.still_on(short)


@network
def test_nothing_is_broken_without_a_probe(cluster: Cluster, lab: LabFaults, what: Fault) -> None:
    with pytest.raises(LabError, match="gameday-probe"):
        lab.apply(what, 0)
    lab.get_ready(what)
    cluster.says = {"open": "none"}
    with pytest.raises(LabError, match="nothing was broken"):
        lab.apply(what, 0)
    assert not cluster.chaos
    assert lab.is_gone(what) == "nothing was broken"


@every
def test_a_target_without_pods_is_an_error(cluster: Cluster, lab: LabFaults, what: Fault) -> None:
    lab.get_ready(what)
    for name in ("api-1", "api-2", "worker-1", "worker-2"):
        del cluster.pods[name]
    with pytest.raises(LabError, match="there is no pod of"):
        lab.apply(what, 0)
    assert not cluster.chaos


@every
def test_a_pod_that_is_replaced_isnt_hit(cluster: Cluster, lab: LabFaults, what: Fault) -> None:
    lab.get_ready(what)
    lab.apply(what, 0)
    cluster.sleep(5)
    changed = "api-2" if what is CRASH else "worker-2"
    # Even one of the same name is another pod.
    cluster.start(changed, cluster.pods[changed].labels)
    if what is CRASH:
        # The next kill doesn't make up for it.
        lab.apply(what, 1)
    with pytest.raises(LabError, match=f"{changed} came or went"):
        lab.still_on(what)


@network
def test_a_silent_probe_proves_nothing(cluster: Cluster, lab: LabFaults, what: Fault) -> None:
    lab.get_ready(what)
    lab.apply(what, 0)
    cluster.probe = None
    with pytest.raises(LabError, match="gameday-probe"):
        lab.still_on(what)
    lab.remove(what)
    with pytest.raises(LabError, match="gameday-probe"):
        lab.is_gone(what)
    cluster.probe, cluster.says = {"kind": "Pod"}, {"something": "else"}
    with pytest.raises(LabError, match="the probe says nothing"):
        lab.is_gone(what)


@network
def test_a_fault_can_outlive_its_object(cluster: Cluster, lab: LabFaults, what: Fault) -> None:
    lab.get_ready(what)
    lab.apply(what, 0)
    cluster.stuck = what.type
    lab.remove(what)
    with pytest.raises(LabError, match="still"):
        lab.is_gone(what)


def test_an_open_connection_may_come_back_later(cluster: Cluster, lab: LabFaults) -> None:
    lab.get_ready(PARTITION)
    lab.apply(PARTITION, 0)
    lab.remove(PARTITION)
    cluster.says = {"open": "none", "new": "0.6"}
    assert "0.6 ms" in lab.is_gone(PARTITION)


@every
def test_without_a_controller_the_fault_stays(
    cluster: Cluster, lab: LabFaults, what: Fault
) -> None:
    lab.get_ready(what)
    lab.apply(what, 0)
    cluster.controller = False
    with pytest.raises(LabError, match="timed out"):
        lab.remove(what)
    with pytest.raises(LabError, match=f"hasn't ended gameday-{what.type}"):
        lab.is_gone(what)
    cluster.controller = True
    lab.remove(what)
    assert "ready" in lab.is_gone(what)


@every
def test_a_run_can_end_at_any_time(cluster: Cluster, lab: LabFaults, what: Fault) -> None:
    assert lab.remove(what) == "there was no fault to remove"
    assert lab.is_gone(what) == "nothing was broken"
    lab.get_ready(what)
    assert lab.is_gone(what) == "nothing was broken"
    cluster.cut_off = True
    with pytest.raises(LabError):
        lab.apply(what, 0)
    assert lab.remove(what).startswith("removed")
    assert "ready" in lab.is_gone(what)


def crash(cluster: Cluster, lab: LabFaults, *away: float) -> None:
    """Kill a container every 30 s. Each comes back after so many seconds."""
    lab.get_ready(CRASH)
    for turn, seconds in enumerate(away):
        for name in ("api-1", "api-2"):
            cluster.pods[name].away = seconds
        lab.apply(CRASH, turn)
        lab.took_effect(CRASH, turn)
        for _ in range(6):
            cluster.sleep(5)
            lab.still_on(CRASH)


def test_the_pods_take_turns(cluster: Cluster, lab: LabFaults) -> None:
    crash(cluster, lab, 1, 1, 11, 11)
    assert [len(cluster.pods[name].crashes) for name in ("api-1", "api-2")] == [2, 2]
    # Kubernetes only remembers the last crash of each. The longest was the one before.
    crash(cluster, lab, 22, 1, 1, 1)
    assert lab.seconds_until_ready() == 22


def test_a_container_that_is_still_away_counts_too(cluster: Cluster, lab: LabFaults) -> None:
    crash(cluster, lab, 1, 80)
    assert lab.seconds_until_ready() == 30
    lab.remove(CRASH)
    assert "ready" in lab.is_gone(CRASH)
    assert lab.seconds_until_ready() == 80


def test_ready_from_before_the_kill_isnt_ready_again(cluster: Cluster, lab: LabFaults) -> None:
    lab.get_ready(CRASH)
    lab.apply(CRASH, 0)
    # The new container runs, and the pod is still said to be ready since long ago.
    cluster.pods["api-1"].crashes = [(cluster.now, cluster.now - 60)]
    lab.took_effect(CRASH, 0)
    cluster.sleep(5)
    assert lab.seconds_until_ready() == 5


def test_a_dead_container_cant_be_killed(cluster: Cluster, lab: LabFaults) -> None:
    crash(cluster, lab, 80, 1)
    with pytest.raises(LabError, match="api-1 hasn't come back"):
        lab.apply(CRASH, 2)


def test_a_time_that_nobody_knows_is_no_number(cluster: Cluster, lab: LabFaults) -> None:
    with pytest.raises(LabError, match="no container was killed"):
        lab.seconds_until_ready()
    crash(cluster, lab, 80)
    del cluster.pods["api-1"]
    with pytest.raises(LabError, match="nobody knows"):
        lab.seconds_until_ready()


def test_an_outage_is_done_elsewhere(cluster: Cluster, lab: LabFaults) -> None:
    outage = fault(type="outage", of="gateway", duration="60s")
    for method in ("get_ready", "still_on", "remove", "is_gone"):
        assert getattr(lab, method)(outage) == f"{method} of outage"
    for method in ("apply", "took_effect"):
        assert getattr(lab, method)(outage, 0) == f"{method} of outage"


def test_a_container_that_never_comes_back_is_an_error(cluster: Cluster, lab: LabFaults) -> None:
    crash(cluster, lab, 500)
    lab.remove(CRASH)
    with pytest.raises(LabError, match="api-1 not ready yet, after 100 s"):
        lab.is_gone(CRASH)
