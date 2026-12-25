"""Where the running lab takes requests, where its Prometheus is, and whether they answer."""

import http.client
import subprocess

# These names are the ones in platform/cluster/kind.yaml.
_CONTROL_PLANE = "lab-control-plane"
_GATEWAY_PORT = "30080/tcp"
_PROMETHEUS_PORT = "30090/tcp"


class LoadError(Exception):
    """The command fails. The message says why, and what to do about it if that is known."""


def gateway() -> str:
    """The host and port of the lab's gateway, once a request there has been answered."""
    port = _host_port(_GATEWAY_PORT)
    if port.returncode != 0:
        raise LoadError(f"the lab isn't running. Run 'make up' first. ({port.stderr.strip()})")
    address = port.stdout.strip()
    # Not urllib, which would send the request to a proxy if one is set up.
    connection = http.client.HTTPConnection(address, timeout=5)
    try:
        connection.request("GET", "/catalog/1")
        status = connection.getresponse().status
    except (OSError, http.client.HTTPException) as error:
        raise LoadError(
            f"the lab doesn't answer on {address} ({error}). Run 'make up' to repair it."
        ) from None
    finally:
        connection.close()
    if status != 200:
        raise LoadError(
            f"the lab answers {status} to GET /catalog/1 on {address}. "
            "'make smoke' shows what is broken."
        )
    return address


def prometheus() -> str:
    """The host and port of the lab's Prometheus. Ask for the gateway first: then the lab runs."""
    port = _host_port(_PROMETHEUS_PORT)
    if port.returncode != 0:
        raise LoadError(
            "this cluster has no port for Prometheus: it was created before the lab had one. "
            "Create it again: 'make down', then 'make up'."
        )
    return port.stdout.strip()


def _host_port(port: str) -> subprocess.CompletedProcess[str]:
    # The ports the cluster was really created with, which LAB_GATEWAY_PORT and
    # LAB_PROMETHEUS_PORT may have changed.
    command = ["docker", "port", _CONTROL_PLANE, port]
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        raise LoadError(
            "docker isn't installed. Install a Docker-compatible runtime (see README)."
        ) from None
    except subprocess.TimeoutExpired:
        raise LoadError("Docker doesn't answer. Restart your Docker runtime.") from None
