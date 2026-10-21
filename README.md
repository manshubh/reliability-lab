# Reliability Lab

A small production-like system that breaks itself on purpose, recovers, and publishes what happened.

> **Under construction.** For now, the repository checks, the local cluster, its gateway, its metrics and its database work, with a stand-in behind the gateway until the real services land. This README grows as each part lands.

## What it will do

Every night, a CI job will:

1. Build a throwaway Kubernetes cluster.
2. Run a set of failure experiments against a small demo system: crashed instances, a slow database, a payment provider that disappears, a bad release, lost data.
3. Judge each experiment against service level objectives set in advance.
4. Publish a report, then delete everything.

The same commands run the whole thing on a laptop.

The point is evidence rather than claims. Each experiment states a hypothesis with numbers, and the report says whether the system held up. A change that makes the system less resilient fails the run, the way a broken function fails a unit test.

## Roadmap

1. **Foundations:** one entry point, and every file checked on every pull request. *(in progress)*
2. **The system and its telemetry:** four small Go services and Postgres on a local cluster, with metrics, logs and dashboards.
3. **Defining reliability:** SLOs, burn-rate alerts, runbooks and a baseline traffic profile.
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
| `reliability/` | SLO definitions, the source of truth, and the alerts and dashboards generated from them. |
| `experiments/` | One data file per failure experiment. |
| `load/` | Traffic profiles. |
| `tools/` | Python tools in one uv workspace: checks, game day runner, report builder. |
| `site/` | Static site templates. The built site is never committed. |
| `docs/` | Architecture, runbooks and postmortems. |
| `.github/workflows/` | CI. Every step calls a make target, so CI and a laptop run the same thing. |

## Quick start

You need:

- macOS or Linux.
- A Docker-compatible runtime whose VM has **4 CPUs and 10 GB of memory**. This laptop profile keeps timing close to the free CI runner (4 vCPUs, 16 GB). The memory is lower because a 16 GB laptop can't give a VM 16 GB.
  - OrbStack: `orb config set cpu 4`, `orb config set memory_mib 10240`, then restart OrbStack.
  - Colima: `colima start --cpu 4 --memory 10`.
  - Docker Desktop: Settings → Resources.
- [mise](https://mise.jdx.dev), which installs every other tool at a pinned version.

Then:

```sh
make tools   # install the pinned tools
make help    # list every target
make pr      # run the same checks as a pull request
```

`make tools` also installs the Helm plugin helm-diff. Helm and helmfile keep all their state in `.cache/` in the repository, never in your home directory.

To run the local cluster (one control plane and three workers, one per zone, an image registry, the metrics stack, the gateway and Postgres):

```sh
make up                                            # create it, or repair it; safe to run again
kubectl get nodes -L topology.kubernetes.io/zone   # every node Ready, workers in zones a, b and c
make smoke                                         # check every user journey, the database, and what the metrics saw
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

Every request enters through one gateway: [Traefik](https://traefik.io), configured only through the Kubernetes [Gateway API](https://gateway-api.sigs.k8s.io). Its files are in `platform/gateway/`.

- **Where requests go.** Port 8080 on your machine reaches a NodePort on the cluster, which forwards each request to one of two Traefik pods, in different zones, so the loss of a node doesn't close the door. Traefik sends it on to the `api` Service in namespace `app`. For now, `api` is a stand-in that answers 200 to everything.
- **How journeys are routed.** Each user journey has its own HTTPRoute: `browse` (`GET /catalog`), `place-order` (`POST /orders`) and `view-order` (`GET /orders/<id>`). Anything else gets a 404. A `PathPrefix` match covers whole path segments and ignores a trailing slash, so `GET /orders` also matches `view-order` (`/orders/`); that is how the Gateway API defines it.
- **Where the metrics come from.** Traefik counts and times every request it serves. The route's name is part of the `router` label of `traefik_router_requests_total` and `traefik_router_request_duration_seconds`, so each journey's SLOs are measured at the gateway, and the duration buckets include the SLO thresholds, 250 ms and 500 ms. Traefik gives up on a backend after 15 s and answers 504, so even a hung request is counted.

## Metrics

Prometheus, run by the Prometheus Operator, records what the system does. It comes from the [kube-prometheus-stack](https://github.com/prometheus-community/helm-charts/tree/main/charts/kube-prometheus-stack) chart, in namespace `monitoring`, with the lab's settings in `platform/observability/`. The operator's CRDs come from their own chart, [prometheus-operator-crds](https://github.com/prometheus-community/helm-charts/tree/main/charts/prometheus-operator-crds), so that chart upgrades reach them too; uninstalling it leaves them, and every monitor, in place. Grafana, also from kube-prometheus-stack, shows the metrics on <http://localhost:3000>, with the chart's default dashboards.

- **What is scraped.** The kubelet and cAdvisor on every node (each container's CPU and memory), CoreDNS, kube-state-metrics (the state of every Kubernetes object), node-exporter, and the stack itself. Monitors are picked up from every namespace, so each part's monitor can live next to it. etcd, the scheduler, the controller manager and kube-proxy aren't scraped: on kind they listen on 127.0.0.1 inside the node. Nor is the API server, whose metrics alone would cost about as much as all the rest.
- **The gateway and the journey label.** Each Traefik pod is scraped on its own, by `platform/gateway/podmonitor.yaml`. As Prometheus scrapes, it adds a `journey` label taken from the router's name, so `sum by (journey) (rate(traefik_router_requests_total[1m]))` gives each journey's request rate. The label depends only on the router, so it adds no series.
- **Every 5 seconds.** Targets are scraped and rules evaluated every 5 s rather than the usual 30 s or more. The lab's alerts use windows compressed from hours to minutes, which need several samples each.
- **For one run.** Data lives in the Prometheus pod (an `emptyDir`), for 12 hours or 1 GiB, whichever comes first: a cluster is thrown away after each run, and what a run found leaves it in its report.
- **Pushed samples too.** Prometheus accepts remote writes, so the load generator can send its own measurements.
- **No alerts by default.** The chart's recording rules stay, but every one of its alerting rules is removed: a healthy lab must fire no alert, and the lab's own alerts will come from its SLOs. `make smoke` checks that no alert fires and no alerting rule is loaded.
- **One VM underneath.** Every kind node is a container on the same Docker VM, so node-exporter reports the VM's CPUs and memory, the same on every node; per-node use comes from the kubelet's metrics.

## The database

Postgres runs on [CloudNativePG](https://cloudnative-pg.io), an operator that runs each database from a `Cluster` resource. Its files are in `platform/data/`.

- **What runs where.** The operator runs in namespace `cnpg-system`. The orders database, `orders-db`, runs in namespace `app`, next to the services that will use it: two Postgres 18 instances, a primary and a streaming replica, always in different zones. Each keeps its data on a volume on its own node.
- **How services reach it.** Through the Service `orders-db-rw`, which always leads to the primary; `orders-db-ro` leads to the replica, and `orders-db-r` to either. The operator generates the credentials and keeps them in the Secret `orders-db-app` in namespace `app`: user `orders`, database `orders`, host `orders-db-rw`, and a password made for this cluster.
- **When the primary is lost.** The operator promotes the replica and points `orders-db-rw` at it. The lost instance comes back under the same name, on the same node, as the new replica. Replication is asynchronous, so a failover can lose the last writes the replica hadn't received. Measured by deleting the primary's pod, six times: writes through `orders-db-rw` worked again after 2.5 to 3 s, and both instances were ready again after 12 to 14 s.
- **Planned changes.** A change that restarts the instances, such as a new image, restarts the replica first, then hands it the primary role with a switchover, so writes stop only for the handover: about 6 s, measured.
- **Its metrics.** Prometheus scrapes each instance's exporter, through `platform/data/podmonitor.yaml`, and the operator. Grafana has the official CloudNativePG dashboard, which the operator's chart provides. `make smoke` checks that both instances report.
- **What `make smoke` checks.** The cluster is healthy, with its instances in two zones; the replica streams from the primary, and a row written on the primary can be read on the replica; and the generated credentials connect through `orders-db-rw` to the primary.

For a psql session on the primary (`make up` prints which instance that is):

```sh
kubectl --context kind-lab --namespace app exec -it orders-db-1 -- psql orders
```

## Contributing

Run `make pr` before you push. The pull request check runs exactly the same thing.

To run the fast linters on every commit, install the hooks in `.pre-commit-config.yaml` with `prek install` (or `pre-commit install`).

## License

[Apache-2.0](LICENSE).
