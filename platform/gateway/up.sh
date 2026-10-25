#!/usr/bin/env bash
# Bring the lab's front door to the desired state on the running cluster: the
# Gateway API CRDs, Traefik as their implementation, the lab Gateway, one
# HTTPRoute per user journey in front of a stand-in api, and Prometheus's
# scrape of Traefik. Each step changes only what differs, so it is safe to
# run again at any time.
#
# `make up` runs it after platform/cluster/up.sh and
# platform/observability/up.sh, and before platform/data/up.sh, with the
# pinned tools first on PATH and Helm's directories inside the repository.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

GATEWAY_DIR=$ROOT/platform/gateway

# Read the pins first, so a missing one stops the run before it changes
# anything.
GATEWAY_API_VERSION=$(pin gateway_api_version)
GATEWAY_API_SHA256=$(pin gateway_api_sha256)

# Applied from the upstream release file, not through Helm. The lab installs
# a set of CRDs with Helm when their own project ships a chart that has them
# as templates, so that upgrades reach them (the Prometheus Operator's, for
# one). The Gateway API project publishes only this YAML, and the one chart
# that packages it, traefik-crds, bundles an older Gateway API (v1.5.1 in
# traefik-crds 1.18.0) than the v1.6.1 Traefik is built against. helmfile
# hooks don't fit either: presync and preapply hooks are skipped when a
# release is unchanged, and prepare hooks also run on `helmfile diff`. The
# file includes a ValidatingAdmissionPolicy that stops an older or
# experimental-channel CRD from replacing these; it is kept.
install_gateway_api() {
  local file=$DOWNLOADS/gateway-api-$GATEWAY_API_VERSION/standard-install.yaml
  fetch_pinned "https://github.com/kubernetes-sigs/gateway-api/releases/download/$GATEWAY_API_VERSION/standard-install.yaml" \
    "$file" "$GATEWAY_API_SHA256" gateway_api_sha256
  apply_files "$file"
  # Gateways and routes can only be created once these are established.
  kubectl --context "$CONTEXT" wait --for=condition=Established --timeout=60s \
    crd/gatewayclasses.gateway.networking.k8s.io crd/gateways.gateway.networking.k8s.io \
    crd/httproutes.gateway.networking.k8s.io >/dev/null
}

# The gateway namespace, our GatewayClass, the lab Gateway and the
# PodMonitor that has Prometheus scrape Traefik. They go in before Traefik,
# whose release lives in that namespace.
apply_gateway() {
  apply_files "$GATEWAY_DIR/gateway.yaml" "$GATEWAY_DIR/podmonitor.yaml"
}

# Only this area's release. helm-diff tells helmfile whether it would change,
# so an unchanged release is left alone: no upgrade, no new revision. The
# waits below allow for image pulls (PULL_TIMEOUT in common.sh).
install_traefik() {
  helmfile --file "$ROOT/platform/helmfile.yaml" --selector name=traefik apply
  kubectl --context "$CONTEXT" --namespace gateway rollout status deployment/traefik --timeout="$PULL_TIMEOUT"
}

# Programmed means Traefik has taken on the Gateway and serves its listener.
wait_for_gateway() {
  kubectl --context "$CONTEXT" --namespace gateway wait --for=condition=Programmed \
    gateway/lab --timeout=120s
}

# One HTTPRoute per journey, and the stand-in api they send requests to. Both
# go in namespace app, which platform/cluster/up.sh creates.
apply_routes() {
  apply_files "$GATEWAY_DIR/routes.yaml" "$GATEWAY_DIR/stand-in-api.yaml"
}

# A route is in service once the Gateway has accepted it (Accepted) and its
# backend Service exists (ResolvedRefs).
wait_for_routes() {
  local condition
  kubectl --context "$CONTEXT" --namespace app wait --for=condition=Available \
    deployment/api --timeout="$PULL_TIMEOUT"
  for condition in Accepted ResolvedRefs; do
    kubectl --context "$CONTEXT" --namespace app wait --all httproute --timeout=60s \
      --for=jsonpath="{.status.parents[?(@.parentRef.name==\"lab\")].conditions[?(@.type==\"$condition\")].status}=True" \
      >/dev/null
  done
  echo "    every route in namespace app is Accepted, with its references resolved"
}

# Every Traefik pod, so the gateway's metrics are flowing when make up returns
# (see wait_for_scrape in common.sh).
wait_for_traefik_scrape() {
  local pods
  pods=$(kubectl --context "$CONTEXT" --namespace gateway get pods \
    --selector app.kubernetes.io/name=traefik --output name | wc -l | tr -d ' ')
  wait_for_scrape gateway/traefik "$pods" platform/gateway/podmonitor.yaml
}

show_gateway() {
  local gateway
  gateway=$(docker port "$CLUSTER-control-plane" 30080/tcp)
  echo
  echo "The gateway is ready on http://$gateway. Try: curl -i http://$gateway/catalog"
}

step "check prerequisites" check_prerequisites
step "install the Gateway API CRDs" install_gateway_api
step "apply the Gateway" apply_gateway
step "install Traefik" install_traefik
step "wait for the Gateway" wait_for_gateway
step "apply the routes and the api" apply_routes
step "wait for the api and the routes" wait_for_routes
step "wait for Prometheus to scrape it" wait_for_traefik_scrape
show_gateway
summary
