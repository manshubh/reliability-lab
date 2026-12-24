"""The commands that ask the running lab: docker, kubectl, and Prometheus through it."""

import json
import subprocess
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# These names are the ones in platform/cluster/common.sh.
CONTEXT = "kind-lab"
CONTROL_PLANE = "lab-control-plane"
REGISTRY = "lab-registry"
NODE_FILTER = "label=io.x-k8s.kind.cluster=lab"
CACHE_FILTER = "name=^lab-cache-"

# Prometheus's HTTP API through the API server's proxy, so no port-forward.
_PROMETHEUS = "/api/v1/namespaces/monitoring/services/lab-prometheus:http-web/proxy/api/v1/query"


class LabError(Exception):
    """The lab can't be measured. The message says why, and what to do about it."""


@dataclass(frozen=True)
class Sample:
    """One series of an answer from Prometheus, and its value."""

    labels: dict[str, str]
    value: float


# Runs one PromQL query. The tests pass one that answers from a recording.
Ask = Callable[[str], list[Sample]]


def _run(*command: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        raise LabError(f"{command[0]} isn't on PATH. Run this through 'make budget'.") from None
    except subprocess.TimeoutExpired:
        raise LabError(f"no answer within a minute from: {' '.join(command)}") from None


def output(*command: str) -> str:
    """What command prints. Fails when it does, or when it hangs."""
    done = _run(*command)
    if done.returncode != 0:
        raise LabError(f"{' '.join(command)} failed: {done.stderr.strip()}")
    return done.stdout


def kubectl(*arguments: str) -> str:
    return output("kubectl", "--context", CONTEXT, *arguments)


def require() -> None:
    """Stop, with the fix, when there is no lab to measure."""
    try:
        output("docker", "info")
    except LabError as error:
        raise LabError(
            f"Docker isn't reachable. Start your Docker runtime, then run 'make up' first. {error}"
        ) from None
    try:
        kubectl("get", "--raw", "/readyz")
    except LabError:
        raise LabError(
            f"the cluster doesn't answer on context {CONTEXT}. Run 'make up' first."
        ) from None


def prometheus(query: str, at: float) -> list[Sample]:
    """The answer to a PromQL query, as of the time `at`."""
    parameters = urllib.parse.urlencode({"query": query, "time": at}, quote_via=urllib.parse.quote)
    return parse(kubectl("get", "--raw", f"{_PROMETHEUS}?{parameters}"), query)


def parse(answer: str, query: str) -> list[Sample]:
    """The samples in Prometheus's answer to query. No samples is an error, never a 0."""
    samples = [
        Sample(series["metric"], float(series["value"][1]))
        for series in json.loads(answer)["data"]["result"]
    ]
    if not samples:
        raise LabError(
            f"Prometheus has no data for: {query}. Is every target up? 'make smoke' checks that."
        )
    return samples


def docker_info() -> dict[str, Any]:
    info: dict[str, Any] = json.loads(output("docker", "info", "--format", "{{json .}}"))
    return info


def containers(selection: str) -> list[str]:
    """The names of the running containers that a `docker ps` filter selects, sorted."""
    names = output("docker", "ps", "--filter", selection, "--format", "{{.Names}}").split()
    if not names:
        raise LabError(f"no running container matches {selection}. Run 'make up' first.")
    return sorted(names)


def bytes_under(container: str, path: str) -> int:
    """What the files under path take up on the disk, other file systems left out."""
    # Not output(): when a file goes away while du counts, as files do in a
    # running system, du fails, but still prints the total.
    done = _run("docker", "exec", container, "du", "-skx", path)
    if not done.stdout.strip():
        raise LabError(f"couldn't measure {path} in {container}: {done.stderr.strip()}")
    return int(done.stdout.split()[0]) * 1024


def docker_disk() -> tuple[int, int]:
    """Free and total bytes of the file system Docker keeps everything on.

    Read inside a node, whose /var is a Docker volume: on macOS, that file
    system is in the VM, out of the reach of this machine's own df.
    """
    line = output("docker", "exec", CONTROL_PLANE, "df", "-B1", "--output=avail,size", "/var")
    free, total = line.splitlines()[-1].split()
    return int(free), int(total)
