# Reliability Lab

Reliability Lab runs a small shop on Kubernetes, breaks it on purpose, and checks whether customers would have noticed.

![Animation: a nightly job builds a Kubernetes cluster on kind, then runs four experiments. An instance crash, a slow database and a bad release stay within the objective and pass. The slow database again, after a change removed the timeouts, drops below it, fires an alert and fails. The report is published and the cluster deleted.](docs/media/game-day.gif)

**The goal.** Every night, a CI job builds a throwaway cluster, runs a set of failure experiments, and grades each one against targets (SLOs) set in advance. A change that makes the shop less resilient fails the run, the way a bug fails a unit test.

**Where it is today.** The shop and its monitoring work, on a laptop and in GitHub Actions, and [seven targets](docs/slos.md) say what users can count on. The lab kept all seven in eleven of [twelve runs](docs/slos.md#what-the-targets-rest-on) of 30 minutes, among them all ten on GitHub's runners. One of the two on a laptop broke one. The experiments come next ([roadmap](#roadmap)).

**Here to learn?** Every part of this lab is also a lesson: [let's learn](#lets-learn).

## What a failure looks like

You can already break the shop by hand. Here the payment provider refuses every charge for 90 seconds:

![Animation of a recorded outage: the share of requests answered without an error stays at 100%, while orders waiting climb to 521 and the oldest waits 107 seconds, past its 30-second limit. Once the provider is back, the worker's retries clear the backlog.](docs/media/outage.gif)

No customer saw an error, and no order was lost. But 433 of the 1,981 orders finished late, which counting failed requests would never show. So the lab also has [a target](docs/slos.md) for how long an order may take: 99% must be completed within 30 seconds.

## Try it

You need macOS or Linux, [mise](https://mise.jdx.dev), and Docker with 4 CPUs and 10 GB of memory ([setup help](docs/running.md#what-you-need)).

```sh
make tools   # install everything else, at pinned versions
make up      # build the cluster and deploy it all: about 6 minutes, longer the first time
make smoke   # check that every part works
```

Place an order:

```sh
curl -X POST localhost:8080/orders -H 'Idempotency-Key: first' -d '{"item_id": 42, "quantity": 2}'
```

See it on the [Journeys dashboard](http://localhost:3000/d/lab-journeys). The user is `admin`, and `make grafana-password` prints the password.

Now break the payments, place a few more orders, each with a new key, and watch them wait:

```sh
# break: every charge is refused
mise exec -- kubectl --context kind-lab -n app set env deployment/payments-sim ERROR_RATE=1
# repair
mise exec -- kubectl --context kind-lab -n app set env deployment/payments-sim ERROR_RATE=0
```

`make down` deletes the lab, and `make help` lists every other command.

## How it works

Taking an order and charging for it are separate steps, so a payment problem doesn't stop anyone from ordering:

![Animation of one real order: curl sends it to Traefik, api and orders. One Postgres transaction stores the order and queues its job, and the client gets 201 with the status pending. A worker then charges the payment provider and marks the order completed, 359 ms after it was placed.](docs/media/one-order.gif)

Metrics show that something is wrong, alerts tell somebody, and logs help to find out why:

![Animation: Prometheus scrapes the gateway, the services, Postgres and Kubernetes, and Grafana draws the result. When a rule is true, Alertmanager sends an alert to the alert sink, with links to a runbook and a dashboard. An OpenTelemetry Collector on every node sends logs to Loki, which still has a deleted pod's last line when kubectl no longer finds the pod.](docs/media/signals.gif)

| Part | Built with | Code | Read more |
| --- | --- | --- | --- |
| Services | Go, River | `app/` | [The app](docs/app.md) |
| Gateway | Traefik, Gateway API | `platform/gateway/` | [The gateway](docs/gateway.md) |
| Database | Postgres, CloudNativePG | `platform/data/` | [The database](docs/database.md) |
| Monitoring | Prometheus, Alertmanager, Loki, OpenTelemetry, Grafana | `platform/observability/`, `reliability/`, `tools/` | [Metrics, alerts and logs](docs/observability.md) |
| Targets | One YAML file per SLO | `reliability/slos/` | [What the lab promises](docs/slos.md) |
| Load | k6 | `load/` | [The baseline load](docs/running.md#the-baseline-load) |
| Faults | Chaos Mesh | `platform/chaos/` | [Faults](docs/running.md#faults) |
| Cluster and CI | kind, Helm, GitHub Actions | `platform/cluster/`, `.github/workflows/` | [Running the lab](docs/running.md) |

All of it takes about 4 GB of memory at rest, and about 5 GB under load, so it fits on a free GitHub runner ([measurements](docs/budget.md)).

## Finding the cause

When something breaks, the next question is why. An agent will read the recorded metrics, logs and events, without being told what was broken, and name the likely cause. [Temporal](https://temporal.io) runs its steps, so a crash doesn't lose the finished ones:

![Animation of a recorded prototype run: an LLM asks read-only tools one question at a time, and each result gets an evidence ID. The worker is killed during the fourth call, and a second worker repeats only that call. The agent answers that payments returned errors since 11:39:40 and cites three pieces of evidence. Code compares the answer with the fault that was really injected. A planned eval repeats this on recordings kept aside, and passes at 70% precision and 50% recall, if it also beats an if/else script.](docs/media/investigator.gif)

The lab caused the incident, so it knows the real answer, and code can score the agent. The agent only explains results: it never decides whether an experiment passed. This part is planned. The run above comes from a prototype, and one run doesn't show how often it is right.

## Let's learn

Each topic explains a few ideas in plain words, shows where this repo uses them and what happened when we measured, and gives you something to try.

| Topic | What it teaches you |
| --- | --- |
| [Queues](docs/learning/queues/README.md) | Doing slow work later without losing it, and why a job that runs twice must not charge twice |
| [Observability](docs/learning/observability/README.md) | Finding out what is wrong and who feels it, and why a p99 is only an estimate |
| [Targets and error budgets](docs/learning/targets/README.md) | Turning a promise into a number, spending the failures it allows, and waking somebody only when it matters |
| [Kubernetes](docs/learning/kubernetes/README.md) | Placing, checking and stopping copies of a service so that losing one goes unnoticed |
| [Networking](docs/learning/networking/README.md) | Following a request to the code that answers it, reading error codes, and setting time limits |
| [Databases](docs/learning/databases/README.md) | Keeping data correct, sharing connections, and carrying on when the main copy dies |
| [Reproducible builds](docs/learning/reproducible-builds/README.md) | Making sure that what you tested is what runs, today and next year |

More topics arrive as the lab grows: [what's coming](docs/learning/README.md#coming-later).

## Roadmap

- [x] One entry point, and every file checked on every pull request
- [x] The shop and its monitoring
- [x] Targets (SLOs), alerts when they are at risk, and runbooks
- [ ] **Next:** experiments as data files, a runner that grades them, and a report
- [ ] An agent that finds the cause of an incident, and is scored on it
- [ ] Nightly runs and a public site with the history
- [ ] Gradual rollouts that undo a bad release on their own
- [ ] Capacity limits, lost nodes and other platform faults
- [ ] Backups, and restores against the clock

## Contributing

Run `make pr` before you push. The pull request check runs exactly the same thing. To run the fast linters on every commit, use `prek install`.

## License

[Apache-2.0](LICENSE).
