#!/usr/bin/env bash
# Build the lab's services and bring their deployment to the desired state:
# ko builds each image and pushes it to the lab's registry; the Job in
# app/deploy/migrate brings the database's schema up to date; then the
# manifests in app/deploy/base (the services and the journeys' routes) are
# applied with those images by digest, and the script waits until every
# service has rolled out, Prometheus scrapes it, and every journey answers
# through the gateway. ko builds reproducibly, so an unchanged tree gives
# the same digests, nothing is changed or run again, and it is safe to run
# again at any time.
#
# `make up` runs it last, after the platform (the namespace, the metrics
# stack's PodMonitor CRD and the database are all there by then), with the
# pinned tools first on PATH.
set -euo pipefail

# shellcheck source=../../platform/cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../../platform/cluster/common.sh"

BASE=$ROOT/app/deploy/base
MIGRATE=$ROOT/app/deploy/migrate
# The rendered manifests, kept (git ignores .cache/) so that you can read
# exactly what was applied.
RENDERED=$ROOT/.cache/app
SELECTOR=app.kubernetes.io/part-of=reliability-lab

# Unlike the platform's steps, this one needs no Helm: kubectl, ko, the
# cluster and the registry.
check_app_prerequisites() {
  local tool
  for tool in kubectl ko curl docker; do
    command -v "$tool" >/dev/null || die "$tool isn't on PATH. Run this through 'make up'."
  done
  kubectl --context "$CONTEXT" get --raw /readyz >/dev/null 2>&1 ||
    die "the cluster doesn't answer on context $CONTEXT. Run 'make up'."
  require_registry
  echo "    cluster and registry reachable"
}

# render KUSTOMIZATION NAME: kubectl kustomize renders KUSTOMIZATION; ko
# resolve builds the image of every ko://<import path> it finds, pushes it,
# and writes in its digest, so the nodes pull exactly what was built. The
# result is $RENDERED/NAME.yaml. With uncommitted changes in the working
# tree, ko prints "git is in a dirty state" and lists them, once per
# architecture: it reads git for its build templates, which the lab doesn't
# use. It is only a notice.
render() {
  kubectl kustomize "$1" >"$RENDERED/$2.kustomized.yaml"
  (cd "$ROOT/app" && KO_DOCKER_REPO=localhost:$REGISTRY_PORT \
    ko resolve --base-import-paths --filename "$RENDERED/$2.kustomized.yaml") >"$RENDERED/$2.yaml.part"
  mv "$RENDERED/$2.yaml.part" "$RENDERED/$2.yaml"
}

build_and_render() {
  mkdir -p "$RENDERED"
  render "$BASE" manifests
  render "$MIGRATE" migrate
  sed -n 's/^ *image: /    /p' "$RENDERED/manifests.yaml" "$RENDERED/migrate.yaml"
}

# How long to wait for the Job to finish. It fails on its own once its
# activeDeadlineSeconds (180 s) have passed, so this only catches a Job
# that, somehow, never reports either way.
MIGRATE_TIMEOUT_SECONDS=300

k() { kubectl --context "$CONTEXT" --namespace app "$@"; }

# job_state: none, complete, failed or running, for the Job in the cluster.
job_state() {
  local conditions
  if ! conditions=$(k get job migrate --ignore-not-found \
    --output jsonpath='{.metadata.name}:{range .status.conditions[?(@.status=="True")]}{.type} {end}'); then
    die "couldn't read job/migrate"
  fi
  case $conditions in
    "") echo none ;;
    *Complete*) echo complete ;;
    *Failed*) echo failed ;;
    *) echo running ;;
  esac
}

# A Job's pod template can't change once the Job exists, so a Job that
# differs from the rendered one (kubectl diff says so, or can't tell) is
# deleted, with its pods, and created again. Running the migrations again
# is harmless: only what is pending is applied.
migrate_database() {
  local file=$RENDERED/migrate.yaml state
  state=$(job_state)
  if [ "$state" != none ] && ! kubectl --context "$CONTEXT" diff --server-side --force-conflicts \
    --field-manager="$FIELD_MANAGER" --filename "$file" >/dev/null 2>&1; then
    echo "    job/migrate differs from ${file#"$ROOT"/}: replacing it"
    k delete job migrate --cascade=foreground --wait=true --timeout=2m
    state=none
  fi
  case $state in
    complete)
      echo "    ${file#"$ROOT"/}: unchanged (job/migrate already completed)"
      return
      ;;
    failed)
      echo "    job/migrate failed last time: running it again"
      k delete job migrate --cascade=foreground --wait=true --timeout=2m
      apply_files "$file"
      ;;
    none) apply_files "$file" ;;
    running) echo "    job/migrate is already running" ;;
  esac
  wait_for_migrations
}

# Until the Job completes or fails. On failure, print why and the logs of
# every attempt, and stop: the services are not applied, so the ones
# running keep running, against the schema they were built for.
wait_for_migrations() {
  local start=$SECONDS state
  until state=$(job_state) && [ "$state" = complete ] || [ "$state" = failed ]; do
    if [ $((SECONDS - start)) -ge "$MIGRATE_TIMEOUT_SECONDS" ]; then
      die "job/migrate hasn't finished after ${MIGRATE_TIMEOUT_SECONDS}s. See: kubectl --context $CONTEXT --namespace app describe job migrate"
    fi
    sleep 1
  done
  if [ "$state" = failed ]; then
    echo "    job/migrate failed: $(k get job migrate \
      --output jsonpath='{.status.conditions[?(@.type=="Failed")].message}')" >&2
    echo "    its pods' logs:" >&2
    k logs --selector batch.kubernetes.io/job-name=migrate --prefix --tail=-1 >&2 || true
    die "the migrations failed, so the services were left as they were"
  fi
  echo "    job/migrate completed in $((SECONDS - start))s: $(migrate_summary)"
}

# migrate_summary: what the successful attempt's last log line says, such as
# "schema at version 10, 10 migration(s) applied".
migrate_summary() {
  local pod line version applied
  pod=$(k get pods --selector batch.kubernetes.io/job-name=migrate --field-selector status.phase=Succeeded \
    --output name | head -n 1)
  line=$(k logs "$pod" --tail=1 2>/dev/null) || line=""
  version=$(sed -n 's/.*"schema_version":\([0-9]*\).*/\1/p' <<<"$line")
  applied=$(sed -n 's/.*"applied":\([0-9]*\).*/\1/p' <<<"$line")
  if [ -n "$version" ] && [ -n "$applied" ]; then
    echo "schema at version $version, $applied migration(s) applied"
  else
    echo "${line:-no log}"
  fi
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

# Each journey, with a request api answers without placing an order, the
# status api answers it with, and a piece of api's body that no proxy in
# front of it would write: a 503 or 404 from Traefik, or a 200 from some
# other backend, doesn't pass. One per line: journey|method|path|status|text.
JOURNEY_PROBES='browse|GET|/catalog|200|"items":[
place-order|POST|/orders|400|Idempotency-Key header is required
view-order|GET|/orders/00000000-0000-0000-0000-000000000000|404|there is no order'

# How long every journey gets, in all, to answer from api. A Deployment is
# rolled out once its pods are ready, but each Traefik pod only routes to
# them once it has seen the new endpoints, and it does so on its own
# schedule. Measured on ten fresh clusters, the wait took 0 to 1 s, and the
# smoke test that followed met no 503; 60 s leaves room for a slow machine
# without hiding a route that will never work.
JOURNEY_TIMEOUT_SECONDS=60

# answer METHOD URL: one request, printed as its status code and body on one
# line, or as 000 and curl's error when no answer came.
answer() {
  local out
  if ! out=$(curl --silent --show-error --max-time 5 --request "$1" --write-out '\n%{http_code}' "$2" 2>&1); then
    echo "000 $(tr '\n' ' ' <<<"$out")"
    return
  fi
  # The code is the last line; the body is everything before it.
  printf '%s %s\n' "${out##*$'\n'}" "$(tr -d '\n' <<<"${out%$'\n'*}")"
}

# journeys_answer_at BASE WHERE START: wait until every journey answers from
# api through BASE (WHERE says what that is, for the message), or the time
# since START runs out.
journeys_answer_at() {
  local base=$1 where=$2 start=$3 journey method path status text got
  while IFS='|' read -r journey method path status text; do
    until got=$(answer "$method" "$base$path") && [ "${got%% *}" = "$status" ] &&
      grep -F -- "$text" <<<"$got" >/dev/null; do
      if [ $((SECONDS - start)) -ge "$JOURNEY_TIMEOUT_SECONDS" ]; then
        die "journey $journey ($method $path) doesn't answer from api through $where after ${JOURNEY_TIMEOUT_SECONDS}s: expected $status, last got: ${got:0:300}. See: kubectl --context $CONTEXT --namespace app get httproutes,pods"
      fi
      sleep 1
    done
  done <<<"$JOURNEY_PROBES"
}

# The last step, so make up returns only once a user's request would be
# answered by the real api, not refused by a gateway that hasn't caught up.
# Through each Traefik pod in turn, because the host port spreads requests
# over them, and one may have caught up before the other: the API server's
# proxy reaches each pod's web entrypoint directly. Then through the host
# port itself, the way a user's request arrives. Only requests that change
# nothing: make up places no order.
wait_for_journeys() {
  local start=$SECONDS pods pod port gateway count=0
  trap stop_proxy EXIT
  start_proxy || die "couldn't start kubectl proxy to reach the Traefik pods"
  pods=$(kubectl --context "$CONTEXT" --namespace gateway get pods --selector app.kubernetes.io/name=traefik \
    --field-selector status.phase=Running --output jsonpath='{.items[*].metadata.name}')
  [ -n "$pods" ] || die "no Traefik pod is running in namespace gateway"
  for pod in $pods; do
    port=$(kubectl --context "$CONTEXT" --namespace gateway get pod "$pod" \
      --output jsonpath='{.spec.containers[0].ports[?(@.name=="web")].containerPort}')
    journeys_answer_at "$PROXY/api/v1/namespaces/gateway/pods/$pod:$port/proxy" "Traefik pod $pod" "$start"
    count=$((count + 1))
  done
  gateway=$(docker port "$CLUSTER-control-plane" 30080/tcp) || die "the cluster has no gateway port"
  journeys_answer_at "http://$gateway" "the gateway's host port, $gateway" "$start"
  echo "    every journey answers from api through $count Traefik pod(s) and http://$gateway, after $((SECONDS - start))s"
}

show_app() {
  local gateway
  gateway=$(docker port "$CLUSTER-control-plane" 30080/tcp)
  echo
  echo "The app is deployed in namespace app, behind the gateway on http://$gateway. Try:"
  echo "  curl -s 'http://$gateway/catalog?limit=3'"
  echo "  curl -i -X POST http://$gateway/orders -H 'Idempotency-Key: try-1' -d '{\"item_id\": 42, \"quantity\": 2}'"
  echo "  curl -s http://$gateway/orders/<the id it answered>"
}

step "check prerequisites" check_app_prerequisites
step "build the images" build_and_render
step "migrate the database" migrate_database
step "apply the app" apply_app
step "wait for the rollouts" wait_for_rollouts
step "wait for Prometheus's scrapes" wait_for_scrapes
step "wait for every journey to answer" wait_for_journeys
show_app
summary
