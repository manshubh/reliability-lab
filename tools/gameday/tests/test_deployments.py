"""Deployments that are changed and put back, in a cluster that isn't there."""

import copy
import json
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from lab_gameday import deployments
from lab_gameday.deployments import DeploymentToggles, GatewayOutage
from lab_gameday.model import Outage
from lab_gameday.seams import LabError

type Json = dict[str, Any]

OUTAGE = Outage.model_validate({"type": "outage", "of": "gateway", "duration": "60s"})
SECRET = {"secretKeyRef": {"name": "orders-db-app", "key": "uri"}}
VARIABLES = {"worker": {"LOG_LEVEL": "debug", "DATABASE_URL": "nowhere"}}


def patched(old: Any, patch: Any) -> Any:
    """What the API server makes of a strategic merge patch: list entries meet by name."""
    if isinstance(patch, list):
        entries = {entry["name"]: entry for entry in old or []}
        for entry in patch:
            entries[entry["name"]] = patched(entries.get(entry["name"]), entry)
        return list(entries.values())
    if not isinstance(patch, dict):
        return patch
    new = dict(old or {})
    for key, value in patch.items():
        if value is None:
            new.pop(key, None)
        else:
            new[key] = patched(new.get(key), value)
    return new


class Cluster:
    """Takes kubectl's place, and the clock's. Each sleep brings a change one step further."""

    def __init__(self) -> None:
        self.now = 0.0
        self.deployments = {
            "gateway/traefik": self._deployment("traefik", []),
            "app/worker": self._deployment(
                "worker",
                [
                    {"name": "LOG_LEVEL", "value": "info"},
                    {"name": "DATABASE_URL", "valueFrom": SECRET},
                    # The API server drops an empty value.
                    {"name": "EMPTY"},
                ],
            ),
            "app/api": self._deployment("api", [{"name": "LOG_LEVEL", "value": "info"}]),
        }
        # The pods that are there: the generation each was made for, and whether it is ready.
        self.pods = {place: [(1, True), (1, True)] for place in self.deployments}
        self.soon: dict[str, Iterator[None]] = {}
        self.patches = 0
        # What comes instead of the next answers.
        self.instead: list[str] = []
        # Called with a patch's number, before and after it is done.
        self.before: Callable[[int], object] = lambda _: None
        self.after: Callable[[int], object] = lambda _: None

    @staticmethod
    def _deployment(name: str, env: list[Json]) -> Json:
        template = {"spec": {"containers": [{"name": name, "env": env}]}}
        selector = {"matchLabels": {"app": name}}
        return {
            "metadata": {"generation": 1, "resourceVersion": "1", "annotations": {"other": "x"}},
            "spec": {"replicas": 2, "selector": selector, "template": template},
            "status": {"observedGeneration": 1, "updatedReplicas": 2},
        }

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float, /) -> None:
        self.now += seconds
        for steps in self.soon.values():
            next(steps, None)

    def kubectl(self, *arguments: str, stdin: str = "", time_limit: float = 10) -> str:
        _, namespace, verb, what, *rest = arguments
        if self.instead:
            return self.instead.pop()
        if what == "pods":
            pods = self.pods[f"{namespace}/{rest[1].removeprefix('app=')}"]
            conditions = [[{"type": "Ready", "status": str(ready)}] for _, ready in pods]
            # One that has only just been made has no conditions yet.
            return json.dumps({"items": [{"status": {"conditions": of}} for of in conditions]})
        place = f"{namespace}/{what.removeprefix('deployment/')}"
        if verb == "patch":
            self.patches += 1
            number = self.patches
            self.before(number)
            self.patch(place, json.loads(rest[-1]))
            self.after(number)
        return json.dumps(self.deployments[place])

    def patch(self, place: str, patch: Json) -> None:
        old = self.deployments[place]
        version = old["metadata"]["resourceVersion"]
        if patch["metadata"].get("resourceVersion", version) != version:
            raise LabError("Conflict: the object has been modified")
        new = self.deployments[place] = patched(copy.deepcopy(old), patch)
        new["metadata"]["resourceVersion"] = str(int(version) + 1)
        if new["spec"] != old["spec"]:
            new["metadata"]["generation"] += 1
            self.soon[place] = self._roll_out(place, new["spec"]["replicas"])

    def _roll_out(self, place: str, replicas: int) -> Iterator[None]:
        # Nobody has seen the change yet, and everything looks complete.
        yield
        deployment = self.deployments[place]
        generation = deployment["metadata"]["generation"]
        old, new = self.pods[place], [(generation, True)] * replicas
        self.pods[place] = [*new, *old]
        deployment["status"] = {"observedGeneration": generation, "updatedReplicas": replicas}
        # Complete, but the old pods are still at work.
        yield
        self.pods[place] = [*new, *((made, False) for made, _ in old)]
        yield
        self.pods[place] = new
        yield

    def state(self) -> Json:
        """What a person would compare with the repository."""
        return {
            place: (deployment["spec"], deployment["metadata"]["annotations"])
            for place, deployment in copy.deepcopy(self.deployments).items()
        }


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> Cluster:
    cluster = Cluster()
    monkeypatch.setattr(deployments, "kubectl", cluster.kubectl)
    return cluster


def refuse(numbers: tuple[int, ...]) -> Callable[[int], None]:
    def check(number: int) -> None:
        if number in numbers:
            raise LabError("no answer within 10 s")

    return check


def test_the_gateway_goes_and_comes_back(cluster: Cluster) -> None:
    before, outage = cluster.state(), GatewayOutage(cluster)
    outage.get_ready(OUTAGE)
    assert "from 2 replicas to 0" in outage.apply(OUTAGE, 0)
    assert "no pod" in outage.took_effect(OUTAGE, 0)
    # One that is ending doesn't have to be gone, but it must not answer.
    assert cluster.pods["gateway/traefik"] == [(1, False), (1, False)]
    assert "no pod" in outage.still_on(OUTAGE)
    assert "has its replicas back" in outage.remove(OUTAGE)
    outage.is_gone(OUTAGE)
    assert cluster.pods["gateway/traefik"] == [(3, True), (3, True)]
    assert cluster.state() == before


def test_repairing_what_is_whole_says_so_and_does_nothing(cluster: Cluster) -> None:
    outage, toggles = GatewayOutage(cluster), DeploymentToggles(cluster)
    for _ in range(2):
        assert "nothing to put back" in outage.remove(OUTAGE)
        outage.is_gone(OUTAGE)
        assert "nothing to put back" in toggles.put_back(VARIABLES)
    assert not cluster.patches


def test_an_apply_that_was_cut_off_is_put_back(cluster: Cluster) -> None:
    """Whoever was cut off never learned that the change had been made."""
    before, outage = cluster.state(), GatewayOutage(cluster)
    cluster.after = refuse((1,))
    with pytest.raises(LabError, match="no answer"):
        outage.apply(OUTAGE, 0)
    # It may even be made only after the repair has looked.
    with pytest.raises(LabError, match="still changed"):
        outage.is_gone(OUTAGE)
    outage.remove(OUTAGE)
    outage.is_gone(OUTAGE)
    assert cluster.state() == before


def test_a_change_that_was_never_put_back_is_not_overwritten(cluster: Cluster) -> None:
    before = cluster.state()
    GatewayOutage(cluster).apply(OUTAGE, 0)
    with pytest.raises(LabError, match="make sweep"):
        GatewayOutage(cluster).apply(OUTAGE, 0)
    GatewayOutage(cluster).remove(OUTAGE)
    assert cluster.state() == before


def test_two_runs_at_once_dont_both_change_it(cluster: Cluster) -> None:
    """The second one looked before the first had made its change."""
    before = cluster.state()
    other = {"metadata": {"annotations": {"gameday/undo": "the other's"}}}
    cluster.before = lambda number: cluster.patch("gateway/traefik", other)
    with pytest.raises(LabError, match="Conflict"):
        GatewayOutage(cluster).apply(OUTAGE, 0)
    assert cluster.state()["gateway/traefik"][0] == before["gateway/traefik"][0]


def test_a_gateway_without_pods_cant_be_taken_away(cluster: Cluster) -> None:
    cluster.deployments["gateway/traefik"]["spec"]["replicas"] = 0
    with pytest.raises(LabError, match="0 replicas"):
        GatewayOutage(cluster).apply(OUTAGE, 0)
    assert not cluster.patches


def test_an_outage_must_begin_and_last(cluster: Cluster) -> None:
    outage = GatewayOutage(cluster)
    outage.apply(OUTAGE, 0)
    cluster.soon.clear()
    with pytest.raises(LabError, match="not after 45 s: 2 of the pods"):
        outage.took_effect(OUTAGE, 0)
    with pytest.raises(LabError, match="ended too soon"):
        outage.still_on(OUTAGE)


def test_pods_that_dont_come_back_are_an_error(cluster: Cluster) -> None:
    outage = GatewayOutage(cluster)
    cluster.pods["gateway/traefik"] = [(1, True), (1, False)]
    with pytest.raises(LabError, match=r"not after 150 s: .* 2 are there, 1 ready"):
        outage.is_gone(OUTAGE)


@pytest.mark.parametrize("answer", ["", '{"items": [', "<html>"])
def test_one_lost_answer_is_no_broken_gateway(cluster: Cluster, answer: str) -> None:
    outage = GatewayOutage(cluster)
    cluster.instead = [answer]
    assert "every pod" in outage.is_gone(OUTAGE)
    cluster.instead = [answer] * 2
    with pytest.raises(LabError, match="an answer that can't be read"):
        outage.is_gone(OUTAGE)


def test_variables_are_switched_and_put_back(cluster: Cluster) -> None:
    before, toggles = cluster.state(), DeploymentToggles(cluster)
    variables = {"worker": {**VARIABLES["worker"], "EMPTY": "full"}, "api": {"LOG_LEVEL": "warn"}}
    toggles.set(variables)
    [container] = cluster.deployments["app/worker"]["spec"]["template"]["spec"]["containers"]
    assert container["env"] == [
        {"name": "LOG_LEVEL", "value": "debug"},
        # Its value came from a Secret, and must not have both.
        {"name": "DATABASE_URL", "value": "nowhere"},
        {"name": "EMPTY", "value": "full"},
    ]
    # The old pods are gone, not only replaced.
    assert cluster.pods["app/worker"] == cluster.pods["app/api"] == [(2, True), (2, True)]
    toggles.put_back(variables)
    assert cluster.pods["app/worker"] == cluster.pods["app/api"] == [(3, True), (3, True)]
    assert cluster.state() == before


def test_a_variable_that_the_deployment_doesnt_have_is_an_error(cluster: Cluster) -> None:
    with pytest.raises(LabError, match="app/worker has no variable BREAKER"):
        DeploymentToggles(cluster).set({"worker": {"BREAKER": "off"}})
    assert not cluster.patches


def test_variables_that_were_only_half_set_are_put_back(cluster: Cluster) -> None:
    before, toggles = cluster.state(), DeploymentToggles(cluster)
    variables = {**VARIABLES, "api": {"LOG_LEVEL": "warn"}}
    cluster.before = refuse((2,))
    with pytest.raises(LabError, match="no answer"):
        toggles.set(variables)
    assert "of worker runs as before" in toggles.put_back(variables)
    assert cluster.state() == before


def test_a_sweep_in_the_middle_ends_the_variant(cluster: Cluster) -> None:
    """Its pods are all ready then, but run with the old variables."""
    toggles = DeploymentToggles(cluster)
    cluster.after = lambda number: number == 1 and toggles.put_back(VARIABLES)
    with pytest.raises(LabError, match="put back meanwhile"):
        toggles.set(VARIABLES)
