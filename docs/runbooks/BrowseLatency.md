# BrowseLatency

`BrowseLatencyFastBurn` is [SEV2](../policies/severity.md), `BrowseLatencySlowBurn` is [SEV2](../policies/severity.md), and both have the label `page`. See [the promise](../../reliability/slos/browse-latency.yaml) and [the rules](../../reliability/alerts/slos.yaml).

## What it means

Requests for the catalog work, but too many take too long. Fast burn: a large share is slow now. Slow burn: a smaller share has been slow for minutes, and the alert rings on for about 2 minutes after the repair. Errors don't count here: if [BrowseAvailability](BrowseAvailability.md) rings too, follow that first.

`api` keeps the catalog [in memory](../app.md#the-catalog-in-memory), and answers from there when the database is slow. So a slow database alone hardly makes this ring. Either there is little in memory, as after a restart, or `api` or the gateway is slow.

## Who is affected

If `api` or the gateway is slow, everyone who opens the catalog or an item. If it is the database, those who ask for something that isn't in memory: they wait for up to 2 seconds, and then get an error. The others get an answer from memory, at once if it is less than 2 minutes old, and otherwise after 0.1 seconds at most. Its price can be up to an hour old. Placing an order needs the database, so it can be slow too.

## First checks

If no line of a check fits, go on to the next one. Grafana's user is `admin`, and `make grafana-password` prints the password. Queries go into Prometheus, on <http://localhost:9090>.

1. **Is `api` there, and since when?** `SINCE` is when its version or a setting last changed, in UTC (`date -u`).

```sh
kubectl --context kind-lab --namespace app get deployments --output custom-columns='NAME:.metadata.name,WANTED:.spec.replicas,READY:.status.readyReplicas,SINCE:.status.conditions[?(@.type=="Progressing")].lastUpdateTime'
```

- `SINCE` of `api` is about when the trouble began: step 1. Minutes later: that was somebody's repair, go on.

2. **Does a session block the database?** Look three times, as a lock can come and go.

```sh
kubectl --context kind-lab --namespace app exec service/orders-db-rw --container postgres -- psql orders -c "
  SELECT b.pid, b.state, left(b.query, 60) AS query, count(*) AS blocks
  FROM pg_stat_activity w JOIN pg_stat_activity b ON b.pid = ANY (pg_blocking_pids(w.pid))
  WHERE pg_blocking_pids(b.pid) = '{}' GROUP BY 1, 2, 3"
```

- A row: step 2.
- `(0 rows)`: no lock. Go on. A slow query, or a database out of connections, doesn't show here.
- An error, at once or after a minute: the primary doesn't answer. Follow [BrowseAvailability](BrowseAvailability.md), step 5.

3. **Is the machine busy?** [Services](http://localhost:3000/d/lab-services), panel "CPU and memory by node". `VM CPU` near 100%: stop what else runs on this computer, such as a build.

4. **Does `api` run into its CPU limit?** This is how often, from 0 to 1:

```promql
max by (pod) (rate(container_cpu_cfs_throttled_periods_total{namespace="app", container="api"}[1m])
  / rate(container_cpu_cfs_periods_total{namespace="app", container="api"}[1m]))
```

- Above 0.1 (10%): step 3.
- Below: go on.

5. **Is the database slow for others too?** [Services](http://localhost:3000/d/lab-services), panel "p99 latency by service". `orders` keeps nothing in memory.

- `orders` is slow too: get the database's owner. Leave the pods of `api` alone: new ones have nothing in memory, and would need the database for every answer.
- Only `api` is slow, or none: step 4. Still slow: get the owner of `api`.

## Mitigation

Do only the step that a check sent you to. Look whether it worked before you try another.

1. **Undo the change, once.** If it doesn't help, go on: a second undo brings the change back.

```sh
kubectl --context kind-lab --namespace app rollout undo deployment/api
```

2. **End the session that blocks.** What it hadn't committed is undone, so a migration has to run again. Then repeat check 2.

```sh
kubectl --context kind-lab --namespace app exec service/orders-db-rw --container postgres -- psql orders -c "
  SELECT pid, pg_terminate_backend(pid) AS ended FROM pg_stat_activity
  WHERE pid IN (SELECT unnest(pg_blocking_pids(pid)) FROM pg_stat_activity) AND pg_blocking_pids(pid) = '{}'"
```

3. **Give it more CPU.** The next `make up` takes it back, unless its file in `app/deploy/base/` has the new limit too.

```sh
kubectl --context kind-lab --namespace app set resources deployment/api --requests=cpu=500m --limits=cpu=500m
```

4. **Replace the pods of `api`.** Not while the database is slow: new pods have nothing in memory, and need it for every answer. If it doesn't help, replace those of the gateway.

```sh
kubectl --context kind-lab --namespace app rollout restart deployment/api
kubectl --context kind-lab --namespace gateway rollout restart deployment/traefik
```

**It worked** when "Fast enough" is back at 100%, and "Errors by journey" is at 0%. The panels show the last minute.

## Escalation

SEV2: look within 30 minutes, and get the owner of `api` after an hour without a way to stop it. `make snapshot` saves the lab's state for them.

## Related experiments

By hand, while `make baseline` runs. With the catalog in memory, browsing would stay fast, so switch that off first:

```sh
kubectl --context kind-lab --namespace app set env deployment/api STALE_CACHE=off
```

Then wait for 10 minutes. Otherwise check 1 finds this change just before the trouble, takes it for the cause and sends you to step 1. That would only bring the memory back, and you would never meet the lock.

This locks a table for 0.8 seconds, over and over, for five minutes. `PlaceOrderLatency` rings too. Step 2 ends it early.

```sh
kubectl --context kind-lab --namespace app exec service/orders-db-rw --container postgres -- psql orders -c "
  DO \$\$ BEGIN FOR i IN 1..300 LOOP
    LOCK TABLE catalog_items IN ACCESS EXCLUSIVE MODE; PERFORM pg_sleep(0.8); COMMIT; PERFORM pg_sleep(0.2); COMMIT;
  END LOOP; END \$\$"
```

Afterwards, switch the memory on again:

```sh
kubectl --context kind-lab --namespace app set env deployment/api STALE_CACHE=on
```

The other way round, `make gameday EXP=e02` makes the database slow for 3 minutes, and expects this alert to stay silent.
