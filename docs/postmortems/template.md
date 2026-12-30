# Postmortem: <!-- title -->what broke, in a few words<!-- /title -->

<!-- about -->

A postmortem says what happened, who felt it, why, and what will change. [The error budget policy](../policies/error-budget.md) says when an incident needs one.

- **Copy this page** to `YYYY-MM-DD-what-broke.md`, next to it, and put your answers in the place of its questions. Where nobody knows, write that: it is an answer, too.
- **Look for causes, not for somebody to blame.** Whoever made a mistake did what seemed right with what they could see. So ask what they saw, and why nothing caught it. Name roles, not people.

`make report` does the first step for each experiment that failed, and fills in what was measured. What it can't know has the word **Open**, and needs a person.

<!--
For whoever changes this page: `make report` replaces what is between two comments
with the same name, such as those around the title. Everything else stays as it is
here, so a heading or a question is changed here and nowhere else.
-->

<!-- /about -->

## Summary

<!-- summary -->

- What was broken, from when to when?
- What should have happened, and what happened instead?
- How bad was it for users, [from SEV1 to SEV3](../policies/severity.md)?

<!-- /summary -->

## Impact

<!-- impact -->

- Which [journeys](../slos.md) suffered, and for how long?
- How many requests or orders went wrong, and out of how many?
- How much of the month's [error budget](../policies/error-budget.md) did it use, and how fast did it burn at its worst?

<!-- /impact -->

## Timeline

<!-- timeline -->

All times in UTC, the earliest first. What people saw and did belongs here as much as what the machines did.

| Time | Since it began | What happened |
| --- | --- | --- |
| 09:30:00 | 0 s | |

<!-- /timeline -->

## Detection

<!-- detection -->

- Which alert came first, and how long after it began? Or who noticed?
- Which alert should have come, and didn't?

<!-- /detection -->

- **Open:** Did anybody follow a runbook? Where did they get stuck?

## What we know

<!-- known -->

- What was measured, and what was the limit?
- What held, although it could have broken as well?
- What is missing, because nobody measured or kept it?

<!-- /known -->

## Cause

- **Open:** Why could this happen? Ask it of each answer again, until you get to something that can be changed. There is often more than one cause.
- **Open:** Why had nobody noticed it before?

## Lessons

- **Open:** What went well?
- **Open:** What went badly?
- **Open:** Where were we lucky?

## What will change

- **Open:** What would have prevented it? What would have shown it sooner? What would have made it hurt less?

| What | Who | Issue |
| --- | --- | --- |
| | | |

## Evidence

<!-- evidence -->

Links to whatever shows that this page is right: dashboards, logs, the change that broke it. A link that only you can open is no evidence.

<!-- /evidence -->
