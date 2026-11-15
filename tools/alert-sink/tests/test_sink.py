"""Tests against the real server, on a free port of this machine."""

import contextlib
import http.client
import json
import os
import resource
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from alert_sink import server
from alert_sink.records import utc
from alert_sink.store import Store

# As Alertmanager 0.34.1 sends it, for one alert.
NOTIFICATION: dict[str, Any] = {
    "receiver": "alert-sink",
    "status": "firing",
    "alerts": [
        {
            "status": "firing",
            "labels": {"alertname": "HighErrorRate", "severity": "page"},
            "annotations": {"summary": "One request in ten fails"},
            "startsAt": "2026-11-14T10:00:05.123Z",
            "endsAt": "0001-01-01T00:00:00Z",
            "generatorURL": "http://prometheus/graph",
            "fingerprint": "8d1e0ac5f7b2c394",
        }
    ],
    "groupLabels": {"alertname": "HighErrorRate", "severity": "page"},
    "commonLabels": {"alertname": "HighErrorRate", "severity": "page"},
    "commonAnnotations": {"summary": "One request in ten fails"},
    "externalURL": "http://alertmanager",
    "version": "4",
    "groupKey": '{}:{alertname="HighErrorRate", severity="page"}',
    "truncatedAlerts": 0,
    "notification_reason": "first notification",
}


FIRING: dict[str, Any] = NOTIFICATION["alerts"][0]
RESOLVED = FIRING | {"status": "resolved", "endsAt": "2026-11-14T10:01:35.123Z"}


class Sink:
    def __init__(self, port: int, file: Path) -> None:
        self.port = port
        self.file = file

    def request(self, method: str, path: str, body: bytes | None = None) -> tuple[int, str]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        with contextlib.closing(connection):
            connection.request(method, path, body)
            response = connection.getresponse()
            return response.status, response.read().decode()

    def deliver(self, notification: Any = NOTIFICATION) -> int:
        return self.request("POST", "/webhook", json.dumps(notification).encode())[0]

    def alerts(self, query: str = "") -> list[dict[str, Any]]:
        status, body = self.request("GET", f"/alerts{query}")
        assert status == 200
        return [json.loads(line) for line in body.splitlines()]

    def connect(self) -> socket.socket:
        return socket.create_connection(("127.0.0.1", self.port), timeout=10)


@contextlib.contextmanager
def running(file: Path) -> Iterator[Sink]:
    with server.Server(("127.0.0.1", 0), Store(file)) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield Sink(httpd.server_port, file)
        finally:
            httpd.shutdown()
            thread.join()


@pytest.fixture
def sink(tmp_path: Path) -> Iterator[Sink]:
    with running(tmp_path / "alerts.jsonl") as sink:
        yield sink


def test_stores_one_record_per_alert(sink: Sink) -> None:
    before = utc(datetime.now(UTC))
    assert sink.deliver(NOTIFICATION | {"alerts": [FIRING, RESOLVED]}) == 200
    firing, over = sink.alerts()
    assert before <= firing["received_at"] <= utc(datetime.now(UTC))
    assert firing == {
        "received_at": firing["received_at"],
        "delivery": firing["delivery"],
        "status": "firing",
        "starts_at": "2026-11-14T10:00:05.123Z",
        "ends_at": None,
        "fingerprint": "8d1e0ac5f7b2c394",
        "labels": {"alertname": "HighErrorRate", "severity": "page"},
        "annotations": {"summary": "One request in ten fails"},
        "group_key": '{}:{alertname="HighErrorRate", severity="page"}',
        "reason": "first notification",
    }
    assert over == firing | {"status": "resolved", "ends_at": "2026-11-14T10:01:35.123Z"}


def test_reason_is_null_when_alertmanager_gives_none(sink: Sink) -> None:
    older = {name: value for name, value in NOTIFICATION.items() if name != "notification_reason"}
    assert sink.deliver(older) == 200
    assert sink.alerts()[0]["reason"] is None


def test_logs_each_record_on_one_line(sink: Sink, capsys: pytest.CaptureFixture[str]) -> None:
    sink.deliver()
    (line,) = capsys.readouterr().out.splitlines()
    logged = json.loads(line)
    assert (logged.pop("level"), logged.pop("msg")) == ("INFO", "alert received")
    assert logged.pop("service") == "alert-sink"
    assert logged.pop("time") >= logged["received_at"]
    assert logged == sink.alerts()[0]


def test_keeps_a_repeated_delivery(sink: Sink) -> None:
    assert [sink.deliver(), sink.deliver()] == [200, 200]
    first, second = sink.alerts()
    assert first["delivery"] != second["delivery"]
    assert first["starts_at"] == second["starts_at"]


def test_stores_deliveries_that_arrive_together(sink: Sink) -> None:
    with ThreadPoolExecutor(20) as pool:
        assert set(pool.map(lambda _: sink.deliver(), range(100))) == {200}
    assert len({alert["delivery"] for alert in sink.alerts()}) == 100


def test_since_selects_by_the_time_received(sink: Sink) -> None:
    sink.deliver()
    time.sleep(0.01)
    sink.deliver()
    first, second = sink.alerts()
    assert sink.alerts(f"?since={first['received_at']}") == [first, second]
    assert sink.alerts(f"?since={second['received_at']}") == [second]
    later = datetime.fromisoformat(second["received_at"]) + timedelta(milliseconds=1)
    assert sink.alerts(f"?since={utc(later)}") == []


@pytest.mark.parametrize("since", ["", "yesterday", "2026-11-14T10:00:00"])
def test_a_bad_since_is_refused(sink: Sink, since: str) -> None:
    assert sink.request("GET", f"/alerts?since={since}")[0] == 400


def bad(**changes: Any) -> bytes:
    return json.dumps(NOTIFICATION | changes).encode()


def bad_alert(**changes: Any) -> bytes:
    return bad(alerts=[FIRING | changes])


@pytest.mark.parametrize(
    ("body", "why"),
    [
        pytest.param(b"not json", "Expecting value", id="not JSON"),
        pytest.param(b"[" * 100_000, "decoding a JSON array", id="nested too deeply"),
        pytest.param(b"[]", "version must be a str", id="not an object"),
        pytest.param(bad(version="5"), "version must be 4, got 5", id="other version"),
        pytest.param(bad(alerts=[]), "alerts is empty", id="no alerts"),
        pytest.param(bad(alerts=[1]), "status must be a str", id="alert not an object"),
        pytest.param(bad_alert(status="pending"), "firing or resolved", id="other status"),
        pytest.param(bad_alert(startsAt="noon"), "noon", id="not a time"),
        pytest.param(bad_alert(fingerprint=None), "fingerprint must be a str", id="missing field"),
        pytest.param(bad_alert(labels=["a"]), "labels must be a dict", id="labels not an object"),
    ],
)
def test_a_request_that_can_never_be_valid_is_refused(
    sink: Sink, capsys: pytest.CaptureFixture[str], body: bytes, why: str
) -> None:
    status, answer = sink.request("POST", "/webhook", body)
    assert status == 400
    assert why in answer
    logged = json.loads(capsys.readouterr().out)
    assert (logged["level"], logged["status"]) == ("WARN", 400)
    assert why in logged["error"]
    assert sink.file.read_bytes() == b""


def test_a_body_without_a_length_is_refused(sink: Sink) -> None:
    with sink.connect() as client:
        client.sendall(b"POST /webhook HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n")
        assert b" 411 " in client.recv(100)


def test_the_sender_of_a_huge_body_gets_its_answer(sink: Sink) -> None:
    # Far more than the sockets' buffers hold, so the sender is still writing
    # when the sink answers.
    assert sink.request("POST", "/webhook", b"x" * (server.MAX_BODY_BYTES * 20))[0] == 413


def test_unknown_paths(sink: Sink) -> None:
    assert sink.request("GET", "/")[0] == 404
    assert sink.request("POST", "/alerts", b"{}")[0] == 404


def test_a_file_that_cannot_be_written(sink: Sink) -> None:
    assert sink.request("GET", "/readyz")[0] == 200
    away = sink.file.rename(sink.file.with_suffix(".away"))
    assert sink.deliver() == 500
    assert sink.request("GET", "/readyz")[0] == 503
    assert sink.request("GET", "/livez")[0] == 200
    away.rename(sink.file)
    assert sink.deliver() == 200
    assert len(sink.alerts()) == 1


@pytest.mark.usefixtures("capsys")  # which keeps the log out of the limit below
def test_a_write_that_fails_halfway_leaves_only_whole_lines(sink: Sink) -> None:
    assert sink.deliver() == 200
    stored = sink.file.read_bytes()
    # A limit on the size of this process's files cuts the next write short,
    # as a full disk does.
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (len(stored) + 100, hard))
    try:
        assert sink.deliver() == 500
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
    assert sink.file.read_bytes() == stored
    assert sink.deliver() == 200
    assert len(sink.alerts()) == 2


def test_half_a_line_left_by_a_killed_process_is_dropped(tmp_path: Path) -> None:
    file = tmp_path / "alerts.jsonl"
    with running(file) as sink:
        sink.deliver()
        whole = sink.alerts()
    file.write_bytes(file.read_bytes() * 2)
    file.write_bytes(file.read_bytes()[:-100])
    with running(file) as sink:
        assert sink.alerts() == whole
        assert sink.file.read_bytes().endswith(b"}\n")
        sink.deliver()
        assert len(sink.alerts()) == 2


@pytest.mark.parametrize("sent", [b"", b"POST /webhook HTTP/1.1\r\n"])
def test_a_silent_client_is_cut_off(
    sink: Sink, monkeypatch: pytest.MonkeyPatch, sent: bytes
) -> None:
    monkeypatch.setattr(server, "REQUEST_SECONDS", 0.2)
    with sink.connect() as client:
        client.sendall(sent)
        while client.recv(1000):
            pass


def test_a_slow_client_is_cut_off(sink: Sink, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "REQUEST_SECONDS", 0.2)
    start = time.monotonic()
    with sink.connect() as client, contextlib.suppress(ConnectionError):
        client.sendall(b"POST /webhook HTTP/1.1\r\nContent-Length: 1000\r\n\r\n")
        while time.monotonic() - start < 5:
            client.sendall(b" ")
            time.sleep(0.05)
    assert time.monotonic() - start < 2


def start(env: dict[str, str]) -> subprocess.Popen[str]:
    program = "import sys; from alert_sink.server import main; sys.exit(main())"
    return subprocess.Popen(
        [sys.executable, "-c", program], env=env, stdout=subprocess.PIPE, text=True
    )


def test_a_stop_finishes_the_request_in_flight(tmp_path: Path) -> None:
    file = tmp_path / "alerts.jsonl"
    with start({"ADDR": "127.0.0.1:0", "ALERTS_FILE": str(file)}) as process:
        assert process.stdout
        address = json.loads(process.stdout.readline())["addr"]
        sink = Sink(int(address.rpartition(":")[2]), file)
        body = json.dumps(NOTIFICATION).encode()
        with sink.connect() as client:
            head = f"POST /webhook HTTP/1.1\r\nContent-Length: {len(body)}\r\n\r\n"
            client.sendall(head.encode() + body[:100])
            time.sleep(0.2)
            os.kill(process.pid, signal.SIGTERM)
            assert json.loads(process.stdout.readline())["msg"] == "stopping"
            time.sleep(0.8)  # longer than the server takes to notice the stop
            client.sendall(body[100:])
            assert b" 200 " in client.recv(100)
        assert process.wait(5) == 0
    assert file.read_text().count("\n") == 1


@pytest.mark.parametrize(
    ("env", "why"),
    [
        ({}, "ALERTS_FILE isn't set"),
        ({"ALERTS_FILE": "alerts.jsonl", "ADDR": ":http"}, "ADDR: ':http' isn't"),
        ({"ALERTS_FILE": "/no/such/folder/alerts.jsonl"}, "No such file or directory"),
    ],
)
def test_bad_settings_stop_the_start(env: dict[str, str], why: str) -> None:
    with start(env) as process:
        assert process.stdout
        assert why in json.loads(process.stdout.readline())["error"]
        assert process.wait(5) == 1
