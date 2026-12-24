# What the lab promises

What does "it works" mean for a user? Each file in `reliability/slos/` holds one promise, a service level objective (SLO): a sentence first, then how it is checked. Every journey has two, that it is answered and that it is answered fast, so that a broken one says which of the two went wrong. Both are measured at [the gateway](gateway.md). The [dashboards](observability.md#dashboards) read their limits from these files, so after changing a threshold, run `make dashboards`.

- `name`: the same as the file's.
- `journey`: the name of the journey's HTTPRoute in `app/deploy/base/routes.yaml`, and of its `journey` label in Prometheus.
- `promise`: what users can count on, in words.
- `indicator`: which answers are good, out of which.
  - `type: availability`: every answer counts, and all but the 5xx are good. A 4xx is good: the request was wrong, not the system. A request that the lab turns away with a 503 is bad: the user wasn't served.
  - `type: latency`: only the answers that aren't a 5xx count, and those that took less than `threshold_ms` are good. A failure is often the fastest answer there is: when no `api` pod is left, the gateway answers 503 at once, and with those counted, an outage would look like a very fast system. So a failure counts once, against availability, and in a total outage the latency SLO has nothing to measure.
- `target_percent`: how many of those answers must be good, in percent. The targets are starting points, to be confirmed by measuring the lab under [the baseline load](running.md#the-baseline-load).

`make test` refuses a file that:

- has an unknown, missing or mistyped field, or another name than its SLO
- has a target of 100, which allows no failure at all and which nothing can keep, or one below 50, which is a slip, such as 0.995 for 99.5
- names a journey that has no route
- has a threshold that isn't an edge of the gateway's histogram buckets (`platform/gateway/traefik-values.yaml`): the share of answers under an edge is exact, and under any other number it is a guess
- promises what another file already does: the same journey, with the same type of indicator
