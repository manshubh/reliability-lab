# Observability

How to find out that something is wrong, who feels it, and why. This page is about reading a system from outside, and about the ways that numbers can mislead you.

![Animation: 13,527 real charges fall into histogram buckets. 13,523 land between 50 and 100 ms, and 4 between 100 and 250 ms. Prometheus only has these counts, so it assumes the charges are spread evenly over the bucket and reads a p99 of 99.5 ms, although the average was 52 ms. The number of charges over 100 ms is exact, because 100 ms is a bucket's edge.](histogram.gif)

## The ideas

### Metrics, logs and alerts answer different questions

- **Metrics** are numbers over time. They are cheap, so they are always on, and they show that something changed and when.
- **Logs** are lines about single events. They help to find out why.
- **Alerts** are rules on metrics that tell a person.

**In this lab:** Prometheus, Loki and Alertmanager, with Grafana to look at them. There is [an animation of how they fit together](../../../README.md#how-it-works), and [the details](../../observability.md).

### Measure where the user is

A service can report that all is well while users get errors from the thing in front of it. So measure at the front door first.

**In this lab:** the gateway counts and times every request, separately for browsing, placing an order and viewing one. Even that isn't enough on its own. In one outage no request failed, yet 433 orders finished late, so how long an order takes is measured too.

### Rate, errors, duration

For any service, three numbers go a long way: how many requests, how many fail, how long they take. Measure calls from the caller's side as well, because a service that is down can't report its own failures.

**In this lab:** every service has both sides. A call that got no answer is counted as `timeout` or `error`, kept apart because they mean different things: a timeout is a slow service, an error is usually one that isn't there ([`client.go`](../../../app/internal/telemetry/client.go)).

### A percentile is an estimate

"p99 = 99.5 ms" should mean that 99 of 100 requests were faster than that. But Prometheus doesn't keep each request. It counts how many fell into each bucket, and guesses the rest, as the animation shows.

**In this lab:** 250 ms and 500 ms, the limits we care about, are bucket edges ([`metrics.go`](../../../app/internal/telemetry/metrics.go)). So "how many were faster than 250 ms" is a count, not a guess.

### Keep labels few

Every combination of label values is a separate series to store. Label by order ID, and each order adds one forever.

**In this lab:** the label is the route's pattern, `/orders/{id}`, never the real path. A method nobody has heard of is counted as `other`, because clients choose it and could send anything.

### Give each request an ID

One order touches several services, each with its own logs. If each passes the same ID on, one search finds all its lines.

**In this lab:** the ID travels in the `traceparent` header, and every log line written for a request carries it as `trace_id` ([`logging.go`](../../../app/internal/telemetry/logging.go)).

### Start with symptoms, then look for causes

A page of a hundred graphs answers nothing. Ask "are users OK?" first, and "why not?" second.

**In this lab:** there is one dashboard for each question, [Journeys](http://localhost:3000/d/lab-journeys) and [Services](http://localhost:3000/d/lab-services).

## Try it

Place a few orders, then open Grafana's [Explore](http://localhost:3000/explore) (user `admin`, password from `make grafana-password`). With the Prometheus data source, look at the buckets behind the animation, and at the p99 made from them:

```promql
sum by (le) (http_server_request_duration_seconds_bucket{job="payments-sim", route="/charge"})
histogram_quantile(0.99, sum by (le) (http_server_request_duration_seconds_bucket{job="payments-sim", route="/charge"}))
```

Each bucket also counts everything in the smaller ones, so the numbers only ever go up. With the Loki data source, read the services' warnings. If there are none, stop the payments as on the [queues page](../queues/README.md#try-it), and the worker will complain:

```logql
{k8s_namespace_name="app"} | severity_text="WARN"
```

## Check yourself

1. The p99 of a service jumps from 99 ms to 175 ms. Did it get 76 ms slower?
2. Why count failed calls in the caller, and not only in the service that failed?
3. Why is an order's ID a bad label for a metric, but a good field in a log line?

### Answers

1. Perhaps not. With edges at 100 and 250 ms, it is enough that 2 of 100 requests go from 99 to 101 ms. The p99 is then read from the next bucket, halfway between its edges.
2. A service that is down, or can't be reached, counts nothing. The caller still knows that it got no answer.
3. Each label value makes a new series, kept for as long as the data is. A log line is stored once, whatever is in it.
