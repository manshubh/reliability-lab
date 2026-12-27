#!/usr/bin/env bash
# Save the lab's state into evidence/<run>/snapshot/, to find out why a run
# failed once its lab is gone: the nodes, the pods and the events, what every
# pod that isn't healthy says for itself, the logs of the services and the
# gateway, the machine's containers, disk and memory, what the image caches
# complained about, and how far `make up` got.
#
# It never fails. It is needed most when something is broken, so it takes a
# lab in any state, half-built or not there at all, says what it couldn't
# get, and always exits 0. That is also why `errexit` (set -e) is off.
#
# It never saves a Secret, not even as `kubectl get secrets` lists them, and
# so no dump of every object either (`kubectl cluster-info dump`). In CI the
# folder becomes an artifact, and anyone signed in to GitHub can download the
# artifacts of a public repository. `kubectl describe pod` is safe: it shows
# which Secret a variable comes from, never the value.
#
# `make snapshot` runs it, with the file that `make up` recorded its steps in.
set -uo pipefail

# shellcheck source=cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/cluster/common.sh"

STEPS_FILE=${1:-}
[ -n "${LAB_RUN_ID:-}" ] || die "LAB_RUN_ID isn't set. Run this through 'make snapshot'."
OUT=$ROOT/evidence/$LAB_RUN_ID/snapshot

# save FILE COMMAND...: keep what COMMAND prints in FILE, and say so when it
# fails. Its error message is kept too: it may be the best clue there is.
save() {
  local file=$OUT/$1
  shift
  mkdir -p "$(dirname "$file")"
  if "$@" >"$file" 2>&1; then
    echo "    ${file#"$OUT"/}"
  else
    echo "    ${file#"$OUT"/}: couldn't get it: $(tail -n 1 "$file")"
  fi
}

# An API server that is on its way down may accept a request and never answer.
k() { kubectl --context "$CONTEXT" --request-timeout=10s "$@"; }

save_machine() {
  save docker-ps.txt docker ps --all
  save docker-disk.txt docker system df
  save disk.txt df -h
  # macOS has no `free`.
  if command -v free >/dev/null; then save memory.txt free -h; fi
}

# What went wrong while a cache fetched images. The caches pull anonymously,
# so a registry may answer 429 once this address has pulled too much: they log
# it as "toomanyrequests". It is worth a look after a run that passed too, as
# a node whose cache fails asks the registry itself, which only takes longer.
cache_errors() {
  local logs
  logs=$(docker logs "$1" 2>&1) || {
    echo "$logs"
    return 1
  }
  grep -E 'level=error|toomanyrequests| 429 ' <<<"$logs" ||
    echo "no errors"
}

save_caches() {
  local name
  while read -r name _; do
    save "caches/$name.txt" cache_errors "$name"
  done <<<"$CACHES"
}

# unhealthy_pods: the namespace and name of each pod that is neither finished
# nor running with all its containers ready, from the READY and STATUS columns.
unhealthy_pods() {
  k get pods --all-namespaces --no-headers | awk '
    { split($3, ready, "/") }
    $4 != "Completed" && !($4 == "Running" && ready[1] == ready[2]) { print $1, $2 }'
}

# save_logs NAMESPACE POD: the log of each of its containers that has started,
# with the one before when it was restarted.
save_logs() {
  local namespace=$1 pod=$2 container restarts
  while read -r container restarts; do
    [ -n "$container" ] || continue
    save "pods/$namespace/$pod/$container.log" \
      k --namespace "$namespace" logs "$pod" --container "$container" --tail=2000
    [ "$restarts" -gt 0 ] || continue
    save "pods/$namespace/$pod/$container.previous.log" \
      k --namespace "$namespace" logs "$pod" --container "$container" --tail=2000 --previous
  done < <(k --namespace "$namespace" get pod "$pod" --output jsonpath='{range .status.initContainerStatuses[*]}{.name} {.restartCount}{"\n"}{end}{range .status.containerStatuses[*]}{.name} {.restartCount}{"\n"}{end}')
}

# The namespaces whose logs are saved even when every pod is healthy: a service
# that gives a wrong answer fails a check and is, to Kubernetes, still fine. So
# is Chaos Mesh when a fault of its had no effect.
ALWAYS_LOGGED="app gateway chaos-mesh"

save_cluster() {
  local unhealthy namespace pod
  if ! k get --raw /readyz >/dev/null 2>&1; then
    echo "    the cluster doesn't answer on context $CONTEXT, so there is nothing from Kubernetes"
    return
  fi
  save nodes.txt k get nodes --output wide
  save pods.txt k get pods --all-namespaces --output wide
  # Sorted by when each last happened. `kubectl get events` isn't.
  save events.txt k events --all-namespaces
  unhealthy=$(unhealthy_pods)
  [ -n "$unhealthy" ] || echo "    every pod is healthy"
  while read -r namespace pod; do
    [ -n "$pod" ] || continue
    save "pods/$namespace/$pod/describe.txt" k --namespace "$namespace" describe pod "$pod"
    save_logs "$namespace" "$pod"
  done <<<"$unhealthy"
  for namespace in $ALWAYS_LOGGED; do
    while read -r pod; do
      [ -n "$pod" ] || continue
      # Saved above already.
      if ! grep -qxF "$namespace $pod" <<<"$unhealthy"; then save_logs "$namespace" "$pod"; fi
    done < <(k --namespace "$namespace" get pods --no-headers --output custom-columns=:metadata.name)
  done
}

save_steps() {
  if [ -s "$STEPS_FILE" ]; then
    save steps.tsv cat "$STEPS_FILE"
  else
    echo "    make up left no record of its steps"
  fi
}

step "save the machine's state" save_machine
step "save the image caches' errors" save_caches
step "save the cluster's state" save_cluster
step "save make up's steps" save_steps
echo
echo "The lab's state is in ${OUT#"$ROOT"/}"
