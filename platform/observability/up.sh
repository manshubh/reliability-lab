#!/usr/bin/env bash
# Bring the lab's metrics stack to the desired state on the running cluster:
# the Prometheus Operator's CRDs, then the kube-prometheus-stack chart
# (the operator, Prometheus, Alertmanager, kube-state-metrics, node-exporter
# and Grafana) in namespace monitoring. Each step changes only what differs,
# so it is safe to run again at any time.
#
# `make up` runs it after platform/cluster/up.sh and before
# platform/gateway/up.sh. Each part's monitors (PodMonitor, ServiceMonitor)
# live next to the part they scrape, so these CRDs must exist before any of
# them is applied.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

OBSERVABILITY_DIR=$ROOT/platform/observability

# Read the pins first, so a missing one stops the run before it changes
# anything.
OPERATOR_VERSION=$(pin prometheus_operator_version)
OPERATOR_CRDS_SHA256=$(pin prometheus_operator_crds_sha256)

# Applied here rather than by the chart, like the Gateway API CRDs: Helm
# installs a chart's CRDs once and never upgrades them, and a CRD is
# cluster-wide and outlives any one release.
install_operator_crds() {
  local file=$DOWNLOADS/prometheus-operator-$OPERATOR_VERSION/stripped-down-crds.yaml
  fetch_pinned "https://github.com/prometheus-operator/prometheus-operator/releases/download/$OPERATOR_VERSION/stripped-down-crds.yaml" \
    "$file" "$OPERATOR_CRDS_SHA256" prometheus_operator_crds_sha256
  apply_files "$file"
  # The file holds only CRDs, so wait for every object in it.
  kubectl --context "$CONTEXT" wait --for=condition=Established --timeout=60s --filename "$file" >/dev/null
}

apply_namespace() {
  apply_files "$OBSERVABILITY_DIR/namespace.yaml"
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
step "install the Prometheus CRDs" install_operator_crds
step "apply the namespace" apply_namespace
step "create Grafana's password" create_grafana_password
step "install the metrics stack" install_stack
show_stack
summary
