# Running the lab

## What you need

- macOS or Linux.
- A Docker-compatible runtime whose VM has **4 CPUs and 10 GB of memory**. This laptop profile keeps timing close to the free CI runner (4 vCPUs, 16 GB). The memory is lower because a 16 GB laptop can't give a VM 16 GB.
  - OrbStack: `orb config set cpu 4`, `orb config set memory_mib 10240`, then restart OrbStack.
  - Colima: `colima start --cpu 4 --memory 10`.
  - Docker Desktop: Settings → Resources.
- Docker's [buildx](https://docs.docker.com/build/install-buildx/), which builds one of the images. OrbStack and Docker Desktop include it; with Colima, install it yourself.
- [mise](https://mise.jdx.dev), which installs every other tool at a pinned version.

## First steps

```sh
make tools   # install the pinned tools
make help    # list every target
make pr      # run the same checks as a pull request
```

`make tools` also installs the Helm plugin helm-diff. Helm and helmfile keep all their state in `.cache/` in the repository, never in your home directory.

`make pr` needs Docker running too: the Go tests that use Postgres run it in a container (see [The app](app.md#tests-and-checks)).

## The local cluster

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

Prometheus's own UI is on <http://localhost:9090>, to try a query, or to see what is scraped. It has no login: whoever reaches the port can read every metric, and add false ones. That is why it listens on 127.0.0.1 only, where nobody but this machine's users can reach it.

The first `make up` on a machine downloads every image the lab runs, which takes a while on a slow link. Four pull-through caches, one per registry (Docker Hub, quay.io, ghcr.io and registry.k8s.io), keep each image they fetch in a Docker volume. `make down` keeps those volumes, so the next `make up` pulls from this machine in seconds; each run prints how much the caches hold. `make clean` deletes the lab and the caches' contents.

The cluster listens on 127.0.0.1 only: port 8080 for the gateway, 3000 for Grafana, 9090 for Prometheus and 5001 for the image registry. If 8080, 3000 or 9090 is taken, pick other ports when you create the cluster, for example `LAB_GATEWAY_PORT=18080 LAB_GRAFANA_PORT=13000 LAB_PROMETHEUS_PORT=19090 make up`.

## The baseline load

A system that nobody uses has no errors. `make baseline` gives the lab its users: the same traffic every time, so that two days, or two versions, can be compared. It needs a running lab.

```sh
make baseline              # for 30 minutes
make baseline MINUTES=1    # to try it out
```

[k6](https://grafana.com/docs/k6/latest/) sends 40 requests a second, as `load/baseline.js` describes them:

| Journey | Requests a second | What they ask for |
| --- | ---: | --- |
| `browse` | 32 | A page of the catalog, then three single items, and so on through the catalog. |
| `place-order` | 6 | An order for one piece of an item, the next item each time. |
| `view-order` | 2 | One of 20 orders, which are placed just before the clock starts. |

- **From outside.** k6 runs on your machine, not in the cluster, and comes in through the gateway's host port, as a user does. What measures the lab must not go down with it.
- **At a fixed rate.** Users don't wait for each other, so each request starts when it is due, whatever became of the ones before. A load that slowed down with the lab would hide the slowness it is there to find.
- **Never random.** The number of a request decides what it asks for. Only the orders' `Idempotency-Key`s are new in each run: with the old ones, the lab would answer with the old orders and place none.
- **Patient.** k6 waits 20 s for an answer, longer than the gateway waits for a service (15 s), so a request that hangs is counted as failed on both sides. 800 requests can then be waiting at once, and each needs a virtual user of its own. So k6 makes 840 before it starts, each with its own connection to the gateway.
- **Watched while it runs.** Every 5 seconds, k6 sends what it has measured to Prometheus (see [Metrics](observability.md#metrics)). If Prometheus is away, k6 goes on sending traffic all the same.

At the end it prints how many requests of each journey were planned, sent and failed, and how long those that worked took: the median (p50), the p99 and the slowest. The table is kept in `evidence/<run>/baseline/summary.md`, next to k6's own numbers (`k6.json`) and its log (`k6.log`), which has a line for each request that got no answer.

**Failed requests are a result, and the command succeeds.** It fails when the measurement did, and such a run says nothing about the lab:

- A request was due but never sent, because every virtual user was still waiting for an answer.
- A journey sent less than 95% of its planned requests.
- k6 didn't get to the end: it was stopped (Ctrl-C), it died, or one of the 20 orders to view wasn't accepted.

## What the lab costs to run

`make budget` measures the running lab, to know what it needs of a machine, and whether a change made it need more. It lets the lab settle for a minute, watches it for five with nobody using it, and writes two files to `evidence/<run>/`, which git ignores: `summary.md`, a page to read, and `budget.json`, with every number behind it. A run is named after the time and the commit, or after `LAB_RUN_ID` if you set it.

Two targets say how much of the machine must stay free with the lab at rest, for the load and the experiments to come:

- **At least 30% of the memory.** What Linux calls available, of the memory of Docker's machine: on macOS, that is the VM.
- **At least 20% of the CPU.** What is neither busy nor stolen, that is, given to another machine by the host they share. Busy is the time spent working, added up. It isn't "100% minus idle", since the idle counter of OrbStack's VM runs slow, and would make the lab look several times busier than it is.

Both are met with room to spare, on GitHub's runners and on a laptop: [the measured budget](budget.md).

A missed target is reported and fails nothing. The command fails only when it can't measure, as when a query to Prometheus returns nothing.

It also records how long the last `make up` took, step by step. That is a setup time only if `make up` created the cluster, and the summary says when it didn't. What the image caches held at the start is recorded with it: on a slow connection, downloading the images can take longer than all the rest. For a setup time and the rest together:

```sh
make down && make up && make budget
```

### On GitHub's runners

The workflow [`smoke`](../.github/workflows/smoke.yml), started by hand from the Actions tab, does all of it on two fresh runners, one x64 and one arm64: `make up`, `make smoke`, `make budget`, and `make down` at the end. The summary appears on the run's page, a missed target as a warning, and each runner's `evidence/` folder is kept as an artifact, whether the run passed or failed. To try again after a failure, start a new run, or re-run only the failed jobs: "Re-run all jobs" makes GitHub delete the artifacts of the attempt before. A runner starts with empty image caches, so it downloads every image. Two runs never get quite the same machine, so compare several before you trust a difference.

### When a run fails

`make snapshot` saves what the lab looks like into `evidence/<run>/snapshot/`: its nodes, pods and events, the description and the logs of every pod that isn't healthy, the logs of the services and the gateway in any case, the containers, the disk and the memory of the machine, the errors of the image caches, such as a registry's rate limit, and the steps of the last `make up`, down to the one it died in. It works on a lab in any state, half-built or not there at all, and never saves a Secret.

`make rehearse` does what the workflow does, on this machine: **it deletes the running lab**, then makes a new one, checks it and measures it, up to the first failure. Whatever happened, it then takes a snapshot, deletes the lab, and says which stage failed. The image caches keep their contents.
