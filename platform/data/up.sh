#!/usr/bin/env bash
# Bring the lab's database to the desired state on the running cluster: the
# CloudNativePG operator in namespace cnpg-system, and Prometheus's scrape of
# it. Each step changes only what differs, so it is safe to run again at any
# time.
#
# `make up` runs it last, after platform/cluster/up.sh,
# platform/observability/up.sh (the operator's PodMonitor needs the
# Prometheus CRDs) and platform/gateway/up.sh, with the pinned tools first on
# PATH and Helm's directories inside the repository.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

DATA_DIR=$ROOT/platform/data

# A Cluster that is only ever sent as a server-side dry run, which goes
# through the operator's webhooks but creates nothing.
WEBHOOK_PROBE='apiVersion: postgresql.cnpg.io/v1
kind: Cluster
metadata:
  name: webhook-probe
  namespace: cnpg-system
spec:
  instances: 1
  storage:
    size: 1Gi'

# The operator's release lives in this namespace, so it comes first.
apply_namespace() {
  apply_files "$DATA_DIR/namespace.yaml"
}

# Only this area's release, which brings the operator's CRDs with it. The
# wait allows for the image pull (PULL_TIMEOUT in common.sh).
install_operator() {
  helmfile --file "$ROOT/platform/helmfile.yaml" --selector name=cloudnative-pg apply
  kubectl --context "$CONTEXT" --namespace cnpg-system rollout status deployment/cloudnative-pg \
    --timeout="$PULL_TIMEOUT"
}

# Every Cluster passes through the operator's webhooks as it is applied, and
# they fail closed. A ready pod isn't enough: the operator makes the
# webhooks' certificate when it starts, then writes its CA into the webhook
# configurations, and the API server only reaches the pod once the Service
# has its endpoint. Until then, applying a Cluster fails, so retry a dry run
# until the webhooks accept one.
wait_for_webhooks() {
  local out tries=0
  until out=$(kubectl --context "$CONTEXT" create --dry-run=server --output name \
    --filename - <<<"$WEBHOOK_PROBE" 2>&1); do
    tries=$((tries + 1))
    [ "$tries" -lt 60 ] || die "the operator's webhooks still refuse a Cluster after 2 minutes: $out"
    sleep 2
  done
  echo "    the operator's webhooks accept a Cluster"
}

# A new monitor takes a minute or so to reach Prometheus (see
# wait_for_scrape in common.sh). The chart's PodMonitor scrapes the
# operator's one pod.
wait_for_scrapes() {
  wait_for_scrape cnpg-system/cloudnative-pg 1 platform/data/cloudnative-pg-values.yaml
}

step "check prerequisites" check_prerequisites
step "apply the namespace" apply_namespace
step "install the operator" install_operator
step "wait for its webhooks" wait_for_webhooks
step "wait for Prometheus to scrape it" wait_for_scrapes
summary
