"""Break the running app through Chaos Mesh, and see with our own eyes that it is broken.

Chaos Mesh is only believed when it says no: that a fault "is injected" says that
its rules are set, not that anyone noticed. Whether a container died is seen in what
Kubernetes says about it, and for the network we ask with a probe, a pod of our own
that the fault hits like the app's (platform/chaos/gameday-probes.yaml).
"""

import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from statistics import median
from typing import Any

import yaml

from lab_gameday.kubectl import as_json, kubectl
from lab_gameday.model import Crash, Delay, Fault, Outage, Partition, spelled
from lab_gameday.seams import Clock, Faults, LabError

type _Json = dict[str, Any]

# On everything that is made here, and on nothing else.
_OURS = "app.kubernetes.io/part-of=gameday"
_KINDS = "podchaos,networkchaos"
_PROBE = "gameday-probe"
_PROBES = Path(__file__).parents[4] / "platform/chaos/gameday-probes.yaml"
# A fault ends by itself this many seconds after its repair was due: then nobody lives to do it.
_LEFT_BEHIND = 60


@dataclass
class _Kill:
    """One killed container, and what Kubernetes noted about it, by the clock of its node."""

    service: str
    pod: str
    # The container's ID. The one that is started in its place has another.
    container: str
    # By our clock.
    at: float
    died: datetime | None = None
    ready: datetime | None = None


class LabFaults:
    """Crashes, delays and partitions. An outage isn't Chaos Mesh's: `outage` does those."""

    def __init__(self, outage: Faults, clock: Clock = time) -> None:
        self._outage, self._clock = outage, clock
        # The pods that the fault hits, by their UIDs. Empty: nothing has been broken yet.
        self._hit: dict[str, str] = {}
        self._kills: list[_Kill] = []
        # How long the probe's question took just before the fault, in milliseconds.
        self._normal = 0.0

    def get_ready(self, fault: Fault) -> str:
        if isinstance(fault, Outage):
            return self._outage.get_ready(fault)
        self._hit, self._kills = {}, []
        if isinstance(fault, Crash):
            return "a crash needs no probe"
        # One that a killed run left behind may hold a connection that is dead by now.
        _app("delete", "pod", "--selector", _OURS, "--ignore-not-found", time_limit=30)
        _app("create", "--filename", "-", stdin=json.dumps(_probe(fault)))
        took = self._wait(60, lambda: self._asked("open"))
        return f"a probe is there, and gets an answer in {took:.1f} ms"

    def apply(self, fault: Fault, turn: int) -> str:
        if isinstance(fault, Outage):
            return self._outage.apply(fault, turn)
        pods = self._pods(fault)
        if isinstance(fault, Crash):
            # In the order of their names, so that each has its turn.
            pod = sorted(pods, key=_name)[turn % len(pods)]
            self._kills.append(self._kill(fault.service, pod))
            chaos, said = _crash(fault.service, _name(pod), turn), f"killed {_name(pod)}"
        else:
            self._normal = self._asked("open")
            if self._normal == math.inf:
                raise LabError("nothing was broken: the probe gets no answer as it is")
            chaos, said = _network(fault), f"applied the {fault.type}"
        if turn == 0:
            self._hit = {pod["metadata"]["uid"]: _name(pod) for pod in pods}
        _app("create", "--filename", "-", stdin=json.dumps(chaos))
        return said

    def took_effect(self, fault: Fault, turn: int) -> str:
        if isinstance(fault, Outage):
            return self._outage.took_effect(fault, turn)
        try:
            return self._wait(
                15, self._died if isinstance(fault, Crash) else lambda: self._came(fault)
            )
        except LabError as error:
            words = '{.type}={.status} {.message}{"\\n"}'
            path = f"{{range .items[*].status.conditions[*]}}{words}{{end}}"
            says = _app("get", _KINDS, "--selector", _OURS, "--output", f"jsonpath={path}")
            raise LabError(f"{error}. Chaos Mesh says: {' '.join(says.split())}") from None

    def still_on(self, fault: Fault) -> str:
        if isinstance(fault, Outage):
            return self._outage.still_on(fault)
        self._same(self._pods(fault))
        return "the pods are the same" if isinstance(fault, Crash) else self._on(fault)

    def remove(self, fault: Fault) -> str:
        if isinstance(fault, Outage):
            return self._outage.remove(fault)
        if not (there := _faults()):
            return "there was no fault to remove"
        # Chaos Mesh cleans up in the pods first, so this ends once the fault has. Without
        # its controller, that is never.
        _app("delete", _KINDS, "--selector", _OURS, "--timeout=20s", time_limit=25)
        return f"removed {there}"

    def is_gone(self, fault: Fault) -> str:
        if isinstance(fault, Outage):
            return self._outage.is_gone(fault)
        self._wait(30, _no_faults)
        if not self._hit:
            return "nothing was broken"
        # Its object can be gone and the fault still there, if Chaos Mesh's controller
        # restarted in between. So the probe has to say it, too.
        said = "" if isinstance(fault, Crash) else self._wait(30, lambda: self._off(fault))
        return said + self._wait(100, lambda: self._ready(fault))

    def seconds_until_ready(self) -> float:
        """The longest time from a kill to that container being ready again, of the last crash.

        One that isn't ready yet counts with its time so far. Kubernetes notes both moments
        in whole seconds, so it can be off by one. Raise LabError if any isn't known.
        """
        there = {pod["metadata"]["uid"] for pod in self._look()}
        if not self._kills:
            raise LabError("no container was killed")
        longest = 0.0
        for kill in self._kills:
            if not kill.died or not (kill.ready or kill.pod in there):
                raise LabError(f"nobody knows when the {kill.service} container was ready again")
            so_far = self._clock.time() - kill.at
            took = (kill.ready - kill.died).total_seconds() if kill.ready else so_far
            longest = max(longest, took)
        return longest

    def _wait[T](self, seconds: float, look: Callable[[], T]) -> T:
        """Look until `look` has an answer. After so many seconds, raise what it said last."""
        give_up = self._clock.time() + seconds
        while True:
            try:
                return look()
            except LabError as error:
                if self._clock.time() >= give_up:
                    raise LabError(f"{error}, after {seconds:g} s") from None
            self._clock.sleep(0.5)

    # The pods

    def _look(self) -> list[_Json]:
        """Every pod in the app. Notes what became of the killed containers.

        At every look: Kubernetes only remembers a container's last crash.
        """
        pods: list[_Json] = as_json(_app("get", "pods", "--output", "json"))["items"]
        by_uid = {pod["metadata"]["uid"]: pod for pod in pods}
        for kill in self._kills:
            if kill.ready or kill.pod not in by_uid:
                continue
            pod = by_uid[kill.pod]
            now = _container(pod, kill.service)
            for state in (now["state"], now["lastState"]):
                ended = state.get("terminated", {})
                if ended.get("containerID") == kill.container:
                    kill.died = datetime.fromisoformat(ended["finishedAt"])
            since = _ready_since(pod)
            if kill.died and since and since >= kill.died and now["containerID"] != kill.container:
                kill.ready = since
        return pods

    def _pods(self, fault: Crash | Delay | Partition) -> list[_Json]:
        """Every pod that the fault is about."""
        pods, about = self._look(), []
        for service in _services(fault):
            labels = _labels(service).items()
            its = [pod for pod in pods if labels <= pod["metadata"]["labels"].items()]
            if not its:
                raise LabError(f"there is no pod of {service}")
            about += its
        return about

    def _same(self, pods: list[_Json]) -> None:
        now = {pod["metadata"]["uid"]: _name(pod) for pod in pods}
        if changed := {name for _, name in now.items() ^ self._hit.items()}:
            raise LabError(
                f"{' and '.join(sorted(changed))} came or went during the fault, "
                "which only hits the pods that were there when it began"
            )

    def _ready(self, fault: Crash | Delay | Partition) -> str:
        if waiting := [_name(pod) for pod in self._pods(fault) if not _ready_since(pod)]:
            raise LabError(f"{' and '.join(waiting)} not ready yet")
        return f"every pod of {' and '.join(_services(fault))} is ready"

    def _kill(self, service: str, pod: _Json) -> _Kill:
        now = _container(pod, service)
        if "running" not in now["state"]:
            raise LabError(f"{_name(pod)} hasn't come back from its last crash yet")
        return _Kill(service, pod["metadata"]["uid"], now["containerID"], self._clock.time())

    def _died(self) -> str:
        self._look()
        if not (died := self._kills[-1].died):
            raise LabError("the container is still running")
        return f"Kubernetes noted the container's end at {died:%H:%M:%S} UTC"

    # The probe

    def _asked(self, kind: str) -> float:
        """How long the probe's last questions took, in milliseconds. inf: there was no answer.

        `kind` is "open", on a connection from before the fault, or "new". The middle one of
        three, as one can be late for any reason.
        """
        said = _app("logs", _PROBE, "--since=5s")
        last = re.findall(rf"^{kind} (\S+)$", said, re.MULTILINE)[-3:]
        if len(last) < 3:
            raise LabError("the probe says nothing")
        return median(math.inf if took == "none" else float(took) for took in last)

    def _came(self, fault: Delay | Partition) -> str:
        """Whether it is on for the probe, and Chaos Mesh has reached all the other pods, too."""
        said = self._on(fault)
        chaos = as_json(_app("get", "networkchaos", f"gameday-{fault.type}", "--output", "json"))
        conditions = chaos.get("status", {}).get("conditions", [])
        if ("AllInjected", "True") not in [(c["type"], c["status"]) for c in conditions]:
            raise LabError(f"{said}, but Chaos Mesh hasn't reached every pod")
        return said

    def _on(self, fault: Delay | Partition) -> str:
        took = self._asked("open")
        if isinstance(fault, Partition):
            if took < math.inf:
                raise LabError("an open connection still gets answers")
            return "a connection that was open before gets no answer"
        # Jitter and all, the middle one is never this far off.
        if took - self._normal < 1000 * fault.latency * 2 / 3:
            raise LabError(
                f"a query takes {took:.1f} ms, and {self._normal:.1f} ms without a delay"
            )
        return f"a query takes {took:.0f} ms, and took {self._normal:.1f} ms before"

    def _off(self, fault: Delay | Partition) -> str:
        """Whether the network is as before.

        After a partition, by a new connection. An open one only tries again after a while, up
        to as long as the partition was: that is the way back of who uses it, not the fault.
        """
        took = self._asked("new" if isinstance(fault, Partition) else "open")
        if isinstance(fault, Partition) and took == math.inf:
            raise LabError("a new connection still gets no answer")
        if isinstance(fault, Delay) and took - self._normal > 1000 * fault.latency / 3:
            raise LabError(f"a query still takes {took:.0f} ms")
        return f"the probe gets an answer in {took:.1f} ms, and "


def _app(*arguments: str, stdin: str = "", time_limit: float = 10) -> str:
    return kubectl("-n", "app", *arguments, stdin=stdin, time_limit=time_limit)


def _faults() -> str:
    """The names of our faults that are there, whatever state they are in."""
    found = as_json(_app("get", _KINDS, "--selector", _OURS, "--output", "json"))["items"]
    return ", ".join(map(_name, found))


def _no_faults() -> None:
    if there := _faults():
        raise LabError(f"Chaos Mesh hasn't ended {there}")


def _services(fault: Crash | Delay | Partition) -> list[str]:
    match fault:
        case Crash():
            return [fault.service]
        case Delay():
            return [fault.source, *fault.to]
        case Partition():
            return fault.between


def _labels(service: str) -> dict[str, str]:
    if service == "orders-db":
        # The replica serves nobody.
        return {"cnpg.io/cluster": service, "cnpg.io/instanceRole": "primary"}
    return {"app.kubernetes.io/name": service}


def _name(one: _Json) -> str:
    return str(one["metadata"]["name"])


def _container(pod: _Json, name: str) -> _Json:
    return next(it for it in pod["status"]["containerStatuses"] if it["name"] == name)


def _ready_since(pod: _Json) -> datetime | None:
    for condition in pod["status"].get("conditions", []):
        if condition["type"] == "Ready" and condition["status"] == "True":
            return datetime.fromisoformat(condition["lastTransitionTime"])
    return None


def _probe(fault: Delay | Partition) -> _Json:
    """The probe's manifest, with the image that the lab runs, and whom to ask."""
    for_delay, for_partition = yaml.safe_load_all(_PROBES.read_text())
    image = "jsonpath={..containers[0].image}"
    if isinstance(fault, Delay):
        pod = for_delay
        whose = [f"{key}={value}" for key, value in _labels(fault.source).items()]
        found = _app("get", "pods", "--selector", ",".join(whose), "--output", image)
    else:
        pod = for_partition
        pod["spec"]["containers"][0]["args"] = [fault.between[1]]
        found = kubectl("-n", "monitoring", "get", "deployment", "alert-sink", "--output", image)
    pod["spec"]["containers"][0]["image"] = found
    return dict(pod)


# What Chaos Mesh is asked for. Every fault names its pods by their labels, so that this file
# and Chaos Mesh mean the same ones.


def _crash(service: str, pod: str, turn: int) -> _Json:
    """SIGKILL: no warning, and no time to end well. Deleting a pod would give it both.

    This one is over once it is done, so it needs no end.
    """
    pods = {"namespaces": ["app"], "pods": {"app": [pod]}}
    spec = {"action": "container-kill", "mode": "one", "containerNames": [service]}
    return _chaos("PodChaos", f"gameday-crash-{turn}", spec | {"selector": pods})


def _network(fault: Delay | Partition) -> _Json:
    if isinstance(fault, Delay):
        by = {"latency": spelled(fault.latency), "jitter": spelled(fault.jitter)}
        # Only what the database sends to these. To its replica, its operator and the
        # kubelet it answers as always.
        spec = {"direction": "to", "delay": by}
        one, other = {"labelSelectors": _labels(fault.source)}, _named(*fault.to, _PROBE)
    else:
        spec = {"direction": "both"}
        one, other = _named(fault.between[0], _PROBE), _named(fault.between[1])
    spec |= {
        "action": fault.type,
        "mode": "all",
        "selector": {"namespaces": ["app"]} | one,
        "target": {"mode": "all", "selector": {"namespaces": ["app"]} | other},
        "duration": spelled(fault.duration + _LEFT_BEHIND),
    }
    return _chaos("NetworkChaos", f"gameday-{fault.type}", spec)


def _named(*names: str) -> _Json:
    key = "app.kubernetes.io/name"
    return {"expressionSelectors": [{"key": key, "operator": "In", "values": list(names)}]}


def _chaos(kind: str, name: str, spec: _Json) -> _Json:
    key, value = _OURS.split("=")
    about = {"name": name, "labels": {key: value}}
    return {"apiVersion": "chaos-mesh.org/v1alpha1", "kind": kind, "metadata": about, "spec": spec}
