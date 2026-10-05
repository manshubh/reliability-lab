#!/usr/bin/env bash
# Bring the lab's metrics stack to the desired state on the running cluster:
# the Prometheus Operator's CRDs for now. Each step changes only what
# differs, so it is safe to run again at any time.
#
# `make up` runs it after platform/cluster/up.sh and before
# platform/gateway/up.sh. Each part's monitors (PodMonitor, ServiceMonitor)
# live next to the part they scrape, so these CRDs must exist before any of
# them is applied.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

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

step "check prerequisites" check_prerequisites
step "install the Prometheus CRDs" install_operator_crds
summary
