"""Ask the lab's cluster, or change it. Every kubectl of a game day is started here."""

import json
import subprocess
from typing import Any

from lab_gameday.seams import LabError

# The name is the one in platform/cluster/common.sh. Named in every call: the
# current context may be somebody's real cluster.
CONTEXT = "kind-lab"


def kubectl(*arguments: str, stdin: str = "", time_limit: float = 10) -> str:
    """What kubectl prints. Raise LabError if it fails, or takes longer than so many seconds."""
    command = ["kubectl", "--context", CONTEXT, *arguments]
    said = f"kubectl {' '.join(arguments[:4])}"
    try:
        done = subprocess.run(
            command,
            input=stdin,
            capture_output=True,
            text=True,
            # What isn't text is no answer either, and as_json says so.
            errors="replace",
            timeout=time_limit,
            # A group of its own. A second Ctrl-C goes to the whole group of the
            # terminal, and would kill the kubectl that is repairing the lab.
            process_group=0,
        )
    except FileNotFoundError:
        raise LabError("kubectl isn't on PATH. Run this through 'make gameday'") from None
    except subprocess.TimeoutExpired:
        raise LabError(f"no answer within {time_limit:g} s from: {said}") from None
    if done.returncode != 0:
        raise LabError(f"{said} failed: {done.stderr.strip()[-500:]}")
    return done.stdout


def as_json(said: str) -> Any:
    """What an answer means. Raise LabError if it's cut off, empty, or something else."""
    try:
        return json.loads(said)
    except ValueError:
        raise LabError(f"an answer that can't be read: {said[:200]!r}") from None


def service(namespace: str, name: str, path: str, time_limit: float = 10) -> str:
    """GET a path of a service in the cluster, through the API server, so without a port of its own.

    `name` is the service's, and its port's: "alert-sink:http".
    """
    root = f"/api/v1/namespaces/{namespace}/services/{name}/proxy"
    return kubectl("get", "--raw", f"{root}{path}", time_limit=time_limit)
