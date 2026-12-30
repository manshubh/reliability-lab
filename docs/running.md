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

To run the local cluster (one control plane and three workers, one per zone, an image registry, the metrics stack, the logs, the gateway, Postgres, a tool to break things with, and the app's services):

```sh
make up                                            # create it, or repair it; safe to run again
kubectl get nodes -L topology.kubernetes.io/zone   # every node Ready, workers in zones a, b and c
make smoke                                         # check every user journey, the database, the app, what the metrics saw, the alerts' path, the logs, and that a fault works
make alert-test                                    # fire a test alert and follow it to where it is delivered
curl -i localhost:8080/catalog                     # one request, the way a user sends it
make grafana-password                              # then sign in to http://localhost:3000 as admin
make sweep                                         # remove every fault, if one was left behind
make down                                          # delete the lab; the image caches keep their contents
```

`make up` sets kubectl's current context to `kind-lab`. If mise isn't activated in your shell, run the pinned kubectl as `mise exec -- kubectl`.

Grafana's admin password is made with the cluster, so each new cluster has its own.

Prometheus's own UI is on <http://localhost:9090>, to try a query, or to see what is scraped. It has no login: whoever reaches the port can read every metric, and add false ones. That is why it listens on 127.0.0.1 only, where nobody but this machine's users can reach it.

The first `make up` on a machine downloads every image the lab runs, which takes a while on a slow link. Four pull-through caches, one per registry (Docker Hub, quay.io, ghcr.io and registry.k8s.io), keep each image they fetch in a Docker volume. `make down` keeps those volumes, so the next `make up` pulls from this machine in seconds; each run prints how much the caches hold. `make clean` deletes the lab and the caches' contents.

The cluster listens on 127.0.0.1 only: port 8080 for the gateway, 3000 for Grafana, 9090 for Prometheus and 5001 for the image registry. If 8080, 3000 or 9090 is taken, pick other ports when you create the cluster, for example `LAB_GATEWAY_PORT=18080 LAB_GRAFANA_PORT=13000 LAB_PROMETHEUS_PORT=19090 make up`.

## Faults

[Chaos Mesh](https://chaos-mesh.org) breaks the lab on purpose. `make up` installs it, with only the parts the lab needs: a controller, and a daemon on each worker.

- **It only reaches the app.** A fault made outside of the namespace `app` does nothing, and one made there that aims at another namespace finds no pod.
- **Its daemon is privileged.** To slow down a pod's network, it has to enter it from the node, so it may do anything there. The controller may read and change the Secrets in `app`, the database's password among them, and run commands in the daemon's pods. So whoever controls it controls the nodes. That is fine in a cluster that holds nothing of value and is deleted afterwards. Think twice before you copy it into another one.
- **Nobody takes its word for it.** Chaos Mesh says when it has set its rules, not whether anything got slower. So the last part of `make smoke` measures it, between two throwaway pods, in about 15 seconds: with a delay of 100 ms, every answer has to take longer, and with a partition, none may arrive. That goes for new connections and for one that was open before. Then all has to be well again. If a check fails, it prints what Chaos Mesh says about the fault, and which of the kernel's parts work.

**A fault can outlive its tool.** It ends on time only while the controller runs. Without it, a delay that should be over after 20 seconds never is, and `kubectl delete` hangs. Even a restart of the controller can do that, if it comes at the wrong moment. `make sweep` ends every fault all the same: it looks into the network of every pod, removes what holds packets back or drops them, and looks again. It gives Chaos Mesh 15 seconds to do it first, works without it too, and can be run at any time. It also puts back what a [game day](#game-days) changes itself, the gateway's replicas and a service's variables, and waits until the pods are ready. After a long partition, a connection that was open can stay silent for a while longer, up to as long as the partition was, because TCP waits longer after each attempt. One thing it can't undo: a fault inside the pod itself, such as a busy process or a wrong clock, whose controller is gone. The lab makes none. If it meets one, it fails and names it, and replacing the pod ends it.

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

**On a laptop, leave the machine alone while it runs.** An order is accepted only once the database has written it to disk, so other work on the disk makes orders slow. In one run, 190 orders took over half a second within four minutes, and an alert rang, while tests were running next to it. That is the likely cause, not a proven one.

**On a Mac, the screen stays on while traffic runs. Don't lock it meanwhile.** When a dark screen comes on, the virtual machine that Docker runs in stands still for 0.3 to 0.5 seconds, and every request under way waits for that long. In a test, it did so at each of six wakes, and at no other time. In one run, it is the likely reason for [a broken promise](slos.md#what-the-targets-rest-on). So the tool keeps the screen on, but it can't keep anybody from locking the Mac. If the screen is dark already, wake it a minute before you start.

At the end it prints how many requests of each journey were planned, sent and failed, and how long those that worked took: the median (p50), the p99 and the slowest. A second table compares [what the users saw with what the gateway saw](#what-the-users-saw-and-what-the-gateway-saw), and a third says [whether the lab kept its promises](#did-the-lab-keep-its-promises). All of it is kept in `evidence/<run>/baseline/summary.md`, a page with the outcome as its title ("Not finished", if the run was stopped or crashed), next to [the commit and the machine](#what-it-ran-on) (`run.json`), k6's own numbers (`k6.json`), its log (`k6.log`), which has a line for each request that got no answer, and [everything that Prometheus measured](#what-prometheus-measured-kept) (`metrics.jsonl.gz`).

**When the command fails, its error says why:** `the lab broke its promises`, `there is nothing to judge`, `nobody can say`, or `the measurement failed, not the lab`. The first three are [the verdict's](#did-the-lab-keep-its-promises). A failed request doesn't have to break a promise: that is what an error budget is for.

**A broken promise can be a warning instead.** With `make baseline ON_BROKEN=warn`, the command succeeds, and its last line and the page's title still say which promise it was. That is for runs whose verdict somebody reads later. Only a broken promise is let through. A run that knows less than it should fails all the same, since there is no verdict to read: nothing to judge, nobody can say, or a failed measurement.

In a GitHub workflow, the page also appears on the page of the workflow's run, and the error or the warning stands there as an annotation. So nobody has to open a log or download a file to know how it went.

The measurement failed, and the run says nothing about the lab, if:

- A request was due but never sent, because every virtual user was still waiting for an answer.
- A journey sent less than 95% of its planned requests.
- It took over 30 s longer than planned, as when the machine falls asleep in the middle: k6 goes on afterwards and sends every request, but there was a gap. On macOS, the tool keeps the machine awake, and its screen on, for as long as it runs (with `caffeinate`). On battery, that doesn't always hold, and a closed lid still sends it to sleep.
- k6 didn't get to the end: it was stopped (Ctrl-C), it died, or one of the 20 orders to view wasn't accepted.

It also failed if nobody can say what the gateway saw: Prometheus doesn't answer, couldn't read one of the gateway's pods just before or just after the run, or lost its data, because its own pod was replaced. The first table is kept, as it is right all the same. Whether Prometheus answers is checked before the run too, not only after half an hour. In all these cases, there is no verdict on the lab.

If what Prometheus measured can't be saved, the command fails too, and says so. The verdict stands.

### What the users saw, and what the gateway saw

The gateway counts what it answers. Ask it about the seconds in which it was dead, and it has nothing to say, which isn't the same as "nothing went wrong". k6 still knows: it plays the users, from outside. So the page has both accounts, side by side. This is a run of one minute, in which the gateway had no pod for 20 seconds (only `browse` is shown):

| Journey | | Users | Gateway | Gap |
| --- | --- | ---: | ---: | ---: |
| browse | requests | 1,920 | 1,559 | **+361** |
| browse | 5xx answers | 0 | 0 | 0 |
| browse | no answer | 461 | 141 | **+320** |
| browse | in time (250 ms) | 58.87% | 100.00% | **-41.13** |

Of the 461 requests without an answer, 320 never reached the gateway. The other 141 did, once it was back, but their users had given up by then. The gateway writes that down with the code 499. Another 41 requests were answered by the old pods in their last seconds, after Prometheus had read them for the last time. So 361 are missing from the gateway's count: 320 and 41. And of the requests that were answered, four in ten had waited for the gateway to come back, which it never knew.

- **5xx answers** and **no answer** are what the users got instead of being served. "Failed" in the first table has the 4xx too: this traffic asks for nothing that should be refused. The availability [SLO](slos.md) has only the 5xx, so a 499 passes for good there, and in its alerts. In [the verdict](#did-the-lab-keep-its-promises), it doesn't.
- **In time** is the latency SLO: of the requests served, the share answered within its threshold. The users' share can be a little lower on a good day, because they are further away: on average, k6 waited 0.5 to 3 ms longer than the gateway measured. From one percentage point on, it is marked as a gap. In a run of one minute, that is only two of `view-order`'s 120 requests.
- **The counts are exact.** Prometheus's `increase()` estimates, and says 20.8 for 20 requests. So the tool reads the samples as they are stored, and adds up what each of the gateway's pods counted from just before the start to just after the end. The 20 orders to view go through the gateway as well. To keep them out of the count, k6 pauses for 15 seconds between them and the start.

On a good day, both sides agree to the last request. **A gap is a result, and doesn't fail the command by itself.** The page lists what a gap can mean, but the numbers can't tell which it was. One cause is easy to miss: Prometheus reads each pod of the gateway every 5 seconds, so a pod that dies takes its last counts with it. In two trials of one minute, killing one of the two pods took 22 and 48 of the 2,400 requests out of the count, though every user had an answer.

### Did the lab keep its promises?

"No alert fired" is weak evidence. If 2% of all orders fail, the error budget burns four times too fast, and [no alert ever fires](slos.md#from-a-promise-to-an-alert). An alert is a smoke detector. This is the inspection: for each [SLO](slos.md), the last table counts the bad answers of the run and gives the burn rate, the share of bad ones divided by the share that the promise allows.

**A healthy lab stays under a burn rate of 0.1.** At 1, a budget lasts just as long as it is meant to. But if a normal day used up half of it, any small fault would use up the rest. In [twelve runs](slos.md#what-the-targets-rest-on) of 30 minutes, eleven kept every promise, and their burn rates all stayed under 0.03. The twelfth, on a laptop, broke one, at 0.115. Of the 864,000 requests of all twelve, one failed, and no order was late.

| It says | When | The command |
| --- | --- | --- |
| kept | The burn rate is under 0.1. | succeeds |
| **BROKEN** | It is 0.1 or more. | fails, or warns with `ON_BROKEN=warn` |
| too short to say | There were so few requests that a single unlucky one would break the promise, and none at all proves nothing. Ten bad ones are no bad luck: then it is broken, however short the run. | succeeds, and warns |
| **NO DATA** | There was nothing to judge: no request, no order, or, for latency, nothing but errors. | fails |
| **missing** | It couldn't be counted, as when the database is gone at the end of the run. The reason is below the table. The other promises are judged all the same. | fails |

With a target of 99.5%, one bad request in 2,000 makes a burn rate of 0.1. With 99%, it is one in 1,000. So how long a run has to be depends on how busy the journey is. `MINUTES=2` is enough to judge how fast `browse` is, and from `MINUTES=18` on, there is a verdict on every SLO. The table says it for each.

- **The first minute isn't judged.** Nothing is warm yet then: the first order of one trial took 407 ms. The tables above the verdict have the whole run. `MINUTES=1` has no verdict, and the command warns of that. If you break something on purpose, do it after the first minute.
- **Orders are judged later.** Whether an order was completed in time is known 40 seconds after it was placed. So the command waits for up to 50 seconds before it prints this table.
- **Both sides count for availability, and the worse one decides.** A gateway that is gone counts no failures. So the users' count has a say too, and more is bad in it than in the SLOs' alerts: every request without an answer. The gateway writes some of those down as "the user left" (its code 499), and the SLO takes that for good, since people do close their tabs. In this run, nobody does: k6 leaves only after 20 seconds of waiting.
- **Only the gateway counts for latency.** k6 shares your machine with everything else on it, and a busy moment there would look like a slow lab. The price: the gateway's clock starts when a request reaches it. In the run above, four in ten answers were late for the users, and none for the gateway. So where the gap "in time" is bold, the page says below the verdict that it isn't in there.

### What it ran on

The same lab is slower on a slower machine. So the page names the commit and the machine first: its processor, its cloud if it is in one, and the CPUs and the memory that Docker has there. `run.json` says the same and more, such as the kernel, Docker's version and the run's address on GitHub, with the names that `budget.json` has for them. What git or Docker can't tell is "unknown" on the page, and the run goes on.

- **The commit is the one that was checked out.** On your machine, the running lab may be older than that: `make up` brings it up to date.
- **How busy the machine was** stands above the verdict, because two machines with the same processor [aren't equally fast](budget.md#reading-these-numbers). It counts everything on the machine that Docker runs on: the lab, and whatever else ran there. On Linux, as on GitHub's runners, k6 is part of that. On a Mac it isn't, because Docker has a machine of its own there and k6 runs outside it. So don't compare the cores of the two. Busy is the time spent working, added up, as in [the budget](#what-the-lab-costs-to-run). Stolen is what the host gave to another machine, as far as the host tells: one that takes some and says nothing looks like one that takes nothing. If Prometheus wasn't there for the whole run, the page says that nobody knows.

None of this is judged, and none of it changes the verdict. It is there for whoever reads "BROKEN", and wants to know if it was the lab or the machine under it.

### What Prometheus measured, kept

Prometheus's data goes with its pod. And next month, you may have a question that nobody has today. So at the end of a run, whatever came out of it, every sample is saved in `metrics.jsonl.gz`: all metrics of the namespaces `app` and `gateway`, k6's, the SLOs' rules and alerts, the CPU, the memory and the state of the nodes, and the CPU and the memory of every pod. Only a run that was stopped has none. For 30 minutes, that is about 2 million samples in 6,000 series, and a file of almost 5 MB.

To ask it something, open it in a Prometheus of its own, which needs no lab:

```sh
make open-baseline RUN=evidence/<run>                # a baseline run
make open-baseline RUN=evidence/<run>/<experiment>   # an experiment of a game day
```

It prints a link that shows the time of the run. If you go there yourself, choose that time in the graph: "now" is empty. Ctrl-C ends it.

- **The file is plain.** `gunzip -c metrics.jsonl.gz` prints a line of JSON for each series: its labels, and its samples, as Prometheus had them.
- **What ended shows for up to 15 seconds more.** When a pod or an alert goes, Prometheus puts a mark at the end of its series, and doesn't give that mark away. Without it, a query takes the last value that it finds. By default, it looks back 5 minutes for one. Everything in the lab is read every 5 seconds, so here it looks back 15.

### Kept runs, side by side

One good run is an anecdote. To see how far apart several lie, judge them again, in one table:

```sh
make judge-baselines RUNS="evidence/<run> evidence/<run>"   # with a space between two runs
```

It prints a row for each run: the processor, how long the traffic lasted, the burn rate of each SLO, how busy the machine was, and which alerts rang. A broken promise is bold. It needs no lab, takes about 6 seconds for a run of 30 minutes, and changes nothing in the runs' folders.

- **The rules are the run's own, and the targets are those in `reliability/slos` now.** So you can try a target out: change a `target_percent` there, and the table says what the same runs would have said. That works for a target, not for every limit. A new `threshold_ms` needs a bucket that the gateway counted by during the run (`buckets` in `platform/gateway/traefik-values.yaml`), or that promise is missing. And a new `threshold_seconds` for `process-order-freshness` changes nothing: the database decided during the run which orders were late.
- **An alert can be left over.** A fault stays in the alerts' windows for 12 minutes, so one that was already ringing when the traffic began isn't this run's. The table names those apart: "none (from before: BrowseAvailabilitySlowBurn)".
- **A run that can't be judged is named, with the reason below the table,** and the others are judged all the same. Then the command fails. A broken promise doesn't fail it: that is what the table is for.
- **The runs of [the `baseline` workflow](#on-githubs-runners)** come as one artifact for each lab. With GitHub's own tool, `gh run download <number> --dir evidence/github` puts them where `RUNS="evidence/github/*/*"` finds all ten.

## The experiments

Each file in `experiments/` breaks one thing on purpose: what, for how long, and what should happen, written down before anybody tries it. What must hold while it is broken and afterwards, which alerts must ring, and when to stop at once. `make show EXP=e03` prints everything that one of them would do, second by second, and does none of it. [`make gameday`](#game-days) does it.

To write one, copy the file that comes closest. An editor that speaks YAML (VS Code with Red Hat's YAML extension, for one) completes the fields and explains them, by `schemas/experiment.schema.json`. `make test-experiments`, a part of `make test`, needs no lab. It names every mistake at once, with what would be right: a misspelled field, SLO, alert or service, and also a limit that no failure can break, since a check that can't fail proves nothing. What can be measured beside the SLOs is in `tools/gameday/src/lab_gameday/measures.py`.

## Game days

On a game day, a team breaks its own system on purpose, at a time that it has chosen, to see whether the system and its alerts do what they should. `make gameday` is that for the lab. It breaks the running lab as [the experiments](#the-experiments) say, one after the other, puts it back each time, and judges what happened.

```sh
make plan                       # first: what a game day would run, and about how long it takes
make show EXP=e03               # everything that this one would do, and what would stop it
make gameday EXP=e03            # do it
make gameday                    # do all of them, one after the other
make gameday EXP=e03 QUIET=2    # a quick try, which proves nothing
make report RUN=evidence/<run>  # what came out, as a page to read
```

An experiment can have variants: the same experiment with one of the app's protections switched off, to show that a check notices when it is missing. `VARIANT=` names the one to run. The outage of the payments has one, `make gameday EXP=e03 VARIANT=breaker-off`: without [its circuit breaker](app.md#the-services), the worker goes on calling a service that doesn't answer. So has the slow database, `make gameday EXP=e02 VARIANT=stale-cache-off`: without [the catalog in memory](app.md#the-catalog-in-memory), everyone who browses waits for the database.

### What it does, and how long it takes

First it [sweeps](#faults) the lab and starts the traffic of [the baseline load](#the-baseline-load), which goes on until the last experiment is over. Without users, nobody would notice that something is broken. Then, for each experiment:

1. **Look.** It sweeps once more, and checks that everything it needs is there and ready, and that the traffic arrives.
2. **Wait for 12 clean minutes.** In those, no [error budget](slos.md#from-a-promise-to-an-alert) may burn at a rate of 1 or more, and no alert may be on. If they weren't clean, it waits for up to 5 more, and then gives up without breaking anything.
3. **Break it, and see that it is broken.** It doesn't take the word of the tool that did it. To see a slow or a cut connection, for example, it has a small pod of its own, which the fault hits as well.
4. **Leave it broken** for as long as the file says, which is 1 to 3 minutes. Every 5 seconds, it asks whether that hurts more than the file allows (`abort_if`). If so, it repairs the lab at once.
5. **Repair it, see that it is whole, and wait until users are served as before,** for 5 minutes at most.
6. **Answer the checks.** The file has its own. Five more are the same for every experiment, and are about the alerts: each one that was expected rang in time, no other did, each ended within 3 minutes of the recovery, each came with a severity, a summary, a runbook and a dashboard, and each one's link leads to a complete runbook.
7. **Repair it once more,** whatever happened. Usually, there is nothing left to do.

**That takes 15 to 20 minutes for each experiment, 12 of them the clean ones,** and about 70 for all four. Why so many? The alerts for a slow burn look back over 12 minutes, so the failures of one experiment stay in their window for that long. If the next one began any sooner, an alert could ring for the last fault, or too early for the new one. The first one waits as long, since something may have failed before it.

`make plan` says how long it would take, without a lab. It adds up what the files say: the clean minutes, the fault, the longest that a recovery may take, and a minute and a half for the rest. An experiment that fails can take longer, and so does one with a variant, as its restarts aren't counted.

It also shows the groups. Each file names one, and the experiments of a group are run in the same lab. So a workflow can give each group a lab of its own, side by side: `plan.json` has the list of jobs for that, as GitHub reads it. None does that yet, and `make gameday` runs all groups in one lab.

To try something out, `QUIET=2` waits for 2 clean minutes only (1 to 11 are possible). Such a run says that it is "a try, and no evidence", on the screen and in its results. In two such tries, on a laptop, the gateway was away for a minute. The alert came after 32 and 35 seconds, the gateway's pods were ready 11 seconds after the repair, and users were served as before 48 and 57 seconds after it.

### The six verdicts

| It says | When | The command |
| --- | --- | --- |
| `pass` | Every check held. | succeeds |
| `fail` | A check didn't hold, users weren't served as before in time, or it hurt so much that it was stopped. | fails |
| `xfail` | It was expected to fail, and did: with a protection switched off, or because of a weakness that the file names, with a link to its issue. | succeeds |
| `xpass` | It was expected to fail, and every check held. The protection may not matter, the experiment may be too weak to show that it does, or the weakness is gone. | succeeds |
| `skipped` | Nothing was broken, because the lab wasn't clean to begin with. | fails |
| `error` | Nobody knows: a step failed, a check got no answer, somebody stopped it, or the lab wasn't put back. That says nothing about how the lab copes. | fails |

None of the four files names a weakness, so `xfail` and `xpass` come up only with `VARIANT=`.

- **A line that begins with "Look:"** changes no verdict, but somebody should read it. It says that the run was only a try, for example, or that a container died that the experiment had left alone.
- **The command also fails if something went wrong beside the experiments:** some evidence wasn't kept, the traffic wasn't sent as planned, the last sweep failed, or a kept file names you, your machine or your home folder, which nobody should publish. The last lines on the screen say what it was, and so does `results.json`.

### The ways back

- **The repair,** at the end of each experiment. And after the last one, the lab is swept.
- **Ctrl-C.** The lab is repaired at once. Then the evidence is kept, the traffic stops, and the lab is swept, so the prompt takes a while to come back. In one run, the fault was gone after 2 seconds, and the prompt was there after 30. Once is enough: a second Ctrl-C changes nothing. Ctrl-\ and closing the terminal do the same.
- **Not Ctrl-Z.** The shell says "suspended" and gives you a prompt, but the runner goes on, because a fault that nobody watches is worse than a prompt that comes late. `fg` brings it back, and only then does Ctrl-C reach it.
- **The fault's own end,** if the runner was killed and can't repair anything. A delay or a cut connection ends by itself a minute after its repair was due, as long as [Chaos Mesh's controller](#faults) is there to end it. A container that was killed is started again by Kubernetes in any case. But a gateway that was taken away stays away, and so does a protection that a variant switched off.
- **`make sweep`** ends all of these, whatever became of the runner. The next `make gameday` begins with one, too. `make up` doesn't bring the gateway back: it stops, and tells you to sweep.

### What is kept

Everything is in `evidence/<run>/`, which git ignores. A run is named after the time and the commit, or after `LAB_RUN_ID` if you set it, and one that has a game day in it already is refused.

| File | What is in it |
| --- | --- |
| `results.json` | What came out of all experiments, for a program to read: `schemas/results.schema.json` explains each field. It also lists the alerts that none of them made ring, since nobody knows whether those work. |
| `run.json` | [The commit and the machine](#what-it-ran-on). |
| `plan.json` | What `make plan` said, for a program to read: `schemas/plan.schema.json` explains each field. It is in a folder of its own, unless `LAB_RUN_ID` was the same for both. |
| `k6.json`, `k6.log` | k6's own numbers, and a line for each request that got no answer. |
| `report.html` | [A page to read](#the-report), once `make report` has made it. |

And in a folder for each experiment, such as `e03-dependency-outage/`:

| File | What is in it |
| --- | --- |
| `result.json` | The verdict and its reason, what each check allowed and what was measured, and when everything happened. |
| `fault.json` | What was broken, and what each step said that broke it, looked at it or repaired it. |
| `journal.json`, `engine.log` | Every step, as [Chaos Toolkit](https://chaostoolkit.org) noted it, which runs them one after the other, and its log. |
| `alerts.json` | Each delivery of an alert, as it arrived where a phone would be. |
| `metrics.jsonl.gz` | [Everything that Prometheus measured](#what-prometheus-measured-kept) meanwhile. |
| `logs/` | Every line that the app's services wrote, a file for each service. |
| `k8s-events.json` | What Kubernetes noted in the whole cluster, such as a container that it started again. |
| `cluster-state.json` | The nodes, the pods and what runs them, at the start and at the end. |
| `postmortem.md` | The draft of [a postmortem](#the-report), after a failure and `make report`. |

To see the graphs of an experiment again, without a lab: `make open-baseline RUN=evidence/<run>/<experiment>`.

### The report

```sh
make report RUN=evidence/<run>
```

This makes one page of a run, `evidence/<run>/report.html`. It is for somebody who wasn't there and doesn't know the lab. It needs neither the lab nor a network, so you can make it months later, and send it to anybody as one file. The same evidence always gives the same page, until the code or an SLO file changes.

How to read it, from the top:

1. **The first lines** say how many experiments passed, who felt what was broken, and what didn't go as expected. That is all there is to know if you have half a minute. "Passed" means that it went as expected, and not that nobody noticed.
2. **What limits these numbers** comes before the numbers: the machine, whether it was only a quick try, what wasn't committed, and what is missing.
3. **A card for each experiment** says what was broken, what was expected and what came out. The checks that failed are on top, each with its limit and what was measured. The ones that held are behind a click, and so are their charts.
4. **The timeline** counts from the break. Every time is there twice: since then, and as UTC, to find it in the logs.
5. **The charts** show the users' count next to the gateway's. When the two part, believe the users: [a gateway that is gone counts nothing](#what-the-users-saw-and-what-the-gateway-saw). They are drawn as things are counted today. If a check counted something else when the run was made, the page says so, and the verdict stays the run's.
6. **The error budget** says how much of [a month's budget](slos.md#from-a-promise-to-an-alert) this one failure used. No check judges that. It is there to compare a failure of three minutes with a month.
7. **The alerts that no experiment has rung** are at the end. Whether those work, nobody has seen yet.

Two things look like mistakes, and aren't. After an outage of payments, new users can be served as before at once, while those who ordered earlier still wait: the backlog isn't worked off yet. And "nobody knows" stands wherever something wasn't measured. It is never a 0.

If an experiment **"contradicts itself"**, its files say things that can't all be true, such as a pass with a check that didn't hold. Then the page shows no verdict for it, whatever the files say, until somebody has found out why.

- **A failed experiment doesn't fail the command.** A report about it is a good report. The command fails if the report has a hole, because a file is missing or damaged, if the files contradict each other, or if the page names you, your machine or your home folder. The page is there all the same, and says what it can't tell. Without any results, there is no page.
- **A postmortem is begun for each experiment that failed,** `postmortem.md` in its folder. What was measured is filled in, and the questions that need a person are open. It comes from [the template](postmortems/template.md) that a real incident would use. Once you have written into it, `make report` leaves it alone.
- **`RUN=` can be left out** if `LAB_RUN_ID` is the one that `make gameday` had. That is for workflows.

### What to leave alone meanwhile

- **The machine.** Run nothing else that is heavy on it, no tests and no builds. They [make orders slow](#the-baseline-load), so the 12 minutes don't get clean, or a check fails that the lab would have passed.
- **A Mac's lid and its screen.** Keep it on power, with its lid open, and don't lock it, [as for the baseline load](#the-baseline-load). If it sleeps after something was broken, the runner notices, and the experiment is an `error`.
- **The lab.** Don't run `make up`, `make sweep` or `make baseline` next to it. The first two change what it is measuring, and the third sends traffic of its own, which nobody could tell apart. A game day doesn't start while a `make baseline` or another game day is going on, but nothing stops a `make baseline` that you start later.

## What the lab costs to run

`make budget` measures the running lab, to know what it needs of a machine, and whether a change made it need more. It lets the lab settle for a minute, watches it for five with nobody using it, and writes two files to `evidence/<run>/`, which git ignores: `summary.md`, a page to read, and `budget.json`, with every number behind it. A run is named after the time and the commit, or after `LAB_RUN_ID` if you set it.

Two targets say how much of the machine must stay free with the lab at rest, for the load and for experiments:

- **At least 30% of the memory.** What Linux calls available, of the memory of Docker's machine: on macOS, that is the VM.
- **At least 20% of the CPU.** What is neither busy nor stolen, that is, given to another machine by the host they share. Busy is the time spent working, added up. It isn't "100% minus idle", since the idle counter of OrbStack's VM runs slow, and would make the lab look several times busier than it is.

Both are met with room to spare, on GitHub's runners and on a laptop: [the measured budget](budget.md).

A missed target is reported and fails nothing. The command fails only when it can't measure, as when a query to Prometheus returns nothing.

It also records how long the last `make up` took, step by step. That is a setup time only if `make up` created the cluster, and the summary says when it didn't. What the image caches held at the start is recorded with it: on a slow connection, downloading the images can take longer than all the rest. For a setup time and the rest together:

```sh
make down && make up && make budget
```

### On GitHub's runners

Three workflows make the lab on fresh runners of GitHub's, half of them x64 and half arm64, and delete it at the end. All are started by hand from the Actions tab:

| Workflow | It asks | Labs, side by side | Each runs | Takes about |
| --- | --- | ---: | --- | ---: |
| [`smoke`](../.github/workflows/smoke.yml) | Does the lab work, and what does it cost? | 2 | `make up`, `make smoke`, `make budget` | 15 minutes |
| [`baseline`](../.github/workflows/baseline.yml) | Does it keep its promises? | 10 | `make up`, `make smoke`, `make baseline` | 45 minutes |
| [`gameday`](../.github/workflows/gameday.yml) | Does it cope with every experiment? | 10 | `make up`, `make smoke`, `make gameday`, `make report` | 90 minutes |

`baseline` and `gameday` start ten because a single good run is an anecdote: a runner is a different machine each time. Ten show how far apart the numbers lie. How long the traffic of `baseline` lasts is asked at the start: 30 minutes, unless you say otherwise. In `gameday`, each lab goes through all [the experiments](#the-experiments), one after the other. Its 90 minutes are added up from what the parts take, and not measured yet.

- **Each lab's page is on the run's page** for `smoke` and `baseline`, so nothing has to be downloaded to read ten verdicts. A missed target of `smoke`, or a broken promise of `baseline`, is a warning there. A game day's verdicts are the last lines of the step `make gameday`, and [its report](#the-report) is in the artifact.
- **A broken promise leaves the job of `baseline` green.** It is what these runs are there to find. A red job is one that measured less than it should: the lab couldn't be made, the traffic wasn't sent as planned, or something couldn't be counted. Green means "kept" only without a warning. With one, a promise was broken, or the traffic was too short to judge them all, as it is under 18 minutes. The other nine labs go on in any case.
- **A failed experiment turns the job of `gameday` red,** as `make gameday` [fails](#the-six-verdicts) on a laptop, too. The baseline measures, and its verdict is for a person to read. An experiment says beforehand what the lab should cope with, so a failure is news. The job is also red if something went wrong beside the experiments. The report is made after a failed experiment as well, as that is when somebody wants to read it. If the lab couldn't even be made, there is nothing to report.
- **Each lab's `evidence/` folder is kept as an artifact,** whether its job passed or failed. After 90 days, GitHub deletes the artifacts, and the run with its pages. The folder explains itself without them.
- **[One table](#kept-runs-side-by-side) shows the ten of `baseline` next to each other,** once the artifacts are on your machine.
- **To try again after a failure,** start a new run, or re-run only the failed jobs. "Re-run all jobs" makes GitHub delete the artifacts of the attempt before.
- **Every image is downloaded,** as a runner starts with empty image caches.

Two runs never get quite the same machine, so compare several before you trust a difference.

### When a run fails

`make snapshot` saves what the lab looks like into `evidence/<run>/snapshot/`: its nodes, pods and events, the description and the logs of every pod that isn't healthy, the logs of the services, the gateway and Chaos Mesh in any case, the containers, the disk and the memory of the machine, the errors of the image caches, such as a registry's rate limit, and the steps of the last `make up`, down to the one it died in. It works on a lab in any state, half-built or not there at all, and never saves a Secret.

`make rehearse` does what `smoke` does, on this machine, and `make rehearse-baseline` and `make rehearse-gameday` what `baseline` and `gameday` do with one of their ten labs. **All three delete the running lab**, then make a new one, check it and measure it, up to the first failure. A game day that failed is still reported. Then, also after a failure, they take a snapshot, delete the lab, and say which stage failed. Ctrl-C ends all of it at once: there is no snapshot, and the lab stays as it is, for you to look at, or for `make down`. A game day still repairs what it broke. The image caches keep their contents. `make test` fails when a workflow and its rehearsal no longer run the same stages.

`make rehearse-gameday` should take about 80 minutes. That is added up from its parts, and nobody has timed the whole yet. It begins with `make plan`, so a misspelled experiment, or a `LAB_RUN_ID` that was used before, is found while the running lab is still there. To try out the rehearsals themselves, `make rehearse-baseline MINUTES=2` sends less traffic, and `make rehearse-gameday EXP=e13 QUIET=2` breaks one thing only, after a short wait.
