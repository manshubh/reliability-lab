#!/usr/bin/env bash
# Remove every fault from the running lab, whatever happened to the tool that
# made it. A fault of Chaos Mesh's ends on time only while its controller
# lives. Without it, a delay stays for good, and even deleting its object hangs.
# A restart of the controller at the wrong moment is enough.
#
# So this trusts no record of what was broken: it looks for the faults
# themselves. First the objects: a controller that lives cleans up by itself,
# and can't put back what it no longer knows of. Then the network of every pod,
# on every node, for whatever is still there: packets that are held back or
# thrown away by the kernel's queues (tc), or dropped by Chaos Mesh's firewall
# rules (iptables). Then it looks again, and fails if anything is left, or if it
# couldn't look. To find nothing is a success.
#
# It never touches a node's own network, where kube-proxy and the pod network
# (kindnet) keep their rules. What it can't undo without a controller is a
# fault inside the pod itself, such as a busy process or a wrong clock. Then it
# fails, and says which: replacing the pod ends it.
#
# `make sweep` runs it.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

# How long Chaos Mesh gets to end its faults itself. It takes about a second.
DEADLINE_SECONDS=15
FOUND=0
# The faults that were deleted without Chaos Mesh, and that only it could undo.
NOT_UNDONE=""

k() { kubectl --context "$CONTEXT" --namespace app "$@"; }

kubectl --context "$CONTEXT" get --raw /readyz >/dev/null 2>&1 ||
  die "the cluster doesn't answer on context $CONTEXT, so there is nothing to sweep, or no way to."

# Every kind of Chaos Mesh's that lives in a namespace, and none when it isn't
# installed. Those that make faults over and over come first, so that they make
# no more. What Chaos Mesh notes down for each pod it has touched
# (PodNetworkChaos and the like) is kept apart: it stays after a fault has
# ended, so it is no sign of one.
kinds() {
  k api-resources --api-group=chaos-mesh.org --namespaced --output name |
    awk '/^(schedules|workflows)\./ { print 1, $0; next } { print 2, $0 }' | sort | cut -d ' ' -f 2
}
# On its own, so that a cluster that can't answer isn't taken for one without
# Chaos Mesh.
KINDS=$(kinds)
FAULTS=$(grep -vE '^pod(network|http|io)chaos\.' <<<"$KINDS" | paste -s -d , - || true)
NOTES=$(grep -E '^pod(network|http|io)chaos\.' <<<"$KINDS" | paste -s -d , - || true)

# webhooks FROM TO: Chaos Mesh's webhooks check every change to its objects, and
# refuse all of them when no controller answers (failurePolicy: Fail), even one
# that only lets an object go.
webhooks() {
  local all
  all=$(k get validatingwebhookconfigurations,mutatingwebhookconfigurations \
    --selector app.kubernetes.io/part-of=chaos-mesh --output json) || return 1
  grep -q "\"failurePolicy\": \"$1\"" <<<"$all" || return 0
  printf '%s' "$all" | sed "s/\"failurePolicy\": \"$1\"/\"failurePolicy\": \"$2\"/" |
    k replace --filename - >/dev/null
}

# Shut them again, at the end of every sweep: an earlier one may have been
# killed before it could. Tried a few times, as another sweep may be at it, too.
shut_webhooks() {
  local try
  for try in 1 2 3 4 5; do
    webhooks Ignore Fail 2>/dev/null && return
    sleep "0.$try"
  done
  webhooks Ignore Fail
}

# let_go: take the finalizers off whatever is left, so that it is deleted. They
# are there to make Chaos Mesh end the fault first, which it had its time for.
let_go() {
  local start=$SECONDS left
  while left=$(k get "$FAULTS" --output name) && [ -n "$left" ]; do
    [ $((SECONDS - start)) -lt "$DEADLINE_SECONDS" ] || return 1
    # Each time, as another sweep that ends just now shuts them.
    webhooks Fail Ignore 2>/dev/null || true
    # One name per word.
    # shellcheck disable=SC2086
    k patch $left --type=merge --patch '{"metadata": {"finalizers": null}}' >/dev/null 2>&1 || sleep 0.5
  done
}

sweep_objects() {
  local objects start=$SECONDS
  objects=$(k get "$FAULTS" --output name)
  if [ -n "$objects" ]; then
    FOUND=1
    echo "    found in namespace app: ${objects//$'\n'/, }"
    k delete "$FAULTS" --all --wait=false >/dev/null
    until [ -z "$(k get "$FAULTS" --output name)" ]; do
      if [ $((SECONDS - start)) -ge "$DEADLINE_SECONDS" ]; then
        echo "    Chaos Mesh hasn't ended them after ${DEADLINE_SECONDS}s, so they are deleted without it"
        # A kill is over once it is done, and the network is looked at below.
        NOT_UNDONE=$(k get "$FAULTS" \
          --output jsonpath='{range .items[*]}{.kind}/{.metadata.name} {.spec.action}{"\n"}{end}' |
          grep -vE '^(NetworkChaos|Schedule|Workflow|WorkflowNode)/|^PodChaos/.* (pod|container)-kill$' || true)
        let_go || true
        break
      fi
      sleep 0.5
    done
  fi
  # With a fault still in it, a note would make a controller that comes back
  # set the fault again.
  k delete "$NOTES" --all --timeout="${DEADLINE_SECONDS}s" >/dev/null
}

# in_pods look|remove: print a line for each fault in a pod's network, and
# remove it if asked to. In a pod's network, a queue that holds packets back,
# and the old iptables tables, are only ever Chaos Mesh's doing: the lab's own
# rules are all on the nodes. A table is read only if there is one, as reading
# it would make it. A stopped node has no pods. It fails when it can't look,
# but not when it can't remove: the second look finds that out.
in_pods() {
  local nodes node
  nodes=$(docker ps --filter "label=io.x-k8s.kind.cluster=$CLUSTER" --format '{{.Names}}') || return 1
  if [ -z "$nodes" ]; then
    echo "Docker knows no running node of the lab's" >&2
    return 1
  fi
  for node in $nodes; do
    docker exec --interactive "$node" bash -s "$1" <<'NODE' || return 1
# A look that fails must not pass for one that found nothing.
set -eo pipefail
for ns in /var/run/netns/*; do
  # A node without pods.
  [ -e "$ns" ] || continue
  in_net() { nsenter --net="$ns" "$@"; }
  devices=$(in_net tc qdisc show | awk '$2 ~ /^(netem|tbf|prio)$/ { print $5 }' | sort -u)
  drops=""
  # There is no such file in a kernel that never made a table.
  if [ -n "$(in_net cat /proc/net/ip_tables_names 2>/dev/null || true)" ]; then
    drops=$(in_net iptables-legacy --wait --table filter --list-rules | { grep -E '^-A CHAOS-(INPUT|OUTPUT) ' || true; })
  fi
  [ -n "$devices$drops" ] || continue
  # A pod's host name is its own name.
  pod=$(nsenter --target "$(ip netns pids "${ns##*/}" | head -n 1)" --uts hostname) || pod="${ns##*/}"
  [ -z "$devices" ] || echo "    $(hostname): pod $pod: packets held back or lost, on ${devices//$'\n'/, }"
  [ -z "$drops" ] || echo "    $(hostname): pod $pod: Chaos Mesh's firewall rules"
  [ "$1" = remove ] || continue
  for device in $devices; do in_net tc qdisc del dev "$device" root || true; done
  if [ -n "$drops" ]; then
    in_net iptables-legacy --wait --table filter --flush || true
    in_net iptables-legacy --wait --table filter --delete-chain || true
  fi
done
NODE
  done
}

BLIND="couldn't look into the network of every pod, so nobody knows whether a fault is left. Try again."

echo "Chaos Mesh's objects"
if [ -n "$FAULTS" ]; then
  trap shut_webhooks EXIT
  # Whatever goes wrong with the objects, the pods' networks come next. The
  # second look says whether any object is left.
  sweep_objects || true
fi
echo "The pods' networks"
removed=$(in_pods remove) || die "$BLIND"
if [ -n "$removed" ]; then
  FOUND=1
  echo "$removed"
fi

left=$(in_pods look) || die "$BLIND"
if [ -n "$FAULTS" ]; then left=$left$(k get "$FAULTS" --output name); fi
[ -z "$left" ] || die "still there after the sweep:
$left"
[ -z "$NOT_UNDONE" ] || die "these were deleted, but what they did inside their pods is still there. Replace the pods:
$NOT_UNDONE"
if [ "$FOUND" = 1 ]; then echo "Everything found is removed."; else echo "No fault anywhere."; fi
