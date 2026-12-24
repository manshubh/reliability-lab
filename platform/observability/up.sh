#!/usr/bin/env bash
# Bring the lab's metrics and logs to the desired state on the running
# cluster: namespace monitoring, the Prometheus Operator's CRDs, the
# kube-prometheus-stack chart (the operator, Prometheus, Alertmanager,
# kube-state-metrics, node-exporter and Grafana), the alert sink that
# Alertmanager sends every alert to, the lab's alerting rules and dashboards,
# Loki, and the OpenTelemetry Collector on every node, which sends every pod's
# logs to Loki. Each step changes only what differs, so it is safe to run again
# at any time.
#
# `make up` runs it after platform/cluster/up.sh and before
# platform/gateway/up.sh. Each part's monitors (PodMonitor, ServiceMonitor)
# live next to the part they scrape, so these CRDs must exist before any of
# them is applied.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

OBSERVABILITY_DIR=$ROOT/platform/observability

# The CRDs' release lives in this namespace, so it comes first.
apply_namespace() {
  apply_files "$OBSERVABILITY_DIR/namespace.yaml"
}

# Their own release, rather than kube-prometheus-stack's crds/ folder, which
# Helm would install once and never upgrade (see platform/helmfile.yaml).
# The CRDs carry helm.sh/resource-policy: keep, so uninstalling the release
# leaves them, and every monitor and rule, in place. The release holds only
# CRDs, so the wait covers every object in it, named from the release's
# manifest (a client-side dry run only parses it): the chart's Prometheus,
# Alertmanager and monitors can only be created once their kinds are served.
install_operator_crds() {
  local crds
  helmfile --file "$ROOT/platform/helmfile.yaml" --selector name=prometheus-operator-crds apply
  crds=$(helm --kube-context "$CONTEXT" --namespace monitoring get manifest prometheus-operator-crds |
    kubectl --context "$CONTEXT" create --dry-run=client --output name --filename - | sed 's|.*/||')
  # One CRD name per word.
  # shellcheck disable=SC2086
  wait_for_crds $crds
}

# Grafana's admin password, made once per cluster and kept in a Secret that
# the chart reads (admin.existingSecret). It is never in a file or on a
# command line: openssl's output goes to kubectl through a pipe.
create_grafana_password() {
  if kubectl --context "$CONTEXT" --namespace monitoring get secret grafana-admin >/dev/null 2>&1; then
    echo "    secret grafana-admin already exists"
    return
  fi
  command -v openssl >/dev/null || die "openssl isn't installed; it makes Grafana's password."
  openssl rand -hex 16 | tr -d '\n' | kubectl --context "$CONTEXT" --namespace monitoring create secret generic \
    grafana-admin --field-manager="$FIELD_MANAGER" --from-literal=admin-user=admin \
    --from-file=admin-password=/dev/stdin
}

# The alert sink, before the stack whose Alertmanager sends to it. Its image
# is built and pushed first, and the manifest applied with the image's digest,
# so the node pulls exactly what was built. What was applied is kept in
# .cache/ (git ignores it), so that you can read it.
install_alert_sink() {
  local image manifest=$ROOT/.cache/alert-sink/manifest.yaml
  image=$("$ROOT/tools/alert-sink/image.sh")
  echo "    $image"
  sed "s|image: localhost:$REGISTRY_PORT/alert-sink$|image: $image|" \
    "$OBSERVABILITY_DIR/alert-sink.yaml" >"$manifest"
  apply_files "$manifest"
  kubectl --context "$CONTEXT" --namespace monitoring rollout status deployment/alert-sink --timeout="$PULL_TIMEOUT"
}

# Only this area's release. The operator then creates the Prometheus and
# Alertmanager StatefulSets; each resource reports Available once its pods
# are ready, which is what the last wait checks.
install_stack() {
  helmfile --file "$ROOT/platform/helmfile.yaml" --selector name=kube-prometheus-stack apply
  kubectl --context "$CONTEXT" --namespace monitoring rollout status --timeout="$PULL_TIMEOUT" \
    deployment/prometheus-operator deployment/kube-state-metrics daemonset/node-exporter \
    deployment/grafana
  kubectl --context "$CONTEXT" --namespace monitoring wait --for=condition=Available \
    --timeout="$PULL_TIMEOUT" prometheus/lab alertmanager/lab
}

# The lab's alerting rules (see ALERT_RULES in common.sh). The chart's own are
# all off.
apply_alerts() {
  apply_files "${ALERT_RULES[@]}"
}

# The lab's own dashboards, one ConfigMap each, for Grafana's sidecar to load.
# The rendered file is kept, so that you can read exactly what was applied.
apply_dashboards() {
  local rendered=$ROOT/.cache/observability/dashboards.yaml
  mkdir -p "$(dirname "$rendered")"
  kubectl kustomize "$ROOT/reliability/dashboards" >"$rendered"
  apply_files "$rendered"
}

# Loki, in one pod, and the PodMonitor that has Prometheus scrape it. The
# wait allows for the image pull (PULL_TIMEOUT in common.sh); Loki reports
# itself ready some 15 s after it starts.
install_loki() {
  helmfile --file "$ROOT/platform/helmfile.yaml" --selector name=loki apply
  apply_files "$OBSERVABILITY_DIR/loki-podmonitor.yaml"
  kubectl --context "$CONTEXT" --namespace monitoring rollout status statefulset/loki --timeout="$PULL_TIMEOUT"
}

# The collector, one pod per node, and the PodMonitor that scrapes each.
install_collector() {
  helmfile --file "$ROOT/platform/helmfile.yaml" --selector name=otel-collector apply
  apply_files "$OBSERVABILITY_DIR/otel-collector-podmonitor.yaml"
  kubectl --context "$CONTEXT" --namespace monitoring rollout status daemonset/otel-collector-agent \
    --timeout="$PULL_TIMEOUT"
}

# Ready pods don't prove that logs reach Loki, so wait until Loki has lines
# from every node written since this step began: proof that they flow now,
# where older lines would only prove that they once did. The CNI agent
# (kindnet) alone writes a line every few seconds on each node. The node is
# a line's structured metadata, not a label, and a LogQL metric query can
# still group by it; its range reaches back to the step's start, less a few
# seconds for any difference between this machine's clock and the nodes'.
# The query goes through the API server's proxy, so no port-forward.
wait_for_logs() {
  local nodes node query answer missing start=$SECONDS
  nodes=$(kubectl --context "$CONTEXT" get nodes --output jsonpath='{.items[*].metadata.name}')
  while :; do
    # sum by (k8s_node_name) (count_over_time({k8s_namespace_name=~".+"}[<n>s]))
    query="sum%20by%20(k8s_node_name)%20(count_over_time(%7Bk8s_namespace_name%3D~%22.%2B%22%7D%5B$((SECONDS - start + 5))s%5D))"
    answer=$(kubectl --context "$CONTEXT" get --raw \
      "/api/v1/namespaces/monitoring/services/loki:http-metrics/proxy/loki/api/v1/query?query=$query" \
      2>/dev/null) || answer=""
    missing=""
    for node in $nodes; do
      grep -q "\"k8s_node_name\":\"$node\"" <<<"$answer" || missing="$missing $node"
    done
    [ -n "$missing" ] || break
    [ $((SECONDS - start)) -lt 120 ] ||
      die "Loki has had no new lines from:$missing for 2 minutes. Check the collector's pods on those nodes, and their logs: kubectl --context $CONTEXT --namespace monitoring get pods --selector app.kubernetes.io/name=opentelemetry-collector --output wide"
    sleep 2
  done
  echo "    Loki has new lines from every node: ${nodes// /, }"
}

# A changed configuration takes up to a minute or so to reach Alertmanager,
# the way a monitor's reaches Prometheus (see wait_for_scrape in common.sh).
# So ask Alertmanager itself which configuration it runs: its status holds it,
# as YAML inside a JSON string, where a line ends in the two characters \n.
wait_for_alert_route() {
  local status start=$SECONDS
  until status=$(kubectl --context "$CONTEXT" get --raw \
    "/api/v1/namespaces/monitoring/services/lab-alertmanager:http-web/proxy/api/v2/status" 2>/dev/null) &&
    grep -F 'route:\n  receiver: alert-sink\n' <<<"$status" >/dev/null; do
    [ $((SECONDS - start)) -lt 180 ] ||
      die "Alertmanager still doesn't send alerts to the alert sink after 3 minutes. If it refused its configuration, its log says why: kubectl --context $CONTEXT --namespace monitoring logs alertmanager-lab-0 alertmanager"
    sleep 2
  done
  echo "    Alertmanager sends every alert to the alert sink"
}

# A rule reaches Prometheus as slowly as a monitor does. Its name wouldn't tell
# that it is there: after a target has changed, Prometheus still has the old
# rule of the same name, with the old limit. So what Prometheus runs is
# compared with the files, until it is what they say.
wait_for_alerts() {
  local answer problems start=$SECONDS
  while :; do
    answer=$(kubectl --context "$CONTEXT" get --raw \
      "/api/v1/namespaces/monitoring/services/lab-prometheus:http-web/proxy/api/v1/rules" 2>/dev/null) || answer=""
    if problems=$(cd "$ROOT/tools" && uv run --locked slos check-loaded "${ALERT_RULES[@]}" <<<"$answer" 2>&1); then
      break
    fi
    [ $((SECONDS - start)) -lt 180 ] ||
      die "Prometheus still doesn't run the lab's alerts as their files have them after 3 minutes:
$(head -n 5 <<<"$problems")
If it refused them, its log says why: kubectl --context $CONTEXT --namespace monitoring logs prometheus-lab-0 prometheus. If it never got them, the operator's does: kubectl --context $CONTEXT --namespace monitoring logs deployment/prometheus-operator"
    sleep 2
  done
  echo "    Prometheus runs the lab's alerts as their files have them"
}

# Last, so that these waits overlap the rest: a new monitor takes a minute
# or so to reach Prometheus (see wait_for_scrape in common.sh). Loki has one
# pod; the collector one per node.
wait_for_scrapes() {
  local collectors
  wait_for_scrape monitoring/loki 1 platform/observability/loki-podmonitor.yaml
  collectors=$(kubectl --context "$CONTEXT" --namespace monitoring get daemonset otel-collector-agent \
    --output jsonpath='{.status.desiredNumberScheduled}')
  wait_for_scrape monitoring/otel-collector "$collectors" platform/observability/otel-collector-podmonitor.yaml
}

# The host ports the cluster was really created with, which LAB_GRAFANA_PORT
# and LAB_PROMETHEUS_PORT may have changed.
show_stack() {
  local grafana prometheus
  grafana=$(docker port "$CLUSTER-control-plane" 30300/tcp)
  prometheus=$(docker port "$CLUSTER-control-plane" 30090/tcp)
  echo
  echo "Grafana is ready on http://$grafana (user admin; 'make grafana-password' prints the password)."
  echo "Prometheus's own UI is on http://$prometheus (no login)."
}

step "check prerequisites" check_prerequisites
step "apply the namespace" apply_namespace
step "install the Prometheus CRDs" install_operator_crds
step "create Grafana's password" create_grafana_password
step "install the alert sink" install_alert_sink
step "install the metrics stack" install_stack
step "apply the alerts" apply_alerts
step "apply the dashboards" apply_dashboards
step "install Loki" install_loki
step "install the collector" install_collector
step "wait for every node's logs" wait_for_logs
step "wait for the alerts' route" wait_for_alert_route
step "wait for the alerts' rules" wait_for_alerts
step "wait for Prometheus's scrapes" wait_for_scrapes
show_stack
summary
