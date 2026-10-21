#!/usr/bin/env bash
# Check the metrics stack end to end: Prometheus is ready and every target it
# scrapes is up, each journey's requests from this run reached Prometheus
# under their journey label, no alert fires and no alerting rule is loaded
# (a healthy lab must fire none), and Grafana answers on its host port with
# a working Prometheus data source.
#
# `make smoke` runs it last, after platform/gateway/smoke.sh, whose requests
# are the ones looked for, and platform/data/smoke.sh, and passes the time
# the gateway's checks started in LAB_SMOKE_SINCE. Run alone, it looks at
# the last five minutes. It prints one line per check and exits non-zero if
# any fails.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

JOURNEYS="browse place-order view-order"
# Every job the lab has Prometheus scrape, as Prometheus names them: the
# cluster's and the metrics stack's own, then the gateway's and the database's.
JOBS="kubelet coredns kube-state-metrics node-exporter prometheus-operator lab-prometheus lab-alertmanager grafana
  gateway/traefik cnpg-system/cloudnative-pg"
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
check_targets() {
  local up job targets down target
  if ! up=$(prometheus "/federate?match%5B%5D=$(urlencode 'up')"); then
    fail "couldn't read the targets' up series"
    return
  fi
  for job in $JOBS; do
    targets=$({ grep "^up{.*job=\"$job\"" || true; } <<<"$up" | wc -l | tr -d ' ')
    [ "$targets" -gt 0 ] || fail "$job: Prometheus has no target for this job"
  done
  down=$(awk '/^up\{/ && $2 == 0 { print $1 }' <<<"$up" |
    sed 's/.*instance="\([^"]*\)".*job="\([^"]*\)".*/\2 at \1/')
  if [ -z "$down" ]; then
    pass "every target is up ($({ grep '^up{' || true; } <<<"$up" | wc -l | tr -d ' ') of them)"
    return
  fi
  while read -r target; do
    fail "target down: $target"
  done <<<"$down"
}

# counted JOURNEY: how many of JOURNEY's requests Prometheus has seen since
# SINCE, added up across Traefik pods and status codes. A series that only
# appeared after SINCE counts from zero.
counted() {
  local series="traefik_router_requests_total{journey=\"$1\"}"
  scalar "sum($series) - (sum($series @ $SINCE) or vector(0))"
}

check_journeys() {
  local journey value start
  for journey in $JOURNEYS; do
    start=$SECONDS
    value=$(counted "$journey")
    # The last requests may not have been scraped yet.
    until [ "${value%.*}" -gt 0 ] 2>/dev/null || [ $((SECONDS - start)) -ge "$DEADLINE_SECONDS" ]; do
      sleep 2
      value=$(counted "$journey")
    done
    if [ "${value%.*}" -gt 0 ] 2>/dev/null; then
      pass "$journey: Prometheus has ${value%.*} request(s) from this run under journey=\"$journey\""
    else
      fail "$journey: no request from this run under journey=\"$journey\" after ${DEADLINE_SECONDS}s (got ${value:-nothing})"
    fi
  done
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
  local grafana password health datasource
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
}

echo "Prometheus"
if [ "$(prometheus /-/ready 2>/dev/null)" = "Prometheus Server is Ready." ]; then
  pass "Prometheus is ready"
else
  fail "Prometheus isn't ready"
fi
check_targets
check_journeys
check_alerts
echo "Grafana"
check_grafana

if [ "$FAILURES" -gt 0 ]; then
  die "$FAILURES check(s) failed"
fi
echo "Every check passed."
