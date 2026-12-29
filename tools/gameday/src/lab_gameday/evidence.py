"""Keep what the lab knows about an experiment.

Next month, somebody will have a question that nobody has today. So every
experiment leaves the same files, whatever its own file says, and one that
can't be written whole isn't there at all.
"""

import getpass
import gzip
import json
import os
import platform
import re
import time
import urllib.parse
import zlib
from collections.abc import Callable
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from lab_gameday import sink
from lab_gameday.kubectl import as_json, kubectl, service
from lab_gameday.seams import LabError
from lab_load import recording
from lab_load.lab import LoadError
from lab_load.prometheus import Prometheus

# The containers in the namespace app that are ours. Each has its own file.
SERVICES = ("api", "orders", "worker", "payments-sim")
STATE = "cluster-state.json"

# As old as the last readings and lines have to be before they are asked for: three
# readings of Prometheus. A line is in Loki after a second or two.
SETTLED_SECONDS = 15
# The most lines that Loki gives for one question (max_entries_limit_per_query).
PAGE = 5000
# How long the API server keeps an event (its --event-ttl, which the lab leaves alone).
EVENTS_KEPT_SECONDS = 3600

# Whatever goes wrong with one file, the others are written. The last three are
# answers that break off, or look different from what is expected.
_TROUBLE = (LabError, LoadError, OSError, ValueError, LookupError, TypeError)


class LabEvidence:
    """The files are all it remembers: the next `begin` can come during a `keep`."""

    def __init__(self, prometheus: Prometheus) -> None:
        self._prometheus = prometheus

    def begin(self, folder: Path) -> str:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            _write(folder / STATE, {"start": _cluster(), "end": None})
        except _TROUBLE as error:
            raise LabError(f"{STATE} is missing. {_why(error, folder)}") from None
        return "noted what the cluster looks like"

    def keep(self, folder: Path, start: float, end: float) -> str:
        files: dict[str, Callable[[Path, float, float], str]] = {
            # First, as the next experiment is about to change it.
            STATE: _state,
            "alerts.json": _alerts,
            "k8s-events.json": _events,
            **{f"logs/{name}.jsonl.gz": partial(_logs, name) for name in SERVICES},
            recording.FILE: partial(recording.save, self._prometheus),
        }
        kept, missing = [], []
        for name, write in files.items():
            if name != STATE:
                time.sleep(max(0, end + SETTLED_SECONDS - time.time()))
            file = folder / name
            try:
                file.parent.mkdir(parents=True, exist_ok=True)
                kept.append(write(file, start, end))
            except _TROUBLE as error:
                missing.append(f"{name} ({_why(error, folder)})")
        if missing:
            raise LabError(f"not everything was kept. Missing: {', '.join(missing)}")
        return f"kept {', '.join(kept)}"


def _why(error: Exception, folder: Path) -> str:
    # A path says whose machine it was, and this is going to be in the journal.
    said = str(error) if isinstance(error, (LabError, LoadError)) else repr(error)
    return said.replace(f"{folder}/", "")


def _write(file: Path, content: object) -> None:
    with recording.whole(file) as unfinished:
        unfinished.write_text(json.dumps(content, indent=1) + "\n")


# The cluster


def _state(file: Path, start: float, end: float) -> str:
    before = json.loads(file.read_text())["start"] if file.exists() else None
    _write(file, {"start": before, "end": _cluster()})
    if before is None:
        raise LabError("it has the end only, as nobody looked at the start")
    return "the cluster at the start and at the end"


def _cluster() -> dict[str, Any]:
    """What a person would look at. Of the environment, only what isn't from a Secret."""
    kinds = "nodes,pods,deployments,statefulsets,clusters.postgresql.cnpg.io"
    at = time.time()
    found = as_json(kubectl("get", kinds, "--all-namespaces", "--output=json"))["items"]
    of = {"Node": _node, "Pod": _pod, "Cluster": _database}
    state: dict[str, Any] = {"at": at}
    for item in found:
        about = {"name": item["metadata"]["name"], "created": item["metadata"]["creationTimestamp"]}
        if "namespace" in item["metadata"]:
            about["namespace"] = item["metadata"]["namespace"]
        conditions = item["status"].get("conditions", [])
        state.setdefault(item["kind"], []).append(
            about
            | of.get(item["kind"], _workload)(item)
            | {"conditions": {condition["type"]: condition["status"] for condition in conditions}}
        )
    return state


def _node(node: Any) -> dict[str, Any]:
    return {
        "version": node["status"]["nodeInfo"]["kubeletVersion"],
        "unschedulable": node["spec"].get("unschedulable", False),
    }


def _pod(pod: Any) -> dict[str, Any]:
    statuses = {status["name"]: status for status in pod["status"].get("containerStatuses", [])}
    containers = {}
    for container in pod["spec"]["containers"]:
        # A pod that waits for a node has none yet.
        status = statuses.get(container["name"], {})
        containers[container["name"]] = {
            "image": container["image"],
            **{key: status.get(key) for key in ("ready", "restartCount", "state", "lastState")},
        }
    return {
        "node": pod["spec"].get("nodeName"),
        "phase": pod["status"]["phase"],
        "deleted": pod["metadata"].get("deletionTimestamp"),
        "containers": containers,
    }


def _workload(workload: Any) -> dict[str, Any]:
    """A Deployment or a StatefulSet."""
    status = workload["status"]
    return {
        # It goes up with every change to what is wanted.
        "generation": workload["metadata"]["generation"],
        "wanted": workload["spec"]["replicas"],
        # Kubernetes leaves out a 0.
        "ready": status.get("readyReplicas", 0),
        "updated": status.get("updatedReplicas", 0),
        "containers": {
            container["name"]: {
                "image": container["image"],
                "env": {v["name"]: v["value"] for v in container.get("env", []) if "value" in v},
            }
            for container in workload["spec"]["template"]["spec"]["containers"]
        },
    }


def _database(cluster: Any) -> dict[str, Any]:
    status = cluster["status"]
    return {
        "wanted": cluster["spec"]["instances"],
        **{key: status.get(key) for key in ("readyInstances", "currentPrimary", "phase", "image")},
    }


# What happened


def _alerts(file: Path, start: float, end: float) -> str:
    received = [record for record in sink.records(start) if _seconds(record["received_at"]) <= end]
    _write(file, received)
    return f"{len(received)} deliveries of alerts"


def _events(file: Path, start: float, end: float) -> str:
    if time.time() > start + EVENTS_KEPT_SECONDS:
        raise LabError("Kubernetes forgets events after an hour, and this began longer ago")
    # kubectl asks for 500 at a time until it has them all.
    found = as_json(kubectl("get", "events", "--all-namespaces", "--output=json"))["items"]
    # One that happens again and again is there once, with its first and its last time.
    # Those have no fractions of a second.
    during = [
        event
        for event in map(_event, found)
        if _seconds(event["last"]) >= int(start) and _seconds(event["first"]) <= end
    ]
    _write(file, sorted(during, key=lambda event: _seconds(event["last"])))
    return f"{len(during)} events"


def _event(event: Any) -> dict[str, Any]:
    about = event["involvedObject"]
    # Some parts of Kubernetes write events of a newer kind, with other fields.
    series = event.get("series") or {}
    first = event.get("firstTimestamp") or event["eventTime"]
    return {
        "first": first,
        "last": series.get("lastObservedTime") or event.get("lastTimestamp") or first,
        "count": series.get("count") or event.get("count") or 1,
        "type": event["type"],
        "reason": event["reason"],
        "kind": about["kind"],
        "namespace": about.get("namespace"),
        "name": about["name"],
        "message": event.get("message"),
        "from": event.get("reportingComponent") or event.get("source", {}).get("component"),
    }


# The logs


def _logs(container: str, file: Path, start: float, end: float) -> str:
    _was_listening(start, end)
    selector = f'{{k8s_namespace_name="app",k8s_container_name="{container}"}}'
    lines = _lines(selector, _nanoseconds(start), _nanoseconds(end))
    with (
        recording.whole(file) as unfinished,
        gzip.open(unfinished, "wt", encoding="utf-8") as text,
    ):
        text.writelines(json.dumps(line) + "\n" for line in lines)
    return f"{len(lines)} lines of {container}"


def _was_listening(start: float, end: float) -> None:
    """Raise unless Loki has a line from every node, from the first minute and from the last.

    A healthy service says nothing for hours, and that looks just like one whose
    lines were lost. But some pod on every node writes something every few
    seconds. If the last minute is there, so is what came before: a node's
    collector reads on where it stopped. Unless Loki has a new pod since, which
    begins with nothing. Then the first minute is missing.
    """
    query = 'sum by (k8s_node_name) (count_over_time({k8s_namespace_name=~".+"}[1m]))'
    nodes = set(kubectl("get", "nodes", "--output=name").split())
    for minute, at in (("first", start + 60), ("last", end)):
        counted = _loki("query", query=query, time=_nanoseconds(at))
        heard = {f"node/{series['metric'].get('k8s_node_name')}" for series in counted}
        if silent := sorted(nodes - heard):
            raise LabError(f"Loki has nothing from {', '.join(silent)} from the {minute} minute")


def _lines(selector: str, start: int, end: int) -> list[dict[str, Any]]:
    """Every line from start up to, but not at, the end. Killed containers wrote some of them."""
    answer = _loki(
        "query_range", query=selector, start=start, end=end, limit=PAGE, direction="forward"
    )
    found = sorted(
        ((int(at), line, stream["stream"]) for stream in answer for at, line in stream["values"]),
        key=lambda entry: entry[0],
    )
    # A full page may be all there is, or not. Loki doesn't say. Ask for each half.
    if len(found) >= PAGE:
        middle = (start + end) // 2
        if middle == start:
            raise LabError(f"Loki has {PAGE} lines or more for a single moment")
        return _lines(selector, start, middle) + _lines(selector, middle, end)
    return [
        {
            "at": at / 1e9,
            "pod": about["k8s_pod_name"],
            "restarts": int(about["k8s_container_restart_count"]),
            # Not known for a pod that was gone before the collector could ask.
            "node": about.get("k8s_node_name"),
            "line": line,
        }
        for at, line, about in found
    ]


def _loki(what: str, **parameters: object) -> Any:
    path = f"/loki/api/v1/{what}?{urllib.parse.urlencode(parameters)}"
    return as_json(service("monitoring", "loki:http-metrics", path))["data"]["result"]


def _nanoseconds(at: float) -> int:
    return round(at * 1000) * 1_000_000


def _seconds(written: str) -> float:
    return datetime.fromisoformat(written).timestamp()


# What must not be in there


def look_for_private(folder: Path) -> None:
    """Raise LabError if a file says whose machine this is: the user, the host, the home folder.

    A run may be published. It only says so and deletes nothing: evidence can't be
    made again, and a name can be taken out.
    """
    # There, everything belongs to a machine that is thrown away, and to a user "runner".
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return
    names = {getpass.getuser(), platform.node().removesuffix(".local"), str(Path.home())}
    # As words: a user "max" isn't in every max_over_time. And in any case, as
    # Kubernetes has only small letters.
    words = "|".join(re.escape(name) for name in names if name)
    private = re.compile(rf"(?<!\w)(?:{words})(?!\w)".encode(), re.IGNORECASE)
    found = []
    try:
        for file in sorted(path for path in folder.rglob("*") if path.is_file()):
            with gzip.open(file) if file.suffix == ".gz" else file.open("rb") as lines:
                if any(private.search(line) for line in lines):
                    found.append(str(file.relative_to(folder)))
    except (OSError, EOFError, zlib.error) as error:
        raise LabError(f"nobody knows if it can be published: {error!r}") from None
    if found:
        raise LabError(f"not to be published, as it says whose machine it was: {', '.join(found)}")
