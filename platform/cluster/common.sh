# shellcheck shell=bash
# Shared by the lab's scripts: the names of what the lab creates, and a few
# small helpers. Sourced, not run.
#
# The scripts run on macOS's bash 3.2 as well as on Linux's bash 5, so they
# stick to features the older one has.

# The names are used by the scripts that source this file, not here.
# shellcheck disable=SC2034

# Everything the lab creates is named after the cluster, so `docker ps` shows
# at a glance what belongs to it.
CLUSTER=lab
# The kubeconfig context kind creates for the cluster. Every kubectl call names
# it, never relying on the current context: a lab script must not act on some
# other cluster just because someone switched context.
CONTEXT=kind-$CLUSTER
REGISTRY=lab-registry
# 5001 rather than the registry's usual 5000, which macOS takes for AirPlay
# Receiver. Fixed, because image names will contain it.
REGISTRY_PORT=5001
# The Docker network kind puts its nodes on. Other kind clusters share it.
NETWORK=kind

# Pull-through caches, one per registry the lab's images come from. A new
# cluster's nodes start empty, so without them every image would be
# downloaded again for every cluster. One line per cache: its container name
# (its volume has the same name), the registry it stands in for, and that
# registry's endpoint. Images named docker.io/... are served from
# registry-1.docker.io.
CACHES="lab-cache-docker docker.io https://registry-1.docker.io
lab-cache-quay quay.io https://quay.io
lab-cache-ghcr ghcr.io https://ghcr.io
lab-cache-k8s registry.k8s.io https://registry.k8s.io"

# How long a wait for new pods allows for their image pulls. The first run on
# a machine downloads every image the lab uses, which takes tens of minutes
# on a slow link; later clusters get them from the caches in seconds.
PULL_TIMEOUT=30m

# The repository root, so the scripts work from any directory.
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)

# The files with the lab's alerting rules, each a PrometheusRule: the switch
# behind `make alert-test`, and whatever is in reliability/alerts. make up loads
# them, and make smoke expects these alerts and no others.
ALERT_RULES=("$ROOT/platform/observability/alert-path-test.yaml" "$ROOT"/reliability/alerts/*.yaml)

# Downloads are kept here, ignored by git, so a second run doesn't fetch them
# again. The Makefile puts Helm's and helmfile's state here too.
DOWNLOADS=$ROOT/.cache/downloads

die() {
  echo "error: $*" >&2
  exit 1
}

# download URL FILE: fetch URL into FILE. A failed or interrupted download
# never leaves a partial FILE behind, and the next run resumes it.
download() {
  local progress=--silent
  # A progress bar for people; logs get only errors.
  if [ -t 2 ]; then progress=--progress-bar; fi
  echo "    downloading $1"
  mkdir -p "$(dirname "$2")"
  # On its own, curl tries again only after some errors: not when the connection
  # was refused.
  curl --fail --location --retry 3 --retry-all-errors --connect-timeout 10 --continue-at - "$progress" --show-error \
    --output "$2.part" "$1" || die "couldn't download $1. Check your connection and run this again."
  mv "$2.part" "$2"
}

# sha256 FILE: print FILE's SHA-256. shasum ships with macOS and Ubuntu alike.
sha256() {
  shasum -a 256 "$1" | awk '{ print $1 }'
}

# fetch_pinned URL FILE SHA256 KEY: make FILE a copy of URL whose SHA-256 is
# SHA256, downloading it unless a good copy is there already. On a mismatch
# the copy is deleted and the script stops, before anything is applied. KEY
# names the checksum's entry in platform/versions.yaml, for the message.
fetch_pinned() {
  local url=$1 file=$2 want=$3 key=$4 got
  if [ -f "$file" ] && [ "$(sha256 "$file")" = "$want" ]; then
    echo "    ${file#"$DOWNLOADS"/} already downloaded"
    return
  fi
  rm -f "$file"
  download "$url" "$file"
  got=$(sha256 "$file")
  if [ "$got" != "$want" ]; then
    rm -f "$file"
    {
      echo "error: ${file#"$DOWNLOADS"/} doesn't match $key in platform/versions.yaml"
      echo "  expected $want"
      echo "  got      $got"
    } >&2
    die "nothing was applied. If you just changed the version, update the checksum (see the comment there); otherwise the download was damaged or altered."
  fi
}

# pin KEY: print the value of KEY from platform/versions.yaml, or fail.
pin() {
  local value
  value=$(awk -v key="$1:" '$1 == key { print $2; exit }' "$ROOT/platform/versions.yaml")
  if [ -z "$value" ]; then
    echo "error: '$1' is missing from platform/versions.yaml" >&2
    return 1
  fi
  echo "$value"
}

# The chart of Chaos Mesh, where platform/helmfile.yaml expects it.
CHAOS_MESH_CHART=$DOWNLOADS/chaos-mesh/chart.tgz

# fetch_chaos_mesh_chart: make CHAOS_MESH_CHART the pinned version. It is the
# one chart that helmfile doesn't download itself (platform/helmfile.yaml says
# why), so whatever renders it calls this first: make up, and make lint.
fetch_chaos_mesh_chart() {
  local version sha256
  version=$(pin chaos_mesh_version) && sha256=$(pin chaos_mesh_chart_sha256) || exit 1
  fetch_pinned "https://charts.chaos-mesh.org/chaos-mesh-$version.tgz" \
    "$CHAOS_MESH_CHART" "$sha256" chaos_mesh_chart_sha256
}

# repo_files PATTERN: the repository's files that match PATTERN, tracked, or
# new and not ignored, one per line, relative to the repository root.
repo_files() {
  git -C "$ROOT" ls-files --cached --others --exclude-standard -- "$1" |
    while read -r f; do if [ -e "$ROOT/$f" ]; then echo "$f"; fi; done
}

# The platform's manifests: every YAML file under platform/ except those that
# aren't Kubernetes objects: Helm values, helmfile's and our own pin files,
# and kind's cluster configuration.
platform_manifests() {
  repo_files 'platform/*.yaml' | { grep -v -E '(-values|/helmfile|/versions|/cluster/kind)\.yaml$' || true; }
}

# One field manager for every server-side apply, run after run, whichever
# script applies. Two managers setting the same fields would conflict.
FIELD_MANAGER=lab

# apply_files FILE...: server-side apply FILEs, unless that would change
# nothing. Server-side, because a client-side apply compares lists with the
# defaults the API server filled in, and so reports objects such as
# HTTPRoutes as "configured" on every run. A server-side apply always reports
# "serverside-applied", changed or not, so diff first: kubectl diff exits 0
# when nothing would change, 1 when something would, and above 1 when it
# can't tell (for example, when a namespace in the files doesn't exist yet).
#
# --force-conflicts: a change made by hand, such as `kubectl set env` or
# `kubectl scale`, makes kubectl the owner of that field, and a plain
# server-side apply then stops with a conflict instead of putting the file's
# value back. The files are the desired state, so the apply takes the field
# back. The flip side: a field that a controller should own, such as the
# replicas of a Deployment that an autoscaler scales, must not be in a file.
apply_files() {
  local file args=()
  for file in "$@"; do args+=(--filename "$file"); done
  if kubectl --context "$CONTEXT" diff --server-side --force-conflicts --field-manager="$FIELD_MANAGER" \
    "${args[@]}" >/dev/null 2>&1; then
    for file in "$@"; do echo "    ${file#"$ROOT"/}: unchanged"; done
    return
  fi
  kubectl --context "$CONTEXT" apply --server-side --force-conflicts --field-manager="$FIELD_MANAGER" "${args[@]}"
}

# wait_for_crds CRD...: wait until each CustomResourceDefinition named is
# established, that is, until the API server serves its kind, so that
# objects of that kind can be created. Not `kubectl wait
# --for=condition=Established`: for a moment after a CRD is created, its
# status.conditions is null rather than a list, and kubectl wait then stops
# with ".status.conditions accessor error" instead of waiting (a fresh make up
# failed that way about once in eleven runs). Here a CRD that has no
# conditions yet, or isn't found yet, is simply not established yet. One
# kubectl call per CRD, because kubectl prints a single name's object and
# several names' list in different shapes. A CRD is usually established
# within a second of its creation; 60 s means something is wrong.
wait_for_crds() {
  local crd start=$SECONDS pending=("$@") still
  # Ranging over a null list is no error in a Go template, unlike a jsonpath
  # filter such as [?(@.type=="Established")].
  local established='{{range .status.conditions}}{{if eq .type "Established"}}{{.status}}{{end}}{{end}}'
  [ "$#" -gt 0 ] || die "wait_for_crds: no CRD named"
  while :; do
    still=()
    for crd in "${pending[@]}"; do
      [ "$(kubectl --context "$CONTEXT" get crd "$crd" --ignore-not-found \
        --output go-template="$established" 2>/dev/null)" = True ] || still+=("$crd")
    done
    [ "${#still[@]}" -gt 0 ] || break
    pending=("${still[@]}")
    [ $((SECONDS - start)) -lt 60 ] ||
      die "CRD(s) not established after 60 s: ${pending[*]}. Their status.conditions say why: kubectl --context $CONTEXT get crd ${pending[*]} --output yaml"
    sleep 1
  done
  echo "    $# CRD(s) established"
}

# wait_for_scrape JOB COUNT MONITOR: wait until Prometheus scrapes COUNT
# targets of JOB, and all of them successfully. A new PodMonitor takes a
# while to reach Prometheus: the operator rewrites Prometheus's configuration
# Secret, and the kubelet refreshes the pod's copy of it on its own schedule,
# often a minute later. After a rollout, the old pods' targets also linger
# for a few scrapes, failing once their server has stopped, until Prometheus
# drops them. Waiting means a part's metrics are flowing, and nothing else
# is failing, when make up returns. MONITOR names the monitor's file, for the
# message. The query, through the API server's proxy, gives the number of
# targets only while every one of them is up:
# count(up{job="JOB"}) == count(up{job="JOB"} == 1).
wait_for_scrape() {
  local job=$1 count=$2 monitor=$3 query answer tries=0 up
  up="up%7Bjob%3D%22${job//\//%2F}%22%7D"
  query="count($up)%3D%3Dcount($up%3D%3D1)"
  until answer=$(kubectl --context "$CONTEXT" get --raw \
    "/api/v1/namespaces/monitoring/services/lab-prometheus:http-web/proxy/api/v1/query?query=$query" \
    2>/dev/null) && grep -q "\"value\":\[[^,]*,\"$count\"\]" <<<"$answer"; do
    tries=$((tries + 1))
    [ "$tries" -lt 90 ] || die "Prometheus doesn't scrape the $count target(s) of job $job after 3 minutes. Check that the monitor in $monitor is applied, and that its labels and port match the pods."
    sleep 2
  done
  echo "    Prometheus scrapes job $job: $count of $count target(s) up"
}

# kubectl's own requests through the API server can't carry headers of our
# choosing, nor tell a caller the status code and body of a proxied answer
# as it was. So scripts that need those go through `kubectl proxy`, on a
# port the system picks, for as long as they run: start_proxy sets PROXY to
# its address. Call it in the script's own shell, not in a $(...) subshell,
# and `trap stop_proxy EXIT` first, so that the proxy is stopped however the
# script ends.
PROXY=""
PROXY_LOG=""
PROXY_PID=""
stop_proxy() {
  if [ -n "$PROXY_PID" ]; then
    kill "$PROXY_PID" 2>/dev/null || true
    # Reaped here, so bash doesn't report the kill.
    wait "$PROXY_PID" 2>/dev/null || true
  fi
  if [ -n "$PROXY_LOG" ]; then rm -f "$PROXY_LOG"; fi
}

# start_proxy: start kubectl proxy and set PROXY to its address, or fail.
start_proxy() {
  local tries=0 address=""
  PROXY_LOG=$(mktemp)
  kubectl --context "$CONTEXT" proxy --port=0 >"$PROXY_LOG" 2>&1 &
  PROXY_PID=$!
  until address=$(sed -n 's/^Starting to serve on \(.*\)$/\1/p' "$PROXY_LOG") && [ -n "$address" ]; do
    tries=$((tries + 1))
    if [ "$tries" -ge 50 ] || ! kill -0 "$PROXY_PID" 2>/dev/null; then
      echo "kubectl proxy didn't start: $(cat "$PROXY_LOG")" >&2
      return 1
    fi
    sleep 0.1
  done
  PROXY="http://$address"
}

# require_registry: stop, with the fix, when the lab's registry doesn't
# answer. Every image the lab builds is pushed there, and the nodes pull from
# it.
require_registry() {
  curl --fail --silent --max-time 5 "http://localhost:$REGISTRY_PORT/v2/" >/dev/null ||
    die "the lab's registry doesn't answer on localhost:$REGISTRY_PORT. Run 'make up', which starts it."
}

# check_prerequisites: what the scripts that install onto the cluster need.
# They run after platform/cluster/up.sh, through `make up`, which puts the
# pinned tools first on PATH and Helm's directories inside the repository.
check_prerequisites() {
  local tool
  for tool in docker kubectl helm helmfile curl shasum; do
    command -v "$tool" >/dev/null || die "$tool isn't on PATH. Run this through 'make up'."
  done
  [ -n "${HELM_PLUGINS:-}" ] || die "HELM_PLUGINS isn't set. Run this through 'make up'."
  kubectl --context "$CONTEXT" get --raw /readyz >/dev/null 2>&1 ||
    die "the cluster doesn't answer on context $CONTEXT. Run 'make up'."
  echo "    cluster reachable on context $CONTEXT"
}

# record EVENT FIELD...: write one event, with the time, to the file that
# LAB_STEPS_FILE names, its fields separated by tabs. Only `make up` names one
# (see the Makefile), for `make budget` to read; anywhere else this does
# nothing. The events are the steps' starts and ends, and the facts that only
# make up is there to see:
#   start SCRIPT STEP
#   end SCRIPT STEP SECONDS
#   fact NAME VALUE
record() {
  [ -n "${LAB_STEPS_FILE:-}" ] || return 0
  local IFS=$'\t'
  printf '%s\t%s\n' "$(date +%s)" "$*" >>"$LAB_STEPS_FILE"
}

# step NAME COMMAND...: run COMMAND as one named, timed step. `summary` then
# prints every step's time. Whole seconds (bash's SECONDS) are precise enough
# for steps that take from nothing to a few minutes. The start is recorded on
# its own, so that a run that dies leaves the name of the step it died in.
STEP_NAMES=()
STEP_TIMES=()
step() {
  local name=$1 start=$SECONDS took
  shift
  echo "==> $name"
  record start "${0#"$ROOT"/}" "$name"
  "$@"
  took=$((SECONDS - start))
  record end "${0#"$ROOT"/}" "$name" "$took"
  echo "    took ${took}s"
  STEP_NAMES+=("$name")
  STEP_TIMES+=("$took")
}

summary() {
  local i
  echo
  echo "Step times:"
  for i in "${!STEP_NAMES[@]}"; do
    printf '  %-32s %4ss\n' "${STEP_NAMES[$i]}" "${STEP_TIMES[$i]}"
  done
  printf '  %-32s %4ss\n' "total" "$SECONDS"
}
