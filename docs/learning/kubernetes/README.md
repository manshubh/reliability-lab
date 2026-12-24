# Kubernetes

How copies of a service are placed, checked and stopped, so that losing one goes unnoticed.

![Animation: two copies of a service share the traffic, and one is told to stop. The gateway hasn't heard yet and keeps sending it requests. A pod that stops at once loses them: 15 requests in one of five runs. A pod that keeps serving for 5 more seconds lost none in four runs.](shutdown.gif)

## The ideas

### Say what you want, not what to do

You don't start a program on a machine. You declare "two copies of `api`", and Kubernetes keeps making it true. Kill one, and another appears. A copy is called a **pod**.

**In this lab:** each service is declared in [`app/deploy/base`](../../../app/deploy/base), usually with two copies.

### Two copies in one place are one copy

If both run on the same machine, its failure takes both. Spread them out. Then make sure that planned work, such as emptying a machine to update it, can't stop both at once either.

**In this lab:** the machines are labelled as three zones, a, b and c. A **topology spread constraint** keeps copies in different zones, and a **pod disruption budget** always leaves one running ([`api.yaml`](../../../app/deploy/base/api.yaml)). The zones are pretend, as everything runs on one computer, but the rules are real. A disruption budget only covers planned work: a crash doesn't ask first.

### Two questions, two probes

Kubernetes keeps asking each pod two things:

| Probe | Question | If the answer is no |
| --- | --- | --- |
| Liveness | Are you stuck? | Restart it |
| Readiness | Can you take requests now? | Send it none, and leave it alone |

Mixing them up is a classic mistake. Check the database in the liveness probe, and a slow database restarts every pod at once, which turns a slow shop into a closed one.

**In this lab:** `/livez` checks nothing else, and `/readyz` checks the database. `api`'s readiness leaves out `orders` on purpose, so customers can still browse while ordering is down ([`httpserver.go`](../../../app/internal/httpserver/httpserver.go)).

### Stopping takes cooperation

When a pod is deleted, two things start at the same time: the pod is told to stop, and everyone who sends it requests is told to stop doing that. The second takes longer. A pod that quits at once refuses the requests still on their way.

**In this lab:** when a service is told to stop, it says "not ready", keeps serving for 5 seconds, finishes what it has, and only then exits. All of that must fit in the 30 seconds after which Kubernetes kills it.

### Ask for what you use

A pod asks for CPU and memory (**requests**), and can be capped (**limits**). Too low a CPU cap doesn't crash anything. It pauses the program for a moment, again and again, and the slowest requests suffer.

**In this lab:** the caps come from measurements. With half its CPU, `api` was paused in under 0.5% of the time slices, and yet the slowest one in a thousand requests went from 7 ms to 185 ms.

## Try it

See where the copies run, and which of them get requests:

```sh
kubectl --context kind-lab get nodes -L topology.kubernetes.io/zone
kubectl --context kind-lab -n app get pods -o wide
kubectl --context kind-lab -n app get endpointslices -l kubernetes.io/service-name=api
```

Now delete a pod while asking for the catalog five times a second. In one terminal:

```sh
while true; do curl -s -o /dev/null -w '%{http_code}\n' localhost:8080/catalog; sleep 0.2; done
```

In another:

```sh
pod=$(kubectl --context kind-lab -n app get pods -l app.kubernetes.io/name=api -o name | head -n 1)
kubectl --context kind-lab -n app delete "$pod"
kubectl --context kind-lab -n app get pods -l app.kubernetes.io/name=api
```

The first terminal should go on printing `200`, and a new pod takes the old one's place.

## Check yourself

1. The database is down for a minute. Should the services restart?
2. Why keep serving after being told to stop?
3. You have two copies and a disruption budget of one. A machine dies. Is one copy sure to survive?

### Answers

1. No. A restart doesn't bring the database back. They should report "not ready", and carry on when it returns.
2. Because some senders haven't heard yet. Their requests are still on the way, and would be refused.
3. Not because of the budget, which only covers planned work. The spread across zones is what helps: the copies aren't on the same machine.
