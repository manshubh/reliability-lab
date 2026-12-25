"""When a promise is kept, when it is broken, and when a run can't say."""

import pytest

from lab_load.verdict import (
    Answer,
    Count,
    Missing,
    Verdict,
    broken,
    minutes_needed,
    page,
    too_short,
    unknown,
    worst,
)
from lab_slos.files import Availability, Latency, Slo

ANSWERED = Slo("browse-availability", "browse", "It can be browsed.", Availability(), 99.5)
FAST = Slo("browse-latency", "browse", "It shows without a wait.", Latency(250), 99)


def answer(slo: Slo, bad: int, every: int) -> Answer:
    return Verdict(slo, Count("gateway", bad, every)).answer


# With the baseline load, in the 29 minutes of 30 that are judged.
@pytest.mark.parametrize(
    ("slo", "every", "affordable"),
    [
        (ANSWERED, 55_680, 27),
        (FAST, 55_680, 55),
        (ANSWERED, 10_440, 5),
        (FAST, 10_440, 10),
        (ANSWERED, 3_480, 1),
        (FAST, 3_480, 3),
    ],
)
def test_how_many_bad_answers_a_healthy_run_can_afford(
    slo: Slo, every: int, affordable: int
) -> None:
    assert answer(slo, 0, every) is Answer.KEPT
    assert answer(slo, affordable, every) is Answer.KEPT
    assert answer(slo, affordable + 1, every) is Answer.BROKEN


def test_a_burn_rate_of_exactly_a_tenth_is_too_much() -> None:
    # 0.05% of the answers, when 0.5% may be bad. In floating point, some of
    # these come out a little under 0.1.
    for bad in range(2, 200):
        assert answer(ANSWERED, bad, 2_000 * bad) is Answer.BROKEN
        assert answer(ANSWERED, bad, 2_000 * bad + 1) is Answer.KEPT
        assert answer(FAST, bad, 1_000 * bad) is Answer.BROKEN


@pytest.mark.parametrize(("slo", "enough"), [(ANSWERED, 2_001), (FAST, 1_001)])
def test_a_short_run_cannot_say(slo: Slo, enough: int) -> None:
    # One bad answer would be one too many, so none proves nothing.
    assert answer(slo, 0, enough - 1) is Answer.TOO_SHORT
    assert answer(slo, 0, enough) is Answer.KEPT
    assert answer(slo, 1, enough) is Answer.KEPT


def test_ten_bad_answers_are_enough_in_the_shortest_run() -> None:
    assert answer(ANSWERED, 9, 360) is Answer.TOO_SHORT
    assert answer(ANSWERED, 10, 360) is Answer.BROKEN
    assert answer(ANSWERED, 10, 10) is Answer.BROKEN


def test_nothing_to_judge_is_not_good_news() -> None:
    assert answer(FAST, 0, 0) is Answer.NO_DATA


@pytest.mark.parametrize(
    ("bad", "every", "rate"),
    [(1, 200, 1), (100, 100, 200), (2, 10_800, 0.037), (0, 5, 0), (0, 0, 0)],
)
def test_the_burn_rate(bad: int, every: int, rate: float) -> None:
    burn_rate = Verdict(ANSWERED, Count("gateway", bad, every)).burn_rate
    assert float(burn_rate) == pytest.approx(rate, abs=0.0005)


@pytest.mark.parametrize(
    ("gateway", "users", "worse", "says"),
    [
        # The gateway was away for 20 s, and counted no failure.
        ((0, 1_920), (66, 1_920), "users", Answer.BROKEN),
        # Its pods answered 503 to requests of somebody else's.
        ((40, 1_960), (0, 1_920), "gateway", Answer.BROKEN),
        # Both are broken: the higher burn rate.
        ((30, 1_920), (31, 1_920), "users", Answer.BROKEN),
        # It was away the whole time, so it has nothing to say. The users do.
        ((0, 0), (1_920, 1_920), "users", Answer.BROKEN),
        # Ten failures say more than nine that are a larger share.
        ((10, 1_100), (9, 900), "gateway", Answer.BROKEN),
        ((0, 0), (3, 1_920), "gateway", Answer.NO_DATA),
        ((0, 2_500), (0, 1_900), "users", Answer.TOO_SHORT),
        # On a good day, they agree.
        ((0, 2_500), (0, 2_500), "gateway", Answer.KEPT),
    ],
)
def test_the_worse_of_two_counts_decides(
    gateway: tuple[int, int], users: tuple[int, int], worse: str, says: Answer
) -> None:
    verdict = worst(ANSWERED, [Count("gateway", *gateway), Count("users", *users)])
    assert (verdict.count.by, verdict.answer) == (worse, says)


# 1,920 requests of browse in a minute, 360 of place-order and 120 of view-order.
@pytest.mark.parametrize(
    ("slo", "a_minute", "minutes"),
    [
        (ANSWERED, 1_920, 3),
        (FAST, 1_920, 2),
        (ANSWERED, 360, 7),
        (FAST, 360, 4),
        (ANSWERED, 120, 18),
        (FAST, 120, 10),
    ],
)
def test_how_long_a_run_must_be(slo: Slo, a_minute: int, minutes: int) -> None:
    assert minutes_needed(slo, a_minute) == minutes
    # The first minute isn't judged, and up to 5 s of the second.
    assert answer(slo, 1, (minutes - 1) * a_minute - 5 * a_minute // 60) is Answer.KEPT
    assert answer(slo, 0, (minutes - 2) * a_minute) in (Answer.TOO_SHORT, Answer.NO_DATA)


def shown(slo: Slo, bad: int, every: int, minutes: int = 2) -> str:
    text = page([Verdict(slo, Count("gateway", bad, every))], {"browse": 1_920}, minutes)
    [row] = [line for line in text.splitlines() if line.startswith("| browse")]
    return row


def test_each_answer_has_its_words() -> None:
    assert shown(FAST, 1, 1_920) == "| browse-latency | gateway | 1 | 1,920 | 0.052 | kept |"
    assert shown(FAST, 1_152, 1_920) == (
        "| browse-latency | gateway | 1,152 | 1,920 | 60.0 | **BROKEN** |"
    )
    assert shown(FAST, 0, 0) == "| browse-latency | gateway | 0 | 0 | - | **NO DATA** |"


def test_an_slo_that_could_not_be_read_hides_no_other() -> None:
    missed = Verdict(ANSWERED, Count("users", 66, 1_920))
    unread = Missing(FAST, "Prometheus couldn't read it.")
    text = page([unread, missed], {"browse": 1_920}, 2)
    assert "| browse-latency | - | - | - | - | **missing** |" in text
    assert "- **browse-latency is missing:** Prometheus couldn't read it." in text
    assert "| browse-availability | users | 66 | 1,920 | 6.8 | **BROKEN** |" in text
    assert unknown([unread, missed]) == "nobody can say (missing): browse-latency"
    assert broken([unread, missed]) == (
        "the lab broke its promises: browse-availability (burn rate 6.8)"
    )


def test_the_page_says_why_more_is_bad_here_than_in_the_alerts() -> None:
    text = page([Verdict(FAST, Count("gateway", 0, 1_920))], {}, 2)
    assert "each request without an answer: nobody closes a tab in this run" in text


def test_a_run_that_is_too_short_says_how_long_it_takes() -> None:
    assert shown(ANSWERED, 0, 1_900).endswith("| 0.000 | too short to say (try `MINUTES=3`) |")
    # In a long run, it isn't the length: nearly every request failed.
    assert shown(ANSWERED, 0, 1_900, minutes=30).endswith("| 0.000 | too short to say |")


def test_a_rate_is_never_rounded_up_to_the_limit() -> None:
    # 0.09999
    assert "| 0.099 | kept |" in shown(ANSWERED, 1, 2_001)
    assert "| 0.100 | **BROKEN** |" in shown(ANSWERED, 2, 4_000)


def test_in_one_line_what_is_broken_unknown_or_kept() -> None:
    kept = Verdict(FAST, Count("gateway", 0, 1_920))
    short = Verdict(ANSWERED, Count("gateway", 9, 1_920))
    missed = Verdict(ANSWERED, Count("users", 66, 1_920))
    silent = Verdict(FAST, Count("gateway", 0, 0))
    unread = Missing(ANSWERED, "Prometheus couldn't read it.")
    assert (broken([kept, short]), unknown([kept, short])) == (None, None)
    assert too_short([kept]) is None
    # Not that they were kept.
    assert too_short([kept, short]) == (
        "no promise was broken, but the run was too short to say for browse-availability"
    )
    assert broken([kept, missed]) == (
        "the lab broke its promises: browse-availability (burn rate 6.8)"
    )
    assert broken([silent, unread]) is None
    assert unknown([missed, kept]) is None
    assert unknown([silent, missed, unread]) == (
        "there is nothing to judge (NO DATA): browse-latency; "
        "nobody can say (missing): browse-availability"
    )
