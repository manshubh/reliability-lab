# The app

The services are small Go programs in one module, in `app/`. A user's requests reach `api` through the gateway; `api` reads the catalog itself and hands orders to `orders`; `worker` charges each order at `payments-sim` and completes it.

```text
browse        GET /catalog, /catalog/<id>   gateway -> api -> its memory, or Postgres (catalog_items)
place order   POST /orders                  gateway -> api -> orders -> Postgres (the order and its job, one transaction)
view order    GET /orders/<id>              gateway -> api -> orders -> Postgres
process       (no request)                  worker <- the job queue (River, in Postgres)
                                            worker -> payments-sim (the charge), then Postgres (the order completed)
```

## The services

- **api.** The public surface, behind the gateway. `GET /catalog?after=<id>&limit=<n>` pages through the catalog by id: 20 items by default, 100 at most, with the next page's URL in `next` until the last page. Paging is by key, not by offset, so a page deep in the catalog costs what the first does. `GET /catalog/<id>` reads one item. Both answer [from memory](#the-catalog-in-memory) when they can. `POST /orders` needs an `Idempotency-Key` header, then goes to orders as it came; `GET /orders/<id>` too. orders' answers come back as they were, with the `Location` of a new order in api's terms (`/orders/<id>`). api waits `ORDERS_TIMEOUT` (3 s) for orders, a little longer than orders waits for the database, so that orders' own 503 reaches the client; after that api answers 504, and 502 when orders can't be reached at all. With no `orders` pod left it can be either: measured, a 502 at once on an idle lab, and a 504 after 3 s under [the baseline load](running.md#the-baseline-load). Its readiness checks the database only, never orders, so an orders outage doesn't take browsing with it. Two replicas, in different zones.
- **orders.** Stores orders; it is internal, for the api to call, and the gateway doesn't route to it. `POST /internal/orders` with an `Idempotency-Key` header and `{"item_id": 42, "quantity": 2}` stores the order, at the item's price, and queues its `process_order` job in the same transaction, then answers 201 with the order. The same request again, with the same key, gets the same order back (200) and queues nothing, so a client can retry safely; the same key with a different request gets 422. `GET /internal/orders/<id>` reads an order back, with its `charge_id` once the worker has completed it. Each request's database work has `REQUEST_TIMEOUT` (2 s), then gets 503. Two replicas, in different zones; `/readyz` fails while the database doesn't answer, so a pod that can't reach it gets no traffic, and isn't restarted.
- **worker.** Works the `process_order` jobs that orders queues. For each, it reads the order, charges payments-sim with the order's ID as the `Idempotency-Key`, and then, in one short transaction, marks the order `completed` with the charge's `charge_id` and completes the job. Nothing is held in the database while payments-sim answers, so a slow or failing payments-sim can't use up the database's connections. River delivers a job at least once: a job that runs again, after a crash, is charged with the same key and gets the same charge. A failed attempt is tried again after a random wait: up to 1 s after the first failure, then up to 2, 4, 8 and 16 s, and never more than 30 s. `RETRY_JITTER=off` always waits for the longest of these. A job has 100 attempts, as with waits this short, River's usual 25 can be gone within minutes. When several charges in a row have failed, a circuit breaker opens: the worker doesn't call payments-sim for 10 s, then lets one charge through to see whether it is back, and so on. Until one succeeds, every job is put off for 5 to 15 s at a time, which uses up none of its attempts, however long that takes. Each pod has a breaker of its own, whose state is `circuit_breaker_state`, and `BREAKER=off` on the Deployment does without. An attempt may take `JOB_TIMEOUT` (10 s), the charge `CHARGE_TIMEOUT` (2 s); a job whose worker died is run again a minute or so later (River looks for them every 30 s; 71 s, measured); at shutdown, running jobs get 10 s, then go back to the queue. Two replicas, in different zones, each working up to 10 jobs at once. It has no Service: it serves only its probes and metrics.
- **payments-sim.** `POST /charge` with `{"order_id": "o-1", "amount_cents": 1250}` waits `LATENCY` (50 ms), then answers 200 with a `charge_id`, or 503 for the fraction `ERROR_RATE` (0) of charges. Both are environment variables, so an experiment can make the provider slow or failing without code changes. A change made by hand, such as `kubectl --context kind-lab --namespace app set env deployment/payments-sim ERROR_RATE=0.5`, lasts until the next `make up`, which puts the manifests' values back. With an `Idempotency-Key` header, the first successful charge under the key is remembered, and the same request again gets the same answer, as from a real provider (`charge_replays_total` counts them); the same key for another charge gets 422. It remembers up to 25,000 keys, for an hour, in memory only: a restart forgets them. One replica: it plays an outside dependency, not part of the system under test.

## The catalog, in memory

Most requests are for the catalog, and it hardly ever changes. So each pod of `api` keeps the answers that it got from the database, both pages and single items. When the database is slow, users get the last answer it gave: a price that is a few minutes old is better than a page that doesn't come.

- **For 2 minutes, an answer is fresh.** It comes from memory, and the database isn't asked.
- **After that, the database has 100 ms.** It is asked again. If its answer comes in time, the user gets that one. If it is late, or an error, the user gets the old one. A late query isn't stopped: it may take 2 s, as every query may, and what it finds is there for the next user.
- **A pod asks the same thing once at a time,** however many users wait for it. The price: if that one query hangs, all of them wait with it, and those for whom there is nothing in memory get an error, although a query of their own might have worked.
- **For an hour, an old answer is good enough.** After that, a request waits for the database, as it does when there is nothing in memory. The hour is for whoever repairs the database. Without a limit, a query that never works again would go unnoticed.
- **So the catalog can be out of date.** A new price, an item that was removed, even a catalog that is empty by mistake: all of it shows up to 2 minutes late. While the database is slow or fails, it takes longer. An item that nobody has asked for in the last 50 minutes then has a price that is 50 minutes old, and an hour is the most. The two pods ask at different times, so one can show the new price and the other still the old one.
- **An order costs what the database says.** `orders` reads the price for itself, so it can be another one than the page showed. The amount is in the answer to the order.
- **It helps against a slow database, not a dead one.** `/readyz` asks the database, too. After two failures, 5 s apart, the pod gets no requests, whatever it has in memory. A failure is also an answer that takes over 800 ms. The check often needs two round trips, as a connection that was idle for a second is tried out first, and more if it has to open a new one. In a test with 300 ms for each round trip, 4 of 11 checks failed, but never two in a row, and users noticed nothing. With 600 ms, the pod was out for 48 of 60 seconds.
- **Half of the connections stay free.** Nobody waits for a query that only replaces an old answer, so many of them could be under way at once. If a lock on the table holds up all of them, they would soon have every connection, and `/readyz` would get none. So they may use 4 of a pod's 8. While those are busy, users get the old answer at once, and the database isn't asked. Queries that users wait for have no such limit.
- **A new pod has nothing in memory.** In its first minutes, it needs the database for nearly everything. So a restart is no cure for a slow database.
- **The memory has a limit:** 20,000 items, on pages or alone. To make room, others are dropped, whichever come first. An item that doesn't exist isn't kept, and neither is a page with nothing on it, as anybody can ask for any number.

`catalog_cache_requests_total` counts the requests: `hit` got a fresh answer from memory, `stale` an old one, and `miss` had to take what the database gave, even an error. `STALE_CACHE=off` on the Deployment switches it all off: then every request waits for the database. The times and the limit are settings, too (`app/cmd/api/cache.go`).

## The schema and the queue

- **The schema.** SQL migrations in `app/internal/schema`, numbered in order and applied with [goose](https://github.com/pressly/goose), build the orders database: the tables of [River](https://riverqueue.com), the job queue, which keeps its jobs in Postgres; the catalog, 1,000 items whose names and prices are computed from their IDs, so every database has the same; and the orders. `make up` runs them as the Kubernetes Job `migrate` (`app/deploy/migrate`) before it applies the services, so a service never meets an older schema than its own. The Job runs again only when it changes, as it does with every new migration, since that means a new image, and it applies only what is pending. If it fails, `make up` stops and prints its logs, and the services keep running as they were. The last run's log: `kubectl --context kind-lab --namespace app logs job/migrate`.
- **The queue, measured from the database.** How many orders wait, and for how long, isn't measured by the worker: a gauge the worker exported would vanish with the worker, which is when it is needed. CloudNativePG's exporter runs queries of ours on the primary, from `platform/data/orders-db-queries.yaml`. Two measure the queue: `cnpg_orders_pending_count` and `cnpg_orders_pending_oldest_age_seconds`, and `cnpg_process_order_jobs_count` by River state (every state present, 0 included). The worker reports what only it knows: `order_completion_seconds`, from placed to completed, with 30 s, the freshness threshold, as a bucket edge; `job_attempts_total` by outcome; and `jobs_in_progress`.
- **Late orders, counted by the database.** An order is late when it isn't completed within 30 s of being placed. The worker can't count those: when no worker runs, every order is late, but nothing completes, so `order_completion_seconds` says nothing. So a third query of the same exporter serves two counters: `cnpg_orders_due_total`, the orders placed at least 40 s ago, and `cnpg_orders_late_total`, those of them that were completed after more than 30 s, or not yet. How large a share may be late is [a promise to users](slos.md), `process-order-freshness`. Orders are judged at 40 s, not at 30, because a completion shows only once its transaction has committed, for which the worker allows up to `JOB_TIMEOUT` (10 s). Judged at 30 s, an order could be counted as late and then taken back, and Prometheus reads a counter that falls as a restart, and adds its whole value again.

## What every service does the same way

- **What every service shares** (`app/internal/`).
  - Settings come from environment variables only, and a bad setting stops the service with every problem listed at once.
  - Logs are JSON lines that name the service and its version, plus the `trace_id` and `span_id` of the request they belong to. Each request continues the trace of its `traceparent` header, or starts one; no tracing backend is installed yet.
  - A service with a database connects through `app/internal/database`: a pool of up to `DB_MAX_CONNS` (8) connections per pod, opened only when needed, so a service whose database is down starts and waits, not ready, instead of crash-looping. Its `db_pool_*` metrics say how many connections are in use, idle or opening, and how often and how long requests waited for one.
  - `/metrics` has `http_server_requests_total` and `http_server_request_duration_seconds` by method, route and status code, with the gateway's buckets. The route is the pattern that matched, such as `/charge` or `/orders/{id}`, never the raw path, so the number of series stays fixed. `build_info` names the commit each pod runs.
  - A service's calls to another are counted too, from the caller's side: `http_client_requests_total` and `http_client_request_duration_seconds` by peer (`orders`, `payments-sim`), method and status code, or `timeout` or `error` when no answer came. Each call carries the caller's trace in its `traceparent` header.
- **Probes.** `/livez` answers while the process can serve at all, and checks no dependency: a slow database must never make Kubernetes restart every pod. `/readyz` also runs the service's dependency checks, and only takes the pod out of the Service's endpoints.
- **Shutdown.** On SIGTERM, readiness fails at once while the server keeps serving for `SHUTDOWN_DELAY` (5 s), as the pod leaves its Service's endpoints and the gateway and kube-proxy catch up. Then it stops accepting connections and lets in-flight requests finish, for up to `SHUTDOWN_TIMEOUT` (20 s). Measured with two replicas behind the gateway at 100 requests/s, deleting one pod per run: with no delay, one run in five lost 15 requests (502 from the gateway); with the 5 s delay, none in four. Through the Service alone, kube-proxy dropped the pod fast enough that no run lost a request either way.
- **Resources and security.** CPU and memory requests equal their limits (Guaranteed QoS), sized from measurements written next to them. The platform creates namespace `app` (`platform/cluster/app-namespace.yaml`) and enforces the restricted Pod Security level there: a pod that could run as root, keeps a Linux capability or has no seccomp profile is refused. The app deploys into the namespace and doesn't own it, so removing the app can't remove the database.

## Building and deploying

- **Images.** `make up` and `make images` build them with [ko](https://ko.build): each binary goes on top of distroless `static` (a nonroot user, CA certificates, no shell), for arm64 and amd64, with no Dockerfile. They're pushed to the lab's registry on `localhost:5001` and deployed by digest. Builds are reproducible, so an unchanged tree gives the same digests and a second `make up` changes nothing.
- **Manifests.** `app/deploy/base` holds them, for Kustomize, with the journeys' HTTPRoutes. `make up` renders them and ko writes in each image's digest; the result is kept in `.cache/app/manifests.yaml`, and the migrate Job's in `.cache/app/migrate.yaml`. One PodMonitor scrapes every service, each as a job named after it (`job="api"`, `job="worker"`), the worker too, which has no Service.

## Tests and checks

- **Tests.** `make test` runs the Go tests with the race detector. Those that need Postgres run it in Docker, through [testcontainers-go](https://golang.testcontainers.org): one container per test package, on the very image the cluster runs (read from `platform/data/orders-db.yaml`), and a database of its own for each test, copied from a template. Without Docker they fail, and say so, rather than skip.
- **Checked before a cluster exists.** `make lint` checks the rendered app manifests and every manifest under `platform/` with [kubeconform](https://github.com/yannh/kubeconform), strictly, against schemas for the cluster's Kubernetes version, pinned to commits in `platform/versions.yaml`. The first run downloads the schemas it needs into `.cache/`.
- **Every image by digest.** A tag can be moved to other content; a digest can't. So `make lint` also renders every Helm chart and manifest, and fails on an image without a digest, naming it and what uses it. It reads the Dockerfile's and ko's base images and `platform/versions.yaml` too.
- **What `make smoke` checks.** Every service is fully rolled out and the migrate Job completed. payments-sim is ready, answers a charge, and the same charge again, with the same key, with the same charge ID. orders is ready, places an order, gives the same order back for the same request again, and reads it back, and the order's job is in River's table. Then each journey through the gateway, as a user takes it: the catalog's first page (20 items and a `next` link) and last page (none), an item, an unknown item (404) and a bad page (400); an order without a key (400), with a key (201 and its `Location`), and the same again (200, the same order); then the order, read until the worker has completed it with a `charge_id`, within 30 s. Prometheus saw all of it: each journey at the gateway, each service's requests and calls, the worker's completed order, the queue's gauges, and the counts of due and late orders.

## Try it

To try the journeys from your machine:

```sh
curl -s 'localhost:8080/catalog?limit=3'                     # then follow its "next" link
curl -i localhost:8080/catalog/1001                          # 404: the catalog has 1,000 items
curl -i -X POST localhost:8080/orders -H 'Idempotency-Key: try-1' -d '{"item_id": 42, "quantity": 2}'
curl -i -X POST localhost:8080/orders -H 'Idempotency-Key: try-1' -d '{"item_id": 42, "quantity": 2}'  # 200: the same order
curl -s localhost:8080/orders/<the id it answered>           # completed, with a charge_id, a moment later
```

And to watch the queue grow while payments-sim is slow (`make up` puts its latency back):

```sh
kubectl --context kind-lab --namespace app set env deployment/payments-sim LATENCY=1.5s
```

then place orders in a loop, and in Grafana's Explore, query `cnpg_orders_pending_count`, `cnpg_orders_pending_oldest_age_seconds` and `sum(jobs_in_progress)`, while `db_pool_connections{job="worker", state="in_use"}` stays flat.

Each service can also be called directly, past the gateway, through a port-forward:

```sh
kubectl --context kind-lab --namespace app port-forward service/payments-sim 8081:8080
curl -i -X POST localhost:8081/charge -H 'Idempotency-Key: k-1' -d '{"order_id": "o-1", "amount_cents": 1250}'
curl -s localhost:8081/metrics | grep -E '^(http_server_requests_total|charge_replays_total)'
```
