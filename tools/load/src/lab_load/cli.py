"""Command line entry point: ``load run``, ``load open`` and ``load judge``."""

import argparse
import signal
import sys
import urllib.parse
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from lab_load import again, compare, counts, gateway, k6, lab, ran_on, recording, results, verdict
from lab_load.page import Page, annotate
from lab_load.prometheus import Prometheus
from lab_load.results import Run
from lab_load.verdict import Missing, Verdict
from lab_slos.files import Freshness, Slo, SloError, load


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="load", description="The lab under load.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser(
        "run",
        help="send a k6 script's traffic to the lab, compare what the users saw with what the "
        "gateway counted, judge the lab by its SLOs, and keep what Prometheus measured",
    )
    run.add_argument("script", metavar="SCRIPT", type=Path, help="the k6 script")
    run.add_argument("directory", metavar="DIR", type=Path, help="where the run's files go")
    run.add_argument("--minutes", metavar="N", required=True, help="how long to send traffic")
    run.add_argument("--slos", metavar="DIR", type=Path, required=True, help="the SLO files")
    run.add_argument(
        "--on-broken",
        metavar="fail|warn",
        default="fail",
        help="whether a broken promise fails the command (as it does by default), or only warns; "
        "whatever else goes wrong fails it in any case",
    )
    show = commands.add_parser("open", help="run a Prometheus that has what one kept from a run")
    show.add_argument(
        "directory", metavar="DIR", type=Path, help="a baseline run's folder, or an experiment's"
    )
    kept = commands.add_parser("judge", help="judge kept runs again, and print a row for each")
    kept.add_argument(
        "runs", metavar="RUN", type=Path, nargs="+", help="a run's folder, with baseline/ in it"
    )
    kept.add_argument("--slos", metavar="DIR", type=Path, required=True, help="the SLO files")
    args = parser.parse_args(argv)
    # Without this, a SIGTERM would end this process at once, and leave k6
    # sending. As an exception, it stops k6 on its way out, as Ctrl-C does. So
    # does a terminal that is closed (SIGHUP), but not one that nohup is for.
    signal.signal(signal.SIGTERM, _stop)
    if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        signal.signal(signal.SIGHUP, _stop)
    try:
        if args.command == "open":
            show_recording(args.directory)
        elif args.command == "judge":
            judge_again(args.runs, read_slos(args.slos))
        else:
            minutes, warn = whole_minutes(args.minutes), only_warns(args.on_broken)
            measure(args.script, args.directory, minutes, args.slos, warn)
    except lab.LoadError as error:
        print(f"error: {error}", file=sys.stderr)
        annotate("error", str(error))
        return 1
    except KeyboardInterrupt:
        print("error: stopped before the end", file=sys.stderr)
        return 130
    return 0


def _stop(*_: object) -> None:
    # Only once. uv passes a SIGTERM on, so when both are told to stop, this
    # gets two. The second would cut the clean-up short, and leave k6 sending.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    sys.exit("error: stopped before the end")


def whole_minutes(value: str) -> int:
    if not value.isdecimal() or int(value) == 0:
        raise lab.LoadError(f"MINUTES must be a whole number above 0, got {value!r}")
    return int(value)


def only_warns(on_broken: str) -> bool:
    if on_broken not in ("fail", "warn"):
        raise lab.LoadError(f"ON_BROKEN must be fail or warn, got {on_broken!r}")
    return on_broken == "warn"


def read_slos(directory: Path) -> list[Slo]:
    try:
        return load(directory)
    except SloError as error:
        raise lab.LoadError(str(error)) from None


def measure(script: Path, directory: Path, minutes: int, slo_files: Path, warn: bool) -> None:
    slos = read_slos(slo_files)
    limits_ms = counts.limits_ms(slos)
    address = lab.gateway()
    # Now, and not after half an hour, when the run would have been for nothing.
    prometheus = Prometheus(lab.prometheus())
    prometheus.check()
    directory.mkdir(parents=True, exist_ok=True)
    page = Page(directory / "summary.md")
    # If this run fails, an earlier one's must not pass for its own.
    (directory / recording.FILE).unlink(missing_ok=True)
    # Before the traffic, so that a run that dies half-way has it too.
    page.tell(ran_on.sentence(ran_on.write(directory / ran_on.FILE, minutes)))
    print(f"\nSending {script.stem} traffic to {address} for {minutes} min", flush=True)
    try:
        summary = k6.run(script, address, prometheus.address, limits_ms, minutes, directory)
    except lab.LoadError as error:
        page.end(f"no verdict: {error}")
        raise
    run = results.read(summary)
    # Each part is told as soon as it is known: whatever happens to the gateway's
    # side, the users' side is kept.
    page.tell(f"{results.table(run.journeys)}\n\nFrom {_utc(run.started)} to {_utc(run.ended)}.")
    failures = []
    problems = results.problems(run, minutes)
    if problems:
        listed = "\n".join(f"- {problem}" for problem in problems)
        page.tell(f"**Not valid: this says nothing about the lab.**\n\n{listed}")
        failures.append("the traffic wasn't sent as planned")
    try:
        counted = gateway.seen(prometheus, limits_ms, run)
        comparison = compare.page(run.journeys, counted, limits_ms)
    except lab.LoadError as error:
        comparison = f"**Missing: nobody knows what the gateway saw.** {error}"
        failures.append("the gateway's side is missing")
    page.tell(f"What the users saw, and what the gateway saw:\n\n{comparison}")
    # Above the verdict: a slow lab may have been a slow machine.
    try:
        used = ran_on.used(ran_on.use(prometheus, run))
    except lab.LoadError as error:
        used = f"Nobody knows how busy the machine was: {error}"
    page.tell(used)

    verdicts: list[Verdict | Missing] = []
    if failures:
        judged = f"No verdict on the lab: {', and '.join(failures)}."
    elif minutes == 1:
        judged = "No verdict on the lab: the first minute isn't judged, and there was no other."
    else:
        verdicts = [judge(prometheus, slo, run) for slo in slos]
        judged = verdict.page(verdicts, _a_minute(run, minutes), minutes)
        if slower := compare.slower_for_users(run.journeys, counted):
            judged += "\n\n" + compare.SLOWER.format(", ".join(slower))
    page.tell(f"Did the lab keep its promises?\n\n{judged}")

    # Whatever came out, above all when it was bad.
    try:
        size = recording.save(prometheus, directory / recording.FILE, since=run.prepared)
        page.tell(
            f"What Prometheus measured is in `{recording.FILE}`: {size}. Opened, it shows whatever "
            f"ended, such as a pod or an alert, for up to {recording.AFTERLIFE_SECONDS} s more."
        )
    except lab.LoadError as error:
        page.tell(f"**What Prometheus measured isn't kept.** {error}")
        failures.append("the recording is missing")
    print(f"\nWritten to {directory.resolve()}", flush=True)

    broken, unknown = verdict.broken(verdicts), verdict.unknown(verdicts)
    why = None
    if broken or unknown:
        why = "; ".join(filter(None, [broken, unknown, *failures]))
    elif failures:
        why = f"the measurement failed, not the lab: {', and '.join(failures)}"
    short = verdict.too_short(verdicts)
    page.end(why or short or "the lab kept its promises")
    # A broken promise is a result, and it can wait to be read. A run that knows
    # less than it should has none, and has to be started again.
    if why and not (warn and broken and not unknown and not failures):
        raise lab.LoadError(why)
    # It succeeds, but not because each promise was judged and kept.
    if said := why or short:
        print(f"warning: {said}", file=sys.stderr)
        annotate("warning", said)


def judge(prometheus: Prometheus, slo: Slo, run: Run) -> Verdict | Missing:
    if isinstance(slo.indicator, Freshness):
        after = slo.indicator.judged_after_seconds
        print(
            f"\nWaiting for the last orders: each is judged {after} s after it was placed.",
            flush=True,
        )
    return counts.judge(prometheus, slo, run)


def _a_minute(run: Run, minutes: int) -> dict[str, int]:
    """How many requests each journey sends in a minute, as planned."""
    planned = {journey.name: journey.planned // minutes for journey in run.journeys}
    # Nobody asks for this one: each order that is placed makes one to process.
    return {**planned, "process-order": planned["place-order"]}


def judge_again(runs: list[Path], slos: list[Slo]) -> None:
    rows = []
    # One after the other: promtool needs over 1 GB for a run of 30 minutes.
    for run in runs:
        print(f"Judging {run.name}", file=sys.stderr, flush=True)
        rows.append(again.judge(run, slos))
    print(again.table(rows, slos), flush=True)
    # A broken promise is what the table is for. A gap in it isn't.
    if gaps := [row.run for row in rows if row.gaps]:
        raise lab.LoadError(f"these runs couldn't be judged, or not in full: {', '.join(gaps)}")


def show_recording(directory: Path) -> None:
    # A baseline run's is one folder further down than an experiment's.
    baseline = directory / "baseline"
    run = again.kept(baseline) if baseline.is_dir() else None
    file = (baseline if run else directory) / recording.FILE
    if not file.is_file():
        raise lab.LoadError(f"there is no recording ({recording.FILE}) in {directory}")
    with recording.opened(file) as prometheus:
        # A baseline's goes on after its traffic, as the last orders are waited for.
        first, last = (run.prepared, run.ended) if run else (prometheus.first, prometheus.last)
        # Prometheus shows the last hour, in which nothing happened. This is the run.
        shown = {
            "g0.expr": "slo:bad_ratio:rate2m",
            "g0.tab": "graph",
            "g0.range_input": f"{last - first:.0f}s",
            "g0.end_input": f"{datetime.fromtimestamp(last, UTC):%Y-%m-%d %H:%M:%S}",
        }
        print(
            f"From {_utc(first)} to {_utc(last)}, until Ctrl-C:\n"
            f"http://{prometheus.address}/query?{urllib.parse.urlencode(shown)}",
            flush=True,
        )
        with suppress(KeyboardInterrupt):
            signal.pause()


def _utc(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")


if __name__ == "__main__":
    sys.exit(main())
