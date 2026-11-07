#!/usr/bin/env bash
# Bring the lab's database to the desired state on the running cluster: the
# CloudNativePG operator in namespace cnpg-system, the orders database (a
# Cluster of two Postgres instances) in namespace app, with the queries that
# measure its order queue, and Prometheus's scrape of both. Each step changes
# only what differs, so it is safe to run again at any time.
#
# `make up` runs it after platform/cluster/up.sh (which creates namespace
# app), platform/observability/up.sh (the operator's PodMonitor needs the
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

# The database, the queries its exporter runs to measure the order queue,
# and the PodMonitor that has Prometheus scrape its instances. They live
# next to the services that will use the database, in namespace app, which
# platform/cluster/up.sh creates. Without it, the Cluster could only fail to
# apply, so say why. The queries' ConfigMap goes first, so that it is there
# when the instances start.
apply_cluster() {
  kubectl --context "$CONTEXT" get namespace app >/dev/null 2>&1 ||
    die "namespace app doesn't exist, and orders-db lives there. platform/cluster/up.sh creates it; run 'make up', which runs that first."
  apply_files "$DATA_DIR/orders-db-queries.yaml" "$DATA_DIR/orders-db.yaml" "$DATA_DIR/podmonitor.yaml"
}

# Ready once both instances run and pass their readiness probes. A new
# cluster runs initdb on the primary, then clones the replica from it; the
# first run on a machine also pulls the Postgres image, hence PULL_TIMEOUT.
wait_for_cluster() {
  kubectl --context "$CONTEXT" --namespace app wait --for=condition=Ready cluster/orders-db \
    --timeout="$PULL_TIMEOUT"
}

# Last, so that these waits overlap the Cluster's start: a new monitor takes
# a minute or so to reach Prometheus (see wait_for_scrape in common.sh). The
# chart's PodMonitor scrapes the operator's one pod, and podmonitor.yaml
# every instance in namespace app.
wait_for_scrapes() {
  local instances
  wait_for_scrape cnpg-system/cloudnative-pg 1 platform/data/cloudnative-pg-values.yaml
  instances=$(kubectl --context "$CONTEXT" --namespace app get pods --selector cnpg.io/podRole=instance \
    --output name | wc -l | tr -d ' ')
  wait_for_scrape app/postgres "$instances" platform/data/podmonitor.yaml
}

# The primary at this moment: a failover moves it to the other instance.
show_database() {
  local primary
  primary=$(kubectl --context "$CONTEXT" --namespace app get cluster orders-db \
    --output jsonpath='{.status.currentPrimary}')
  echo
  echo "Postgres is ready: orders-db in namespace app, primary $primary. Services connect to"
  echo "orders-db-rw with the credentials in the Secret orders-db-app. For psql on the primary:"
  echo "  kubectl --context $CONTEXT --namespace app exec -it $primary -- psql orders"
}

step "check prerequisites" check_prerequisites
step "apply the namespace" apply_namespace
step "install the operator" install_operator
step "wait for its webhooks" wait_for_webhooks
step "apply the orders database" apply_cluster
step "wait for it to be ready" wait_for_cluster
step "wait for Prometheus's scrapes" wait_for_scrapes
show_database
summary
