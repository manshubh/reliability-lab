# Metrics, alerts and logs

## Metrics

Prometheus, run by the Prometheus Operator, records what the system does. It comes from the [kube-prometheus-stack](https://github.com/prometheus-community/helm-charts/tree/main/charts/kube-prometheus-stack) chart, in namespace `monitoring`, with the lab's settings in `platform/observability/`. The operator's CRDs come from their own chart, [prometheus-operator-crds](https://github.com/prometheus-community/helm-charts/tree/main/charts/prometheus-operator-crds), so that chart upgrades reach them too; uninstalling it leaves them, and every monitor, in place. Grafana, also from kube-prometheus-stack, shows the metrics on <http://localhost:3000>: the lab's own two [dashboards](#dashboards), and the chart's default ones for digging deeper.

- **What is scraped.** The kubelet and cAdvisor on every node (each container's CPU and memory), CoreDNS, kube-state-metrics (the state of every Kubernetes object), node-exporter, and the stack itself. Monitors are picked up from every namespace, so each part's monitor can live next to it. etcd, the scheduler, the controller manager and kube-proxy aren't scraped: on kind they listen on 127.0.0.1 inside the node. Nor is the API server, whose metrics alone would cost about as much as all the rest.
- **The gateway and the journey label.** Each Traefik pod is scraped on its own, by `platform/gateway/podmonitor.yaml`. As Prometheus scrapes, it adds a `journey` label taken from the router's name, so `sum by (journey) (rate(traefik_router_requests_total[1m]))` gives each journey's request rate. The label depends only on the router, so it adds no series.
- **Every 5 seconds.** Targets are scraped and rules evaluated every 5 s rather than the usual 30 s or more. The lab's alerts use windows compressed from hours to minutes, which need several samples each.
- **For one run.** Data lives in the Prometheus pod (an `emptyDir`), for 12 hours or 1 GiB, whichever comes first: a cluster is thrown away after each run. What was measured during a baseline run [is saved at its end](running.md#what-prometheus-measured-kept).
- **A new counter starts at 0.** A counter only exists once it has counted something: the gateway has one for each status code, and none for 503 before the first 503. If 20 requests fail before the next scrape, the first value Prometheus sees is 20. `rate()` and `increase()` compare two readings, so they would show no error at all, just when the trouble begins. So Prometheus also asks when each counter was born, and stores a 0 for that moment (the feature flag `created-timestamp-zero-ingestion`). The program has to know the answer: the gateway and the lab's services do, the database's exporter doesn't. `make smoke` checks it on one counter, a stand-in for all of them: it asks a worker pod that has just been made for pages that don't exist.
- **The users' side too.** Prometheus fetches everything itself, but for one thing: while [the baseline load](running.md#the-baseline-load) runs, k6 sends its own measurements, every 5 seconds, over OTLP, the protocol of OpenTelemetry. So what the users saw is next to what the gateway saw, under the same `journey` label: compare `sum by (journey) (rate(http_reqs_total[1m]))` with `sum by (journey) (rate(traefik_router_requests_total[1m]))`. k6's series have `job="k6"`, times in milliseconds, and the status `0` for a request that got no answer. Each run counts from 0 again. After its end, the last values stay visible for 5 minutes. One caution: k6 says that all its counters were born when it started. So the 0 of a first failure lies back there, and a rate over less time than that misses the failures of the first 5 seconds.
- **Only the lab's own alerts.** The chart's recording rules stay, but every one of its alerting rules is removed: a healthy lab must fire no alert, and several of the chart's fire on any kind cluster. Loaded are two alerts for each SLO ([From a promise to an alert](slos.md#from-a-promise-to-an-alert)), one for [users who get no answer](slos.md#when-nobody-answers), and a test alert that only fires on request (see [Alerts](#alerts)). `make smoke` checks that Prometheus runs exactly these, with the limits the files have now, that no rule fails, that every SLO is measured, and that no alert fires.
- **One VM underneath.** Every kind node is a container on the same Docker VM, so node-exporter reports the VM's CPUs and memory, the same on every node; per-node use comes from the kubelet's metrics.

### Dashboards

Two dashboards, in Grafana's folder "Reliability Lab". Each links to the other, for the same time range.

- **[Journeys](http://localhost:3000/d/lab-journeys): are users OK?** The alerts firing now and over time; how fast each promise uses up its error budget; each journey's requests, errors, latency and share of fast enough answers, measured at the gateway; the share of orders that are late, how long orders take to complete, how many are pending and for how long.
- **[Services](http://localhost:3000/d/lab-services): if not, why?** Each service's requests, errors and p99 latency; the same for the calls between them, as the caller sees them; whether the catalog's answers come from memory or from the database; the database connections in use and the waits for one; order jobs and their attempts; the circuit breaker of each worker; the pods ready, of those wanted; and the CPU and memory of each node.

How to read them:

- **Each panel explains itself.** Its description (the "i" next to the title) says what it answers and what a bad value looks like.
- **Rates are over the last minute.** Grafana's usual window grows as you zoom out, so the same moment would read differently at each zoom. Here it doesn't, and a spike shorter than a minute shows as a lower bump a minute long. One panel looks back 2 minutes: "Burn rate by SLO", because [both alerts](slos.md#from-a-promise-to-an-alert) do. With 2 requests a second, as `view-order` gets under the baseline load, a single failure in that time is a burn rate of 0.8. So a short bump there is no reason to worry.
- **0% errors is a measurement, a gap is not.** A ratio or a latency with no requests in the last minute has nothing to measure, so the line has a gap. In a total outage, "Fast enough" has one too: like [the latency SLO](slos.md), it leaves out the 5xx, and then no answer is left. "Errors by journey" shows 100% at that moment.
- **Percentiles are estimates.** They are read from histogram buckets, so they are only as fine as those: payments-sim answers in about 50 ms, and its p99 reads 99.5 ms, as its bucket ends at 100 ms. "Fast enough" is exact, because each threshold is a bucket's edge.
- **An order can fail without a single failed request.** Placing it only stores it; the charge comes later. With payments-sim refusing every charge, all the panels about requests stay healthy. "Pending orders" and "Oldest pending order" climb, and "Order completion time" stops, since it only sees orders that complete. 40 seconds later, when the first of those orders is judged, "Late orders" climbs too, and soon [the alert](slos.md) fires.

The dashboards are code, in `tools/dashboards`: Python, with Grafana's [Foundation SDK](https://github.com/grafana/grafana-foundation-sdk). The JSON it generates is committed in `reliability/dashboards`, so a change shows in review as the dashboard it makes. Grafana lets you try a change with "Make editable", but can't save it: these dashboards come from files. To change a panel:

1. Edit it in `tools/dashboards/src/lab_dashboards/journeys.py` or `services.py`. To add one, copy a panel like it. The limits of "Fast enough", the one for orders, and the shares in "Burn rate by SLO" come from the [SLO files](slos.md): to change one, change it there.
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

`make test` keeps those links and pages complete, without a lab or a network:

- **Every alert** is a `page` or a `ticket` ([what that means](policies/severity.md)), has a summary and a link to a dashboard, and links to its own runbook in the repository: the alert's name begins with the runbook's.
- **Every runbook** has the same six sections, each with something in it: What it means, Who is affected, First checks, Mitigation, Escalation, Related experiments.
- **No alert is forgotten.** The Makefile names the files with alerts (`test-runbooks`), and an alert in any other YAML file in `app/`, `platform/` or `reliability/` is an error.

It can't tell whether a page helps, only that its sections are there. Nor does it open a link: `make alert-test` does that, for the runbook of the test alert alone.

## Logs

`kubectl logs` reads a container's log file on its node, so a pod's logs go with the pod: once a rollout, a drain or an experiment has deleted it, they are gone, which is just when an incident needs them. So every pod's lines are copied, as they are written, to [Loki](https://grafana.com/oss/loki/), in namespace `monitoring`, and Grafana queries them there. The files are in `platform/observability/`.

- **What is collected.** Every container's stdout and stderr, on all four nodes, the control plane's included: the services, Postgres, the gateway, the metrics stack, Kubernetes' own components. The one exception is the collector's own logs. An [OpenTelemetry Collector](https://opentelemetry.io/docs/collector/) on each node (a DaemonSet) reads the log files the kubelet writes under `/var/log/pods`, adds what Kubernetes knows about each pod, and sends the lines to Loki over OTLP. It reads each new file from its start, so a fresh cluster's first lines arrive too, and it keeps its place in each file on the node, so a restarted collector carries on where the last one stopped and reads no line twice. While Loki is away, it keeps what it has read in memory and retries until Loki is back, then reads on from the files. A collector that stops normally sends what it has queued first; one that is killed outright loses the lines it had queued but not yet sent.
- **How lines are found.** Loki indexes only a few labels per stream, chosen so streams outlive pods: `service_name`, `k8s_namespace_name`, `k8s_container_name` and the workload (`k8s_deployment_name`, `k8s_statefulset_name`, `k8s_daemonset_name`, `k8s_job_name`). Everything that changes with each pod is stored with each line as structured metadata instead: `k8s_pod_name`, `k8s_pod_uid`, `k8s_node_name`, the container's restart count, the stream (stdout or stderr). Select a stream with labels, then filter on metadata with `| name="value"`, no parsing needed. The control plane's static pods (etcd, the API server, the scheduler, the controller manager) are the exception: the kubelet names their log directories after their manifests, not after the pods the API server shows, so the collector can't match them, and their lines carry no node or workload.
- **The services' lines.** The services write JSON lines. The collector reads each one's `level` into the line's severity (`severity_text`, and Loki's `detected_level`), and its `trace_id` and `span_id` into the line's trace context, which Loki stores as metadata too. The line itself stays exactly as written. Other components' lines aren't parsed; Loki still finds a level in most of them.
- **For a day.** Loki keeps 24 hours, and deletes older lines. Like Prometheus's data, its data lives in its pod, on an `emptyDir` limited to 1 GiB: when the Loki pod goes, every log goes with it. The lab sends Loki about 1 KB a second, which it stores in some 10 MB a day; Loki has no limit by size, so the volume's limit is the backstop.
- **One Loki.** Loki runs as one process, in one pod, with one tenant. Its gateway, caches, canary and anonymous usage reports are off.
- **When `make up` returns.** Its log steps wait until Loki has lines from every node written since the wait began, not only until the pods are ready, and until Prometheus scrapes Loki and every collector.
- **Its metrics.** Prometheus scrapes Loki (what it receives and refuses, its streams, its storage) and each collector (lines read, sent and failed, its queue).
- **What `make smoke` checks.** Loki is ready and Grafana's Loki data source works; the stream labels are as above, never the pod or the node; every node sent lines in the last 5 minutes. Then the point of it all: it deletes one of the two worker pods, as a rollout would, waits until the pod is gone and `kubectl logs` can no longer read it, and finds the pod's last line, `shutdown: stopped`, in Loki by the pod's name. Every JSON line the services wrote in the last 10 minutes has a severity. Then it waits until the worker has both replicas ready again, and scraped. The new pod is needed for one last check, of the metrics: that [a new counter starts at 0](#metrics).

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
