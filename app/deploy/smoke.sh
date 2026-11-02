#!/usr/bin/env bash
# Check the app's services: each Deployment has every replica ready; the
# migrate Job completed; payments-sim answers a charge with a charge ID and
# reports itself ready; orders reports itself ready, places an order once
# however many times it is sent, reads it back, and queued its job in the
# database. Requests go through the API server's proxy to the Service, so no
# port-forward is needed.
#
# `make smoke` runs it after platform/data/smoke.sh and before
# platform/observability/smoke.sh, which then looks for this charge and this
# order in the services' metrics. It prints one line per check and exits
# non-zero if any fails.
set -euo pipefail

# shellcheck source=../../platform/cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../../platform/cluster/common.sh"

SELECTOR=app.kubernetes.io/part-of=reliability-lab
PAYMENTS=/api/v1/namespaces/app/services/payments-sim:http/proxy
ORDERS=/api/v1/namespaces/app/services/orders:http/proxy
FAILURES=0

pass() { echo "  ok    $*"; }
fail() {
  echo "  FAIL  $*"
  FAILURES=$((FAILURES + 1))
}

kubectl --context "$CONTEXT" get --raw /readyz >/dev/null 2>&1 ||
  die "the cluster doesn't answer on context $CONTEXT. Run 'make up' first."

check_rollouts() {
  local name want ready found=0
  while read -r name want ready; do
    found=1
    if [ "${ready:-0}" = "$want" ]; then
      pass "$name: $ready of $want replica(s) ready"
    else
      fail "$name: ${ready:-0} of $want replica(s) ready"
    fi
  done < <(kubectl --context "$CONTEXT" --namespace app get deployments --selector "$SELECTOR" \
    --output jsonpath='{range .items[*]}{.metadata.name} {.spec.replicas} {.status.readyReplicas}{"\n"}{end}')
  [ "$found" = 1 ] || fail "no Deployment in namespace app has $SELECTOR"
}

check_payments() {
  local answer
  if answer=$(kubectl --context "$CONTEXT" get --raw "$PAYMENTS/readyz" 2>&1) && [ "$answer" = ok ]; then
    pass "payments-sim: /readyz says ok"
  else
    fail "payments-sim: /readyz answered: $answer"
  fi
  # `create --raw` sends the body as a POST.
  if answer=$(kubectl --context "$CONTEXT" create --raw "$PAYMENTS/charge" --filename - \
    <<<'{"order_id": "smoke", "amount_cents": 100}' 2>&1) && grep -q '"charge_id":"[0-9a-f-]\{36\}"' <<<"$answer"; then
    pass "payments-sim: POST /charge returned a charge ID"
  else
    fail "payments-sim: POST /charge answered: $answer"
  fi
}

# A UUID, as orders writes them: lower-case hex in groups of 8-4-4-4-12.
UUID='[0-9a-f]\{8\}-[0-9a-f]\{4\}-[0-9a-f]\{4\}-[0-9a-f]\{4\}-[0-9a-f]\{12\}'

check_migrations() {
  local succeeded
  succeeded=$(kubectl --context "$CONTEXT" --namespace app get job migrate --output jsonpath='{.status.succeeded}' 2>&1) || succeeded=""
  if [ "$succeeded" = 1 ]; then
    pass "migrate: the Job completed"
  else
    fail "migrate: the Job hasn't completed (succeeded: ${succeeded:-none}). See: kubectl --context $CONTEXT --namespace app logs job/migrate"
  fi
}

# kubectl's own requests through the API server can't carry headers of our
# choosing (`create --raw` sends only a body), and placing an order needs an
# Idempotency-Key. So the order checks go through `kubectl proxy`, on a
# port the system picks, for as long as they run. It is started in this
# shell, not in a $(...) subshell, so that the trap knows its PID and stops
# it however the script ends.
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
trap stop_proxy EXIT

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

# post_order URL KEY: POST one order with KEY, and print the status code,
# then the body, on one line.
post_order() {
  local out
  out=$(curl --silent --max-time 10 --write-out '\n%{http_code}' --request POST \
    --header "Idempotency-Key: $2" --header 'Content-Type: application/json' \
    --data '{"item_id": 1, "quantity": 2}' "$1$ORDERS/internal/orders") || return 1
  # The code is the last line; the body, which ends with a newline of its
  # own, is everything before it.
  printf '%s %s\n' "${out##*$'\n'}" "$(tr -d '\n' <<<"${out%$'\n'*}")"
}

check_orders() {
  local answer key first again id
  if answer=$(kubectl --context "$CONTEXT" get --raw "$ORDERS/readyz" 2>&1) && [ "$answer" = ok ]; then
    pass "orders: /readyz says ok"
  else
    fail "orders: /readyz answered: $answer"
  fi
  if ! start_proxy; then
    fail "orders: couldn't start kubectl proxy for the order checks"
    return
  fi
  # A key of its own for each run, so each run places a new order.
  key="smoke-$(date +%s)-$$-$RANDOM"
  first=$(post_order "$PROXY" "$key") || first="curl failed"
  id=$(sed -n "s/.*\"id\":\"\($UUID\)\".*/\1/p" <<<"$first")
  if [ "${first%% *}" = 201 ] && [ -n "$id" ]; then
    pass "orders: POST /internal/orders placed order $id (201)"
  else
    fail "orders: POST /internal/orders answered: $first"
    return
  fi
  again=$(post_order "$PROXY" "$key") || again="curl failed"
  if [ "${again%% *}" = 200 ] && grep -q "\"id\":\"$id\"" <<<"$again"; then
    pass "orders: the same request again, with the same key, got the same order (200)"
  else
    fail "orders: the same request again answered: $again"
  fi
  answer=$(kubectl --context "$CONTEXT" get --raw "$ORDERS/internal/orders/$id" 2>&1) || answer="error: $answer"
  if grep -q "\"id\":\"$id\"" <<<"$answer"; then
    pass "orders: GET /internal/orders/$id returned the order"
  else
    fail "orders: GET /internal/orders/$id answered: $answer"
  fi
  check_job "$id"
}

# check_job ID: the order's process_order job is in River's table, looked up
# on the primary as the postgres superuser over the local socket. ID has
# matched $UUID, so it is safe inside the query.
check_job() {
  local primary job
  primary=$(kubectl --context "$CONTEXT" --namespace app get pods \
    --selector cnpg.io/cluster=orders-db,cnpg.io/instanceRole=primary \
    --output jsonpath='{.items[0].metadata.name}' 2>/dev/null) || primary=""
  if [ -z "$primary" ]; then
    fail "orders: no primary to look for the order's job on"
    return
  fi
  job=$(kubectl --context "$CONTEXT" --namespace app exec "$primary" --container postgres -- \
    psql --no-psqlrc --tuples-only --no-align --dbname orders --command \
    "select count(*) from river_job where kind = 'process_order' and args->>'order_id' = '$1'" 2>&1) || job="error: $job"
  if [ "$job" = 1 ]; then
    pass "orders: the order's process_order job is queued (river_job on $primary)"
  else
    fail "orders: expected one process_order job for $1 in river_job, found: $job"
  fi
}

echo "App"
check_rollouts
check_migrations
check_payments
check_orders

if [ "$FAILURES" -gt 0 ]; then
  die "$FAILURES check(s) failed"
fi
echo "Every check passed."
