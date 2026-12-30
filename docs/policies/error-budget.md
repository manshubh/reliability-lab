# The error budget policy

Nothing works every time, so each of the lab's [promises to its users](../slos.md) (SLOs) says how often it may be broken. That allowance is its **error budget**.

Take placing an order: 99.5% of orders must be accepted, so 0.5% may fail. At the 6 orders a second of [the baseline load](../running.md#the-baseline-load), a month has 15,552,000 orders, so 77,760 may fail. One minute in which every order fails costs 360 of them, 0.46% of the budget. After 216 such minutes, it is used up. The budgets of the other promises are worked out in the same way, from their own targets and rates.

This page says what happens as a budget is used up. It is decided now, while everybody is calm. On the day, the answer would always be "just this one release".

## What happens, and when

Each promise has its own budget, counted over a *lab month*: the last thirty nightly runs ([more below](#two-clocks-never-mixed)).

| Budget used | What happens |
| --- | --- |
| Under 50% | Normal work |
| 50 to 100% | Reliability work comes first, and every incident gets a postmortem |
| 100% or more | **Changes to `app/` stop.** Only those labelled `reliability` go in: fixes and reverts |

- **One is enough.** The most used budget decides. Users who can't order aren't helped by a catalog that works.
- **[A postmortem](../postmortems/template.md)** is a short text: what happened, who felt it, why, and what will change. It looks for causes, not for somebody to blame.
- **It ends by itself.** Bad nights drop out of the last thirty, and changes go in again once less than 100% is used.

**Why it blocks, and doesn't just warn.** There is always a release that can't wait, so a warning would be passed over just when it matters. Blocking has a price: finished work waits, perhaps for weeks, even if it had nothing to do with the failures.

## Exceptions

They are possible, for a security fix for example. Each is written down here before the change goes in, so that it can't become a silent habit.

| Date | Change | Who decided | Reason |
| --- | --- | --- | --- |

## Too little used is a signal too

A budget works in both directions. In a real shop, one that is hardly touched means that there was room for a bolder change, or that the target is too low and users could be promised more. In the lab, a low number says little: nothing can fail in the hours without a run.

## Two clocks, never mixed

A real shop runs all month. The lab runs for minutes at a time, so it shortens time, in two different ways.

**The alerts' clock runs 30 times faster.** In production, an alert for a bad outage commonly looks back [over an hour](https://sre.google/workbook/alerting-on-slos/). In the lab, an experiment would be over by then. So the lab's alert looks back over 2 minutes, a thirtieth. On this clock, a day in the lab stands for a month in production.

**The lab month skips time, and doesn't speed it up.** Each nightly run stands for one day. The failures of thirty runs are added up as they are, and compared with what a real month of 30 days would allow: the 77,760 above. That is 7.2 minutes in which every order fails, in each of the thirty runs. It is a lot, because the hours without a run count as hours without a failure. The runs need some of it, as they break things on purpose.

The same outage therefore reads differently. Say that every order fails for ten minutes:

- **In the lab month,** that is 3,600 orders, 4.6% of the budget.
- **On the alerts' clock,** ten minutes stand for five hours. An outage of 216 minutes, or 3.6 hours, already uses up a whole month's budget.

Both are right, because they answer different questions. The alerts ask: would somebody have been told in time? The policy asks: how much did users have to put up with? So never put a number from one next to a number from the other:

| Number | Where it belongs |
| --- | --- |
| 2 and 12 minutes, how far back the alerts for a [fast and a slow burn](severity.md#users-not-machines) look | The alerts' clock: 1 and 6 hours in production |
| 30 seconds, the fast burn's second, shorter look: is it still going on? | The alerts' clock, but not a thirtieth of production's 5 minutes: with a measurement every 5 seconds, 10 seconds would hold only two |
| 2 minutes, the slow burn's second, shorter look | The alerts' clock, but not a thirtieth of production's 30 minutes, which is 1 minute: the alert for a fast burn already looks back 2, so three windows serve both |
| The share of bad answers at which an alert fires | Neither: a share is the same on every clock |
| 30 runs, 15,552,000 orders, 77,760 failures, 360 a minute, 7.2 minutes a run | The lab month |
| 50% and 100% of the budget used | The lab month |
| 15 minutes, 30 minutes and an hour, in [What a page and a ticket mean](severity.md) | Neither: people need real minutes |

## A model that can't stop anything yet

An experiment breaks things on purpose, and its failures count all the same. They show what the system does to its users when a part breaks: a lab that hides the broken part from them spends nothing.

The nightly runs are on the [roadmap](../../README.md#roadmap) and aren't built. Until they are, there is no lab month to add up, so this policy can't stop a change yet. Nor does anything check a pull request against it.
