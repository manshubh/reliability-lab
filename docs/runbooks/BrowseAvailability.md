# BrowseAvailability

`BrowseAvailabilityFastBurn` is [SEV1](../policies/severity.md), `BrowseAvailabilitySlowBurn` is [SEV2](../policies/severity.md), and both have the label `page`. See [the promise](../../reliability/slos/browse-availability.yaml) and [the rules](../../reliability/alerts/slos.yaml).

## What it means

Too many requests for the catalog get an error (a 5xx). Fast burn: a large share fails now. Slow burn: a smaller share has failed for minutes, and the alert rings on for about 2 minutes after the repair.

## Who is affected

Everyone who opens the catalog or an item. The other journeys need the same gateway, `api` and database, so their alerts can ring too: this page is for all of them.

## First checks

If no line of a check fits, go on to the next one. Grafana's user is `admin`, and `make grafana-password` prints the password.

1. **Is everything there, and since when?** `SINCE` is when its version or a setting last changed, in UTC (`date -u`).

```sh
kubectl --context kind-lab get nodes
kubectl --context kind-lab get deployments --all-namespaces --output custom-columns='NAME:.metadata.name,WANTED:.spec.replicas,READY:.status.readyReplicas,SINCE:.status.conditions[?(@.type=="Progressing")].lastUpdateTime'
```

- A node is `NotReady`: step 5.
- `api`, or `traefik`, the gateway, has `WANTED` 0: step 1.
- `traefik` has fewer `READY` than `WANTED`: step 4, its second command.
- `SINCE` of `api` is about when the trouble began: step 2. Minutes later: that was somebody's repair, go on.

2. **Does a session block the database?** Look three times, as a lock can come and go.

```sh
kubectl --context kind-lab --namespace app exec service/orders-db-rw --container postgres -- psql orders -c "
  SELECT b.pid, b.state, left(b.query, 60) AS query, count(*) AS blocks
  FROM pg_stat_activity w JOIN pg_stat_activity b ON b.pid = ANY (pg_blocking_pids(w.pid))
  WHERE pg_blocking_pids(b.pid) = '{}' GROUP BY 1, 2, 3"
```

- A row: step 3.
- `(0 rows)`: no lock. Go on. A slow query, or a database out of connections, doesn't show here.
- An error, at once or after a minute: the primary doesn't answer. Step 5.

3. **Does `api` answer?** Compare "Errors by service" on [Services](http://localhost:3000/d/lab-services) with "Errors by journey" on [Journeys](http://localhost:3000/d/lab-journeys).

- `api` is about as high as `browse`: it answers, and the database fails it. Get the database's owner.
- `api` is near 0%, or has a gap: requests don't reach it. Go on.
- All are at 0%: it is over.

4. **Has `api` lost the database?** Each pod asks the database every 5 seconds, and gets no requests while the answer takes too long. It writes that down when it changes:

```sh
kubectl --context kind-lab --namespace app logs --selector app.kubernetes.io/name=api --prefix --tail=-1 --since=1h | grep -E '"(not ready|ready again)"'
```

- The last line of a pod says `not ready`, and names the `database`: get the database's owner. Leave the pods of `api` alone: new ones ask the same database, and have lost the catalog that these [have in memory](../app.md#the-catalog-in-memory).
- No line, or the last ones say `ready again`: step 4.

## Mitigation

Do only the step that a check sent you to. Look whether it worked before you try another.

1. **Bring the pods back.** The first command is for `api`, the second for the gateway.

```sh
kubectl --context kind-lab --namespace app scale deployment/api --replicas=2
kubectl --context kind-lab --namespace gateway scale deployment/traefik --replicas=2
```

2. **Undo the change, once.** If it doesn't help, go on: a second undo brings the change back.

```sh
kubectl --context kind-lab --namespace app rollout undo deployment/api
```

3. **End the session that blocks.** What it hadn't committed is undone, so a migration has to run again. Then repeat check 2.

```sh
kubectl --context kind-lab --namespace app exec service/orders-db-rw --container postgres -- psql orders -c "
  SELECT pid, pg_terminate_backend(pid) AS ended FROM pg_stat_activity
  WHERE pid IN (SELECT unnest(pg_blocking_pids(pid)) FROM pg_stat_activity) AND pg_blocking_pids(pid) = '{}'"
```

4. **Replace the pods of `api`.** Not while the database is slow: new pods have nothing in memory, and need it for every answer. If it doesn't help, replace those of the gateway.

```sh
kubectl --context kind-lab --namespace app rollout restart deployment/api
kubectl --context kind-lab --namespace gateway rollout restart deployment/traefik
```

5. **Bring the database's primary back.** Its operator, `cloudnative-pg`, promotes the replica by itself, in seconds. This starts what that needs, the nodes with the data and the operator, and changes nothing that runs. If check 2 still ends in an error a minute later, get the database's owner.

```sh
docker start lab-worker lab-worker2 lab-worker3
kubectl --context kind-lab --namespace cnpg-system scale deployment/cloudnative-pg --replicas=1
```

6. **Run `make up`** for what no other step repairs, such as a broken Service or route. It takes minutes, and brings back the repository's version: a bad one too.

**It worked** when "Errors by journey" is back at 0%. The panels show the last minute.

## Escalation

SEV1: look at once, and get the owner of `api` after 15 minutes without a way to stop it. SEV2: look within 30 minutes, and get the owner after an hour. If step 4 didn't help, get the gateway's too. `make snapshot` saves the lab's state for them.

## Related experiments

By hand, while `make baseline` runs. The first command makes all three availability alerts ring, the second repairs it.

```sh
kubectl --context kind-lab --namespace app scale deployment/api --replicas=0
kubectl --context kind-lab --namespace app scale deployment/api --replicas=2
```
