"""What is asked of Prometheus, and what happens when it doesn't answer."""

import json
import socket
import threading
import time
import urllib.parse
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from lab_load.lab import LoadError
from lab_load.prometheus import Prometheus


class Api(BaseHTTPRequestHandler):
    status = 200
    result: object = []
    asked = ""

    def do_GET(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        assert url.path == "/api/v1/query"
        [type(self).asked] = urllib.parse.parse_qs(url.query)["query"]
        self.send_response(self.status)
        self.end_headers()
        self.wfile.write(json.dumps({"data": {"result": self.result}}).encode())

    def log_message(self, *_: object) -> None:
        pass


@pytest.fixture
def prometheus() -> Iterator[Prometheus]:
    with HTTPServer(("127.0.0.1", 0), Api) as server:
        threading.Thread(target=server.serve_forever).start()
        yield Prometheus(f"127.0.0.1:{server.server_port}")
        server.shutdown()


def test_a_prometheus_that_answers(prometheus: Prometheus, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Api, "result", [time.time(), str(time.time())])
    prometheus.check()


@pytest.mark.parametrize(("apart", "said"), [(-7, "-7.0 s"), (7, r"\+7.0 s")])
def test_a_clock_that_shows_another_time(
    prometheus: Prometheus, monkeypatch: pytest.MonkeyPatch, apart: int, said: str
) -> None:
    monkeypatch.setattr(Api, "result", [0, str(time.time() + apart)])
    with pytest.raises(LoadError, match=f"clock is {said}.*Restart your Docker runtime"):
        prometheus.check()


def test_a_query_reaches_it_unchanged(
    prometheus: Prometheus, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Api, "result", [{"metric": {}, "values": [[1.5, "2"], [6.5, "3"]]}])
    selector = 'requests_total{journey="browse",code=~"5.."}'
    assert prometheus.samples(selector, 90) == [[(1.5, 2.0), (6.5, 3.0)]]
    assert Api.asked == f"{selector}[90s]"


def test_the_latest_values(prometheus: Prometheus, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Api, "result", [{"metric": {}, "value": [1.5, "2"]}])
    assert prometheus.latest("up") == [2.0]


def test_an_answer_that_is_an_error(
    prometheus: Prometheus, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Api, "status", 503)
    with pytest.raises(LoadError, match="answers 503"):
        prometheus.latest("up")


def test_a_port_nothing_listens_on() -> None:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    with pytest.raises(LoadError, match=r"Prometheus doesn't answer on 127.*make up"):
        Prometheus(f"127.0.0.1:{port}").check()
