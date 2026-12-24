#!/usr/bin/env bash
# Check the logs end to end: Loki is ready, and Grafana's Loki data source
# can query it; Loki's stream labels are the ones chosen (the service, the
# namespace, the container; never the pod); every node's collector sent
# lines in the last few minutes; then the reason the logs exist at all: a
# worker pod is deleted, as a rollout would, and once the pod is gone and
# `kubectl logs` can't read it any more, its last line is found in Loki by
# the pod's name. Then the services' lines, the deleted pod's among them,
# are checked for a severity, set by the collector from their JSON. Then it
# waits until the worker is back to full strength and scraped, so the lab
# is left as it was found. The last check is about the metrics, and is here
# because it needs a pod that has just been made: Prometheus must count a new
# counter from 0.
#
# `make smoke` runs it last, after platform/observability/smoke.sh: deleting
# a pod must not disturb the checks of what the metrics saw. It prints one
# line per check and exits non-zero if any fails.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

# Loki's HTTP API through the API server's proxy, so no port-forward.
LOKI=/api/v1/namespaces/monitoring/services/loki:http-metrics/proxy
# The labels each stream must have, and resource attributes that must never
# be labels: they change with every pod, and would start new streams.
LABELS="service_name k8s_namespace_name k8s_container_name"
NOT_LABELS="k8s_pod_name k8s_pod_uid k8s_node_name"
# The services whose JSON lines the collector parses (their containers are
# named after them; see otel-collector-values.yaml).
SERVICES="api orders worker payments-sim"
# The pod that is deleted: one of the worker's, which has no Service, so no
# request fails while it goes.
VICTIM=worker
# How long each wait allows. The worker stops within its grace period (30 s);
# a line reaches Loki within a second or two.
GONE_DEADLINE_SECONDS=60
FOUND_DEADLINE_SECONDS=30
READY_DEADLINE_SECONDS=120
FAILURES=0

pass() { echo "  ok    $*"; }
fail() {
  echo "  FAIL  $*"
  FAILURES=$((FAILURES + 1))
}

command -v docker >/dev/null || die "docker isn't installed. Install a Docker-compatible runtime (see README)."
docker info >/dev/null 2>&1 || die "Docker isn't reachable. Start your Docker runtime, then run 'make up' first."
kubectl --context "$CONTEXT" get --raw /readyz >/dev/null 2>&1 ||
  die "the cluster doesn't answer on context $CONTEXT. Run 'make up' first."

k() { kubectl --context "$CONTEXT" "$@"; }

# urlencode TEXT: TEXT made safe for a query string. Only ASCII is expected.
urlencode() {
  local text=$1 out="" char i
  for ((i = 0; i < ${#text}; i++)); do
    char=${text:i:1}
    case $char in
      [a-zA-Z0-9.~_-]) out+=$char ;;
      *) out+=$(printf '%%%02X' "'$char") ;;
    esac
  done
  printf '%s' "$out"
}

# now: the time in seconds, to the millisecond (see app/deploy/smoke.sh).
now() {
  perl -MTime::HiRes=time -e 'printf "%.3f", time'
}

# elapsed FROM [TO]: seconds from FROM to TO (default now), two times from
# now, to a tenth.
elapsed() {
  perl -e 'printf "%.1f", $ARGV[1] - $ARGV[0]' "$1" "${2:-$(now)}"
}

# loki PATH: GET PATH from Loki's HTTP API.
loki() {
  k get --raw "$LOKI$1"
}

# count QUERY: the value of a LogQL metric QUERY that adds up to one
# number, 0 when it finds nothing. The answer looks like
# {..."result":[{"metric":{},"value":[<time>,"<value>"]}]...}.
count() {
  local answer value
  answer=$(loki "/loki/api/v1/query?query=$(urlencode "$1")") || return 1
  value=$(sed -n 's/.*"value":\[[^,]*,"\([^"]*\)"\].*/\1/p' <<<"$answer")
  echo "${value:-0}"
}

LOKI_READY=0
check_ready() {
  local answer
  if answer=$(loki /ready 2>&1) && [ "$answer" = ready ]; then
    pass "Loki is ready"
    LOKI_READY=1
  else
    fail "Loki isn't ready: $answer"
  fi
}

check_datasource() {
  local grafana password answer
  if ! grafana=$(docker port "$CLUSTER-control-plane" 30300/tcp 2>/dev/null); then
    fail "the cluster has no Grafana port"
    return
  fi
  password=$("$ROOT/platform/observability/grafana-password.sh") || {
    fail "couldn't read Grafana's password"
    return
  }
  # The password goes to curl on stdin, never on its command line.
  answer=$(printf 'user = "admin:%s"\n' "$password" |
    curl --silent --max-time 20 --config - "http://$grafana/api/datasources/uid/loki/health") || answer=""
  if grep -q '"status": *"OK"' <<<"$answer"; then
    pass "Grafana's Loki data source can query Loki"
  else
    fail "Grafana's Loki data source isn't healthy: ${answer:-no response}"
  fi
}

# The labels API lists every label of the streams of the last 6 hours.
check_labels() {
  local answer label bad=""
  if ! answer=$(loki /loki/api/v1/labels 2>&1); then
    fail "couldn't read Loki's labels: $answer"
    return
  fi
  for label in $LABELS; do
    grep -q "\"$label\"" <<<"$answer" || bad="$bad $label is missing;"
  done
  for label in $NOT_LABELS; do
    if grep -q "\"$label\"" <<<"$answer"; then bad="$bad $label is a label;"; fi
  done
  if [ -z "$bad" ]; then
    pass "streams are labelled by ${LABELS// /, } and workload, never by pod or node"
  else
    fail "stream labels:$bad got $answer"
  fi
}

# The node is a line's structured metadata, not a label; a metric query can
# still group by it.
check_nodes() {
  local answer nodes node missing=""
  nodes=$(k get nodes --output jsonpath='{.items[*].metadata.name}')
  if ! answer=$(loki "/loki/api/v1/query?query=$(urlencode 'sum by (k8s_node_name) (count_over_time({k8s_namespace_name=~".+"}[5m]))')" 2>&1); then
    fail "couldn't count each node's lines: $answer"
    return
  fi
  for node in $nodes; do
    grep -q "\"k8s_node_name\":\"$node\"" <<<"$answer" || missing="$missing $node"
  done
  if [ -z "$missing" ]; then
    pass "Loki has lines from the last 5 minutes from every node ($(wc -w <<<"$nodes" | tr -d ' '))"
  else
    fail "Loki has no lines from the last 5 minutes from:$missing"
  fi
}

# The pod is deleted the way a rollout replaces it: with its grace period,
# so it logs its shutdown, whose last line is "shutdown: stopped"
# (app/internal/httpserver). Once the pod object is gone, kubectl has
# nowhere to read its logs from; Loki still has them, found by the pod's
# name, which is structured metadata.
check_killed_pod() {
  local pod start deleted gone answer query out
  pod=$(k --namespace app get pods --selector "app.kubernetes.io/name=$VICTIM" \
    --field-selector status.phase=Running --output jsonpath='{.items[0].metadata.name}' 2>/dev/null) || pod=""
  if [ -z "$pod" ]; then
    fail "$VICTIM: no running pod to delete"
    return
  fi
  start=$(date +%s)
  deleted=$(now)
  k --namespace app delete pod "$pod" --wait=false >/dev/null
  # Gone means kubectl answered, and found nothing: a failed request (the
  # API server busy for a moment) proves nothing, so it is asked again.
  until out=$(k --namespace app get pod "$pod" --ignore-not-found --output name 2>&1) && [ -z "$out" ]; do
    if [ "$(elapsed "$deleted" | cut -d. -f1)" -ge "$GONE_DEADLINE_SECONDS" ]; then
      fail "$VICTIM: pod $pod still exists ${GONE_DEADLINE_SECONDS}s after it was deleted (${out:-no answer})"
      return
    fi
    sleep 0.2
  done
  gone=$(now)
  if out=$(k --namespace app logs "$pod" 2>&1); then
    fail "$VICTIM: pod $pod is gone, yet kubectl logs still reads it"
  elif grep -q 'NotFound' <<<"$out"; then
    pass "$VICTIM: pod $pod deleted, and gone $(elapsed "$deleted" "$gone")s later; kubectl logs can't find it any more"
  else
    fail "$VICTIM: kubectl logs failed for pod $pod, but not because it is gone: $out"
  fi
  query="{k8s_namespace_name=\"app\", k8s_container_name=\"$VICTIM\"} | k8s_pod_name=\"$pod\" |= \"shutdown: stopped\""
  until answer=$(loki "/loki/api/v1/query_range?query=$(urlencode "$query")&start=$((start - 60))&limit=1" 2>/dev/null) &&
    grep -q 'shutdown: stopped' <<<"$answer"; do
    if [ "$(elapsed "$gone" | cut -d. -f1)" -ge "$FOUND_DEADLINE_SECONDS" ]; then
      fail "$VICTIM: Loki has no 'shutdown: stopped' line from pod $pod ${FOUND_DEADLINE_SECONDS}s after it was gone. Query: $query"
      return
    fi
    sleep 0.5
  done
  pass "$VICTIM: pod $pod's last line, \"shutdown: stopped\", is in Loki $(elapsed "$gone")s after the pod was gone"
}

# Every JSON line the services wrote in the last 10 minutes (the deleted
# pod's shutdown and its replacement's start, at least) has a severity:
# there are such lines, and none of them lacks one. Counting the lines
# without a severity, rather than comparing two counts, keeps the check
# true while new lines arrive between two queries. A LogQL raw string
# (`...`) keeps the quotes in the line filter as they are.
check_severity() {
  local json total bare
  json="{k8s_namespace_name=\"app\", k8s_container_name=~\"${SERVICES// /|}\"} |= \`{\"time\":\`"
  total=$(count "sum(count_over_time($json [10m]))") || total=""
  if ! [ "${total:-0}" -gt 0 ] 2>/dev/null; then
    fail "Loki has no JSON line from ${SERVICES// /, } in the last 10 minutes (got ${total:-no answer})"
    return
  fi
  bare=$(count "sum(count_over_time($json | severity_text=\"\" [10m]))") || bare=""
  if [ "$bare" = 0 ]; then
    pass "none of the $total JSON line(s) from ${SERVICES// /, } in the last 10 minutes lacks a severity"
  else
    fail "${bare:-an unknown number} JSON line(s) from ${SERVICES// /, } in the last 10 minutes have no severity"
  fi
}

# The ReplicaSet replaces the deleted pod; the lab is left as found once
# every replica is ready and Prometheus scrapes them all, so that the next
# smoke finds no target down.
check_restored() {
  local want answer start=$SECONDS up
  want=$(k --namespace app get deployment "$VICTIM" --output jsonpath='{.spec.replicas}')
  if ! k --namespace app wait --for=jsonpath='{.status.readyReplicas}'="$want" deployment/"$VICTIM" \
    --timeout="${READY_DEADLINE_SECONDS}s" >/dev/null 2>&1; then
    fail "$VICTIM: not all $want replica(s) ready ${READY_DEADLINE_SECONDS}s after the deletion"
    return
  fi
  up="up%7Bjob%3D%22$VICTIM%22%7D"
  until answer=$(k get --raw "/api/v1/namespaces/monitoring/services/lab-prometheus:http-web/proxy/api/v1/query?query=count($up)%3D%3Dcount($up%3D%3D1)" \
    2>/dev/null) && grep -q "\"value\":\[[^,]*,\"$want\"\]" <<<"$answer"; do
    if [ $((SECONDS - start)) -ge "$READY_DEADLINE_SECONDS" ]; then
      fail "$VICTIM: Prometheus doesn't scrape its $want pod(s), all up, ${READY_DEADLINE_SECONDS}s after the deletion"
      return
    fi
    sleep 2
  done
  pass "$VICTIM: back to $want ready replica(s), every one scraped"
}

# prometheus QUERY: the value of a PromQL QUERY that finds one series, NaN when
# it finds none.
prometheus() {
  k get --raw "/api/v1/namespaces/monitoring/services/lab-prometheus:http-web/proxy/api/v1/query?query=$(urlencode "scalar($1)")" |
    sed -n 's/.*"result":\[[^,]*,"\([^"]*\)"\].*/\1/p'
}

# A counter only exists once it has counted something, and by the first scrape
# after that it may be at 5. A rate compares two readings, so without a 0
# before that 5 it would never show those five. Prometheus stores the 0 because
# of a feature flag (see kube-prometheus-stack-values.yaml), which any new
# version may change, so this looks at what is really stored. It takes a
# counter that is sure to be new, on any lab and in every run: the new pod's,
# of requests for pages that don't exist. Nobody has sent it one before.
check_new_counter() {
  local pod series i first last="" start=$SECONDS
  pod=$(k --namespace app get pods --selector "app.kubernetes.io/name=$VICTIM" \
    --sort-by=.metadata.creationTimestamp --output jsonpath='{.items[-1:].metadata.name}') || pod=""
  for i in 1 2 3 4 5; do
    # A 404, which kubectl takes for a failure.
    k get --raw "/api/v1/namespaces/app/pods/$pod:8080/proxy/no-such-page-$i" >/dev/null 2>&1 || true
  done
  series="http_server_requests_total{job=\"$VICTIM\",pod=\"$pod\",route=\"unmatched\"}"
  until last=$(prometheus "$series") && [ "$last" = 5 ]; do
    if [ $((SECONDS - start)) -ge "$FOUND_DEADLINE_SECONDS" ]; then
      fail "$VICTIM: Prometheus should count 5 requests in $series, and has ${last:-no answer} after ${FOUND_DEADLINE_SECONDS}s"
      return
    fi
    sleep 1
  done
  first=$(prometheus "min_over_time(${series}[5m])") || first=""
  if [ "$first" = 0 ]; then
    pass "$VICTIM: a new counter in pod $pod went from 0 to 5 in Prometheus"
  else
    fail "$VICTIM: Prometheus first saw a new counter in pod $pod at ${first:-no value}, not at 0, so no rate shows what it counted before. Does Prometheus still have the feature flag created-timestamp-zero-ingestion?"
  fi
}

echo "Loki"
check_ready
check_datasource
check_labels
check_nodes
echo "A deleted pod's logs"
# Without Loki, a pod would be deleted for nothing.
if [ "$LOKI_READY" = 1 ]; then
  check_killed_pod
  check_severity
  check_restored
  echo "A new pod's counters"
  check_new_counter
else
  fail "not run: Loki isn't ready, so no pod is deleted"
fi

if [ "$FAILURES" -gt 0 ]; then
  die "$FAILURES check(s) failed"
fi
echo "Every check passed."
