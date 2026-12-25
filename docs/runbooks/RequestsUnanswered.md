# RequestsUnanswered

`RequestsUnanswered` is [SEV1](../policies/severity.md), and has the label `page`. See [the rule](../../reliability/alerts/requests-unanswered.yaml).

## What it means

Many requests get no answer at all, not even an error. When a service is gone or hangs, the gateway says so, with a 5xx. So it is probably the gateway itself, or the way to it. It can also be the machine that sends the requests: they are counted there, by k6. If the control plane is gone, this alert is silent: k6's reports to Prometheus come in through it.

The trouble began about 15 s before the alert if requests are refused at once, and half a minute if they hang, as k6 waits for 20 s. The alert rings on for almost a minute after the repair. It also ends 40 s after k6 stops, repaired or not.

## Who is affected

Everyone, if the gateway is gone. If only some requests hang, it can be a single journey. The other alerts may stay silent, and the dashboards have gaps: they count at the gateway. An order without an answer may be stored all the same: sending it again with the same `Idempotency-Key` never places it twice.

## First checks

1. **Is it still so?** This asks ten times, as only one of the gateway's two pods may be broken. The port is 8080, unless the cluster was created with another.

```sh
for i in 1 2 3 4 5 6 7 8 9 10; do curl --silent --max-time 2 --output /dev/null --write-out '%{http_code} ' localhost:8080/catalog; done
```

- One `000` or more: no answer. Go on.
- Only `200`: it is over, or only k6 has the trouble. If new errors still come at the end of `evidence/<run>/baseline/k6.log`, stop the run with Ctrl-C: it measures this machine, not the lab.
- Another code: that is an answer. Leave this page and follow [BrowseAvailability](BrowseAvailability.md).

2. **Is the gateway there, and since when?** `SINCE` is when its version or a setting last changed, in UTC (`date -u`).

```sh
kubectl --context kind-lab get nodes
kubectl --context kind-lab --namespace gateway get deployment traefik --output custom-columns='WANTED:.spec.replicas,READY:.status.readyReplicas,SINCE:.status.conditions[?(@.type=="Progressing")].lastUpdateTime'
```

- An error, or a node is `NotReady`: step 4. The way to the gateway leads through the control plane.
- `WANTED` is 0: step 1.
- `SINCE` is about when the trouble began: step 2.
- None of these: step 3. If that doesn't help, it may be the port: step 5.

## Mitigation

Do only the step that a check sent you to. Look whether it worked before you try another.

1. **Bring the pods back.**

```sh
kubectl --context kind-lab --namespace gateway scale deployment/traefik --replicas=2
```

2. **Undo the change, once.** If it doesn't help, go on: a second undo brings the change back.

```sh
kubectl --context kind-lab --namespace gateway rollout undo deployment/traefik
```

3. **Replace the pods.**

```sh
kubectl --context kind-lab --namespace gateway rollout restart deployment/traefik
```

4. **Start the nodes.** This changes nothing that runs.

```sh
docker start lab-control-plane lab-worker lab-worker2 lab-worker3
```

5. **Open the port again.** It belongs to the control plane, so Grafana, Prometheus and kubectl are away too until that is back. If it doesn't help: step 6.

```sh
docker restart lab-control-plane
```

6. **Run `make up`** for what no other step repairs, such as a broken Service. It takes minutes, and brings back the repository's version: a bad one too. It leaves the ports as they are. If it doesn't help, only a new lab does: `make down`, then `make up`. All orders are gone then.

**It worked** when check 1 prints ten times `200`.

## Escalation

Look at once, and get the gateway's owner after 15 minutes without a way to stop it. `make snapshot` saves the lab's state for them.

## Related experiments

By hand, while `make baseline` runs. The first command makes this alert ring, and no other. The second repairs it.

```sh
kubectl --context kind-lab --namespace gateway scale deployment/traefik --replicas=0
kubectl --context kind-lab --namespace gateway scale deployment/traefik --replicas=2
```
