"""The same traffic as in k6.py, for as long as somebody needs it.

A game day doesn't know how long it takes. So k6 runs in the background, with
more time than it needs, and is stopped once the last question about the lab has
its answer.
"""

import subprocess
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path

from lab_load import k6, results
from lab_load.prometheus import Prometheus

# How long k6 gets to write its summary. It takes about a second.
_STOP_SECONDS = 20
# k6 sends its numbers every 5 s. After this long without any, it is gone.
_GONE_SECONDS = 12
# Waits until the pipe that it reads from is closed. The system closes it however
# the process at the other end goes, kill -9 included. The number of a process is
# given away again once it is gone, so the guard looks whose it is before it kills.
_GUARD = """\
read -r _
case "$(/bin/ps -ww -o args= -p "$1")" in *"SUMMARY=$2"*) kill -9 "$1" ;; esac
"""


class Traffic:
    """k6 at work, or what it left behind."""

    def __init__(self, process: subprocess.Popen[bytes], minutes: int, directory: Path) -> None:
        self._process = process
        self._minutes = minutes
        self._directory = directory
        # Why it ended before it was told to.
        self._ended_early: str | None = None

    def trouble(self) -> str | None:
        """Why there is no traffic any more, or None while k6 runs."""
        code = self._process.poll()
        if code is None:
            return None
        why = k6.last_error(self._directory) or f"exit code {code}"
        return f"k6 has ended, and with it the traffic: {why}"

    def stop(self) -> None:
        self._ended_early = self.trouble()
        self._process.terminate()
        try:
            with suppress(subprocess.TimeoutExpired):
                self._process.wait(_STOP_SECONDS)
        finally:
            # On one that has finished, this does nothing.
            self._process.kill()
            self._process.wait()

    def problems(self) -> list[str]:
        """Why the traffic wasn't as planned, once it is over. Valid traffic has no problems."""
        if self._ended_early:
            return [self._ended_early]
        try:
            run = results.read(self._directory / k6.SUMMARY)
        except OSError, ValueError, KeyError:
            # It writes one even when it is stopped, but without times if that
            # was before the traffic began.
            return ["k6 left no result. It was stopped before its traffic began, or was killed"]
        # k6 planned for all of its minutes. Only this share of them was due.
        due = (run.ended - run.started) / (self._minutes * 60)
        journeys = [replace(j, planned=int(j.planned * due)) for j in run.journeys]
        return results.problems(replace(run, journeys=journeys), self._minutes)


@contextmanager
def flowing(
    script: Path,
    gateway: str,
    prometheus: Prometheus,
    limits_ms: Mapping[str, int],
    minutes: int,
    directory: Path,
) -> Iterator[Traffic]:
    """Send the script's traffic for as long as the block runs, and leave no k6 behind.

    `minutes` is only the most that there can be. A higher number costs nothing:
    all that k6 sets aside beforehand is the virtual users. Its traffic begins
    some 16 s after the block does, once the orders to view are placed.

    A k6 that ends in the middle raises nothing here. Whoever needs the traffic
    asks for `trouble`.
    """
    _wait_until_alone(prometheus)
    process = k6.start(
        script, gateway, prometheus.address, limits_ms, minutes, directory, background=True
    )
    traffic, guard = Traffic(process, minutes, directory), None
    try:
        guard = subprocess.Popen(
            ["/bin/sh", "-c", _GUARD, "guard", str(process.pid), str(directory / k6.SUMMARY)],
            stdin=subprocess.PIPE,
            # Whoever reads what this command prints must not wait for the guard's end.
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            process_group=0,
        )
        yield traffic
    finally:
        traffic.stop()
        # Last: this process can still be killed while it waits for k6.
        if guard:
            guard.kill()
            guard.communicate()


def _wait_until_alone(prometheus: Prometheus) -> None:
    """Two k6 would write into the same series, and nobody could tell their users apart."""
    lately = f'timestamp(vus_max{{job="k6"}}) > time() - {_GONE_SECONDS}'
    prometheus.wait_until(
        lambda: not prometheus.latest(lately),
        "another k6 sends this lab its traffic. Wait for the end of that 'make baseline' or game "
        "day. If there is none, k6 was left behind: 'pgrep -fl baseline.js' finds it.",
        due=time.time(),
    )
