# What the lab promises

What does "it works" mean for a user? Each file in `reliability/slos/` holds one promise, a service level objective (SLO): a sentence first, then how it is checked. Each journey that a user takes has two, that it is answered and that it is answered fast, so that a broken one says which of the two went wrong. Both are measured at [the gateway](gateway.md).

One promise, `process-order-freshness`, is about what comes after. An order is accepted at once, and [charged and completed later](app.md), by a worker. If that stops, no request fails, and every other promise is kept. So this one is measured in the database, where every order is, and not by the worker, which can't report its own death.

The [dashboards](observability.md#dashboards) and the [alerts](#from-a-promise-to-an-alert) are made from these files, and the names are in the experiments' schema, so after changing one, run `make dashboards alerts schemas`, then `make up` to load them.

- `name`: the same as the file's.
- `journey`: the name of the journey's HTTPRoute in `app/deploy/base/routes.yaml`, and of its `journey` label in Prometheus. `process-order` has no route, as no request is made for it.
- `promise`: what users can count on, in words.
- `indicator`: which answers are good, out of which (or which orders).
  - `type: availability`: every answer counts, and all but the 5xx are good. A 4xx is good: the request was wrong, not the system. A request that the lab turns away with a 503 is bad: the user wasn't served.
  - `type: latency`: only the answers that aren't a 5xx count, and those that took less than `threshold_ms` are good. A failure is often the fastest answer there is: when no `api` pod is left, the gateway answers 503 at once, and with those counted, an outage would look like a very fast system. So a failure counts once, against availability, and in a total outage the latency SLO has nothing to measure.
  - `type: freshness`: only the orders placed at least `judged_after_seconds` ago count, and those that were completed within `threshold_seconds` are good. One that is completed later stays bad. The two numbers differ because a completion shows only once the database has committed it, for which the worker allows up to 10 seconds. Judged at 30 seconds, an order could be called late, and turn out to have been in time.
- `target_percent`: how many of those must be good, in percent. [Twelve runs](#what-the-targets-rest-on) show how well the lab keeps them.

`make test` refuses a file that:

- has an unknown, missing or mistyped field, or another name than its SLO
- has a target over 99.7 or under 95, because [the fast alert](#from-a-promise-to-an-alert) couldn't work: on the quietest journey, a stricter target would make it fire for a handful of failures, and under about 93 it could never fire. A small number is a slip, such as 0.995 for 99.5
- names a journey that has no route, or, for freshness, another one than `process-order`
- has a threshold that isn't an edge of the gateway's histogram buckets (`platform/gateway/traefik-values.yaml`): the share of answers under an edge is exact, and under any other number it is a guess
- has other numbers for freshness than the query that counts the late orders (`platform/data/orders-db-queries.yaml`), or judges an order before it can be late
- promises what another file already does: the same journey, with the same type of indicator

To change the 30 or the 40 seconds of `process-order-freshness`, change the file and the query. `make test` then fails until the query's own tests (`app/internal/schema/late_orders_test.go`) have the new number too. Two copies of the 30 are compared with nothing: how long `make smoke` waits for its order (`app/deploy/smoke.sh`), and an edge of the worker's histogram (`app/cmd/worker/metrics.go`).

## From a promise to an alert

"Ring when more than 1% of the requests fail" is the obvious alert, and a poor one. It rings for a short bout of 2% as loudly as for an outage. And it stays silent when 0.9% fail for a whole month, although the promise is long broken by then: a target of 99.5% allows 0.5%.

That 0.5% is the **error budget**: the failures that the promise allows. What matters is how fast it is used up. The **burn rate** says so: the share of bad answers, divided by the share that is allowed. At a burn rate of 1, a month's budget lasts exactly a month. At 14.4, it is gone in two days.

So every SLO has two alerts, one for a budget that burns fast and one for a slower fire. In production, their long windows are usually 1 and 6 hours. An experiment here lasts minutes, so the lab's are 30 times shorter: a day in the lab stands for a month, and 10 seconds stand for 5 minutes.

| Alert | Fires above a burn rate of | Long window | Short window | Which uses, in the long window |
| --- | ---: | ---: | ---: | ---: |
| Fast burn | 14.4 | 2 min | 30 s | 2% of the budget |
| Slow burn | 6 | 12 min | 2 min | 5% of the budget |

The burn rate has to be above the limit in both windows. The long one says that it matters: a few failures hardly move it. The short one says that it is still happening, so the alert ends soon after the trouble does.

And the long window has to hold about ten bad answers. At night, or when nobody but you uses the lab, a single failure is a large share of all there is, and would get somebody out of bed. Under the baseline load this changes nothing: there, it takes about 17 failures in a row to fire an alert, on the journey with the fewest requests. It is about ten because Prometheus estimates the number. Of the first failures ever, five at once can be enough.

**The ten can be left over from before.** They are counted in the long window. So for 12 minutes after an incident, the slow alert has them already, and on a quiet lab a single failure rings it again. Tried: 8 minutes after an outage of 108 seconds, with nobody using the lab, one failed request rang it 6 seconds later, for 2 min 20 s. Under the baseline load it takes more than one, as a single failure is a small share there. The cure would be worse: with ten needed in the short window too, the slow alert would stay silent while 3% of the `view-order` requests fail. In 2 minutes, those are only 7.

**An example.** Of the orders placed, 99.5% must be accepted, so 0.5% may fail. The fast alert's limit is then 14.4 × 0.5% = 7.2% of the requests, and the slow one's is 6 × 0.5% = 3%. With 6 orders a second, as [the baseline load](running.md#the-baseline-load) sends them:

| Orders that fail | Burn rate | The fast alert fires after | The slow one fires after |
| ---: | ---: | ---: | ---: |
| 100% | 200 | 10 s | 25 s |
| 20% | 40 | 45 s | 1 min 50 s |
| 10% | 20 | 1 min 30 s | 3 min 40 s |
| 4% | 8 | never | 9 min 5 s |
| 2.5% | 5 | never | never |

The times are Prometheus's own, worked out by its test tool for a system that never failed before. When an outage of a few minutes is over, the fast alert ends after 40 s and the slow one after 2 min 10 s. The last 15 s of that are on purpose (`keep_firing_for`). Alertmanager looks for changes every 10 s, and misses an alert that ends and comes back in between. Held for 15 s, an alert that hovers around its limit does that about a third as often.

**On the lab,** a total outage rang after 19 seconds, not after 10. The faults below were made by hand on 24 and 25 December 2026, under the baseline load: a single try each, on a laptop, so the times are examples. The clock runs from the command that broke something, or repaired it, until [the alert sink](observability.md#alerts) had the alert, or its end.

| What broke | Fast alert after | Slow alert after | Fast one ended after | Slow one ended after |
| --- | ---: | ---: | ---: | ---: |
| `api` is gone, for 108 s | 19 s | 29 to 34 s | 50 s | 2 min 15 s to 2 min 21 s |
| `worker` is gone, for 97 s | 62 s | 92 s | 55 s | 2 min 24 s |
| `payments-sim` is gone, for 5 min | 75 s | 100 s | 64 s | 2 min 29 s |
| `payments-sim` refuses 45% of the charges, for 12 min | never | 9 min | | 1 min 50 s |
| `payments-sim` refuses 30% of the charges, for 14 min | never | never | | |
| The database fails over | never | never | | |
| The gateway is gone, for 60 s | 32 s ([an alert of its own](#when-nobody-answers)) | has none | 52 s | |

- **Without `api`,** every journey fails, so three fast alerts rang, and three slow ones.
- **A refused charge is tried again,** so few orders are late: one in 11 when 45% are refused, and one in 37 when 30% are. Those are burn rates of about 9 and 2.7.
- **The worker has changed since.** It tries a refused charge again within seconds, where it used to wait for 1, 16 and then 81 of them. And it stops calling a `payments-sim` that fails several charges in a row ([how](app.md#the-services)), so the three rows about it would look different today.
- **The failover** made 42 requests fail, at most 1.8% of a journey's in 2 minutes.
- **One alert rang for another reason.** When `payments-sim` was stopped, the laptop's disk happened to be slow for some minutes. So orders were slow to place, and `PlaceOrderLatencyFastBurn` rang too.

To try some of them, start `make baseline`, and take the commands at the end of the runbooks for [`api`](runbooks/BrowseAvailability.md#related-experiments), [`worker`](runbooks/ProcessOrderFreshness.md#related-experiments) and [the gateway](runbooks/RequestsUnanswered.md#related-experiments), or those that make [`payments-sim`](learning/queues/README.md#try-it) refuse every charge.

**Why not shorter windows, which ring sooner?** A healthy lab can't tell: in [the twelve runs](#what-the-targets-rest-on), no alert would have fired with windows of a quarter, half or twice the size either. Recordings of faults can. With a quarter of the size, the failover in the table would have paged somebody, although it was over by itself within seconds. With half the size, a slower one would have, of almost 6 seconds. With these windows, neither did. The price is paid in a slow fire: when one order in 11 is late, the slow alert takes 9 minutes, and with half the size it would take 5. The recordings of the faults aren't published, so this and the times in the table can't be checked, only tried again.

What the alerts can't see:

- **A slow leak.** At a burn rate of 5, as in the example's last row, a month's budget is gone in six days (in the lab, a day's in under five hours), and no alert says so. Production has a third one for that, with a window of days. In the lab, [a baseline run](running.md#did-the-lab-keep-its-promises) does: at its end, a burn rate of 0.1 is already too much. When `payments-sim` refused 30% of the charges for 14 minutes, no alert rang, but the run was judged broken, at a burn rate of 2.0: 137 of 6,798 orders were late.
- **A late order, before it is judged.** That takes 40 seconds, whatever happened to it, so no alert about late orders can come sooner. After only a minute of traffic, the slow one came first when the worker was gone, after 53 seconds: its 12 minutes were nearly empty.
- **An order that is gone.** The late orders are counted among those in the database. A failover [can lose the last ones](database.md), and an order that was lost is neither due nor late.
- **A handful of failures.** That is the price of the ten: a shop with one customer an hour never pages anybody, even if it turns away every one of them. There are too few to judge.
- **No traffic at all.** Then there is nothing to judge, and none of them fires. That includes a gateway that is gone, as it can't count the requests it never got. An alert that was ringing ends then too, although the trouble got worse. Only the users' side still shows it, and has [an alert of its own](#when-nobody-answers).

`make alerts` writes the rules to `reliability/alerts/slos.yaml`, in the form the cluster takes them, a `PrometheusRule`. For each SLO it has the share of bad answers in each window, from 0 to 1 (`slo:bad_ratio:rate30s`, `slo:bad_ratio:rate2m` and `slo:bad_ratio:rate12m`), and the two alerts, such as `PlaceOrderAvailabilityFastBurn`. The code is in `tools/slos`, and `make test` fails if the file isn't what the SLO files ask for. `make up` loads it, and waits until Prometheus runs it, which can take a minute.

Whether they fire when they should is tested without a cluster. `make test-alerts`, a part of `make test`, uses `promtool`, which comes with Prometheus and evaluates rules just as the server does. It plays the same stories to every SLO's rules, in a few seconds: 20 times the allowed errors, half of them, an outage and its end, a system that never failed, no traffic at all, one, nine and a dozen failures with no other request, a gateway pod that is replaced by another (for freshness, a database that fails over), and, for latency, an outage in which every answer is an error. A new SLO of a known journey gets these tests by itself. What promtool read is kept in `.cache/alerts/`.

Each alert has the labels `severity` (always `page`: users feel it now), `slo`, `journey` and `burn` (`fast` or `slow`), a summary that says what is wrong, and links to a runbook and to the Journeys dashboard.

## When nobody answers

`RequestsUnanswered` is written by hand, not by `make alerts`, and is the only alert that asks the users: k6, while [the baseline load](running.md#the-baseline-load) runs. It counts the requests that got no answer in 20 seconds, not even an error. It fires when they are more than 7.2% of all requests in the last 30 seconds and in the last 2 minutes, and at least ten: the limits of the fast alert in the example above.

- **An error doesn't count.** It is an answer, and has its alerts already. When `api` is gone, six of those ring, and a seventh would tell nobody anything new.
- **It comes late.** When requests are refused at once, it fires after 15 seconds. When they hang, it takes half a minute, as k6 waits for 20 seconds. In the recordings of two runs in which the gateway was gone, for 20 and for 60 seconds, it fires after 32 and 31, and on the lab, it did after 32. So an outage of 20 seconds is over by then, or nearly.
- **Without k6, it is silent,** whatever happens. A real shop has a small robot customer for this, which never sleeps. The lab has one only while a run lasts.
- **It needs the way into the lab.** k6 reports to Prometheus through the lab's control plane, so when that is gone, its reports are lost with its requests, and nothing rings.
- **A small journey can stay silent.** The share is that of all requests together, and `view-order` sends only 5% of them: if all of its requests go unanswered, and no others, nothing rings.

Its tests are in `tools/slos/tests/test_requests_unanswered.py`.

## What the targets rest on

99.5% isn't a measurement. It was chosen, like the other targets, as this shop has no real users to ask. The alerts set a limit: above 99.7%, they couldn't work. What can be measured is whether the lab keeps its promises, and with how much room.

So on the evening of 25 December 2026 (UTC), the lab was built twelve times from commit `8057230`, and had [the baseline load](running.md#the-baseline-load) for 30 minutes each time: ten times on GitHub's runners, five of them x64 and five arm64, and twice on a laptop. A healthy run may use up only a tenth of what a promise allows, which is a burn rate of 0.1.

**Eleven of the twelve runs kept all seven promises. The twelfth, `mac-1` on the laptop, broke one.** 4 of its 3,477 `view-order` answers took over 250 ms. The target of 99% allows 34 of them, and a tenth of that is 3. Two more promises were close, at burn rates of 0.095 and 0.086, and one order failed. None of the 15 alerts fired in any run.

All slow answers of that run came in two short pauses, 14 seconds apart. The first began a second after the laptop's dark screen was woken, and between the two, the screen went off and was woken again. So the laptop, and not the lab, is the likely cause. For that run, it isn't proved, but a test on the same laptop has since shown that it can be: at each of six wakes, Docker's virtual machine stood still for 0.3 to 0.5 seconds. That is why [the screen now stays on](running.md#the-baseline-load) while traffic runs.

The run counts all the same. The rule, fixed before the first one, was that a lab counts if it got its traffic, and is replaced if it never got any. None had to be, and no other run of 30 minutes was made from this commit.

| Promise | Target | Judged | Bad | Highest burn rate on GitHub | Highest burn rate on the laptop |
| --- | ---: | ---: | ---: | ---: | ---: |
| `browse-availability` | 99.5% | 667,293 | 0 | 0.000 | 0.000 |
| `browse-latency` | 99% | 667,293 | 54 | 0.001 | 0.095 |
| `place-order-availability` | 99.5% | 125,098 | 1 | 0.000 | 0.019 |
| `place-order-latency` | 99% | 125,114 | 9 | 0.000 | 0.086 |
| `process-order-freshness` | 99% | 124,848 | 0 | 0.000 | 0.000 |
| `view-order-availability` | 99.5% | 41,695 | 0 | 0.000 | 0.000 |
| `view-order-latency` | 99% | 41,695 | 5 | 0.000 | **0.115** |

"Judged" are the answers or orders of all twelve runs, without [each first minute](running.md#did-the-lab-keep-its-promises). Burn rates are rounded down, as on the runs' own pages. `place-order` has two totals because failures are counted by the gateway and by the users, and the worse count is taken: in `mac-1`, that was the users', with 16 orders fewer.

| Run | Processor | Busy cores | Slowest answer | Highest burn rate |
| --- | --- | ---: | ---: | ---: |
| x64-1 | AMD EPYC 9V74 (Azure) | 0.61 | 398 ms | 0.000 |
| x64-2 | Intel Xeon Platinum 8573C (Azure) | 0.59 | 80 ms | 0.000 |
| x64-3 | Intel Xeon Platinum 8573C (Azure) | 0.62 | 130 ms | 0.000 |
| x64-4 | AMD EPYC 9V74 (Azure) | 0.56 | 469 ms | 0.000 |
| x64-5 | Intel Xeon 6975P-C (AWS) | 0.44 | 24 ms | 0.000 |
| arm64-1 | Neoverse-N2 (Azure) | 0.54 | 74 ms | 0.000 |
| arm64-2 | Neoverse-N2 (Azure) | 0.53 | 65 ms | 0.000 |
| arm64-3 | Neoverse-N2 (Azure) | 0.70 | 256 ms | 0.001 |
| arm64-4 | Neoverse-N2 (Azure) | 0.63 | 75 ms | 0.000 |
| arm64-5 | Neoverse-N2 (Azure) | 0.58 | 90 ms | 0.000 |
| mac-1 | Apple M5 | 0.52 | 2,240 ms | **0.115** |
| mac-2 | Apple M5 | 0.52 | 320 ms | 0.028 |

Busy cores are [averages of the whole machine](running.md#what-it-ran-on). On the laptop, the load generator isn't in them.

### How much room is left

- **The alerts** had plenty. They look at the burn rate of some minutes, not of the whole run. The fast ones fire above 14.4, and came to 1.75 at most. The slow ones fire above 6, and came to 0.28. Both were in `mac-1`: on GitHub, it was 0.03 and 0.01. No request went [without any answer](#when-nobody-answers).
- **Reading is much faster than promised.** On GitHub, `browse` and `view-order` would have kept a limit of 25 ms, too, instead of 250.
- **Placing an order isn't.** With 250 ms instead of 500, one of the ten runs on GitHub, `x64-4`, would have broken the promise: 11 of its orders took longer, and 10 are a tenth of what is allowed. There and on `x64-1`, the databases waited longer for the disk than on the other eight, and so did the orders.

The targets stay as they are, although one run of twelve missed one. A target says what users need, not what a machine can do on a good day. And on GitHub's runners, where the lab is meant to run, all ten kept them with room to spare. That room is for [the experiments](../README.md#roadmap), which will break things on purpose.

### What twelve runs prove, and what they don't

Not one `view-order` request failed, but that doesn't mean that none can. If none of n requests fails, the true share of failures is under 3/n, with a confidence of 95% ([the rule of three](https://en.wikipedia.org/wiki/Rule_of_three_(statistics))). In one run, about 3,480 of them are judged, so up to 0.086% could still fail: a burn rate of 0.17, which is too much. The 41,695 of all twelve bring it down to 0.014.

This is true for failures that come one by one. Real ones come in bunches, as on the laptop. While a lab stands still, every journey is slow, so the limit for speed leaves a run about 1.7 seconds of that: 0.1% of its 29 judged minutes. Two short pauses used them up. So the runs show how the lab does under this traffic when nobody breaks anything. They say little about a bad day, and nothing about a whole month or ten times as many users.

### Judge them yourself

[A release on GitHub](https://github.com/manshubh/reliability-lab/releases/tag/baselines-2026-12) has all twelve: each run's page, its commit and machine, what k6 counted, and [what Prometheus measured](running.md#what-prometheus-measured-kept). It is locked: nobody can change its files any more. To judge them again, you need `make tools` and GitHub's own tool, `gh`, but no lab:

```sh
gh release download baselines-2026-12 --repo manshubh/reliability-lab --dir evidence/baselines
(cd evidence/baselines && shasum -a 256 -c SHA256SUMS && for f in *.tar.gz; do tar xzf "$f"; done)
make judge-baselines RUNS="evidence/baselines/*64-? evidence/baselines/mac-?"
```

The last command prints [a row for each run](running.md#kept-runs-side-by-side), judged by the targets in your `reliability/slos`.

## When a promise is in danger

An alert tells somebody. How fast they look, and whom they get to help, depends on what users feel: [What a page and a ticket mean](policies/severity.md).

How often a promise may be broken is its error budget. [The error budget policy](policies/error-budget.md) says what happens as it is used up.
