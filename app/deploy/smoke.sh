#!/usr/bin/env bash
# Check the app's services: each Deployment has every replica ready, and
# payments-sim answers a charge with a charge ID and reports itself ready.
# Requests go through the API server's proxy to the Service, so no
# port-forward is needed.
#
# `make smoke` runs it after platform/data/smoke.sh and before
# platform/observability/smoke.sh, which then looks for this charge in
# payments-sim's metrics. It prints one line per check and exits non-zero if
# any fails.
set -euo pipefail

# shellcheck source=../../platform/cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../../platform/cluster/common.sh"

SELECTOR=app.kubernetes.io/part-of=reliability-lab
PAYMENTS=/api/v1/namespaces/app/services/payments-sim:http/proxy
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

echo "App"
check_rollouts
check_payments

if [ "$FAILURES" -gt 0 ]; then
  die "$FAILURES check(s) failed"
fi
echo "Every check passed."
