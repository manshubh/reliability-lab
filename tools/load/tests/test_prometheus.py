"""What is asked of Prometheus, and what happens when it doesn't answer."""

import json
import socket
import threading
import time
import urllib.parse
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar

import pytest

from lab_load.lab import LoadError
from lab_load.prometheus import Prometheus


class Api(BaseHTTPRequestHandler):
    status = 200
    result: object = []
    # What comes instead of an answer.
    instead = b""
    asked: ClassVar[dict[str, list[str]]] = {}

    def do_GET(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        type(self).asked = urllib.parse.parse_qs(url.query)
        answers = {
            "/api/v1/query": {"result": self.result},
            "/api/v1/label/__name__/values": self.result,
        }
        self.send_response(self.status)
        self.end_headers()
        self.wfile.write(self.instead or json.dumps({"data": answers[url.path]}).encode())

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


@pytest.mark.parametrize("result", [[], [0], [0, None], [0, "now"]])
def test_an_answer_without_the_time(
    prometheus: Prometheus, monkeypatch: pytest.MonkeyPatch, result: list[object]
) -> None:
    monkeypatch.setattr(Api, "result", result)
    with pytest.raises(LoadError, match="doesn't say what time it is"):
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
    stored = [{"metric": {"pod": "a"}, "values": [[1.5, "2"], [6.5, "3"]]}]
    monkeypatch.setattr(Api, "result", stored)
    selector = 'requests_total{journey="browse",code=~"5.."}'
    # A day up to then: 1798207194 is a day after 1798120794.
    everything_since = {"query": [f"{selector}[1d]"], "time": ["1798207193.990"]}
    assert prometheus.samples(selector, since=1798120793.99) == [[(1.5, 2.0), (6.5, 3.0)]]
    assert Api.asked == everything_since
    # As it came, for the recording.
    assert prometheus.series(selector, since=1798120793.99) == stored
    assert Api.asked == everything_since


def test_the_names_of_the_metrics(prometheus: Prometheus, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Api, "result", ["served_total", "vus"])
    assert prometheus.names('{job="k6"}', since=1798120793.99) == ["served_total", "vus"]
    assert Api.asked == {"match[]": ['{job="k6"}'], "start": ["1798120793.990"]}


def test_the_latest_values(prometheus: Prometheus, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Api, "result", [{"metric": {}, "value": [1.5, "2"]}])
    assert prometheus.latest("up") == [2.0]


def test_an_answer_that_is_an_error(
    prometheus: Prometheus, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Api, "status", 503)
    with pytest.raises(LoadError, match="answers 503"):
        prometheus.latest("up")


@pytest.mark.parametrize("instead", [b"<html>", b'{"data": {"res', b'{"status": "error"}', b"[]"])
def test_an_answer_that_is_something_else(
    prometheus: Prometheus, monkeypatch: pytest.MonkeyPatch, instead: bytes
) -> None:
    monkeypatch.setattr(Api, "instead", instead)
    with pytest.raises(LoadError, match="can't be read"):
        prometheus.latest("up")


def test_a_port_nothing_listens_on() -> None:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    with pytest.raises(LoadError, match=r"Prometheus doesn't answer on 127.*make up"):
        Prometheus(f"127.0.0.1:{port}").check()
