#!/usr/bin/env bash
# Bring the lab's front door to the desired state on the running cluster: the
# Gateway API CRDs, Traefik as their implementation, the lab Gateway, and one
# HTTPRoute per user journey in front of a stand-in api. Each step changes
# only what differs, so it is safe to run again at any time.
#
# `make up` runs it last, after platform/cluster/up.sh and
# platform/observability/up.sh, with the pinned tools first on PATH and Helm's
# directories inside the repository.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

GATEWAY_DIR=$ROOT/platform/gateway

# Read the pins first, so a missing one stops the run before it changes
# anything.
GATEWAY_API_VERSION=$(pin gateway_api_version)
GATEWAY_API_SHA256=$(pin gateway_api_sha256)

# CRDs are cluster-wide and outlive any one release, so they are applied here
# rather than through Helm. As a chart, these would be stored in a Helm
# release Secret, and the file is larger than a Secret may be (1 MiB).
# helmfile hooks don't fit either: presync and preapply hooks are skipped when
# a release is unchanged, and prepare hooks also run on `helmfile diff`. The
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

# The gateway namespace, our GatewayClass and the lab Gateway. They go in
# before Traefik, whose release lives in that namespace.
apply_gateway() {
  apply_files "$GATEWAY_DIR/gateway.yaml"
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

# One HTTPRoute per journey, their namespace, and the stand-in api they
# send requests to.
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
show_gateway
summary
