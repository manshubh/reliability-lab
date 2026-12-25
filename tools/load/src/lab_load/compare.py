"""The two accounts of a run next to each other: the users', and the gateway's."""

from collections.abc import Mapping, Sequence

from lab_load.results import Journey, Seen

# The users are further away than the gateway, so a few more of their requests
# are late, even on a good day. One point is another matter: it is all that a
# target of 99% allows.
POINTS_OF_NOTE = 1

AGREED = "The two agree on every request, every 5xx answer and every request without an answer."
# The numbers can't tell which it was, so all of them are named.
DIFFERENT = """\
**The two differ, where the gap is bold.** That can mean:

- The gateway was down, or out of reach. It can't count a request that never reached it. \
"No answer", to the gateway, is a user who had left before it could answer.
- One of its pods died, with the requests it was answering, and with what it had counted since \
Prometheus last read it. It does so every 5 seconds.
- Somebody else used the lab as well, if the gateway counted more.
- Requests waited on their way, or this machine was too busy to time them well, if fewer were \
in time for the users."""

# For the end of the verdict, which would read as if all had been well.
SLOWER = """\
**It was slower for the users than for the gateway: {}.** Latency is judged by the gateway's \
count alone, so that isn't in the verdict. See the bold gaps "in time" above, and what they can \
mean."""


def page(
    journeys: Sequence[Journey], gateway: Mapping[str, Seen], limits_ms: Mapping[str, int]
) -> str:
    rows = []
    for j in journeys:
        users, counted = j.seen, gateway[j.name]
        rows += [
            _row(j.name, "requests", users.requests, counted.requests),
            _row(j.name, "5xx answers", users.errors, counted.errors),
            _row(j.name, "no answer", users.unanswered, counted.unanswered),
            _row_of_shares(j.name, limits_ms[j.name], users, counted),
        ]
    return "\n".join(
        [
            "| Journey | | Users | Gateway | Gap |",
            "| --- | --- | ---: | ---: | ---: |",
            *rows,
            "",
            DIFFERENT if any("**" in row for row in rows) else AGREED,
        ]
    )


def slower_for_users(journeys: Sequence[Journey], gateway: Mapping[str, Seen]) -> list[str]:
    """The journeys in which clearly fewer answers were in time for the users."""
    gaps = {j.name: _points(j.seen, gateway[j.name]) for j in journeys}
    return [name for name, points in gaps.items() if points and points <= -POINTS_OF_NOTE]


def _row(journey: str, what: str, users: int, gateway: int) -> str:
    gap = users - gateway
    return f"| {journey} | {what} | {users:,} | {gateway:,} | {f'**{gap:+,}**' if gap else 0} |"


def _row_of_shares(journey: str, limit_ms: int, users: Seen, gateway: Seen) -> str:
    gap = ""
    points = _points(users, gateway)
    if points is not None:
        gap = f"{points:+.2f}" if points else "0"
        if abs(points) >= POINTS_OF_NOTE:
            gap = f"**{gap}**"
    shares = " | ".join(f"{_percent(s):.2f}%" if s.served else "-" for s in (users, gateway))
    return f"| {journey} | in time ({limit_ms} ms) | {shares} | {gap} |"


def _points(users: Seen, gateway: Seen) -> float | None:
    """The gap between the two shares in time, or None when one side served nobody."""
    if not users.served or not gateway.served:
        return None
    return round(_percent(users) - _percent(gateway), 2)


def _percent(side: Seen) -> float:
    # Rounded down, so that 100% is all of them.
    return side.in_time * 10_000 // side.served / 100
