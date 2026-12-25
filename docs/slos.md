# What the lab promises

What does "it works" mean for a user? Each file in `reliability/slos/` holds one promise, a service level objective (SLO): a sentence first, then how it is checked. Each journey that a user takes has two, that it is answered and that it is answered fast, so that a broken one says which of the two went wrong. Both are measured at [the gateway](gateway.md).

One promise, `process-order-freshness`, is about what comes after. An order is accepted at once, and [charged and completed later](app.md), by a worker. If that stops, no request fails, and every other promise is kept. So this one is measured in the database, where every order is, and not by the worker, which can't report its own death.

The [dashboards](observability.md#dashboards) and the [alerts](#from-a-promise-to-an-alert) are made from these files, so after changing one, run `make dashboards alerts`, then `make up` to load them.

- `name`: the same as the file's.
- `journey`: the name of the journey's HTTPRoute in `app/deploy/base/routes.yaml`, and of its `journey` label in Prometheus. `process-order` has no route, as no request is made for it.
- `promise`: what users can count on, in words.
- `indicator`: which answers are good, out of which (or which orders).
  - `type: availability`: every answer counts, and all but the 5xx are good. A 4xx is good: the request was wrong, not the system. A request that the lab turns away with a 503 is bad: the user wasn't served.
  - `type: latency`: only the answers that aren't a 5xx count, and those that took less than `threshold_ms` are good. A failure is often the fastest answer there is: when no `api` pod is left, the gateway answers 503 at once, and with those counted, an outage would look like a very fast system. So a failure counts once, against availability, and in a total outage the latency SLO has nothing to measure.
  - `type: freshness`: only the orders placed at least `judged_after_seconds` ago count, and those that were completed within `threshold_seconds` are good. One that is completed later stays bad. The two numbers differ because a completion shows only once the database has committed it, for which the worker allows up to 10 seconds. Judged at 30 seconds, an order could be called late, and turn out to have been in time.
- `target_percent`: how many of those must be good, in percent. The targets are starting points, to be confirmed by measuring the lab under [the baseline load](running.md#the-baseline-load).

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

**An example.** Of the orders placed, 99.5% must be accepted, so 0.5% may fail. The fast alert's limit is then 14.4 × 0.5% = 7.2% of the requests, and the slow one's is 6 × 0.5% = 3%. With 6 orders a second, as [the baseline load](running.md#the-baseline-load) sends them:

| Orders that fail | Burn rate | The fast alert fires after | The slow one fires after |
| ---: | ---: | ---: | ---: |
| 100% | 200 | 10 s | 25 s |
| 20% | 40 | 45 s | 1 min 50 s |
| 10% | 20 | 1 min 30 s | 3 min 40 s |
| 4% | 8 | never | 9 min 5 s |
| 2.5% | 5 | never | never |

The times are Prometheus's own, worked out by its test tool for a system that never failed before. When an outage of a few minutes is over, the fast alert ends after 40 s and the slow one after 2 min 10 s. The last 15 s of that are on purpose (`keep_firing_for`). Alertmanager looks for changes every 10 s, and misses an alert that ends and comes back in between. Held for 15 s, an alert that hovers around its limit does that about a third as often.

What the alerts can't see:

- **A slow leak.** At the burn rate in the table's last row, a month's budget is gone in six days (in the lab, a day's in under five hours), and no alert says so. Production has a third one for that, with a window of days. In the lab, [a baseline run](running.md#did-the-lab-keep-its-promises) does: at its end, a burn rate of 0.1 is already too much.
- **A late order, before it is judged.** That takes 40 seconds, whatever happened to it. With no worker left, after a quarter of an hour of the baseline load, the fast alert fired after 62 seconds and the slow one after 92. After only a minute of traffic, the slow one came first, after 53: its 12 minutes were nearly empty.
- **An order that is gone.** The late orders are counted among those in the database. A failover [can lose the last ones](database.md), and an order that was lost is neither due nor late.
- **A handful of failures.** That is the price of the ten: a shop with one customer an hour never pages anybody, even if it turns away every one of them. There are too few to judge.
- **No traffic at all.** Then there is nothing to judge, and none of them fires. That includes a gateway that is gone, as it can't count the requests it never got. An alert that was ringing ends then too, although the trouble got worse. Only the users' side still shows it, and has [an alert of its own](#when-nobody-answers).

`make alerts` writes the rules to `reliability/alerts/slos.yaml`, in the form the cluster takes them, a `PrometheusRule`. For each SLO it has the share of bad answers in each window, from 0 to 1 (`slo:bad_ratio:rate30s`, `slo:bad_ratio:rate2m` and `slo:bad_ratio:rate12m`), and the two alerts, such as `PlaceOrderAvailabilityFastBurn`. The code is in `tools/slos`, and `make test` fails if the file isn't what the SLO files ask for. `make up` loads it, and waits until Prometheus runs it, which can take a minute.

Whether they fire when they should is tested without a cluster. `make test-alerts`, a part of `make test`, uses `promtool`, which comes with Prometheus and evaluates rules just as the server does. It plays the same stories to every SLO's rules, in a few seconds: 20 times the allowed errors, half of them, an outage and its end, a system that never failed, no traffic at all, one, nine and a dozen failures with no other request, a gateway pod that is replaced by another (for freshness, a database that fails over), and, for latency, an outage in which every answer is an error. A new SLO of a known journey gets these tests by itself. What promtool read is kept in `.cache/alerts/`.

Each alert has the labels `severity` (always `page`: users feel it now), `slo`, `journey` and `burn` (`fast` or `slow`), a summary that says what is wrong, and links to a runbook and to the Journeys dashboard.

## When nobody answers

`RequestsUnanswered` is written by hand, not by `make alerts`, and is the only alert that asks the users: k6, while [the baseline load](running.md#the-baseline-load) runs. It counts the requests that got no answer in 20 seconds, not even an error. It fires when they are more than 7.2% of all requests in the last 30 seconds and in the last 2 minutes, and at least ten: the limits of the fast alert in the example above.

- **An error doesn't count.** It is an answer, and has its alerts already. When `api` is gone, six of those ring, and a seventh would tell nobody anything new.
- **It comes late.** When requests are refused at once, it fires after 15 seconds. When they hang, it takes half a minute, as k6 waits for 20 seconds. In the recordings of two runs in which the gateway was gone, for 20 and for 60 seconds, it fires after 32 and 31. So an outage of 20 seconds is over by then, or nearly.
- **Without k6, it is silent,** whatever happens. A real shop has a small robot customer for this, which never sleeps. The lab has one only while a run lasts.
- **It needs the way into the lab.** k6 reports to Prometheus through the lab's control plane, so when that is gone, its reports are lost with its requests, and nothing rings.
- **A small journey can stay silent.** The share is that of all requests together, and `view-order` sends only 5% of them: if all of its requests go unanswered, and no others, nothing rings.

Its tests are in `tools/slos/tests/test_requests_unanswered.py`.

## When a promise is in danger

An alert tells somebody. How fast they look, and whom they get to help, depends on what users feel: [What a page and a ticket mean](policies/severity.md).

How often a promise may be broken is its error budget. [The error budget policy](policies/error-budget.md) says what happens as it is used up.
