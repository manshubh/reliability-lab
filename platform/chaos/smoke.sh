#!/usr/bin/env bash
# Check that a fault takes effect, and goes away again: first a delay of 100
# ms, then a partition, both between two throwaway pods in namespace app (see
# smoke-probe.yaml). One asks the other several times a second, on a connection
# that was open before the fault, and on new ones. Only what it measures
# counts. Chaos Mesh's own status says that it has set its rules, not that any
# packet was ever late, and a fault that silently did nothing would make every
# experiment pass.
#
# `make smoke` runs it last, so that a kernel that can't do this hides nothing
# else. When a check fails, it prints what Chaos Mesh and the kernel say: the
# failure may be on a machine that nobody can log in to. It leaves nothing
# behind, also after Ctrl-C.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

CHAOS_DIR=$ROOT/platform/chaos
PROBE=app.kubernetes.io/name=smoke-fault
# How long the probe's pods may take to start, and then each change. A fault
# takes effect, and goes away, within a second or two.
START_DEADLINE_SECONDS=60
DEADLINE_SECONDS=15
FAILURES=0

pass() { echo "  ok    $*"; }
fail() {
  echo "  FAIL  $*"
  FAILURES=$((FAILURES + 1))
}

k() { kubectl --context "$CONTEXT" --namespace app "$@"; }

k get --raw /readyz >/dev/null 2>&1 ||
  die "the cluster doesn't answer on context $CONTEXT. Run 'make up' first."
k get crd networkchaos.chaos-mesh.org >/dev/null 2>&1 ||
  die "Chaos Mesh isn't installed. Run 'make up' first."

# Faults first: Chaos Mesh cleans up in the pods' network, so these must still
# be there. When it can't, as without its controller, the delete hangs, and the
# sweep does it, which ends every other fault in the app as well.
remove_all() {
  local status=0
  k delete networkchaos --selector "$PROBE" --timeout=10s || "$CHAOS_DIR/sweep.sh" || status=1
  k delete pod,service --selector "$PROBE" --timeout=20s || status=1
  return $status
}

cleanup() {
  local out
  out=$(remove_all 2>&1) ||
    die "couldn't remove the probe and its faults from namespace app: $out"
}

# seen STATE: true when the probe's last 3 answers, on the open connection and
# on new ones alike, are in STATE: well (under 50 ms), slow (100 ms or more) or
# none (no answer within half a second).
seen() {
  k logs smoke-fault-client --tail=40 2>/dev/null | awk -v want="$1" '
    { state = $2 == "none" ? "none" : $2 >= 100 ? "slow" : $2 < 50 ? "well" : "neither" }
    { row[$1] = state == want ? row[$1] + 1 : 0 }
    END { exit !(row["open"] >= 3 && row["new"] >= 3) }'
}

wait_for() {
  local start=$SECONDS
  until seen "$1"; do
    [ $((SECONDS - start)) -lt "$2" ] || return 1
    sleep 0.2
  done
}

# The probe's last answers, for people.
answers() {
  k logs smoke-fault-client --tail=40 2>/dev/null | awk '
    { last[$1] = $2 == "none" ? "no answer" : $2 " ms" }
    END { printf "open connection: %s, new one: %s", last["open"] ? last["open"] : "nothing yet", last["new"] ? last["new"] : "nothing yet" }'
}

# explain_fault NAME: what Chaos Mesh says about a fault. Its pods' own objects
# (PodNetworkChaos) have what a command answered that failed in a pod's network.
explain_fault() {
  echo "Chaos Mesh about $1:"
  k get networkchaos "$1" --output \
    jsonpath='{range .status.conditions[*]}{.type}={.status} {end}{"\n"}' || return 0
  k get podnetworkchaos --output \
    jsonpath='{range .items[*]}{.metadata.name}: {.status.failedMessage}{"\n"}{end}'
  k get events --field-selector "involvedObject.uid=$(k get networkchaos "$1" --output jsonpath='{.metadata.uid}')" \
    --output jsonpath='{range .items[*]}{.type} {.reason}: {.message}{"\n"}{end}' |
    grep -E '^(Normal|Warning) ' | sort | uniq -c
}

# explain_lab: what else may be the reason: a pod of Chaos Mesh's that doesn't
# run, its last errors, or a kernel without the parts that it needs. These are
# tried out rather than looked up: a part may be built in, or be a module that
# loads when it is first used. unshare gives them a network of their own, which
# ends with the command, so they can't touch the node's or a pod's.
# shellcheck disable=SC2016
TRY='try() { if out=$("$@" 2>&1); then echo "works: $*"; else echo "FAILS: $*: $out"; fi; }'
errors() { k --namespace chaos-mesh logs "$@" --tail=1000 | grep ERROR | tail -n 4; }
explain_lab() {
  local node daemon
  k get pods --selector "$PROBE" --output wide
  k --namespace chaos-mesh get pods --output wide
  echo "The controller's last errors:"
  errors --selector app.kubernetes.io/component=controller-manager
  for node in $(k get pods --selector "$PROBE" --output jsonpath='{.items[*].spec.nodeName}'); do
    echo "$node, kernel $(docker exec "$node" uname -rm):"
    docker exec "$node" unshare --net sh -c "$TRY"'
      try tc qdisc add dev lo root handle 1: prio bands 4
      try tc qdisc add dev lo parent 1:4 handle 40: netem delay 10ms
      try iptables-legacy --table filter --list-rules'
    daemon=$(k --namespace chaos-mesh get pods --selector app.kubernetes.io/component=chaos-daemon \
      --field-selector "spec.nodeName=$node" --output name)
    if [ -z "$daemon" ]; then
      echo "no daemon of Chaos Mesh's runs there"
      continue
    fi
    # The node has no ipset, the daemon has.
    k --namespace chaos-mesh exec "$daemon" -- unshare --net sh -c "$TRY"'
      try ipset create one hash:net
      try ipset create all list:set
      try iptables-legacy -A OUTPUT -m set --match-set one dst -j CLASSIFY --set-class 1:4
      try iptables-legacy -A INPUT -m set --match-set all src -j DROP'
    echo "its daemon's last errors:"
    errors "$daemon"
  done
}

# Below the check that it belongs to. Chaos Mesh logs an error with its whole
# call stack in one line, after what matters.
indent() { sed 's/^/        /' | cut -c 1-300; }

# check_fault NAME STATE: the fault in smoke-NAME.yaml puts the probe in STATE,
# and once it is deleted, all is well again.
check_fault() {
  local name=$1 state=$2 start out during took
  if ! wait_for well "$DEADLINE_SECONDS"; then
    fail "a $name: not tried, as the probe isn't well without it ($(answers))"
    return
  fi
  start=$SECONDS
  if ! out=$(k apply --filename "$CHAOS_DIR/smoke-$name.yaml" 2>&1); then
    fail "a $name couldn't be made: $(tail -n 1 <<<"$out")"
  elif ! wait_for "$state" "$DEADLINE_SECONDS"; then
    fail "a $name had no effect within ${DEADLINE_SECONDS}s ($(answers))"
  else
    took=$((SECONDS - start))
    during=$(answers)
    start=$SECONDS
    if ! out=$(k delete networkchaos "smoke-$name" --timeout="${DEADLINE_SECONDS}s" 2>&1); then
      fail "a $name took effect, but couldn't be deleted: $(tail -n 1 <<<"$out")"
    elif ! wait_for well "$DEADLINE_SECONDS"; then
      fail "a $name was still there ${DEADLINE_SECONDS}s after it was deleted ($(answers))"
    else
      pass "a $name took effect within ${took}s ($during), and was gone within $((SECONDS - start))s ($(answers))"
      return
    fi
  fi
  explain_fault "smoke-$name" 2>&1 | indent || true
  k delete networkchaos "smoke-$name" --ignore-not-found --timeout="${DEADLINE_SECONDS}s" >/dev/null 2>&1 || true
}

echo "Faults"
trap cleanup EXIT
# What an earlier run may have left, if it was killed.
cleanup
IMAGE=$(k --namespace monitoring get deployment alert-sink \
  --output jsonpath='{.spec.template.spec.containers[0].image}')
sed "s|image: localhost:$REGISTRY_PORT/alert-sink$|image: $IMAGE|" "$CHAOS_DIR/smoke-probe.yaml" |
  k apply --filename - >/dev/null
if wait_for well "$START_DEADLINE_SECONDS"; then
  check_fault delay slow
  check_fault partition none
else
  fail "no fault was tried: the probe's pods didn't start talking within ${START_DEADLINE_SECONDS}s ($(answers))"
  k describe pods --selector "$PROBE" | sed -n '/^Name:/p; /^Events:/,/^$/p' | indent
fi

if [ "$FAILURES" -gt 0 ]; then
  explain_lab 2>&1 | indent || true
  die "$FAILURES check(s) failed"
fi
echo "Every check passed."
