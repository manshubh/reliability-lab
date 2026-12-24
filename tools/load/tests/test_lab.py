"""Finding the lab, or saying what to do without one."""

import socket
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from lab_load.lab import LoadError, gateway, prometheus

StandIn = Callable[[str, str], None]


class Lab(BaseHTTPRequestHandler):
    status = 200

    def do_GET(self) -> None:
        self.send_response(self.status if self.path == "/catalog/1" else 404)
        self.end_headers()

    def log_message(self, *_: object) -> None:
        pass


@pytest.fixture
def address() -> Iterator[str]:
    with HTTPServer(("127.0.0.1", 0), Lab) as server:
        threading.Thread(target=server.serve_forever).start()
        yield f"127.0.0.1:{server.server_port}"
        server.shutdown()


def test_the_port_is_the_one_docker_published(stand_in: StandIn, address: str) -> None:
    stand_in("docker", f'[ "$*" = "port lab-control-plane 30080/tcp" ] && echo {address}')
    assert gateway() == address


def test_a_lab_that_answers_with_an_error(
    stand_in: StandIn, address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Lab, "status", 503)
    stand_in("docker", f"echo {address}")
    with pytest.raises(LoadError, match=r"answers 503.*make smoke"):
        gateway()


def test_a_port_nothing_listens_on(stand_in: StandIn) -> None:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    stand_in("docker", f"echo 127.0.0.1:{port}")
    with pytest.raises(LoadError, match=r"doesn't answer.*make up"):
        gateway()


def test_no_lab(stand_in: StandIn) -> None:
    stand_in("docker", 'echo "No such container: lab-control-plane" >&2; exit 1')
    with pytest.raises(LoadError, match=r"Run 'make up' first.*No such container"):
        gateway()


def test_no_docker(stand_in: StandIn) -> None:
    with pytest.raises(LoadError, match="docker isn't installed"):
        gateway()


def test_prometheus_has_a_port_of_its_own(stand_in: StandIn) -> None:
    stand_in("docker", '[ "$*" = "port lab-control-plane 30090/tcp" ] && echo 127.0.0.1:19090')
    assert prometheus() == "127.0.0.1:19090"


def test_a_cluster_from_before_prometheus_had_a_port(stand_in: StandIn) -> None:
    stand_in("docker", "echo \"no public port '30090/tcp' published\" >&2; exit 1")
    with pytest.raises(LoadError, match="'make down', then 'make up'"):
        prometheus()
