# Reliability Lab

A small production-like system that breaks itself on purpose, recovers, and publishes what happened.

> **Under construction.** For now, the repository checks, the local cluster, its gateway, its metrics, alerts and logs, its database and the services behind the gateway work, on a laptop and on GitHub's runners. This README grows as each part lands.

## What it will do

Every night, a CI job will:

1. Build a throwaway Kubernetes cluster.
2. Run a set of failure experiments against a small demo system: crashed instances, a slow database, a payment provider that disappears, a bad release, lost data.
3. Judge each experiment against service level objectives set in advance.
4. Publish a report, then delete everything.

The same commands run the whole thing on a laptop.

The point is evidence rather than claims. Each experiment states a hypothesis with numbers, and the report says whether the system held up. A change that makes the system less resilient fails the run, the way a broken function fails a unit test.

## Roadmap

1. **Foundations:** one entry point, and every file checked on every pull request. *(done)*
2. **The system and its telemetry:** four small Go services and Postgres on a local cluster, with metrics, logs and dashboards. *(done)*
3. **Defining reliability:** SLOs, burn-rate alerts, runbooks and a baseline traffic profile. *(next)*
4. **The game day engine:** experiments as data files, a runner that judges them, and a report per run.
5. **Nightly runs and a public site** with history and trends.
6. **Safe change:** gradual rollouts that roll back on their own.
7. **Capacity, limits and platform faults.**
8. **Data protection:** backups and timed restore drills.
9. **Polish and the write-up.**

## Repository layout

Folders appear as their first content lands.

| Path | What lives there |
| --- | --- |
| `Makefile` | The single entry point. Run `make help`. |
| `app/` | The demo system: Go services and their tests, in one Go module. |
| `platform/` | Everything the cluster needs, as code: cluster, gateway, observability, data. |
| `reliability/` | The Grafana dashboards. Later, SLO definitions, the source of truth, and the alerts generated from them. |
| `experiments/` | One data file per failure experiment. |
| `load/` | Traffic profiles. |
| `tools/` | Python tools in one uv workspace: checks, alert sink, dashboard generator, resource measurements, game day runner, report builder. |
| `site/` | Static site templates. The built site is never committed. |
| `docs/` | Architecture, runbooks, postmortems and the measured resource budget. |
| `.github/workflows/` | CI. Every step calls a make target, so CI and a laptop run the same thing. |

## Quick start

You need:

- macOS or Linux.
- A Docker-compatible runtime whose VM has **4 CPUs and 10 GB of memory**. This laptop profile keeps timing close to the free CI runner (4 vCPUs, 16 GB). The memory is lower because a 16 GB laptop can't give a VM 16 GB.
  - OrbStack: `orb config set cpu 4`, `orb config set memory_mib 10240`, then restart OrbStack.
  - Colima: `colima start --cpu 4 --memory 10`.
  - Docker Desktop: Settings → Resources.
- Docker's [buildx](https://docs.docker.com/build/install-buildx/), which builds one of the images. OrbStack and Docker Desktop include it; with Colima, install it yourself.
- [mise](https://mise.jdx.dev), which installs every other tool at a pinned version.

Then:

```sh
make tools   # install the pinned tools
make help    # list every target
make pr      # run the same checks as a pull request
```

`make tools` also installs the Helm plugin helm-diff. Helm and helmfile keep all their state in `.cache/` in the repository, never in your home directory.

`make pr` needs Docker running too: the Go tests that use Postgres run it in a container (see [The app](#the-app)).

To run the local cluster (one control plane and three workers, one per zone, an image registry, the metrics stack, the logs, the gateway, Postgres and the app's services):

```sh
make up                                            # create it, or repair it; safe to run again
kubectl get nodes -L topology.kubernetes.io/zone   # every node Ready, workers in zones a, b and c
make smoke                                         # check every user journey, the database, the app, what the metrics saw, the alerts' path and the logs
make alert-test                                    # fire a test alert and follow it to where it is delivered
curl -i localhost:8080/catalog                     # one request, the way a user sends it
make grafana-password                              # then sign in to http://localhost:3000 as admin
make down                                          # delete the lab; the image caches keep their contents
```

`make up` sets kubectl's current context to `kind-lab`. If mise isn't activated in your shell, run the pinned kubectl as `mise exec -- kubectl`.

Grafana's admin password is made with the cluster, so each new cluster has its own.

Prometheus's own UI isn't published on a host port. To open it on <http://localhost:9090>, run:

```sh
kubectl --context kind-lab --namespace monitoring port-forward service/lab-prometheus 9090
```

The first `make up` on a machine downloads every image the lab runs, which takes a while on a slow link. Four pull-through caches, one per registry (Docker Hub, quay.io, ghcr.io and registry.k8s.io), keep each image they fetch in a Docker volume. `make down` keeps those volumes, so the next `make up` pulls from this machine in seconds; each run prints how much the caches hold. `make clean` deletes the lab and the caches' contents.

The cluster listens on 127.0.0.1 only: port 8080 for the gateway, 3000 for Grafana and 5001 for the image registry. If 8080 or 3000 is taken, pick other ports when you create the cluster, for example `LAB_GATEWAY_PORT=18080 LAB_GRAFANA_PORT=13000 make up`.

## The front door

Every request enters through one gateway: [Traefik](https://traefik.io), configured only through the Kubernetes [Gateway API](https://gateway-api.sigs.k8s.io). Its files are in `platform/gateway/`; the journeys' routes come with the app, in `app/deploy/base/routes.yaml`.

- **Where requests go.** Port 8080 on your machine reaches a NodePort on the cluster, which forwards each request to one of two Traefik pods, in different zones, so the loss of a node doesn't close the door. Traefik sends it on to the `api` Service in namespace `app`.
- **How journeys are routed.** Each user journey has its own HTTPRoute: `browse` (`GET /catalog`), `place-order` (`POST /orders`) and `view-order` (`GET /orders/<id>`). Anything else gets a 404 from Traefik. A `PathPrefix` match covers whole path segments and ignores a trailing slash, so `GET /orders` also matches `view-order` (`/orders/`), and api answers it 405; that is how the Gateway API defines it.
- **When `make up` returns.** Its last step waits until every journey answers from api, not from Traefik, through each Traefik pod and then through the host port, so the first request after it can't meet a gateway that hasn't caught up with api's pods yet. It sends only requests that change nothing: the catalog, an order without its key, and an order that doesn't exist.
- **Where the metrics come from.** Traefik counts and times every request it serves. The route's name is part of the `router` label of `traefik_router_requests_total` and `traefik_router_request_duration_seconds`, so each journey's SLOs are measured at the gateway, and the duration buckets include the SLO thresholds, 250 ms and 500 ms. Traefik gives up on a backend after 15 s and answers 504, so even a hung request is counted.

## Metrics

Prometheus, run by the Prometheus Operator, records what the system does. It comes from the [kube-prometheus-stack](https://github.com/prometheus-community/helm-charts/tree/main/charts/kube-prometheus-stack) chart, in namespace `monitoring`, with the lab's settings in `platform/observability/`. The operator's CRDs come from their own chart, [prometheus-operator-crds](https://github.com/prometheus-community/helm-charts/tree/main/charts/prometheus-operator-crds), so that chart upgrades reach them too; uninstalling it leaves them, and every monitor, in place. Grafana, also from kube-prometheus-stack, shows the metrics on <http://localhost:3000>: the lab's own two [dashboards](#dashboards), and the chart's default ones for digging deeper.

- **What is scraped.** The kubelet and cAdvisor on every node (each container's CPU and memory), CoreDNS, kube-state-metrics (the state of every Kubernetes object), node-exporter, and the stack itself. Monitors are picked up from every namespace, so each part's monitor can live next to it. etcd, the scheduler, the controller manager and kube-proxy aren't scraped: on kind they listen on 127.0.0.1 inside the node. Nor is the API server, whose metrics alone would cost about as much as all the rest.
- **The gateway and the journey label.** Each Traefik pod is scraped on its own, by `platform/gateway/podmonitor.yaml`. As Prometheus scrapes, it adds a `journey` label taken from the router's name, so `sum by (journey) (rate(traefik_router_requests_total[1m]))` gives each journey's request rate. The label depends only on the router, so it adds no series.
- **Every 5 seconds.** Targets are scraped and rules evaluated every 5 s rather than the usual 30 s or more. The lab's alerts use windows compressed from hours to minutes, which need several samples each.
- **For one run.** Data lives in the Prometheus pod (an `emptyDir`), for 12 hours or 1 GiB, whichever comes first: a cluster is thrown away after each run, and what a run found leaves it in its report.
- **Pushed samples too.** Prometheus accepts remote writes, so the load generator can send its own measurements.
- **No alerts by default.** The chart's recording rules stay, but every one of its alerting rules is removed: a healthy lab must fire no alert, and the lab's own alerts will come from its SLOs. The one alerting rule loaded is a test alert that only fires on request (see [Alerts](#alerts)). `make smoke` checks that no alert fires and that no other alerting rule is loaded.
- **One VM underneath.** Every kind node is a container on the same Docker VM, so node-exporter reports the VM's CPUs and memory, the same on every node; per-node use comes from the kubelet's metrics.

### Dashboards

Two dashboards, in Grafana's folder "Reliability Lab". Each links to the other, for the same time range.

- **[Journeys](http://localhost:3000/d/lab-journeys): are users OK?** The alerts firing now and over time; each journey's requests, errors, latency and share of fast enough answers, measured at the gateway; how long orders take to complete, how many are pending and for how long.
- **[Services](http://localhost:3000/d/lab-services): if not, why?** Each service's requests, errors and p99 latency; the same for the calls between them, as the caller sees them; the database connections in use and the waits for one; order jobs and their attempts; the pods ready, of those wanted; and the CPU and memory of each node.

How to read them:

- **Each panel explains itself.** Its description (the "i" next to the title) says what it answers and what a bad value looks like.
- **Rates are over the last minute, always.** Grafana's usual window grows as you zoom out, so the same moment would read differently at each zoom. Here it doesn't, and a spike shorter than a minute shows as a lower bump a minute long.
- **0% errors is a measurement, a gap is not.** A ratio or a latency with no requests in the last minute has nothing to measure, so the line has a gap.
- **Percentiles are estimates.** They are read from histogram buckets, so they are only as fine as those: payments-sim answers in about 50 ms, and its p99 reads 99.5 ms, as its bucket ends at 100 ms. "Fast enough" is exact, because each threshold is a bucket's edge.
- **An order can fail without a single failed request.** Placing it only stores it; the charge comes later. With payments-sim refusing every charge, all the panels about requests stay healthy. "Pending orders" and "Oldest pending order" climb, and "Order completion time" stops, since it only sees orders that complete.

The dashboards are code, in `tools/dashboards`: Python, with Grafana's [Foundation SDK](https://github.com/grafana/grafana-foundation-sdk). The JSON it generates is committed in `reliability/dashboards`, so a change shows in review as the dashboard it makes. Grafana lets you try a change with "Make editable", but can't save it: these dashboards come from files. To change a panel:

1. Edit it in `tools/dashboards/src/lab_dashboards/journeys.py` or `services.py`. To add one, copy a panel like it. Each journey's latency threshold is in `thresholds.py`.
2. Run `make dashboards`, which writes the JSON. `make test` fails if the two differ.
3. Run `make up`, which loads it into Grafana, then `make smoke`, which runs every panel's query and fails on one that returns nothing, as a misspelt metric does.

## Alerts

How long does it take until somebody could know that something is wrong? Prometheus only knows when an alert started firing, so the lab also records when each alert arrived. Alertmanager sends every alert to the alert sink, a small Python service (`tools/alert-sink`) that takes the place of a pager: it stores each delivery with the time it came in, and never interprets it. It runs in namespace `monitoring`, and nothing leaves the cluster. Its image comes from a Dockerfile, which `make up` and `make images` build with Docker's buildx.

- **What a record holds.** One line of JSON for each alert in each delivery: when the sink received it (`received_at`), an ID for the delivery, whether the alert was firing or resolved, when it started and ended, its fingerprint, labels and annotations, and why Alertmanager sent it.
- **Stored, then answered.** The sink answers 200 only once the line is on disk. When it can't write, it answers 500, and Alertmanager tries again every few seconds until it can. A request that will never be valid gets a 4xx, which Alertmanager doesn't retry, and a line in the sink's log that says what was wrong.
- **Each alert alone, and at once.** Alertmanager sends each alert on its own, without waiting for others. A pager needs the opposite: grouping, so that one outage isn't forty pages, at the price of a wait (`group_wait`, 30 s by default). A time to alert measured here doesn't include that wait. The end of an alert is sent at the next tick of a 10 s clock (`group_interval`).
- **Some deliveries are repeats.** Alertmanager delivers at least once, and the sink keeps every delivery. When Alertmanager's pod is replaced, or its process is killed, it no longer knows what it sent, and sends every firing alert again. So the time an alert arrived is that of its *earliest* record with the same `fingerprint` and `starts_at`.
- **What never arrives.** While the sink is away, Alertmanager keeps trying, but an alert that starts and ends in that time is never delivered. An alert that ends and fires again within one 10 s tick looks unchanged to Alertmanager, which sends neither; the end that does come, later, carries the new start. And an alert that ends while Alertmanager's pod is replaced has a record of its start only, as Alertmanager doesn't report the end of an alert it doesn't remember. `make smoke` then calls it still firing until the sink's pod is replaced. Prometheus's own `ALERTS` series has the truth in both cases.
- **An end that isn't one.** If Prometheus falls silent, Alertmanager declares its alerts over 4 minutes after the last word it had. Once Prometheus is back, an alert that still fires is delivered again, with the same start.
- **Where the records are.** In a file on the sink pod's `emptyDir`, which goes with the pod. The sink prints each record too, so Loki keeps a copy for a day.
- **What `make smoke` checks,** without sending an alert: the sink is ready, the configuration Alertmanager runs sends to it, no delivery failed since the checks began, and no alert in the record is still firing.

To read the records, all of them or those received since a given time:

```sh
kubectl --context kind-lab get --raw '/api/v1/namespaces/monitoring/services/alert-sink:http/proxy/alerts'
kubectl --context kind-lab get --raw '/api/v1/namespaces/monitoring/services/alert-sink:http/proxy/alerts?since=2026-11-14T09:00:00Z'
```

or in Grafana's Explore, with the Loki data source, those of every sink pod: `{service_name="alert-sink"} |= "alert received"`.

To test the whole path, `make alert-test` fires a real alert, `AlertPathTest`, and follows it. The rule is always loaded, and fires while a ConfigMap named `alert-test` exists in namespace `monitoring`. The target creates it, waits for the delivery, checks the alert's severity, summary and links, opens the runbook's page, checks that the [Journeys dashboard](#dashboards) shows the alert, deletes the ConfigMap, and waits for the delivery that says the alert is over. It prints how long each stage took. In 14 runs started at random moments, the alert was delivered 4.2 to 9.0 s after the switch (median 7.5 s). Nearly all of that is Prometheus noticing, with a scrape and a rule evaluation every 5 s; once Prometheus fired, the delivery took under 0.1 s.

Every alert links to a runbook in `docs/runbooks/`, on branch `main` on GitHub, where whoever is paged can open it. So `make alert-test` fails on a runbook that isn't pushed yet, after making every other check.

## Logs

`kubectl logs` reads a container's log file on its node, so a pod's logs go with the pod: once a rollout, a drain or an experiment has deleted it, they are gone, which is just when an incident needs them. So every pod's lines are copied, as they are written, to [Loki](https://grafana.com/oss/loki/), in namespace `monitoring`, and Grafana queries them there. The files are in `platform/observability/`.

- **What is collected.** Every container's stdout and stderr, on all four nodes, the control plane's included: the services, Postgres, the gateway, the metrics stack, Kubernetes' own components. The one exception is the collector's own logs. An [OpenTelemetry Collector](https://opentelemetry.io/docs/collector/) on each node (a DaemonSet) reads the log files the kubelet writes under `/var/log/pods`, adds what Kubernetes knows about each pod, and sends the lines to Loki over OTLP. It reads each new file from its start, so a fresh cluster's first lines arrive too, and it keeps its place in each file on the node, so a restarted collector carries on where the last one stopped and reads no line twice. While Loki is away, it keeps what it has read in memory and retries until Loki is back, then reads on from the files. A collector that stops normally sends what it has queued first; one that is killed outright loses the lines it had queued but not yet sent.
- **How lines are found.** Loki indexes only a few labels per stream, chosen so streams outlive pods: `service_name`, `k8s_namespace_name`, `k8s_container_name` and the workload (`k8s_deployment_name`, `k8s_statefulset_name`, `k8s_daemonset_name`, `k8s_job_name`). Everything that changes with each pod is stored with each line as structured metadata instead: `k8s_pod_name`, `k8s_pod_uid`, `k8s_node_name`, the container's restart count, the stream (stdout or stderr). Select a stream with labels, then filter on metadata with `| name="value"`, no parsing needed. The control plane's static pods (etcd, the API server, the scheduler, the controller manager) are the exception: the kubelet names their log directories after their manifests, not after the pods the API server shows, so the collector can't match them, and their lines carry no node or workload.
- **The services' lines.** The services write JSON lines. The collector reads each one's `level` into the line's severity (`severity_text`, and Loki's `detected_level`), and its `trace_id` and `span_id` into the line's trace context, which Loki stores as metadata too. The line itself stays exactly as written. Other components' lines aren't parsed; Loki still finds a level in most of them.
- **For a day.** Loki keeps 24 hours, and deletes older lines. Like Prometheus's data, its data lives in its pod, on an `emptyDir` limited to 1 GiB: when the Loki pod goes, every log goes with it. The lab sends Loki about 1 KB a second, which it stores in some 10 MB a day; Loki has no limit by size, so the volume's limit is the backstop.
- **One Loki.** Loki runs as one process, in one pod, with one tenant. Its gateway, caches, canary and anonymous usage reports are off.
- **When `make up` returns.** Its log steps wait until Loki has lines from every node written since the wait began, not only until the pods are ready, and until Prometheus scrapes Loki and every collector.
- **Its metrics.** Prometheus scrapes Loki (what it receives and refuses, its streams, its storage) and each collector (lines read, sent and failed, its queue).
- **What `make smoke` checks.** Loki is ready and Grafana's Loki data source works; the stream labels are as above, never the pod or the node; every node sent lines in the last 5 minutes. Then the point of it all: it deletes one of the two worker pods, as a rollout would, waits until the pod is gone and `kubectl logs` can no longer read it, and finds the pod's last line, `shutdown: stopped`, in Loki by the pod's name. Every JSON line the services wrote in the last 10 minutes has a severity. Last, it waits until the worker has both replicas ready again, and scraped.

To read a deleted pod's logs, open Grafana's Explore (<http://localhost:3000/explore>), pick the Loki data source, and query, for example:

```logql
{service_name="worker"} | k8s_pod_name="worker-7b84d754fd-2kg27"
```

The pod's name is in the metadata of any of its lines: `{service_name="worker"}` alone shows each line's pod. A few more:

```logql
{k8s_namespace_name="app"} | severity_text="ERROR"                          # the services' errors, without parsing a line
{k8s_namespace_name="app"} | trace_id="4bf92f3577b34da6a3ce929d0e0e4736"    # one request's lines, across every service
{k8s_namespace_name="app", k8s_container_name="postgres"} |= "checkpoint"   # Postgres's lines with a word in them
sum by (k8s_node_name) (count_over_time({k8s_namespace_name=~".+"}[5m]))     # lines per node
```

The services log each request at the `debug` level only. To see a request's lines, raise one service's level and, once its new pods serve (the old ones keep serving for a few seconds as they stop), send the request with a trace of your choosing:

```sh
kubectl --context kind-lab --namespace app set env deployment/orders LOG_LEVEL=debug
curl -i -X POST localhost:8080/orders -H 'Idempotency-Key: try-2' -H 'traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01' -d '{"item_id": 7, "quantity": 1}'
```

then query `{k8s_namespace_name="app"} | trace_id="4bf92f3577b34da6a3ce929d0e0e4736"`. The level stays raised until the next `make up`, which puts the manifests' value, `info`, back. To put it back yourself: `kubectl --context kind-lab --namespace app set env deployment/orders LOG_LEVEL=info`.

## The database

Postgres runs on [CloudNativePG](https://cloudnative-pg.io), an operator that runs each database from a `Cluster` resource. Its files are in `platform/data/`.

- **What runs where.** The operator runs in namespace `cnpg-system`. The orders database, `orders-db`, runs in namespace `app`, next to the services that will use it: two Postgres 18 instances, a primary and a streaming replica, always in different zones. Each keeps its data on a volume on its own node.
- **How services reach it.** Through the Service `orders-db-rw`, which always leads to the primary; `orders-db-ro` leads to the replica, and `orders-db-r` to either. The operator generates the credentials and keeps them in the Secret `orders-db-app` in namespace `app`: user `orders`, database `orders`, host `orders-db-rw`, and a password made for this cluster. The app's connections use TLS and check the server's certificate against the CA the operator made for this cluster, from the Secret `orders-db-ca` (`sslmode=verify-full`), so nothing in between can pose as the database.
- **When the primary is lost.** The operator promotes the replica and points `orders-db-rw` at it. The lost instance comes back under the same name, on the same node, as the new replica. Replication is asynchronous, so a failover can lose the last writes the replica hadn't received. Measured by deleting the primary's pod, six times: writes through `orders-db-rw` worked again after 2.5 to 3 s, and both instances were ready again after 12 to 14 s.
- **Stopping without waiting for the pools.** Postgres's polite "smart" shutdown waits for clients to disconnect, and connection pools never do, so a deleted primary, a drain or hibernation waited the operator's default 180 s before the failover could start. `smartShutdownTimeout: 0` skips straight to the "fast" shutdown. Measured under traffic from all three services: writes worked again 3.3 s after the primary's pod was deleted, instead of 184 s.
- **Planned changes.** A change that restarts the instances, such as a new image, restarts the replica first, then hands it the primary role with a switchover, so writes stop only for the handover: about 6 s, measured.
- **Its metrics.** Prometheus scrapes each instance's exporter, through `platform/data/podmonitor.yaml`, and the operator. Grafana has the official CloudNativePG dashboard, which the operator's chart provides. `make smoke` checks that both instances report.
- **What `make smoke` checks.** The cluster is healthy, with its instances in two zones; the replica streams from the primary, and a row written on the primary can be read on the replica; and the generated credentials connect through `orders-db-rw` to the primary.

For a psql session on the primary (`make up` prints which instance that is):

```sh
kubectl --context kind-lab --namespace app exec -it orders-db-1 -- psql orders
```

## The app

The services are small Go programs in one module, in `app/`. A user's requests reach `api` through the gateway; `api` reads the catalog itself and hands orders to `orders`; `worker` charges each order at `payments-sim` and completes it.

```text
browse        GET /catalog, /catalog/<id>   gateway -> api -> Postgres (catalog_items)
place order   POST /orders                  gateway -> api -> orders -> Postgres (the order and its job, one transaction)
view order    GET /orders/<id>              gateway -> api -> orders -> Postgres
process       (no request)                  worker <- the job queue (River, in Postgres)
                                            worker -> payments-sim (the charge), then Postgres (the order completed)
```

- **api.** The public surface, behind the gateway. `GET /catalog?after=<id>&limit=<n>` pages through the catalog by id: 20 items by default, 100 at most, with the next page's URL in `next` until the last page. Paging is by key, not by offset, so a page deep in the catalog costs what the first does. `GET /catalog/<id>` reads one item. `POST /orders` needs an `Idempotency-Key` header, then goes to orders as it came; `GET /orders/<id>` too. orders' answers come back as they were, with the `Location` of a new order in api's terms (`/orders/<id>`). api waits `ORDERS_TIMEOUT` (3 s) for orders, a little longer than orders waits for the database, so that orders' own 503 reaches the client; after that api answers 504, and 502 when orders can't be reached at all. Its readiness checks the database only, never orders, so an orders outage doesn't take browsing with it. Two replicas, in different zones.
- **worker.** Works the `process_order` jobs that orders queues. For each, it reads the order, charges payments-sim with the order's ID as the `Idempotency-Key`, and then, in one short transaction, marks the order `completed` with the charge's `charge_id` and completes the job. Nothing is held in the database while payments-sim answers, so a slow or failing payments-sim can't use up the database's connections. River delivers a job at least once: a job that runs again, after a crash, is charged with the same key and gets the same charge. A failed attempt is tried again later, with River's backoff (1 s, 16 s, 81 s and on, up to 25 attempts). An attempt may take `JOB_TIMEOUT` (10 s), the charge `CHARGE_TIMEOUT` (2 s); a job whose worker died is run again a minute or so later (River looks for them every 30 s; 71 s, measured); at shutdown, running jobs get 10 s, then go back to the queue. Two replicas, in different zones, each working up to 10 jobs at once. It has no Service: it serves only its probes and metrics.
- **payments-sim.** `POST /charge` with `{"order_id": "o-1", "amount_cents": 1250}` waits `LATENCY` (50 ms), then answers 200 with a `charge_id`, or 503 for the fraction `ERROR_RATE` (0) of charges. Both are environment variables, so an experiment can make the provider slow or failing without code changes. A change made by hand, such as `kubectl --context kind-lab --namespace app set env deployment/payments-sim ERROR_RATE=0.5`, lasts until the next `make up`, which puts the manifests' values back. With an `Idempotency-Key` header, the first successful charge under the key is remembered, and the same request again gets the same answer, as from a real provider (`charge_replays_total` counts them); the same key for another charge gets 422. It remembers up to 25,000 keys, for an hour, in memory only: a restart forgets them. One replica: it plays an outside dependency, not part of the system under test.
- **orders.** Stores orders; it is internal, for the api to call, and the gateway doesn't route to it. `POST /internal/orders` with an `Idempotency-Key` header and `{"item_id": 42, "quantity": 2}` stores the order, at the item's price, and queues its `process_order` job in the same transaction, then answers 201 with the order. The same request again, with the same key, gets the same order back (200) and queues nothing, so a client can retry safely; the same key with a different request gets 422. `GET /internal/orders/<id>` reads an order back, with its `charge_id` once the worker has completed it. Each request's database work has `REQUEST_TIMEOUT` (2 s), then gets 503. Two replicas, in different zones; `/readyz` fails while the database doesn't answer, so a pod that can't reach it gets no traffic, and isn't restarted.
- **The schema.** SQL migrations in `app/internal/schema`, numbered in order and applied with [goose](https://github.com/pressly/goose), build the orders database: the tables of [River](https://riverqueue.com), the job queue, which keeps its jobs in Postgres; the catalog, 1,000 items whose names and prices are computed from their IDs, so every database has the same; and the orders. `make up` runs them as the Kubernetes Job `migrate` (`app/deploy/migrate`) before it applies the services, so a service never meets an older schema than its own. The Job runs again only when it changes, as it does with every new migration, since that means a new image, and it applies only what is pending. If it fails, `make up` stops and prints its logs, and the services keep running as they were. The last run's log: `kubectl --context kind-lab --namespace app logs job/migrate`.
- **What every service shares** (`app/internal/`).
  - Settings come from environment variables only, and a bad setting stops the service with every problem listed at once.
  - Logs are JSON lines that name the service and its version, plus the `trace_id` and `span_id` of the request they belong to. Each request continues the trace of its `traceparent` header, or starts one; no tracing backend is installed yet.
  - A service with a database connects through `app/internal/database`: a pool of up to `DB_MAX_CONNS` (8) connections per pod, opened only when needed, so a service whose database is down starts and waits, not ready, instead of crash-looping. Its `db_pool_*` metrics say how many connections are in use, idle or opening, and how often and how long requests waited for one.
  - `/metrics` has `http_server_requests_total` and `http_server_request_duration_seconds` by method, route and status code, with the gateway's buckets. The route is the pattern that matched, such as `/charge` or `/orders/{id}`, never the raw path, so the number of series stays fixed. `build_info` names the commit each pod runs.
  - A service's calls to another are counted too, from the caller's side: `http_client_requests_total` and `http_client_request_duration_seconds` by peer (`orders`, `payments-sim`), method and status code, or `timeout` or `error` when no answer came. Each call carries the caller's trace in its `traceparent` header.
- **Probes.** `/livez` answers while the process can serve at all, and checks no dependency: a slow database must never make Kubernetes restart every pod. `/readyz` also runs the service's dependency checks, and only takes the pod out of the Service's endpoints.
- **Shutdown.** On SIGTERM, readiness fails at once while the server keeps serving for `SHUTDOWN_DELAY` (5 s), as the pod leaves its Service's endpoints and the gateway and kube-proxy catch up. Then it stops accepting connections and lets in-flight requests finish, for up to `SHUTDOWN_TIMEOUT` (20 s). Measured with two replicas behind the gateway at 100 requests/s, deleting one pod per run: with no delay, one run in five lost 15 requests (502 from the gateway); with the 5 s delay, none in four. Through the Service alone, kube-proxy dropped the pod fast enough that no run lost a request either way.
- **Images.** `make up` and `make images` build them with [ko](https://ko.build): each binary goes on top of distroless `static` (a nonroot user, CA certificates, no shell), for arm64 and amd64, with no Dockerfile. They're pushed to the lab's registry on `localhost:5001` and deployed by digest. Builds are reproducible, so an unchanged tree gives the same digests and a second `make up` changes nothing.
- **Manifests.** `app/deploy/base` holds them, for Kustomize, with the journeys' HTTPRoutes. `make up` renders them and ko writes in each image's digest; the result is kept in `.cache/app/manifests.yaml`, and the migrate Job's in `.cache/app/migrate.yaml`. One PodMonitor scrapes every service, each as a job named after it (`job="api"`, `job="worker"`), the worker too, which has no Service.
- **The queue, measured from the database.** How many orders wait, and for how long, isn't measured by the worker: a gauge the worker exported would vanish with the worker, which is when it is needed. CloudNativePG's exporter runs two queries of ours on the primary, from `platform/data/orders-db-queries.yaml`: `cnpg_orders_pending_count` and `cnpg_orders_pending_oldest_age_seconds`, and `cnpg_process_order_jobs_count` by River state (every state present, 0 included). The worker reports what only it knows: `order_completion_seconds`, from placed to completed, with 30 s, the freshness threshold, as a bucket edge; `job_attempts_total` by outcome; and `jobs_in_progress`.
- **Resources and security.** CPU and memory requests equal their limits (Guaranteed QoS), sized from measurements written next to them. The platform creates namespace `app` (`platform/cluster/app-namespace.yaml`) and enforces the restricted Pod Security level there: a pod that could run as root, keeps a Linux capability or has no seccomp profile is refused. The app deploys into the namespace and doesn't own it, so removing the app can't remove the database.
- **Tests.** `make test` runs the Go tests with the race detector. Those that need Postgres run it in Docker, through [testcontainers-go](https://golang.testcontainers.org): one container per test package, on the very image the cluster runs (read from `platform/data/orders-db.yaml`), and a database of its own for each test, copied from a template. Without Docker they fail, and say so, rather than skip.
- **Checked before a cluster exists.** `make lint` checks the rendered app manifests and every manifest under `platform/` with [kubeconform](https://github.com/yannh/kubeconform), strictly, against schemas for the cluster's Kubernetes version, pinned to commits in `platform/versions.yaml`. The first run downloads the schemas it needs into `.cache/`.
- **Every image by digest.** A tag can be moved to other content; a digest can't. So `make lint` also renders every Helm chart and manifest, and fails on an image without a digest, naming it and what uses it. It reads the Dockerfile's and ko's base images and `platform/versions.yaml` too.
- **What `make smoke` checks.** Every service is fully rolled out and the migrate Job completed. payments-sim is ready, answers a charge, and the same charge again, with the same key, with the same charge ID. orders is ready, places an order, gives the same order back for the same request again, and reads it back, and the order's job is in River's table. Then each journey through the gateway, as a user takes it: the catalog's first page (20 items and a `next` link) and last page (none), an item, an unknown item (404) and a bad page (400); an order without a key (400), with a key (201 and its `Location`), and the same again (200, the same order); then the order, read until the worker has completed it with a `charge_id`, within 30 s. Prometheus saw all of it: each journey at the gateway, each service's requests and calls, the worker's completed order, and the queue's gauges.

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

## What the lab costs to run

`make budget` measures the running lab, to know what it needs of a machine, and whether a change made it need more. It lets the lab settle for a minute, watches it for five with nobody using it, and writes two files to `evidence/<run>/`, which git ignores: `summary.md`, a page to read, and `budget.json`, with every number behind it. A run is named after the time and the commit, or after `LAB_RUN_ID` if you set it.

Two targets say how much of the machine must stay free with the lab at rest, for the load and the experiments to come:

- **At least 30% of the memory.** What Linux calls available, of the memory of Docker's machine: on macOS, that is the VM.
- **At least 20% of the CPU.** What is neither busy nor stolen, that is, given to another machine by the host they share. Busy is the time spent working, added up. It isn't "100% minus idle", since the idle counter of OrbStack's VM runs slow, and would make the lab look several times busier than it is.

Both are met with room to spare, on GitHub's runners and on a laptop: [the measured budget](docs/budget.md).

A missed target is reported and fails nothing. The command fails only when it can't measure, as when a query to Prometheus returns nothing.

It also records how long the last `make up` took, step by step. That is a setup time only if `make up` created the cluster, and the summary says when it didn't. What the image caches held at the start is recorded with it: on a slow connection, downloading the images can take longer than all the rest. For a setup time and the rest together:

```sh
make down && make up && make budget
```

### On GitHub's runners

The workflow [`smoke`](.github/workflows/smoke.yml), started by hand from the Actions tab, does all of it on two fresh runners, one x64 and one arm64: `make up`, `make smoke`, `make budget`, and `make down` at the end. The summary appears on the run's page, a missed target as a warning, and each runner's `evidence/` folder is kept as an artifact, whether the run passed or failed. To try again after a failure, start a new run, or re-run only the failed jobs: "Re-run all jobs" makes GitHub delete the artifacts of the attempt before. A runner starts with empty image caches, so it downloads every image. Two runs never get quite the same machine, so compare several before you trust a difference.

### When a run fails

`make snapshot` saves what the lab looks like into `evidence/<run>/snapshot/`: its nodes, pods and events, the description and the logs of every pod that isn't healthy, the logs of the services and the gateway in any case, the containers, the disk and the memory of the machine, the errors of the image caches, such as a registry's rate limit, and the steps of the last `make up`, down to the one it died in. It works on a lab in any state, half-built or not there at all, and never saves a Secret.

`make rehearse` does what the workflow does, on this machine: **it deletes the running lab**, then makes a new one, checks it and measures it, up to the first failure. Whatever happened, it then takes a snapshot, deletes the lab, and says which stage failed. The image caches keep their contents.

## Contributing

Run `make pr` before you push. The pull request check runs exactly the same thing.

To run the fast linters on every commit, install the hooks in `.pre-commit-config.yaml` with `prek install` (or `pre-commit install`).

## License

[Apache-2.0](LICENSE).
