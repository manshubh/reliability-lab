"""Run k6, up to the end or not at all. In traffic.py, it runs until somebody stops it."""

import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from lab_load.lab import LoadError

# What k6 leaves in a run's folder.
SUMMARY = "k6.json"
LOG = "k6.log"


def run(
    script: Path,
    gateway: str,
    prometheus: str,
    limits_ms: Mapping[str, int],
    minutes: int,
    directory: Path,
) -> Path:
    """Send the script's traffic to the gateway, and return the file with k6's summary.

    A k6 that didn't get to the end is an error, though it writes a summary
    even then.
    """
    process = start(script, gateway, prometheus, limits_ms, minutes, directory)
    try:
        code = process.wait()
    finally:
        # Whatever ended the wait, such as Ctrl-C, no k6 is left sending. On
        # one that has finished, this does nothing.
        process.kill()
        process.wait()
    # A k6 that couldn't write its summary logs an error, and still exits with 0.
    summary = directory / SUMMARY
    if code != 0 or not summary.is_file():
        raise LoadError(f"k6 left no result: {last_error(directory) or f'exit code {code}'}")
    return summary


def start(
    script: Path,
    gateway: str,
    prometheus: str,
    limits_ms: Mapping[str, int],
    minutes: int,
    directory: Path,
    *,
    background: bool = False,
) -> subprocess.Popen[bytes]:
    """Start k6, and leave its end to the caller.

    In the background, it prints nothing, and a Ctrl-C in the terminal doesn't
    reach it, as that goes to the process group of the command.
    """
    # An earlier run's, when LAB_RUN_ID names the same folder again. Its
    # summary must not be taken for this one's, and k6 would add to its log.
    for name in (SUMMARY, LOG):
        (directory / name).unlink(missing_ok=True)
    command = ["k6", "run", f"--log-output=file={directory / LOG}", "--out=opentelemetry"]
    # The progress bars are for a person: in a log, they are four lines a second.
    if background or not sys.stdout.isatty():
        command.append("--quiet")
    settings = {
        "GATEWAY": gateway,
        "MINUTES": minutes,
        "LIMITS_MS": json.dumps(limits_ms),
        "SUMMARY": directory / SUMMARY,
    }
    for name, value in settings.items():
        command.append(f"--env={name}={value}")
    _keep_awake()
    try:
        return subprocess.Popen(
            [*command, str(script)],
            env=os.environ | _to_prometheus(prometheus),
            process_group=0 if background else None,
        )
    except FileNotFoundError:
        raise LoadError("k6 isn't on PATH. Run this through 'make baseline'.") from None


def _keep_awake() -> None:
    """Keep a Mac awake until this process is gone, however it ends.

    A Mac that nobody touches falls asleep in the middle of a run, and k6 with
    it. -i prevents that, but doesn't hold a Mac that is only half awake, with
    its screen off, as after a nap. -s does, on mains power. -d keeps the screen
    on: when a dark one comes on, the virtual machine that Docker runs in stands
    still for 0.3 to 0.5 s, and every answer waits. It did at 6 of 6 wakes.

    Linux has no such command, and needs none. A closed lid still sends the Mac
    to sleep, so results.py looks at how long the run took.
    """
    command = ["caffeinate", "-d", "-i", "-s", "-w", str(os.getpid())]
    with suppress(FileNotFoundError):
        # A group of its own: a Ctrl-C that this process survives must not end it.
        subprocess.Popen(command, process_group=0)


def _to_prometheus(address: str) -> dict[str, str]:
    """Settings of k6's opentelemetry output: send every measurement to Prometheus."""
    return {
        "K6_OTEL_EXPORTER_PROTOCOL": "http/protobuf",
        "K6_OTEL_HTTP_EXPORTER_ENDPOINT": address,
        "K6_OTEL_HTTP_EXPORTER_URL_PATH": "/api/v1/otlp/v1/metrics",
        # Plain HTTP. Prometheus listens on this machine only.
        "K6_OTEL_HTTP_EXPORTER_INSECURE": "true",
        # As often as Prometheus reads everything else.
        "K6_OTEL_EXPORT_INTERVAL": "5s",
    }


def last_error(directory: Path) -> str | None:
    """The message of the log's last error, from a line like: level=error msg="..."."""
    log = directory / LOG
    text = log.read_text() if log.is_file() else ""
    errors = re.findall(r'level=error msg="((?:[^"\\]|\\.)*)"', text)
    return errors[-1].replace('\\"', '"') if errors else None
