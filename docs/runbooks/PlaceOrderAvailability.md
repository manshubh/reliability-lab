# PlaceOrderAvailability

`PlaceOrderAvailabilityFastBurn` is [SEV1](../policies/severity.md), `PlaceOrderAvailabilitySlowBurn` is [SEV2](../policies/severity.md), and both have the label `page`. See [the promise](../../reliability/slos/place-order-availability.yaml) and [the rules](../../reliability/alerts/slos.yaml).

## What it means

Too many orders get an error (a 5xx) when they are placed. Fast burn: a large share fails now. Slow burn: a smaller share has failed for minutes, and the alert rings on for about 2 minutes after the repair.

## Who is affected

Everyone who places an order. One that got an error may be stored all the same: sending it again with the same `Idempotency-Key` never places it twice. Orders accepted before are still completed, unless the database is the cause.

## First checks

If no line of a check fits, go on to the next one. Grafana's user is `admin`, and `make grafana-password` prints the password.

1. **Does `browse` fail too?** [Journeys](http://localhost:3000/d/lab-journeys), panel "Errors by journey". If so, leave this page and follow [BrowseAvailability](BrowseAvailability.md). If all are at 0%, it is over.

2. **Is `orders` there, and since when?** `SINCE` is when its version or a setting last changed, in UTC (`date -u`).

```sh
kubectl --context kind-lab --namespace app get deployments --output custom-columns='NAME:.metadata.name,WANTED:.spec.replicas,READY:.status.readyReplicas,SINCE:.status.conditions[?(@.type=="Progressing")].lastUpdateTime'
```

- `orders` has `WANTED` 0: step 1.
- `SINCE` of `orders` or `api` is about when the trouble began: step 2. Minutes later: that was somebody's repair, go on.

3. **Does a session block the database?** Look three times, as a lock can come and go.

```sh
kubectl --context kind-lab --namespace app exec service/orders-db-rw --container postgres -- psql orders -c "
  SELECT b.pid, b.state, left(b.query, 60) AS query, count(*) AS blocks
  FROM pg_stat_activity w JOIN pg_stat_activity b ON b.pid = ANY (pg_blocking_pids(w.pid))
  WHERE pg_blocking_pids(b.pid) = '{}' GROUP BY 1, 2, 3"
```

- A row: step 3.
- `(0 rows)`: no lock. Go on. A slow query, or a database out of connections, doesn't show here.
- An error, at once or after a minute: the primary doesn't answer. Follow [BrowseAvailability](BrowseAvailability.md), step 5.

4. **Does `orders` answer?** [Services](http://localhost:3000/d/lab-services), panel "Errors by service".

- `orders` is about as high as the journey in check 1: it does, and the database fails it. Get the database's owner.
- Near 0%, or a gap: step 4.

## Mitigation

Do only the step that a check sent you to. Look whether it worked before you try another.

1. **Bring the pods back.**

```sh
kubectl --context kind-lab --namespace app scale deployment/orders --replicas=2
```

2. **Undo the change, once.** Name what changed: `deployment/api`, or both. If it doesn't help, go on: a second undo brings the change back.

```sh
kubectl --context kind-lab --namespace app rollout undo deployment/orders
```

3. **End the session that blocks.** What it hadn't committed is undone, so a migration has to run again. Then repeat check 3.

```sh
kubectl --context kind-lab --namespace app exec service/orders-db-rw --container postgres -- psql orders -c "
  SELECT pid, pg_terminate_backend(pid) AS ended FROM pg_stat_activity
  WHERE pid IN (SELECT unnest(pg_blocking_pids(pid)) FROM pg_stat_activity) AND pg_blocking_pids(pid) = '{}'"
```

4. **Replace the pods of `orders`,** with the first command. If it doesn't help, those of `api`. Not while the database is slow: new ones have no catalog [in memory](../app.md#the-catalog-in-memory), so browsing would break too.

```sh
kubectl --context kind-lab --namespace app rollout restart deployment/orders
kubectl --context kind-lab --namespace app rollout restart deployment/api
```

5. **Run `make up`** for what no other step repairs, such as a broken Service or route. It takes minutes, and brings back the repository's version: a bad one too.

**It worked** when "Errors by journey" is back at 0%. The panels show the last minute.

## Escalation

SEV1: look at once, and get the owner of `orders` after 15 minutes without a way to stop it. SEV2: look within 30 minutes, and get the owner after an hour. `make snapshot` saves the lab's state for them.

## Related experiments

By hand, while `make baseline` runs. The first command makes this alert and `ViewOrderAvailability` ring, the second repairs it.

```sh
kubectl --context kind-lab --namespace app scale deployment/orders --replicas=0
kubectl --context kind-lab --namespace app scale deployment/orders --replicas=2
```
