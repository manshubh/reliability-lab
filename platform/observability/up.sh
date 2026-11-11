#!/usr/bin/env bash
# Bring the lab's metrics and logs to the desired state on the running
# cluster: namespace monitoring, the Prometheus Operator's CRDs, the
# kube-prometheus-stack chart (the operator, Prometheus, Alertmanager,
# kube-state-metrics, node-exporter and Grafana), then Loki. Each step
# changes only what differs, so it is safe to run again at any time.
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

# Loki, in one pod, and the PodMonitor that has Prometheus scrape it. The
# wait allows for the image pull (PULL_TIMEOUT in common.sh); Loki reports
# itself ready some 15 s after it starts.
install_loki() {
  helmfile --file "$ROOT/platform/helmfile.yaml" --selector name=loki apply
  apply_files "$OBSERVABILITY_DIR/loki-podmonitor.yaml"
  kubectl --context "$CONTEXT" --namespace monitoring rollout status statefulset/loki --timeout="$PULL_TIMEOUT"
}

# Loki's metrics are flowing when make up returns (see wait_for_scrape in
# common.sh).
wait_for_loki_scrape() {
  wait_for_scrape monitoring/loki 1 platform/observability/loki-podmonitor.yaml
}

# The host port the cluster was really created with, which LAB_GRAFANA_PORT
# may have changed.
show_stack() {
  local grafana
  grafana=$(docker port "$CLUSTER-control-plane" 30300/tcp)
  echo
  echo "Grafana is ready on http://$grafana (user admin; 'make grafana-password' prints the password)."
  echo "To open Prometheus's own UI on http://localhost:9090:"
  echo "  kubectl --context $CONTEXT --namespace monitoring port-forward service/lab-prometheus 9090"
}

step "check prerequisites" check_prerequisites
step "apply the namespace" apply_namespace
step "install the Prometheus CRDs" install_operator_crds
step "create Grafana's password" create_grafana_password
step "install the metrics stack" install_stack
step "install Loki" install_loki
step "wait for Prometheus to scrape it" wait_for_loki_scrape
show_stack
summary
