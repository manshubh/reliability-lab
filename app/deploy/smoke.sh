#!/usr/bin/env bash
# Check the app: each service, then each journey, the way a user takes it.
#
# The services, through the API server's proxy to each Service, so no
# port-forward is needed: each Deployment has every replica ready; the
# migrate Job completed; payments-sim reports itself ready and answers a
# charge, and the same charge again, under the same Idempotency-Key, with
# the same charge ID; orders reports itself ready, places an order once
# however many times it is sent, reads it back, and queued its job.
#
# The journeys, through the gateway's host port: browse reads the catalog's
# first and last pages, an item, and an unknown item and a bad page refused;
# place order refuses an order without a key, places one with a key, and
# gives the same order back for the same request; view order reads it back,
# and is polled until the worker has charged and completed it, within 30 s,
# the threshold of the SLO process-order-freshness.
#
# `make smoke` runs it after platform/gateway/smoke.sh and before
# platform/observability/smoke.sh, which then looks for this run's charges,
# orders and completion in the services' metrics. It prints one line per
# check and exits non-zero if any fails.
set -euo pipefail

# shellcheck source=../../platform/cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../../platform/cluster/common.sh"

SELECTOR=app.kubernetes.io/part-of=reliability-lab
PAYMENTS=/api/v1/namespaces/app/services/payments-sim:http/proxy
ORDERS=/api/v1/namespaces/app/services/orders:http/proxy
FAILURES=0
# How long an order may take, from placed to completed: the threshold of the SLO
# process-order-freshness.
COMPLETION_DEADLINE_SECONDS=30

pass() { echo "  ok    $*"; }
fail() {
  echo "  FAIL  $*"
  FAILURES=$((FAILURES + 1))
}

kubectl --context "$CONTEXT" get --raw /readyz >/dev/null 2>&1 ||
  die "the cluster doesn't answer on context $CONTEXT. Run 'make up' first."
command -v docker >/dev/null || die "docker isn't installed. Install a Docker-compatible runtime (see README)."
# The host port the cluster was really created with, which LAB_GATEWAY_PORT
# may have changed.
GATEWAY=$(docker port "$CLUSTER-control-plane" 30080/tcp 2>/dev/null) ||
  die "the lab cluster isn't running. Run 'make up' first."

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

# request METHOD URL [KEY [BODY]]: send one request, with an Idempotency-Key
# when KEY isn't empty, and print the status code, then the body, on one
# line ("000 ..." when no answer came).
request() {
  local out args=(--silent --show-error --max-time 10 --request "$1" --write-out '\n%{http_code}')
  if [ -n "${3:-}" ]; then args+=(--header "Idempotency-Key: $3"); fi
  if [ -n "${4:-}" ]; then args+=(--header 'Content-Type: application/json' --data "$4"); fi
  if ! out=$(curl "${args[@]}" "$2" 2>&1); then
    echo "000 $(tr '\n' ' ' <<<"$out")"
    return
  fi
  # The code is the last line; the body, which ends with a newline of its
  # own, is everything before it.
  printf '%s %s\n' "${out##*$'\n'}" "$(tr -d '\n' <<<"${out%$'\n'*}")"
}

# now: the time in seconds, to the millisecond. bash's SECONDS counts whole
# seconds, and macOS's date has no finer unit; perl is on every machine the
# lab runs on.
now() {
  perl -MTime::HiRes=time -e 'printf "%.3f", time'
}

# field NAME ANSWER: the value of the JSON string field NAME in ANSWER, as
# printed by request. The services write compact JSON, so sed can find it.
field() {
  sed -n "s/.*\"$1\":\"\([^\"]*\)\".*/\1/p" <<<"$2"
}

check_payments() {
  local answer key first again
  if answer=$(kubectl --context "$CONTEXT" get --raw "$PAYMENTS/readyz" 2>&1) && [ "$answer" = ok ]; then
    pass "payments-sim: /readyz says ok"
  else
    fail "payments-sim: /readyz answered: $answer"
  fi
  key="smoke-charge-$(date +%s)-$$-$RANDOM"
  first=$(request POST "$PROXY$PAYMENTS/charge" "$key" '{"order_id": "smoke", "amount_cents": 100}')
  if [ "${first%% *}" = 200 ] && grep -q '"charge_id":"[0-9a-f-]\{36\}"' <<<"$first"; then
    pass "payments-sim: POST /charge returned a charge ID"
  else
    fail "payments-sim: POST /charge answered: $first"
    return
  fi
  again=$(request POST "$PROXY$PAYMENTS/charge" "$key" '{"order_id": "smoke", "amount_cents": 100}')
  if [ "${again%% *}" = 200 ] && [ "$(field charge_id "$again")" = "$(field charge_id "$first")" ]; then
    pass "payments-sim: the same charge again, with the same key, got the same charge ID"
  else
    fail "payments-sim: the same charge again answered: $again"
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

# Placing an order needs an Idempotency-Key header, which `kubectl create
# --raw` can't send, so the order checks go through `kubectl proxy`
# (start_proxy in common.sh), stopped however the script ends.
trap stop_proxy EXIT

check_orders() {
  local answer key first again id order='{"item_id": 1, "quantity": 2}'
  if answer=$(kubectl --context "$CONTEXT" get --raw "$ORDERS/readyz" 2>&1) && [ "$answer" = ok ]; then
    pass "orders: /readyz says ok"
  else
    fail "orders: /readyz answered: $answer"
  fi
  # A key of its own for each run, so each run places a new order.
  key="smoke-$(date +%s)-$$-$RANDOM"
  first=$(request POST "$PROXY$ORDERS/internal/orders" "$key" "$order")
  id=$(sed -n "s/.*\"id\":\"\($UUID\)\".*/\1/p" <<<"$first")
  if [ "${first%% *}" = 201 ] && [ -n "$id" ]; then
    pass "orders: POST /internal/orders placed order $id (201)"
  else
    fail "orders: POST /internal/orders answered: $first"
    return
  fi
  again=$(request POST "$PROXY$ORDERS/internal/orders" "$key" "$order")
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
# on the primary as the postgres superuser over the local socket. The worker
# may have worked it already, so any state will do. ID has matched $UUID, so
# it is safe inside the query.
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
    pass "orders: the order's process_order job was queued (river_job on $primary)"
  else
    fail "orders: expected one process_order job for $1 in river_job, found: $job"
  fi
}

# browse: the first page (20 items, and the next page's link), the last
# page (no link), one item, and what is refused.
check_browse() {
  local answer items next
  answer=$(request GET "http://$GATEWAY/catalog")
  items=$(grep -o '"id":' <<<"$answer" | wc -l | tr -d ' ')
  next=$(field next "$answer")
  if [ "${answer%% *}" = 200 ] && [ "$items" = 20 ] && [ "$next" = "/catalog?after=20&limit=20" ]; then
    pass "browse: GET /catalog: 20 items, and next $next"
  else
    fail "browse: GET /catalog: expected 200, 20 items and a next link; got: ${answer:0:200}"
  fi
  answer=$(request GET "http://$GATEWAY/catalog?after=980")
  items=$(grep -o '"id":' <<<"$answer" | wc -l | tr -d ' ')
  if [ "${answer%% *}" = 200 ] && [ "$items" = 20 ] && ! grep -q '"next"' <<<"$answer"; then
    pass "browse: GET /catalog?after=980, the last page: 20 items, and no next link"
  else
    fail "browse: GET /catalog?after=980: expected 200, 20 items and no next link; got: ${answer:0:200}"
  fi
  expect_journey GET /catalog/42 200 '"id":42,'
  expect_journey GET /catalog/1001 404 'no item'
  expect_journey GET '/catalog?limit=0' 400 'limit must be'
}

# expect_journey METHOD PATH STATUS TEXT: one request through the gateway,
# answered with STATUS and a body that contains TEXT.
expect_journey() {
  local answer
  answer=$(request "$1" "http://$GATEWAY$2")
  if [ "${answer%% *}" = "$3" ] && grep -F -- "$4" <<<"$answer" >/dev/null; then
    pass "$1 $2 -> $3"
  else
    fail "$1 $2: expected $3 with '$4'; got: ${answer:0:200}"
  fi
}

# place order and view order: the order is placed through api, once, then
# read back until the worker has completed it, with the charge that paid
# for it.
check_place_and_view() {
  local key out first again id location answer status charge start placed waited order='{"item_id": 7, "quantity": 1}'
  answer=$(request POST "http://$GATEWAY/orders" "" "$order")
  if [ "${answer%% *}" = 400 ] && grep -q 'Idempotency-Key' <<<"$answer"; then
    pass "place order: POST /orders without an Idempotency-Key -> 400"
  else
    fail "place order: POST /orders without a key: expected 400; got: ${answer:0:200}"
  fi
  # The first request by hand, for its Location header as well.
  key="smoke-journey-$(date +%s)-$$-$RANDOM"
  start=$SECONDS
  placed=$(now)
  out=$(curl --silent --show-error --max-time 10 --request POST --header "Idempotency-Key: $key" \
    --header 'Content-Type: application/json' --data "$order" \
    --write-out '\n%{http_code} %header{location}' "http://$GATEWAY/orders" 2>&1) || out=$'\n000 '
  location=${out##*$'\n'}
  first="${location%% *} $(tr -d '\n' <<<"${out%$'\n'*}")"
  location=${location#* }
  id=$(sed -n "s/.*\"id\":\"\($UUID\)\".*/\1/p" <<<"$first")
  if [ "${first%% *}" = 201 ] && [ -n "$id" ] && [ "$location" = "/orders/$id" ]; then
    pass "place order: POST /orders placed order $id (201, Location $location)"
  else
    fail "place order: POST /orders: expected 201 with an order and a Location /orders/<id>; got: ${first:0:200}, Location '$location'"
    return
  fi
  again=$(request POST "http://$GATEWAY/orders" "$key" "$order")
  if [ "${again%% *}" = 200 ] && [ "$(field id "$again")" = "$id" ]; then
    pass "place order: the same request again, with the same key, got the same order (200)"
  else
    fail "place order: the same request again: expected 200 with order $id; got: ${again:0:200}"
  fi
  until answer=$(request GET "http://$GATEWAY/orders/$id") && status=$(field status "$answer") &&
    [ "$status" = completed ]; do
    if [ $((SECONDS - start)) -ge "$COMPLETION_DEADLINE_SECONDS" ]; then
      fail "view order: order $id isn't completed ${COMPLETION_DEADLINE_SECONDS}s after it was placed; last answer: ${answer:0:300}"
      return
    fi
    sleep 0.2
  done
  waited=$(perl -e 'printf "%.1f", $ARGV[0] - $ARGV[1]' "$(now)" "$placed")
  charge=$(field charge_id "$answer")
  if [ "${answer%% *}" = 200 ] && [ -n "$charge" ]; then
    pass "view order: GET /orders/$id: completed, charge $charge, seen ${waited}s after it was placed"
  else
    fail "view order: GET /orders/$id is completed, but with no charge_id: ${answer:0:300}"
  fi
}

echo "App"
check_rollouts
check_migrations
start_proxy || die "couldn't start kubectl proxy for the service checks"
check_payments
check_orders
echo "Journeys through http://$GATEWAY"
check_browse
check_place_and_view

if [ "$FAILURES" -gt 0 ]; then
  die "$FAILURES check(s) failed"
fi
echo "Every check passed."
