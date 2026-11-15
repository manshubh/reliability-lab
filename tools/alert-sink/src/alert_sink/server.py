"""The alert sink's HTTP server.

    POST /webhook   a notification from Alertmanager
    GET  /alerts    every record, oldest first; with ?since=<RFC 3339 time>,
                    those received from then on
    GET  /livez     200 while the process can answer
    GET  /readyz    200 while records can be written

Settings, from the environment: ALERTS_FILE, the file the records go to, and
ADDR, the address to listen on (:8080).
"""

import contextlib
import os
import signal
import socket
import sys
import threading
import traceback
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from alert_sink.records import parse_time, read_notification, utc
from alert_sink.store import Store, to_line

# A notification for one alert is about 1 KB.
MAX_BODY_BYTES = 1024 * 1024
# How long a connection may take, from first byte to last. Longer than
# Alertmanager waits for an answer, so the sink never gives up first.
REQUEST_SECONDS = 10.0


def log(level: str, msg: str, **fields: Any) -> None:
    """Write one JSON line to stdout, with the field names the services use."""
    line = {"time": utc(datetime.now(UTC)), "level": level, "msg": msg, "service": "alert-sink"}
    # In one write, so that the lines of two threads can't mix.
    sys.stdout.write(to_line(line | fields))
    sys.stdout.flush()


class Refused(Exception):
    """A request that will never be valid, however often it is sent."""

    def __init__(self, status: HTTPStatus, why: str) -> None:
        super().__init__(why)
        self.status = status


class Server(ThreadingHTTPServer):
    # The library's default, True, drops the requests in flight at exit.
    daemon_threads = False
    # How many connections may wait to be accepted. With the library's 5,
    # some of 20 alerts sent at once arrived a second late, or not at all.
    request_queue_size = 128

    def __init__(self, address: tuple[str, int], store: Store) -> None:
        self.store = store
        super().__init__(address, Handler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        log("ERROR", "request failed", error=traceback.format_exc())


class Handler(BaseHTTPRequestHandler):
    server: Server

    def setup(self) -> None:
        super().setup()
        # One limit for the whole request. A timeout for each read would start
        # again with every byte, so a slow client could stay forever.
        self._limit = threading.Timer(REQUEST_SECONDS, self._cut_off)
        self._limit.daemon = True
        self._limit.start()

    def finish(self) -> None:
        self._limit.cancel()
        super().finish()

    def _cut_off(self) -> None:
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)

    def do_POST(self) -> None:
        received_at = datetime.now(UTC)
        try:
            records = read_notification(self._read_body(), received_at)
        except (Refused, ValueError, RecursionError) as error:
            # Alertmanager won't send this again, so say here what was wrong.
            status = error.status if isinstance(error, Refused) else HTTPStatus.BAD_REQUEST
            log("WARN", "request refused", status=status, error=str(error))
            self._answer(status, str(error))
            self._discard_input()
            return
        try:
            self.server.store.append(records)
        except OSError as error:
            # Alertmanager tries again after a 5xx.
            log("ERROR", "couldn't store the alerts", error=str(error))
            self._answer(HTTPStatus.INTERNAL_SERVER_ERROR, str(error))
            return
        for record in records:
            log("INFO", "alert received", **record)
        self._answer(HTTPStatus.OK, "stored")

    def _read_body(self) -> bytes:
        if self.path != "/webhook":
            raise Refused(HTTPStatus.NOT_FOUND, f"no such path: {self.path}")
        length = self.headers.get("Content-Length")
        if length is None:
            raise Refused(HTTPStatus.LENGTH_REQUIRED, "no Content-Length")
        if not (length.isascii() and length.isdigit()):
            raise Refused(HTTPStatus.BAD_REQUEST, f"bad Content-Length: {length:.80}")
        if len(length) > 10 or int(length) > MAX_BODY_BYTES:
            raise Refused(HTTPStatus.CONTENT_TOO_LARGE, f"over {MAX_BODY_BYTES} bytes")
        return self.rfile.read(int(length))

    def _discard_input(self) -> None:
        """Read what the client is still sending, until it hangs up.

        Closing first would reset the connection, and the client could lose
        the answer: Alertmanager would then retry what was refused.
        """
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_WR)
            while self.rfile.read(64 * 1024):
                pass

    def do_GET(self) -> None:
        url, store = urlsplit(self.path), self.server.store
        try:
            match url.path:
                case "/livez":
                    self._answer(HTTPStatus.OK, "ok")
                case "/readyz":
                    store.check()
                    self._answer(HTTPStatus.OK, "ok")
                case "/alerts":
                    since = parse_qs(url.query, keep_blank_values=True).get("since")
                    lines = store.read(parse_time(since[0]) if since else None)
                    self._answer(HTTPStatus.OK, lines)
                case _:
                    self._answer(HTTPStatus.NOT_FOUND, f"no such path: {url.path}")
        except ValueError as error:
            self._answer(HTTPStatus.BAD_REQUEST, f"since: {error}")
        except OSError as error:
            self._answer(HTTPStatus.SERVICE_UNAVAILABLE, str(error))

    def _answer(self, status: HTTPStatus, body: str | bytes) -> None:
        if isinstance(body, str):
            body = f"{body}\n".encode()
        # A client that has gone gets no answer, and that is no error here.
        with contextlib.suppress(OSError):
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """Say nothing about each request: most of them are probes."""

    def log_message(self, format: str, *args: Any) -> None:
        log("WARN", format % args)


def main() -> int:
    addr, file = os.environ.get("ADDR", ":8080"), os.environ.get("ALERTS_FILE")
    host, _, port = addr.rpartition(":")
    try:
        if not (port.isascii() and port.isdigit() and int(port) < 65536):
            raise ValueError(f"ADDR: {addr!r} isn't <host>:<port> or :<port>")
        if not file:
            raise ValueError("ALERTS_FILE isn't set")
        server = Server((host, int(port)), Store(Path(file)))
    except (ValueError, OSError) as error:
        log("ERROR", "can't start", error=str(error))
        return 1

    def stop(signum: int, _frame: object) -> None:
        log("INFO", "stopping", signal=signal.Signals(signum).name)
        # In a thread, because shutdown waits for the loop this interrupts.
        threading.Thread(target=server.shutdown).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("INFO", "serving", addr=f"{host}:{server.server_port}", file=file)
    with server:  # which waits, at the end, for the requests in flight
        server.serve_forever()
    log("INFO", "stopped")
    return 0
