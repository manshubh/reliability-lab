"""Where the running lab takes requests, and whether it answers them."""

import http.client
import subprocess

# These names are the ones in platform/cluster/kind.yaml.
_CONTROL_PLANE = "lab-control-plane"
_GATEWAY_PORT = "30080/tcp"


class LoadError(Exception):
    """There is no result. The message says why, and what to do about it."""


def gateway() -> str:
    """The host and port of the lab's gateway, once a request there has been answered."""
    address = _address()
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


def _address() -> str:
    # The port the cluster was really created with, which LAB_GATEWAY_PORT may
    # have changed.
    command = ["docker", "port", _CONTROL_PLANE, _GATEWAY_PORT]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        raise LoadError(
            "docker isn't installed. Install a Docker-compatible runtime (see README)."
        ) from None
    except subprocess.TimeoutExpired:
        raise LoadError("Docker doesn't answer. Restart your Docker runtime.") from None
    if done.returncode != 0:
        raise LoadError(f"the lab isn't running. Run 'make up' first. ({done.stderr.strip()})")
    return done.stdout.strip()
