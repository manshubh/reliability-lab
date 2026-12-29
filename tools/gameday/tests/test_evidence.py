"""Every experiment leaves the same files, whole ones, and none of them names this machine."""

import errno
import gzip
import json
import platform
import re
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import pytest

from lab_gameday import evidence, sink
from lab_gameday.evidence import LabEvidence, look_for_private
from lab_gameday.seams import LabError
from lab_load import recording
from lab_load.prometheus import Prometheus

START, END = 1_800_000_000.0, 1_800_000_600.0
NODES = ["lab-control-plane", "lab-worker"]
FILES = {
    "alerts.json",
    "cluster-state.json",
    "k8s-events.json",
    "logs/api.jsonl.gz",
    "logs/orders.jsonl.gz",
    "logs/payments-sim.jsonl.gz",
    "logs/worker.jsonl.gz",
    "metrics.jsonl.gz",
}


def event(reason: str, first: str | None, last: str | None, **more: object) -> dict[str, Any]:
    about = {"kind": "Pod", "namespace": "app", "name": "api-0"}
    return {
        "involvedObject": about,
        "reason": reason,
        "type": "Normal",
        "message": f"{reason} it",
        "firstTimestamp": first,
        "lastTimestamp": last,
        **more,
    }


def thing(kind: str, name: str, spec: object, status: object, **more: object) -> dict[str, Any]:
    applied = {"kubectl.kubernetes.io/last-applied-configuration": "/home/sam/lab/api.yaml"}
    metadata = {
        "name": name,
        "namespace": "app",
        "creationTimestamp": "2027-01-15T07:00:00Z",
        "generation": 3,
        "annotations": applied,
        "managedFields": [{"manager": "sam"}],
    }
    return {"kind": kind, "metadata": metadata | more, "spec": spec, "status": status}


CONTAINER = {
    "name": "api",
    "image": "api@sha256:1",
    "env": [
        {"name": "LOG_LEVEL", "value": "info"},
        {"name": "DATABASE_URL", "valueFrom": {"secretKeyRef": {"name": "api-db", "key": "uri"}}},
    ],
}
ENDED = {"terminated": {"reason": "Error", "exitCode": 137}}
CLUSTER = [
    thing("Node", "lab-worker", {}, {"nodeInfo": {"kubeletVersion": "v1.36.4"}}),
    thing(
        "Pod",
        "api-0",
        {"nodeName": "lab-worker", "containers": [CONTAINER]},
        {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True"}],
            "containerStatuses": [
                {"name": "api", "ready": True, "restartCount": 1, "state": {}, "lastState": ENDED}
            ],
        },
    ),
    # Nobody has given it a node yet.
    thing("Pod", "api-1", {"containers": [CONTAINER]}, {"phase": "Pending"}),
    thing(
        "Deployment",
        "api",
        {"replicas": 2, "template": {"spec": {"containers": [CONTAINER]}}},
        {"readyReplicas": 1},
    ),
    thing("Cluster", "orders-db", {"instances": 2}, {"readyInstances": 2, "phase": "healthy"}),
]


class Lab:
    """Answers as the lab's API server, Loki, alert sink and Prometheus do."""

    def __init__(self) -> None:
        # Each has its time in ns, and the container that wrote it.
        self.lines: list[tuple[int, str, str]] = []
        # By the time in ns up to which Loki is asked for a minute.
        self.heard = {evidence._nanoseconds(at): list(NODES) for at in (START + 60, END)}
        self.events: list[dict[str, Any]] = []
        self.records: list[dict[str, Any]] = []
        # What is asked for, and what comes instead of the answer.
        self.trouble: dict[str, Callable[[], str]] = {}
        self.pages = 0

    def _answer(self, what: str, usual: object) -> str:
        if what in self.trouble:
            return self.trouble[what]()
        return usual if isinstance(usual, str) else json.dumps(usual)

    def kubectl(self, *arguments: str) -> str:
        assert arguments[0] == "get"
        if arguments[1] == "events":
            return self._answer("events", {"items": self.events})
        if arguments[-1] == "--output=name":
            return "".join(f"node/{node}\n" for node in NODES)
        return self._answer("cluster", {"items": CLUSTER})

    def service(self, namespace: str, name: str, path: str) -> str:
        assert (namespace, name) == ("monitoring", "loki:http-metrics")
        asked = dict(urllib.parse.parse_qsl(path.partition("?")[2]))
        if path.startswith("/loki/api/v1/query?"):
            heard = self.heard[int(asked["time"])]
            counted = [{"metric": {"k8s_node_name": node}} for node in heard]
            return json.dumps({"data": {"result": [{"metric": {}}, *counted]}})
        self.pages += 1
        container = asked["query"].split('"')[3]
        start, end = int(asked["start"]), int(asked["end"])
        found = sorted(
            line for line in self.lines if line[1] == container and start <= line[0] < end
        )
        # Not in the order of time: each pod is a stream of its own.
        streams = [
            {
                "stream": {"k8s_pod_name": pod, "k8s_container_restart_count": "1"},
                "values": [
                    [str(at), text]
                    for n, (at, _, text) in enumerate(found[: int(asked["limit"])])
                    if n % 2 == turn
                ],
            }
            for turn, pod in enumerate([f"{container}-0", f"{container}-1"])
        ]
        return self._answer(container, {"data": {"result": streams}})

    def sink(self, since: float) -> list[dict[str, Any]]:
        assert since == START
        answer: list[dict[str, Any]] = json.loads(self._answer("sink", self.records))
        return answer


class Kept(Prometheus):
    """Has one series for each of the sources, with a sample at the end."""

    def names(self, selector: str, since: float) -> list[str]:
        return ["up"]

    def at(self, query: str, time: float) -> list[dict[str, Any]]:
        assert query.endswith("[600000ms]")
        return [{"metric": {"__name__": "up", "of": query}, "values": [[time, "1"]]}]


@pytest.fixture
def lab(monkeypatch: pytest.MonkeyPatch) -> Lab:
    lab = Lab()
    monkeypatch.setattr(evidence, "kubectl", lab.kubectl)
    monkeypatch.setattr(evidence, "service", lab.service)
    monkeypatch.setattr(sink, "records", lab.sink)
    # A minute after the end. Nothing here has to wait.
    monkeypatch.setattr(time, "time", lambda: END + 60)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    return lab


def keep(folder: Path) -> str:
    kept = LabEvidence(Kept("127.0.0.1:9090"))
    kept.begin(folder)
    return kept.keep(folder, START, END)


def files(folder: Path) -> set[str]:
    return {str(file.relative_to(folder)) for file in folder.rglob("*") if file.is_file()}


def logs(folder: Path, container: str) -> list[dict[str, Any]]:
    with gzip.open(folder / "logs" / f"{container}.jsonl.gz", "rt", encoding="utf-8") as text:
        return [json.loads(line) for line in text]


def fails(message: str, error: type[Exception] = LabError) -> Callable[[], NoReturn]:
    def raises() -> NoReturn:
        raise error(message)

    return raises


def test_a_wild_experiment_and_a_quiet_one_leave_the_same_files(lab: Lab, tmp_path: Path) -> None:
    keep(tmp_path / "quiet")
    # Everything is fine, and says so: nothing rang, and no service had anything to say.
    assert json.loads((tmp_path / "quiet" / "alerts.json").read_text()) == []
    assert logs(tmp_path / "quiet", "api") == []

    lab.lines = [(int(START * 1e9) + n, "api", "it hurts") for n in range(9)]
    lab.events = [event("Killing", "2027-01-15T08:00:01Z", "2027-01-15T08:00:01Z")]
    lab.records = [{"received_at": "2027-01-15T08:01:00.250Z", "status": "firing"}]
    said = keep(tmp_path / "wild")
    assert files(tmp_path / "wild") == files(tmp_path / "quiet") == FILES
    for told in ("1 deliveries of alerts", "1 events", "9 lines of api", "0 lines of worker"):
        assert told in said


@pytest.mark.parametrize("amount", [0, 3, 4, 5, 60])
def test_no_line_is_missing_however_many_there_are(
    amount: int, lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(evidence, "PAGE", 4)
    start, end = int(START * 1e9), int(END * 1e9)
    # The first and the last moment, those around the middle, and most of them in one burst.
    middle = (start + end) // 2
    times = [middle, middle - 1, start, end - 1, *(start + n**3 for n in range(1, 60))][:amount]
    lab.lines = [(at, "orders", f"line {n}") for n, at in enumerate(sorted(times))]
    # These don't belong to it.
    lab.lines += [(at, "orders", "somebody else's") for at in (start - 1, end)]
    keep(tmp_path)
    kept = logs(tmp_path, "orders")
    assert [line["line"] for line in kept] == [f"line {n}" for n in range(amount)]
    assert {line["pod"] for line in kept} <= {"orders-0", "orders-1"}
    assert all(line["restarts"] == 1 and START <= line["at"] <= END for line in kept)


def test_more_lines_in_one_moment_than_loki_gives(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(evidence, "PAGE", 4)
    lab.lines = [(int(START * 1e9) + 7, "worker", f"line {n}") for n in range(4)]
    with pytest.raises(LabError, match=r"Missing: logs/worker.jsonl.gz \(Loki has 4 lines or more"):
        keep(tmp_path)
    assert files(tmp_path) == FILES - {"logs/worker.jsonl.gz"}
    # It gives up soon, and doesn't ask for ever.
    assert lab.pages < 100


@pytest.mark.parametrize(("minute", "at"), [("first", START + 60), ("last", END)])
def test_silence_counts_only_if_every_node_was_heard(
    minute: str, at: float, lab: Lab, tmp_path: Path
) -> None:
    lab.heard[evidence._nanoseconds(at)].remove("lab-worker")
    with pytest.raises(LabError, match=f"nothing from node/lab-worker from the {minute} minute"):
        keep(tmp_path)
    assert files(tmp_path) == {name for name in FILES if not name.startswith("logs/")}


# What was asked, and the file that is missing without its answer.
ASKED = {
    "sink": "alerts.json",
    "events": "k8s-events.json",
    "orders": "logs/orders.jsonl.gz",
}


@pytest.mark.parametrize("what", ASKED)
@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (fails("no answer within 10 s from: kubectl get"), "no answer within 10 s"),
        (lambda: '{"items": [', "(an answer that can't be read|JSONDecodeError)"),
        (lambda: '{"error": "too many outstanding requests"}', "Error"),
    ],
    ids=["no answer", "half an answer", "another answer"],
)
def test_what_can_be_kept_is_kept(
    what: str, answer: Callable[[], str], why: str, lab: Lab, tmp_path: Path
) -> None:
    lab.trouble[what] = answer
    with pytest.raises(LabError) as raised:
        keep(tmp_path)
    assert re.search(rf"Missing: {ASKED[what]} \(.*{why}", str(raised.value))
    assert files(tmp_path) == FILES - {ASKED[what]}


def test_a_full_disk_leaves_no_half_a_file(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Full(gzip.GzipFile):
        def write(self, data: Any) -> int:
            super().write(data)
            raise OSError(errno.ENOSPC, "No space left on device", str(tmp_path / "x"))

    lab.lines = [(int(START * 1e9), "api", "it hurts")]
    monkeypatch.setattr(gzip, "GzipFile", Full)
    with pytest.raises(LabError) as raised:
        keep(tmp_path)
    said = str(raised.value)
    assert "logs/api.jsonl.gz (OSError(28, 'No space left on device'))" in said
    assert "metrics.jsonl.gz (The recording can't be written" in said
    # A path says whose machine it is.
    assert str(tmp_path) not in said
    assert not {"logs/api.jsonl.gz", "metrics.jsonl.gz"} & files(tmp_path)
    assert files(tmp_path) <= FILES


def test_a_disk_that_was_full_from_the_start(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(file: Path, text: str) -> int:
        with file.open("w") as half:
            half.write(text[:9])
        raise OSError(errno.ENOSPC, "No space left on device", str(file))

    monkeypatch.setattr(Path, "write_text", full)
    with pytest.raises(LabError, match=r"cluster-state.json is missing. OSError\(28"):
        LabEvidence(Kept("127.0.0.1:9090")).begin(tmp_path)
    assert files(tmp_path) == set()


def test_the_last_readings_are_waited_for(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now, asked = [END + 1], []

    def later(seconds: float) -> None:
        now[0] += seconds

    def save(prometheus: Prometheus, file: Path, since: float, until: float) -> str:
        asked.append((since, until, now[0]))
        return "nothing"

    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(time, "sleep", later)
    monkeypatch.setattr(recording, "save", save)
    # Even if the cluster can't be looked at, which comes first.
    lab.trouble["cluster"] = fails("the API server is busy")
    with pytest.raises(LabError, match=r"Missing: cluster-state.json"):
        LabEvidence(Kept("127.0.0.1:9090")).keep(tmp_path, START, END)
    assert asked == [(START, END, END + evidence.SETTLED_SECONDS)]


@pytest.mark.parametrize(
    ("first", "last", "more", "kept"),
    [
        ("2027-01-15T08:00:00Z", "2027-01-15T08:00:00Z", {}, True),
        ("2027-01-15T08:10:00Z", "2027-01-15T08:10:00Z", {}, True),
        ("2027-01-15T07:59:59Z", "2027-01-15T07:59:59Z", {}, False),
        ("2027-01-15T08:10:01Z", "2027-01-15T08:10:01Z", {}, False),
        # Again and again: it began before, and went on.
        ("2027-01-15T05:00:00Z", "2027-01-15T08:05:00Z", {"count": 12}, True),
        ("2027-01-15T08:09:00Z", "2027-01-15T08:20:00Z", {"count": 3}, True),
        # The newer kind.
        (None, None, {"eventTime": "2027-01-15T08:00:00.500000Z"}, True),
        (
            None,
            None,
            {
                "eventTime": "2027-01-15T07:00:00.500000Z",
                "series": {"count": 4, "lastObservedTime": "2027-01-15T08:00:30.500000Z"},
            },
            True,
        ),
    ],
)
def test_the_events_of_a_stretch_of_time(
    first: str | None,
    last: str | None,
    more: dict[str, object],
    kept: bool,
    lab: Lab,
    tmp_path: Path,
) -> None:
    lab.events = [event("Killing", first, last, **more)]
    keep(tmp_path)
    found = json.loads((tmp_path / "k8s-events.json").read_text())
    assert [(one["reason"], one["name"]) for one in found] == [("Killing", "api-0")] * kept


def test_events_that_kubernetes_has_forgotten_are_missing(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: START + 3601)
    with pytest.raises(LabError, match=r"Missing: k8s-events.json \(Kubernetes forgets"):
        keep(tmp_path)
    assert files(tmp_path) == FILES - {"k8s-events.json"}


def test_what_the_cluster_looked_like(lab: Lab, tmp_path: Path) -> None:
    keep(tmp_path)
    text = (tmp_path / "cluster-state.json").read_text()
    state = json.loads(text)
    assert state["start"] == state["end"]
    running, pending = state["start"]["Pod"]
    assert running["containers"]["api"] == {
        "image": "api@sha256:1",
        "ready": True,
        "restartCount": 1,
        "state": {},
        "lastState": ENDED,
    }
    assert (running["node"], running["conditions"]) == ("lab-worker", {"Ready": "True"})
    assert (pending["node"], pending["containers"]["api"]["ready"]) == (None, None)
    (deployment,) = state["start"]["Deployment"]
    assert (deployment["wanted"], deployment["ready"], deployment["updated"]) == (2, 1, 0)
    # What comes from a Secret isn't there, not even by its name.
    assert deployment["containers"]["api"]["env"] == {"LOG_LEVEL": "info"}
    assert "api-db" not in text


def test_an_end_without_a_start_says_so(lab: Lab, tmp_path: Path) -> None:
    with pytest.raises(LabError, match=r"Missing: cluster-state.json \(it has the end only"):
        LabEvidence(Kept("127.0.0.1:9090")).keep(tmp_path, START, END)
    state = json.loads((tmp_path / "cluster-state.json").read_text())
    assert state["start"] is None
    assert state["end"]["Pod"]


@pytest.fixture
def machine(monkeypatch: pytest.MonkeyPatch) -> None:
    """A machine of our own, wherever this runs."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("LOGNAME", "sam")
    monkeypatch.setenv("HOME", "/home/lab7")
    monkeypatch.setattr(platform, "node", lambda: "Sams-Laptop.local")


@pytest.mark.usefixtures("machine")
def test_what_is_kept_does_not_name_the_machine(lab: Lab, tmp_path: Path) -> None:
    # The cluster's own objects do, in what kubectl notes down in them.
    assert "/home/sam/lab" in json.dumps(CLUSTER)
    keep(tmp_path)
    look_for_private(tmp_path)


@pytest.mark.usefixtures("machine")
@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("applied by Sam", True),
        ("sam@example.org", True),
        ("on sams-laptop", True),
        ("open /home/lab7/lab/baseline.js", True),
        ("the same sample, from sam_1", False),
    ],
)
@pytest.mark.parametrize("name", ["run.json", "e01-crash/logs/api.jsonl.gz"])
def test_a_file_that_names_the_machine_is_found(
    name: str, text: str, found: bool, tmp_path: Path
) -> None:
    file = tmp_path / name
    file.parent.mkdir(parents=True, exist_ok=True)
    content = f"a line\n{text}\n".encode()
    file.write_bytes(gzip.compress(content) if name.endswith(".gz") else content)
    if not found:
        look_for_private(tmp_path)
        return
    with pytest.raises(LabError) as raised:
        look_for_private(tmp_path)
    # It says where, and doesn't say it again.
    assert str(raised.value).endswith(f"whose machine it was: {name}")
    # The evidence is still there. Whoever publishes it has to take the name out.
    assert file.is_file()


@pytest.mark.usefixtures("machine")
def test_a_file_that_cannot_be_looked_into_is_not_taken_for_clean(tmp_path: Path) -> None:
    (tmp_path / "metrics.jsonl.gz").write_bytes(gzip.compress(b"a line\n" * 99)[:-9])
    with pytest.raises(LabError, match="nobody knows if it can be published: EOFError"):
        look_for_private(tmp_path)
