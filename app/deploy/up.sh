#!/usr/bin/env bash
# Build the lab's services and bring their deployment to the desired state:
# ko builds each service's image and pushes it to the lab's registry, the
# manifests in app/deploy/base are applied with those images by digest, and
# the script waits until every service has rolled out and Prometheus scrapes
# it. ko builds reproducibly, so an unchanged tree gives the same digests,
# the apply changes nothing, and it is safe to run again at any time.
#
# `make up` runs it last, after the platform (the namespace, the metrics
# stack's PodMonitor CRD and the database are all there by then), with the
# pinned tools first on PATH.
set -euo pipefail

# shellcheck source=../../platform/cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../../platform/cluster/common.sh"

BASE=$ROOT/app/deploy/base
# The rendered manifests, kept (git ignores .cache/) so that you can read
# exactly what was applied.
RENDERED=$ROOT/.cache/app
SELECTOR=app.kubernetes.io/part-of=reliability-lab

# Unlike the platform's steps, this one needs no Helm: kubectl, ko, the
# cluster and the registry.
check_app_prerequisites() {
  local tool
  for tool in kubectl ko curl; do
    command -v "$tool" >/dev/null || die "$tool isn't on PATH. Run this through 'make up'."
  done
  kubectl --context "$CONTEXT" get --raw /readyz >/dev/null 2>&1 ||
    die "the cluster doesn't answer on context $CONTEXT. Run 'make up'."
  require_registry
  echo "    cluster and registry reachable"
}

# kubectl kustomize renders the base; ko resolve builds the image of every
# ko://<import path> it finds, pushes it, and writes in its digest, so the
# nodes pull exactly what was built. With uncommitted changes in the working
# tree, ko prints "git is in a dirty state" and lists them, once per
# architecture: it reads git for its build templates, which the lab doesn't
# use. It is only a notice.
build_and_render() {
  mkdir -p "$RENDERED"
  kubectl kustomize "$BASE" >"$RENDERED/base.yaml"
  (cd "$ROOT/app" && KO_DOCKER_REPO=localhost:$REGISTRY_PORT \
    ko resolve --base-import-paths --filename "$RENDERED/base.yaml") >"$RENDERED/manifests.yaml.part"
  mv "$RENDERED/manifests.yaml.part" "$RENDERED/manifests.yaml"
  sed -n 's/^ *image: /    /p' "$RENDERED/manifests.yaml"
}

apply_app() {
  apply_files "$RENDERED/manifests.yaml"
}

# Every service's rollout, which allows for a first pull of its image.
wait_for_rollouts() {
  local deployment
  for deployment in $(kubectl --context "$CONTEXT" --namespace app get deployments \
    --selector "$SELECTOR" --output name); do
    kubectl --context "$CONTEXT" --namespace app rollout status "$deployment" --timeout="$PULL_TIMEOUT"
  done
}

# Each service is a job of its own (the PodMonitor's jobLabel), with one
# target per replica.
wait_for_scrapes() {
  local name replicas
  while read -r name replicas; do
    wait_for_scrape "$name" "$replicas" app/deploy/base/podmonitor.yaml
  done < <(kubectl --context "$CONTEXT" --namespace app get deployments --selector "$SELECTOR" \
    --output jsonpath='{range .items[*]}{.metadata.name} {.spec.replicas}{"\n"}{end}')
}

show_app() {
  echo
  echo "The app is deployed in namespace app. To call payments-sim from your machine:"
  echo "  kubectl --context $CONTEXT --namespace app port-forward service/payments-sim 8081:8080"
  echo "  curl -i -X POST localhost:8081/charge -d '{\"order_id\": \"o-1\", \"amount_cents\": 1250}'"
}

step "check prerequisites" check_app_prerequisites
step "build the images" build_and_render
step "apply the app" apply_app
step "wait for the rollouts" wait_for_rollouts
step "wait for Prometheus's scrapes" wait_for_scrapes
show_app
summary
