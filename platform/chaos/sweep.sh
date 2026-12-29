#!/usr/bin/env bash
# Remove every fault from the running lab, whatever happened to the tool that
# made it. A fault of Chaos Mesh's ends on time only while its controller
# lives. Without it, a delay stays for good, and even deleting its object hangs.
# A restart of the controller at the wrong moment is enough. And what a game day
# changes by itself, such as the gateway's replicas, ends only if the game day
# lives to do it.
#
# So this trusts no record of what was broken: it looks for the faults
# themselves. First the objects: a controller that lives cleans up by itself,
# and can't put back what it no longer knows of. Then the network of every pod,
# on every node, for whatever is still there: packets that are held back or
# thrown away by the kernel's queues (tc), or dropped by Chaos Mesh's firewall
# rules (iptables). Then the Deployments, in every namespace, that a game day has
# changed. Those carry the way back: the annotation gameday/undo, a patch that
# restores what was there and removes the annotation. They come after the
# network, because new pods may need it to become ready. Then it looks again, and
# fails if anything is left, or if it couldn't look. To find nothing is a success.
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
# How long all changed Deployments get until their pods are ready. It takes about
# 15 seconds.
ROLLOUT_SECONDS=90
# The Deployments that were put back, but whose pods weren't ready in time.
NOT_READY=""

# limited SECONDS COMMAND...: run it, but not for longer than that. A Docker or an
# API server that hangs must not keep this from what it can still repair. macOS
# has no command for that, and Go programs, as both clients are, ignore an alarm.
limited() {
  perl -e '
    my $seconds = shift;
    defined(my $child = fork) or die "no fork: $!";
    if (!$child) { exec @ARGV or die "$ARGV[0]: $!\n" }
    $SIG{ALRM} = sub { kill "KILL", $child; waitpid $child, 0; warn "no answer within $seconds s: @ARGV[0, 1]\n"; exit 124 };
    alarm $seconds;
    waitpid $child, 0;
    exit($? & 127 ? 1 : $? >> 8)' "$@"
}

# Longer than the wait in sweep_objects, the only one in here.
k() { limited $((DEADLINE_SECONDS + 5)) kubectl --context "$CONTEXT" --namespace app "$@"; }

k get --raw /readyz >/dev/null 2>&1 ||
  die "the cluster doesn't answer on context $CONTEXT, so there is nothing to sweep, or no way to."

# An answer can get lost without an error, and nothing would then pass for "no
# fault". So whatever is looked for below comes out of a list that is never
# empty, and without that list, it couldn't look.

# Every kind of Chaos Mesh's that lives in a namespace, and none when it isn't
# installed. Every cluster has the kind "pods". Chaos Mesh's kinds that make
# faults over and over come first, so that they make no more. What it notes down
# for each pod it has touched (PodNetworkChaos and the like) is kept apart: it
# stays after a fault has ended, so it is no sign of one.
kinds() {
  local all
  all=$(k api-resources --namespaced --output name) || return 1
  grep -qx pods <<<"$all" || return 1
  awk '!/\.chaos-mesh\.org$/ { next } /^(schedules|workflows)\./ { print 1, $0; next } { print 2, $0 }' <<<"$all" |
    sort | cut -d ' ' -f 2
}
# Without an answer, the networks and the Deployments come next all the same. No
# cluster has the kind "unknown", so every look at the objects fails.
KINDS=$(kinds) || KINDS=unknown
FAULTS=$(grep -vE '^pod(network|http|io)chaos\.' <<<"$KINDS" | paste -s -d , - || true)
NOTES=$(grep -E '^pod(network|http|io)chaos\.' <<<"$KINDS" | paste -s -d , - || true)

# The names of all faults that are there, whatever state they are in. Every
# namespace has the service account "default".
objects() {
  local all
  all=$(k get "$FAULTS,serviceaccounts" --output name) || return 1
  grep -qx serviceaccount/default <<<"$all" || return 1
  grep -v '^serviceaccount/' <<<"$all" || true
}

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
  until left=$(objects) && [ -z "$left" ]; do
    [ $((SECONDS - start)) -lt "$DEADLINE_SECONDS" ] || return 1
    # Each time, as another sweep that ends just now shuts them.
    webhooks Fail Ignore 2>/dev/null || true
    # One name per word.
    # shellcheck disable=SC2086
    k patch $left --type=merge --patch '{"metadata": {"finalizers": null}}' >/dev/null 2>&1 || sleep 0.5
  done
}

sweep_objects() {
  local found left start=$SECONDS
  found=$(objects) || return 1
  if [ -n "$found" ]; then
    FOUND=1
    echo "    found in namespace app: ${found//$'\n'/, }"
    k delete "$FAULTS" --all --wait=false >/dev/null
    until left=$(objects) && [ -z "$left" ]; do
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
# but not when it can't remove: the second look finds that out. Each node says
# at the end how many networks it has looked at, as docker exec can end well
# without having run anything. One node may have none, but never all of them.
in_pods() {
  local nodes node
  nodes=$(limited 20 docker ps --filter "label=io.x-k8s.kind.cluster=$CLUSTER" --format '{{.Names}}') || return 1
  if [ -z "$nodes" ]; then
    echo "Docker knows no running node of the lab's" >&2
    return 1
  fi
  for node in $nodes; do
    limited 20 docker exec --interactive "$node" bash -s "$1" <<'NODE' || return 1
# A look that fails must not pass for one that found nothing.
set -eo pipefail
networks=0
for ns in /var/run/netns/*; do
  # A node without pods.
  [ -e "$ns" ] || continue
  in_net() { nsenter --net="$ns" "$@"; }
  networks=$((networks + 1))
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
echo "looked at $networks networks"
NODE
  done | awk -v nodes="$(wc -w <<<"$nodes")" '
    /^looked at / { nodes--; networks += $3; next }
    { print }
    END { exit (nodes != 0 || !networks) }'
}

# Every Deployment: its namespace, its name, whether all of its pods are the ones
# that it wants now ("whole" or "rolling"), and the patch that undoes what a game
# day has changed, if there is one. The patch is one line, without a tab in it
# (tools/gameday/src/lab_gameday/deployments.py). Every lab has Deployments.
deployments() {
  local all
  all=$(k get deployments --all-namespaces --output jsonpath='{range .items[*]}{.metadata.namespace}{"\t"}{.metadata.name}{"\t"}{.metadata.generation}{"\t"}{.status.observedGeneration}{"\t"}{.spec.replicas}{"\t"}{.status.updatedReplicas}{"\t"}{.status.replicas}{"\t"}{.metadata.annotations.gameday/undo}{"\n"}{end}') || return 1
  [ -n "$all" ] || return 1
  # Kubernetes leaves out a 0.
  awk -F '\t' -v OFS='\t' '{
    whole = $3 == $4 && $5 + 0 == $6 + 0 && $5 + 0 == $7 + 0
    print $1, $2, (whole ? "whole" : "rolling"), $8
  }' <<<"$all"
}

sweep_deployments() {
  local all namespace name state undo start=$SECONDS left
  all=$(deployments) || return 1
  while IFS=$'\t' read -r namespace name state undo; do
    [ -n "$undo" ] || continue
    FOUND=1
    echo "    $namespace/$name: changed by a game day"
    k --namespace "$namespace" patch deployment "$name" --field-manager=gameday --patch "$undo" >/dev/null || true
  done <<<"$all"
  # The patch goes at once, and the pods take their time. A game day may have come
  # as far as that and no further, so this looks at the pods, too.
  all=$(deployments) || return 1
  while IFS=$'\t' read -r namespace name state _; do
    case $namespace/$state in app/rolling | gateway/rolling) ;; *) continue ;; esac
    left=$((ROLLOUT_SECONDS - (SECONDS - start)))
    # With 0, kubectl would wait for ever.
    left=$((left > 0 ? left : 1))
    limited $((left + 5)) kubectl --context "$CONTEXT" --namespace "$namespace" \
      rollout status "deployment/$name" --timeout="${left}s" >/dev/null ||
      NOT_READY="$NOT_READY $namespace/$name"
  done <<<"$all"
}

# Whatever is left, one per line. It fails when it can't look at one of the three.
look_again() {
  in_pods look || return 1
  if [ -n "$FAULTS" ]; then objects || return 1; fi
  deployments | awk -F '\t' '$4 != "" { print "    " $1 "/" $2 ": still changed by a game day" }'
}

echo "Chaos Mesh's objects"
if [ -n "$FAULTS" ]; then
  trap shut_webhooks EXIT
  # Whatever goes wrong with the objects, the pods' networks come next. The
  # second look says whether any object is left.
  sweep_objects || true
fi
echo "The pods' networks"
# If it can't look, the Deployments come next all the same. The second look
# decides.
removed=$(in_pods remove) || true
if [ -n "$removed" ]; then
  FOUND=1
  echo "$removed"
fi
echo "The Deployments"
sweep_deployments || true
# The pod that a game day measures with. It breaks nothing and ends by itself, so
# it is no finding.
k delete pod --selector app.kubernetes.io/part-of=gameday --wait=false >/dev/null || true

left=$(look_again) || die "couldn't look everywhere, so nobody knows whether a fault is left. Try again."
[ -z "$left" ] || die "still there after the sweep:
$left"
[ -z "$NOT_UNDONE" ] || die "these were deleted, but what they did inside their pods is still there. Replace the pods:
$NOT_UNDONE"
[ -z "$NOT_READY" ] || die "put back, but their pods aren't ready after ${ROLLOUT_SECONDS}s:$NOT_READY"
if [ "$FOUND" = 1 ]; then echo "Everything found is removed."; else echo "No fault anywhere."; fi
