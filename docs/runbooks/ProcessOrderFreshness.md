# ProcessOrderFreshness

`ProcessOrderFreshnessFastBurn` is [SEV2](../policies/severity.md), `ProcessOrderFreshnessSlowBurn` is [SEV2](../policies/severity.md), and both have the label `page`. See [the promise](../../reliability/slos/process-order-freshness.yaml) and [the rules](../../reliability/alerts/slos.yaml).

## What it means

Orders are accepted, but too many aren't charged and completed in time. No request fails. Fast burn: a large share is late now. Slow burn: a smaller share has been late for minutes.

**The alert comes late, and so does its end.** An order is judged 40 seconds after it was placed ([why](../app.md#the-schema-and-the-queue)). So after the repair, the count of late orders climbs on until the waiting ones are done, and for up to 20 seconds more. In two trials, the alert for a fast burn rang on for about a minute after the repair, and the one for a slow burn for about 2 minutes and 20 seconds. That doesn't mean that the repair failed.

## Who is affected

Everyone who placed an order since the trouble began: it stays `pending`. Everything else works. If it doesn't, another alert rings too: follow that one first.

## First checks

If no line of a check fits, go on to the next one. Grafana's user is `admin`, and `make grafana-password` prints the password. Queries go into Prometheus, on <http://localhost:9090>.

1. **Is the worker there, and since when?** `SINCE` is when its version or a setting last changed, in UTC (`date -u`).

```sh
kubectl --context kind-lab --namespace app get deployments --output custom-columns='NAME:.metadata.name,WANTED:.spec.replicas,READY:.status.readyReplicas,SINCE:.status.conditions[?(@.type=="Progressing")].lastUpdateTime'
```

- `worker` or `payments-sim` has `WANTED` 0: step 1.
- `SINCE` of `worker` or `payments-sim` is about when the trouble began: step 2. Minutes later: that was somebody's repair, go on.

2. **What does payments-sim answer the worker?**

```promql
sum by (code) (rate(http_client_requests_total{peer="payments-sim"}[1m]))
```

- `503`, `timeout` or `error`, and hardly any `200`: it refuses, is too slow, or can't be reached. The numbers may be tiny, as a worker that has seen several failures in a row calls it only every 10 seconds or so. No step here helps: get its owner. It stands for the payment provider.
- `503`, `timeout` or `error`, and many `200`: only some charges fail. Get its owner, too. Meanwhile, `avg_over_time(circuit_breaker_state{state="open"}[2m])` says for which part of the last 2 minutes each worker called nobody. If it is `0.25` or more, the worker holds back too many orders that could be charged: step 5.
- Only `200`, or no line: look at "Pending orders" on [Journeys](http://localhost:3000/d/lab-journeys). If it falls, or is near 0, the trouble is over, and only the end of the alert is late. If not, go on.

3. **Does a session block the database?** Look three times, as a lock can come and go.

```sh
kubectl --context kind-lab --namespace app exec service/orders-db-rw --container postgres -- psql orders -c "
  SELECT b.pid, b.state, left(b.query, 60) AS query, count(*) AS blocks
  FROM pg_stat_activity w JOIN pg_stat_activity b ON b.pid = ANY (pg_blocking_pids(w.pid))
  WHERE pg_blocking_pids(b.pid) = '{}' GROUP BY 1, 2, 3"
```

- A row: step 3.
- `(0 rows)`: no lock. Step 4. A slow query, or a database out of connections, doesn't show here.
- An error, at once or after a minute: the primary doesn't answer. Follow [BrowseAvailability](BrowseAvailability.md), step 5.

## Mitigation

Do only the step that a check sent you to. Look whether it worked before you try another.

1. **Bring the pods back.**

```sh
kubectl --context kind-lab --namespace app scale deployment/worker --replicas=2
kubectl --context kind-lab --namespace app scale deployment/payments-sim --replicas=1
```

2. **Undo the change, once.** Name what changed: `deployment/worker`, or both. A restarted payments-sim has forgotten its charges: an order that was charged but not completed is charged again. If it doesn't help, go on: a second undo brings the change back.

```sh
kubectl --context kind-lab --namespace app rollout undo deployment/payments-sim
```

3. **End the session that blocks.** What it hadn't committed is undone, so a migration has to run again. Then repeat check 3.

```sh
kubectl --context kind-lab --namespace app exec service/orders-db-rw --container postgres -- psql orders -c "
  SELECT pid, pg_terminate_backend(pid) AS ended FROM pg_stat_activity
  WHERE pid IN (SELECT unnest(pg_blocking_pids(pid)) FROM pg_stat_activity) AND pg_blocking_pids(pid) = '{}'"
```

4. **Add workers,** if those there hang or can't keep up.

```sh
kubectl --context kind-lab --namespace app scale deployment/worker --replicas=4
```

5. **Charge without the circuit breaker,** but only while payments-sim answers a good part of the charges. The workers restart for it. Then look whether "Pending orders" falls.

```sh
kubectl --context kind-lab --namespace app set env deployment/worker BREAKER=off
```

Don't leave it off. Without it, an outage uses up the attempts of the waiting orders, and an order without any is never charged. When payments-sim is well again, or fails altogether, use `BREAKER=on`. `make up` does that, too.

6. **Don't let the last orders wait.** One that failed several times is tried again minutes later. Once check 2 shows `200`, this has them all tried within seconds.

```sh
kubectl --context kind-lab --namespace app exec service/orders-db-rw --container postgres -- psql orders -c "
  UPDATE river_job SET scheduled_at = now() WHERE state = 'retryable'"
```

7. **Run `make up`** for what no other step repairs, such as a broken Service or route. It takes minutes, and brings back the repository's version: a bad one too.

**It worked** when "Job attempts" on [Services](http://localhost:3000/d/lab-services) shows only `completed`, and "Pending orders" on [Journeys](http://localhost:3000/d/lab-journeys) falls to near 0. The panels show the last minute.

## Escalation

SEV2: look within 30 minutes, and get the owner of `worker` after an hour without a way to stop it. `make snapshot` saves the lab's state for them.

## Related experiments

By hand, while `make baseline` runs. The first command stops the worker, the second repairs it.

```sh
kubectl --context kind-lab --namespace app scale deployment/worker --replicas=0
kubectl --context kind-lab --namespace app scale deployment/worker --replicas=2
```
