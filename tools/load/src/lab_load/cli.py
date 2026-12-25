"""Command line entry point: ``load SCRIPT DIR --minutes N --slos DIR``."""

import argparse
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path

from lab_load import compare, gateway, k6, lab, results
from lab_load.prometheus import Prometheus
from lab_slos.files import Latency, SloError, load


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="load",
        description="Send a k6 script's traffic to the lab, and compare what the users saw "
        "with what the gateway counted.",
    )
    parser.add_argument("script", metavar="SCRIPT", type=Path, help="the k6 script")
    parser.add_argument("directory", metavar="DIR", type=Path, help="where the run's files go")
    parser.add_argument("--minutes", metavar="N", required=True, help="how long to send traffic")
    parser.add_argument("--slos", metavar="DIR", type=Path, required=True, help="the SLO files")
    args = parser.parse_args(argv)
    # Without this, a SIGTERM would end this process at once, and leave k6
    # sending. As an exception, it stops k6 on its way out, as Ctrl-C does.
    signal.signal(signal.SIGTERM, _stop)
    try:
        measure(args.script, args.directory, whole_minutes(args.minutes), args.slos)
    except lab.LoadError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("error: stopped before the end, so there is no result", file=sys.stderr)
        return 130
    return 0


def _stop(*_: object) -> None:
    # Only once. uv passes a SIGTERM on, so when both are told to stop, this
    # gets two. The second would cut the clean-up short, and leave k6 sending.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    sys.exit("error: stopped before the end")


def whole_minutes(value: str) -> int:
    if not value.isdecimal() or int(value) == 0:
        raise lab.LoadError(f"MINUTES must be a whole number above 0, got {value!r}")
    return int(value)


def latency_limits(slos: Path) -> dict[str, int]:
    """How soon each journey must be answered, in milliseconds."""
    try:
        return {
            slo.journey: slo.indicator.threshold_ms
            for slo in load(slos)
            if isinstance(slo.indicator, Latency)
        }
    except SloError as error:
        raise lab.LoadError(str(error)) from None


def measure(script: Path, directory: Path, minutes: int, slos: Path) -> None:
    limits_ms = latency_limits(slos)
    address = lab.gateway()
    # Now, and not after half an hour, when the run would have been for nothing.
    prometheus = Prometheus(lab.prometheus())
    prometheus.check()
    directory.mkdir(parents=True, exist_ok=True)
    page = directory / "summary.md"
    # If this run fails, an earlier one's page must not pass for its result.
    page.unlink(missing_ok=True)
    print(f"Sending {script.stem} traffic to {address} for {minutes} min", flush=True)
    run = results.read(k6.run(script, address, prometheus.address, limits_ms, minutes, directory))
    # Each part is told as soon as it is known: whatever happens to the gateway's
    # side, the users' side is kept.
    _tell(page, f"{results.table(run.journeys)}\n\nFrom {_utc(run.started)} to {_utc(run.ended)}.")
    failures = []
    problems = results.problems(run, minutes)
    if problems:
        listed = "\n".join(f"- {problem}" for problem in problems)
        _tell(page, f"**Not valid: this says nothing about the lab.**\n\n{listed}")
        failures.append("the traffic wasn't sent as planned")
    try:
        counted = gateway.seen(prometheus, limits_ms, run)
        comparison = compare.page(run.journeys, counted, limits_ms)
    except lab.LoadError as error:
        comparison = f"**Missing: nobody knows what the gateway saw.** {error}"
        failures.append("the gateway's side is missing")
    _tell(page, f"What the users saw, and what the gateway saw:\n\n{comparison}")
    print(f"\nWritten to {directory.resolve()}", flush=True)
    if failures:
        raise lab.LoadError(f"the measurement failed, not the lab: {', and '.join(failures)}")


def _tell(page: Path, text: str) -> None:
    """Print a part of the result, and add it to the page."""
    print(f"\n{text}", flush=True)
    with page.open("a") as file:
        file.write(f"\n{text}\n")


def _utc(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")


if __name__ == "__main__":
    sys.exit(main())
