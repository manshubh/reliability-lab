#!/usr/bin/env bash
# Check the metrics stack end to end: Prometheus is ready and every target it
# scrapes is up, each journey's requests from this run reached Prometheus
# under their journey label, the services counted this run's requests under
# their route patterns (api's orders, orders' orders, payments-sim's
# charges), their calls to each other by peer (api to orders, the worker to
# payments-sim), and the worker this run's completed order; both Postgres
# instances report through their exporter, and the primary reports the
# order queue; no alert fires and no alerting rule is loaded (a healthy lab
# must fire none), and Grafana answers on its host port with a working
# Prometheus data source and the CloudNativePG dashboard.
#
# `make smoke` runs it last, after platform/gateway/smoke.sh and
# app/deploy/smoke.sh, whose requests are the ones looked for. It passes
# the time the checks started in LAB_SMOKE_SINCE. Run alone, it looks at
# the last five minutes. It prints one line per check and exits non-zero if
# any fails.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

JOURNEYS="browse place-order view-order"
# Every job the lab has Prometheus scrape, as Prometheus names them: the
# cluster's and the metrics stack's own, Loki's and the log collectors',
# then the gateway's, the database's and the services'.
JOBS="kubelet coredns kube-state-metrics node-exporter prometheus-operator lab-prometheus lab-alertmanager grafana
  monitoring/loki monitoring/otel-collector
  gateway/traefik cnpg-system/cloudnative-pg app/postgres payments-sim orders worker api"
# The Postgres instances: the orders-db Cluster in platform/data/orders-db.yaml.
DB=orders-db
DB_INSTANCES=2
SINCE=${LAB_SMOKE_SINCE:-$(($(date +%s) - 300))}
# Prometheus scrapes every 5 s; a few scrapes' worth of patience.
DEADLINE_SECONDS=30
# Prometheus's HTTP API through the API server's proxy, so no port-forward.
PROMETHEUS=/api/v1/namespaces/monitoring/services/lab-prometheus:http-web/proxy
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

# prometheus PATH: GET PATH from Prometheus's HTTP API.
prometheus() {
  kubectl --context "$CONTEXT" get --raw "$PROMETHEUS$1"
}

# scalar QUERY: the value of a PromQL QUERY that returns a scalar, such as
# 3 or NaN. The response looks like {..."result":[<time>,"<value>"]}, which
# sed can take apart, so no JSON tool is needed.
scalar() {
  prometheus "/api/v1/query?query=$(urlencode "scalar($1)")" |
    sed -n 's/.*"result":\[[^,]*,"\([^"]*\)"\].*/\1/p'
}

# A target's `up` is 1 after a successful scrape and 0 after a failed one.
# The federation endpoint lists them as text, one target per line, with the
# job and instance labels that name it. A job with no target at all has
# nothing to be down (its monitor selects nothing, or its pods are gone), so
# each job the lab expects is checked for targets too.
#
# A pod that a rollout has just replaced stops answering a few seconds before
# it is gone, and is a target that is down until then. So a target that is
# down gets a while to come back or to go.
check_targets() {
  local up job targets down target start=$SECONDS
  while true; do
    if ! up=$(prometheus "/federate?match%5B%5D=$(urlencode 'up')"); then
      fail "couldn't read the targets' up series"
      return
    fi
    down=$(awk '/^up\{/ && $2 == 0 { print $1 }' <<<"$up" |
      sed 's/.*instance="\([^"]*\)".*job="\([^"]*\)".*/\2 at \1/')
    if [ -z "$down" ] || [ $((SECONDS - start)) -ge "$DEADLINE_SECONDS" ]; then break; fi
    sleep 2
  done
  for job in $JOBS; do
    targets=$({ grep "^up{.*job=\"$job\"" || true; } <<<"$up" | wc -l | tr -d ' ')
    [ "$targets" -gt 0 ] || fail "$job: Prometheus has no target for this job"
  done
  if [ -z "$down" ]; then
    pass "every target is up ($({ grep '^up{' || true; } <<<"$up" | wc -l | tr -d ' ') of them)"
    return
  fi
  while read -r target; do
    fail "target still down after ${DEADLINE_SECONDS}s: $target"
  done <<<"$down"
}

# counted SERIES: how much the counters matching SERIES grew since SINCE,
# added up across pods and labels. A series that only appeared after SINCE
# counts from zero. The growth is each series' own, added up afterwards:
# right after a rollout, the replaced pods' counters are still there at SINCE
# but gone now, and subtracting one total from the other would take what they
# had counted away from what the new pods did.
counted() {
  scalar "sum(clamp_min($1 - $1 @ $SINCE, 0) or $1)"
}

# seen SERIES: how much SERIES grew since SINCE, waiting for it to grow at
# all, as the last requests may not have been scraped yet.
seen() {
  local value start=$SECONDS
  value=$(counted "$1")
  until [ "${value%.*}" -gt 0 ] 2>/dev/null || [ $((SECONDS - start)) -ge "$DEADLINE_SECONDS" ]; do
    sleep 2
    value=$(counted "$1")
  done
  echo "${value:-nothing}"
}

check_journeys() {
  local journey value
  for journey in $JOURNEYS; do
    value=$(seen "traefik_router_requests_total{journey=\"$journey\"}")
    if [ "${value%.*}" -gt 0 ] 2>/dev/null; then
      pass "$journey: Prometheus has ${value%.*} request(s) from this run under journey=\"$journey\""
    else
      fail "$journey: no request from this run under journey=\"$journey\" after ${DEADLINE_SECONDS}s (got $value)"
    fi
  done
}

# expect_counted WHO WHAT SERIES: SERIES grew in this run (WHO and WHAT name
# it in the message).
expect_counted() {
  local value
  value=$(seen "$3")
  if [ "${value%.*}" -gt 0 ] 2>/dev/null; then
    pass "$1: Prometheus has ${value%.*} $2 from this run"
  else
    fail "$1: no $2 from this run after ${DEADLINE_SECONDS}s (got $value): $3"
  fi
}

# The services label their request metrics by route pattern, never by raw
# path, and their calls by peer, never by URL. app/deploy/smoke.sh's orders
# were placed through api (route /orders) and directly (route
# /internal/orders), each with code 201 the first time; its charge, and the
# worker's for each order, are under route /charge.
check_services() {
  expect_counted api 'order(s) placed under route="/orders"' \
    'http_server_requests_total{job="api",method="POST",route="/orders",code="201"}'
  expect_counted api 'call(s) to orders under peer="orders"' \
    'http_client_requests_total{job="api",peer="orders",method="POST",code="201"}'
  expect_counted orders 'order(s) placed under route="/internal/orders"' \
    'http_server_requests_total{job="orders",method="POST",route="/internal/orders",code="201"}'
  expect_counted payments-sim 'charge(s) under route="/charge"' \
    'http_server_requests_total{job="payments-sim",method="POST",route="/charge",code="200"}'
  expect_counted worker 'charge(s) under peer="payments-sim"' \
    'http_client_requests_total{job="worker",peer="payments-sim",method="POST",code="200"}'
  expect_counted worker 'completed attempt(s)' 'job_attempts_total{job="worker",outcome="completed"}'
  expect_counted worker 'completed order(s) in order_completion_seconds' 'order_completion_seconds_count{job="worker"}'
}

# A scrape can succeed while the exporter fails to reach Postgres: up is 1,
# and cnpg_collector_up, its own view of the instance, is 0. The pod name
# starts with the Cluster's name. Counted per pod, so that an instance
# scraped by two monitors counts once.
check_postgres() {
  local value
  value=$(scalar "count(max by (pod) (cnpg_collector_up{namespace=\"app\",pod=~\"$DB-[0-9]+\"}) == 1)")
  # scalar() of nothing is NaN.
  case $value in NaN | "") value=0 ;; esac
  if [ "${value%.*}" = "$DB_INSTANCES" ]; then
    pass "$DB: all $DB_INSTANCES instances report cnpg_collector_up 1"
  else
    fail "$DB: ${value%.*} instance(s) report cnpg_collector_up 1, $DB_INSTANCES expected"
  fi
}

# The database's exporter measures the order queue on the primary (the
# queries in platform/data/orders-db-queries.yaml): pending orders, the
# oldest one's age, and process_order jobs in each of six states, every one
# of them present even at 0.
check_queue() {
  local value
  value=$(scalar "count(cnpg_orders_pending_count{namespace=\"app\",pod=~\"$DB-[0-9]+\"}) + count(cnpg_orders_pending_oldest_age_seconds{namespace=\"app\",pod=~\"$DB-[0-9]+\"})")
  if [ "${value%.*}" = 2 ]; then
    pass "$DB: the primary reports cnpg_orders_pending_count and cnpg_orders_pending_oldest_age_seconds"
  else
    fail "$DB: expected one cnpg_orders_pending_count and one cnpg_orders_pending_oldest_age_seconds series, from the primary; got ${value:-none}"
  fi
  value=$(scalar "count(cnpg_process_order_jobs_count{namespace=\"app\",pod=~\"$DB-[0-9]+\"})")
  if [ "${value%.*}" = 6 ]; then
    pass "$DB: the primary reports cnpg_process_order_jobs_count for all 6 states"
  else
    fail "$DB: expected cnpg_process_order_jobs_count for 6 states, from the primary; got ${value:-none}"
  fi
}

# A firing alert is an ALERTS series with alertstate="firing".
check_alerts() {
  local series alerts alert rules
  if ! series=$(prometheus "/federate?match%5B%5D=$(urlencode 'ALERTS{alertstate="firing"}')"); then
    fail "couldn't read the ALERTS series"
  else
    alerts=$(sed -n 's/^ALERTS{.*alertname="\([^"]*\)".*/\1/p' <<<"$series" | sort -u)
    if [ -z "$alerts" ]; then
      pass "no alert is firing"
    fi
    for alert in $alerts; do fail "alert firing: $alert"; done
  fi
  # Each alerting rule appears as "type":"alerting" in the rules API. grep
  # exits 1 when there is none, which is the good case.
  if ! rules=$(prometheus "/api/v1/rules?type=alert"); then
    fail "couldn't read the rules"
    return
  fi
  rules=$({ grep -o '"type":"alerting"' || true; } <<<"$rules" | wc -l | tr -d ' ')
  if [ "$rules" = 0 ]; then
    pass "no alerting rule is loaded"
  else
    fail "$rules alerting rule(s) loaded; the lab expects none yet"
  fi
}

check_grafana() {
  local grafana password health datasource dashboard
  if ! grafana=$(docker port "$CLUSTER-control-plane" 30300/tcp 2>/dev/null); then
    fail "the cluster has no Grafana port"
    return
  fi
  health=$(curl --silent --max-time 10 "http://$grafana/api/health") || health=""
  if grep -q '"database": *"ok"' <<<"$health"; then
    pass "Grafana answers on http://$grafana"
  else
    fail "Grafana doesn't answer on http://$grafana/api/health"
    return
  fi
  password=$("$ROOT/platform/observability/grafana-password.sh") || {
    fail "couldn't read Grafana's password"
    return
  }
  # The password goes to curl on stdin, never on its command line.
  datasource=$(printf 'user = "admin:%s"\n' "$password" |
    curl --silent --max-time 10 --config - "http://$grafana/api/datasources/uid/prometheus/health") || datasource=""
  if grep -q '"status": *"OK"' <<<"$datasource"; then
    pass "Grafana's Prometheus data source can query Prometheus"
  else
    fail "Grafana's Prometheus data source isn't healthy: ${datasource:-no response}"
  fi
  # The dashboard the CloudNativePG chart ships as a ConfigMap, which
  # Grafana's sidecar loads; it is found by its uid.
  dashboard=$(printf 'user = "admin:%s"\n' "$password" |
    curl --silent --max-time 10 --config - "http://$grafana/api/search?type=dash-db&query=CloudNativePG") || dashboard=""
  if grep -q '"uid": *"cloudnative-pg"' <<<"$dashboard"; then
    pass "Grafana has the CloudNativePG dashboard"
  else
    fail "Grafana has no CloudNativePG dashboard (uid cloudnative-pg): ${dashboard:-no response}"
  fi
}

echo "Prometheus"
if [ "$(prometheus /-/ready 2>/dev/null)" = "Prometheus Server is Ready." ]; then
  pass "Prometheus is ready"
else
  fail "Prometheus isn't ready"
fi
check_targets
check_journeys
check_services
check_postgres
check_queue
check_alerts
echo "Grafana"
check_grafana

if [ "$FAILURES" -gt 0 ]; then
  die "$FAILURES check(s) failed"
fi
echo "Every check passed."
