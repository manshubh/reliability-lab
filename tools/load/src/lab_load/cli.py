"""Command line entry point: ``load SCRIPT DIR --minutes N``."""

import argparse
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path

from lab_load import k6, lab, results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="load", description="Send a k6 script's traffic to the lab and check it was all sent."
    )
    parser.add_argument("script", metavar="SCRIPT", type=Path, help="the k6 script")
    parser.add_argument("directory", metavar="DIR", type=Path, help="where the run's files go")
    parser.add_argument("--minutes", metavar="N", required=True, help="how long to send traffic")
    args = parser.parse_args(argv)
    # Without this, a SIGTERM would end this process at once, and leave k6
    # sending. As an exception, it stops k6 on its way out, as Ctrl-C does.
    signal.signal(signal.SIGTERM, _stop)
    try:
        measure(args.script, args.directory, whole_minutes(args.minutes))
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


def measure(script: Path, directory: Path, minutes: int) -> None:
    gateway = lab.gateway()
    prometheus = lab.prometheus()
    directory.mkdir(parents=True, exist_ok=True)
    page = directory / "summary.md"
    # If this run fails, an earlier one's page must not pass for its result.
    page.unlink(missing_ok=True)
    print(f"Sending {script.stem} traffic to {gateway} for {minutes} min", flush=True)
    started = _now()
    journeys = results.read(k6.run(script, gateway, prometheus, minutes, directory))
    text = f"{results.table(journeys)}\n\nFrom {started} to {_now()}.\n"
    problems = results.problems(journeys)
    if problems:
        text += "\n**Not valid: this says nothing about the lab.**\n\n"
        text += "".join(f"- {problem}\n" for problem in problems)
    page.write_text(text)
    print(f"\n{text}\nWritten to {directory.resolve()}", flush=True)
    if problems:
        raise lab.LoadError(
            "the measurement failed, not the lab: the traffic wasn't sent as planned"
        )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


if __name__ == "__main__":
    sys.exit(main())
