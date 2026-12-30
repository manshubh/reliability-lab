# PlaceOrderLatency

`PlaceOrderLatencyFastBurn` is [SEV2](../policies/severity.md), `PlaceOrderLatencySlowBurn` is [SEV2](../policies/severity.md), and both have the label `page`. See [the promise](../../reliability/slos/place-order-latency.yaml) and [the rules](../../reliability/alerts/slos.yaml).

## What it means

Orders work, but too many take too long. Fast burn: a large share is slow now. Slow burn: a smaller share has been slow for minutes, and the alert rings on for about 2 minutes after the repair. Errors don't count here: if [PlaceOrderAvailability](PlaceOrderAvailability.md) rings too, follow that first.

## Who is affected

Everyone who places an order. They wait for up to 3 seconds, and then get an error. Pressing the button again doesn't order twice, as long as the `Idempotency-Key` stays the same.

## First checks

If no line of a check fits, go on to the next one. Grafana's user is `admin`, and `make grafana-password` prints the password. Queries go into Prometheus, on <http://localhost:9090>.

1. **Is `browse` slow too?** [Journeys](http://localhost:3000/d/lab-journeys), panel "Latency by journey", the solid lines. If so, leave this page and follow [BrowseLatency](BrowseLatency.md). If all are fast again, it is over.

2. **Is `orders` there, and since when?** `SINCE` is when its version or a setting last changed, in UTC (`date -u`).

```sh
kubectl --context kind-lab --namespace app get deployments --output custom-columns='NAME:.metadata.name,WANTED:.spec.replicas,READY:.status.readyReplicas,SINCE:.status.conditions[?(@.type=="Progressing")].lastUpdateTime'
```

- `SINCE` of `orders` or `api` is about when the trouble began: step 1. Minutes later: that was somebody's repair, go on.

3. **Does a session block the database?** Look three times, as a lock can come and go.

```sh
kubectl --context kind-lab --namespace app exec service/orders-db-rw --container postgres -- psql orders -c "
  SELECT b.pid, b.state, left(b.query, 60) AS query, count(*) AS blocks
  FROM pg_stat_activity w JOIN pg_stat_activity b ON b.pid = ANY (pg_blocking_pids(w.pid))
  WHERE pg_blocking_pids(b.pid) = '{}' GROUP BY 1, 2, 3"
```

- A row: step 2.
- `(0 rows)`: no lock. Go on. A slow query, or a database out of connections, doesn't show here.
- An error, at once or after a minute: the primary doesn't answer. Follow [BrowseAvailability](BrowseAvailability.md), step 5.

4. **Does a pod run into its CPU limit?** This is how often, from 0 to 1:

```promql
max by (pod) (rate(container_cpu_cfs_throttled_periods_total{namespace="app", container=~"api|orders"}[1m])
  / rate(container_cpu_cfs_periods_total{namespace="app", container=~"api|orders"}[1m]))
```

- Above 0.1 (10%): step 3.
- Below: step 4. Still slow: get the database's owner.

## Mitigation

Do only the step that a check sent you to. Look whether it worked before you try another.

1. **Undo the change, once.** Name what changed: `deployment/api`, or both. If it doesn't help, go on: a second undo brings the change back.

```sh
kubectl --context kind-lab --namespace app rollout undo deployment/orders
```

2. **End the session that blocks.** What it hadn't committed is undone, so a migration has to run again. Then repeat check 3.

```sh
kubectl --context kind-lab --namespace app exec service/orders-db-rw --container postgres -- psql orders -c "
  SELECT pid, pg_terminate_backend(pid) AS ended FROM pg_stat_activity
  WHERE pid IN (SELECT unnest(pg_blocking_pids(pid)) FROM pg_stat_activity) AND pg_blocking_pids(pid) = '{}'"
```

3. **Give it more CPU.** If the pod is one of `api`, write `api`. The next `make up` takes it back, unless its file in `app/deploy/base/` has the new limit too.

```sh
kubectl --context kind-lab --namespace app set resources deployment/orders --requests=cpu=500m --limits=cpu=500m
```

4. **Replace the pods of `orders`,** with the first command. If it doesn't help, look at [Services](http://localhost:3000/d/lab-services), panel "p99 latency by service". `orders` is still slow: it is the database, so get its owner. Leave the pods of `api` alone then: browsing is fast only because they have the catalog [in memory](../app.md#the-catalog-in-memory), and new ones don't. `orders` is fast: replace those of `api`.

```sh
kubectl --context kind-lab --namespace app rollout restart deployment/orders
kubectl --context kind-lab --namespace app rollout restart deployment/api
```

**It worked** when "Fast enough" is back at 100%, and "Errors by journey" is at 0%. The panels show the last minute.

## Escalation

SEV2: look within 30 minutes, and get the owner of `orders` after an hour without a way to stop it. `make snapshot` saves the lab's state for them.

## Related experiments

By hand, while `make baseline` runs. This locks a table for 1.2 seconds, over and over, for five minutes. Step 2 ends it early.

```sh
kubectl --context kind-lab --namespace app exec service/orders-db-rw --container postgres -- psql orders -c "
  DO \$\$ BEGIN FOR i IN 1..200 LOOP
    LOCK TABLE orders IN SHARE MODE; PERFORM pg_sleep(1.2); COMMIT; PERFORM pg_sleep(0.3); COMMIT;
  END LOOP; END \$\$"
```
