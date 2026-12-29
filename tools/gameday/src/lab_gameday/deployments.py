"""Change a Deployment, and put it back.

Two changes are the runner's own, without Chaos Mesh: the gateway to 0 replicas,
and a variant's variables. The way back is written onto the Deployment itself, in
the same request as the change, so there is never one without the other. The
annotation `gameday/undo` holds a patch that restores what was there and removes
the annotation. Whoever finds one applies it, and needs to know nothing else:
that is the runner, or `make sweep` (platform/chaos/sweep.sh) if it was killed.
"""

import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from lab_gameday.kubectl import as_json, kubectl
from lab_gameday.model import Fault
from lab_gameday.seams import Clock, LabError, Variables

type _Json = dict[str, Any]

_UNDO = "gameday/undo"
_LOOK_EVERY = 0.5
# How long pods may take, in seconds: to go, and to be replaced. Less than their
# steps get, so that the message is ours, which says what was missing.
_GO_WITHIN, _WHOLE_WITHIN = 45, 150


@dataclass(frozen=True)
class _Deployment:
    namespace: str
    name: str

    def __str__(self) -> str:
        return f"{self.namespace}/{self.name}"

    def read(self) -> _Json:
        """What it is now. One that wants no pods is an error: nobody could say how many it had."""
        now: _Json = self._get(f"deployment/{self.name}")
        if not now["spec"]["replicas"] and not _note(now):
            raise LabError(f"{self} is set to 0 replicas, and no game day did that")
        return now

    def change(self, now: _Json, spec: _Json, undo: _Json) -> None:
        """Change parts of the spec that `now` has. `undo` is the same parts as they are in it."""
        if _note(now):
            raise LabError(f"{self} was changed before and never put back. Run 'make sweep'")
        note = json.dumps({"metadata": {"annotations": {_UNDO: None}}, "spec": undo})
        # With the version, it is refused if anybody has changed it since, such as another run.
        version = now["metadata"]["resourceVersion"]
        metadata = {"annotations": {_UNDO: note}, "resourceVersion": version}
        self._patch(json.dumps({"metadata": metadata, "spec": spec}))

    def put_back(self) -> bool:
        """Apply the patch that is noted on it. False: there is none."""
        if note := _note(self.read()):
            self._patch(note)
        return bool(note)

    def ready(self, now: _Json) -> list[bool]:
        """Whether it is ready, for every pod that is there, those that are ending included."""
        labels = now["spec"]["selector"]["matchLabels"].items()
        # What a restart of a node leaves behind, for example, has no containers any more.
        there = ("--field-selector", "status.phase!=Failed,status.phase!=Succeeded")
        pods = self._get("pods", "-l", ",".join(f"{key}={value}" for key, value in labels), *there)
        ready = ("Ready", "True")
        conditions = [pod["status"].get("conditions", []) for pod in pods["items"]]
        return [ready in [(c["type"], c["status"]) for c in of] for of in conditions]

    def missing(self, changed: bool) -> str:
        """What there is still to wait for, until its pods are all ready and as it says.

        Nothing: "". A rollout counts as complete while the old pods are still
        ending, and still at work. So they are counted here.
        """
        now = self.read()
        if changed != bool(_note(now)):
            raise LabError(f"{self} {'was put back meanwhile' if changed else 'is still changed'}")
        wanted, status, ready = now["spec"]["replicas"], now["status"], self.ready(now)
        seen = status.get("observedGeneration") == now["metadata"]["generation"]
        new = status.get("updatedReplicas", 0) if seen else 0
        if new == wanted == len(ready) == sum(ready):
            return ""
        return f"{self} wants {wanted} pods: {len(ready)} are there, {sum(ready)} ready, {new} new"

    def _get(self, *what: str) -> Any:
        question = ("-n", self.namespace, "get", *what, "-o", "json")
        try:
            return as_json(kubectl(*question))
        except LabError:
            # Once more: one answer that got lost isn't a Deployment that is still broken.
            return as_json(kubectl(*question))

    def _patch(self, patch: str) -> None:
        name, manager = f"deployment/{self.name}", "--field-manager=gameday"
        kubectl("-n", self.namespace, "patch", name, manager, "--patch", patch)


def _note(now: _Json) -> str | None:
    note: str | None = now["metadata"].get("annotations", {}).get(_UNDO)
    return note


def _wait(clock: Clock, within: float, missing: Callable[[], str]) -> None:
    give_up = clock.time() + within
    while said := missing():
        if clock.time() >= give_up:
            raise LabError(f"not after {within:g} s: {said}")
        clock.sleep(_LOOK_EVERY)


class GatewayOutage:
    """`Faults`, for an outage: no gateway pod is there. Its Deployment is scaled to 0."""

    def __init__(self, clock: Clock = time) -> None:
        self._clock = clock
        self._gateway = _Deployment("gateway", "traefik")

    def get_ready(self, fault: Fault) -> str:
        return self.is_gone(fault)

    def apply(self, fault: Fault, turn: int) -> str:
        now = self._gateway.read()
        replicas = now["spec"]["replicas"]
        self._gateway.change(now, {"replicas": 0}, {"replicas": replicas})
        return f"scaled {self._gateway} from {replicas} replicas to 0"

    def took_effect(self, fault: Fault, turn: int) -> str:
        _wait(self._clock, _GO_WITHIN, self._serving)
        return f"no pod of {self._gateway} is ready"

    def still_on(self, fault: Fault) -> str:
        if serving := self._serving():
            raise LabError(f"the outage ended too soon: {serving}")
        return f"no pod of {self._gateway} is ready"

    def remove(self, fault: Fault) -> str:
        if self._gateway.put_back():
            return f"{self._gateway} has its replicas back"
        return f"nothing to put back on {self._gateway}"

    def is_gone(self, fault: Fault) -> str:
        _wait(self._clock, _WHOLE_WITHIN, lambda: self._gateway.missing(changed=False))
        return f"every pod of {self._gateway} is ready"

    def _serving(self) -> str:
        # One that is ending is ready for as long as it answers.
        ready = sum(self._gateway.ready(self._gateway.read()))
        return f"{ready} of the pods of {self._gateway} are ready" if ready else ""


class DeploymentToggles:
    """`Toggles`, by the variables of the services' Deployments."""

    def __init__(self, clock: Clock = time) -> None:
        self._clock = clock

    def set(self, variables: Variables) -> str:
        for service, wanted in variables.items():
            deployment = _Deployment("app", service)
            now = deployment.read()
            [container] = now["spec"]["template"]["spec"]["containers"]
            before = {variable["name"]: variable for variable in container.get("env", [])}
            if unknown := wanted.keys() - before.keys():
                named = ", ".join(sorted(unknown))
                raise LabError(f"{deployment} has no variable {named}. Does 'make up' add it?")
            # A variable has a value or a source, never both. null takes the other one away.
            old = [{"value": None, "valueFrom": None} | before[name] for name in wanted]
            new = [{"name": n, "value": value, "valueFrom": None} for n, value in wanted.items()]
            deployment.change(now, _env(container, new), _env(container, old))
        self._wait_for(variables, changed=True)
        return f"every pod of {', '.join(variables)} runs with the variant's variables"

    def put_back(self, variables: Variables) -> str:
        found = [service for service in variables if _Deployment("app", service).put_back()]
        self._wait_for(variables, changed=False)
        if not found:
            return f"nothing to put back on {', '.join(variables)}"
        return f"every pod of {', '.join(found)} runs as before"

    def _wait_for(self, services: Iterable[str], changed: bool) -> None:
        def missing() -> str:
            said = (_Deployment("app", service).missing(changed) for service in services)
            return next(filter(None, said), "")

        _wait(self._clock, _WHOLE_WITHIN, missing)


def _env(container: _Json, variables: list[_Json]) -> _Json:
    """The part of a Deployment's spec that sets these variables, and leaves the others alone.

    In such a patch, the entries of both lists are found by their names.
    """
    change = {"name": container["name"], "env": variables}
    return {"template": {"spec": {"containers": [change]}}}
