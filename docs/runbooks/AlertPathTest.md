# AlertPathTest

Severity: `ticket`. The rule is in [`platform/observability/alert-path-test.yaml`](../../platform/observability/alert-path-test.yaml).

## What it means

Somebody is testing the way alerts take: Prometheus, then Alertmanager, then the alert sink. The alert fires while a ConfigMap named `alert-test` exists in namespace `monitoring`. `make alert-test` creates it, and deletes it within a minute or so.

## Who is affected

Nobody. No journey and no user depends on it.

## First checks

If the alert keeps firing, a test was cut short and left its switch on. See whether it is there, and since when:

```sh
kubectl --context kind-lab --namespace monitoring get configmap alert-test
```

If a test ran and its alert didn't arrive, follow the path from the start. The first step that doesn't have the alert is where it stopped. Create the switch, wait half a minute, and look:

```sh
kubectl --context kind-lab --namespace monitoring create configmap alert-test
services=/api/v1/namespaces/monitoring/services

# 1. Prometheus sees the switch, and fires the alert
kubectl --context kind-lab get --raw "$services/lab-prometheus:http-web/proxy/api/v1/alerts"
# 2. Alertmanager has the alert
kubectl --context kind-lab get --raw "$services/lab-alertmanager:http-web/proxy/api/v2/alerts"
# 3. The alert sink got it
kubectl --context kind-lab get --raw "$services/alert-sink:http/proxy/alerts"
```

What each step's own logs say:

```sh
kubectl --context kind-lab --namespace monitoring logs prometheus-lab-0 prometheus --tail=20
kubectl --context kind-lab --namespace monitoring logs alertmanager-lab-0 alertmanager --tail=20
kubectl --context kind-lab --namespace monitoring logs deployment/alert-sink --tail=20
```

Alertmanager's deliveries and failures over time are on its [dashboard](http://localhost:3000/d/alertmanager-overview).

## Mitigation

1. Turn the switch off, and the alert ends within seconds: `kubectl --context kind-lab --namespace monitoring delete configmap alert-test --ignore-not-found`
2. If a step of the path is broken, run `make up`, which repairs what differs from the repository and waits until Alertmanager sends its alerts to the alert sink.
3. Run `make alert-test` again.

## Escalation

None for the alert itself. If `make alert-test` still fails after `make up`, treat it as urgent and tell whoever looks after the lab's monitoring: until it is fixed, a real alert may not arrive either.

## Related experiments

None. No experiment fires this alert, and a test must not run during one: it would add an alert to what the experiment is judged on.
