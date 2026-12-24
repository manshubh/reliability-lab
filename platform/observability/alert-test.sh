#!/usr/bin/env bash
# Send one test alert all the way: from Prometheus through Alertmanager to
# the alert sink, and back to quiet. It turns the switch of the AlertPathTest
# rule on (platform/observability/alert-path-test.yaml), waits for the
# delivery and checks what arrived, opens the runbook the alert links to,
# checks that the dashboard's alert panels show the alert, turns the switch
# off, and waits for the delivery that says it is over. It prints how long
# each stage took. However it ends, the switch is off afterwards.
#
# `make alert-test` runs it. It prints one line per check and exits non-zero
# if any fails.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

ALERT=AlertPathTest
SWITCH=alert-test
SERVICES=/api/v1/namespaces/monitoring/services
# How long each delivery may take. Both usually take well under half of it.
DEADLINE_SECONDS=60
FAILURES=0

pass() { echo "  ok    $*"; }
fail() {
  echo "  FAIL  $*"
  FAILURES=$((FAILURES + 1))
}

k() { kubectl --context "$CONTEXT" --namespace monitoring "$@"; }

# now: the time in seconds, to the millisecond (see app/deploy/smoke.sh).
now() {
  perl -MTime::HiRes=time -e 'printf "%.3f", time'
}

# seconds TIME: a time as the sink writes it (2026-01-31T09:30:00.125Z), in
# the same seconds as now.
seconds() {
  perl -MTime::Local=timegm -e '
    $ARGV[0] =~ /^(\d+)-(\d+)-(\d+)T(\d+):(\d+):(\d+)(\.\d+)?Z$/ or die "not a time: $ARGV[0]\n";
    printf "%.3f", timegm($6, $5, $4, $3, $2 - 1, $1) + ($7 || 0)' "$1"
}

# between FROM TO: the seconds from one to the other, to a tenth.
between() {
  perl -e 'printf "%.1f s", $ARGV[1] - $ARGV[0]' "$1" "$2"
}

# field NAME RECORD: the value of a text field in one of the sink's records.
field() {
  sed -n "s/.*\"$1\":\"\([^\"]*\)\".*/\1/p" <<<"$2"
}

records() {
  k get --raw "$SERVICES/alert-sink:http/proxy/alerts"
}

# wait_for_record STATUS STARTS_AT: print the first of this run's records of
# the test alert with STATUS, and with STARTS_AT unless that is empty. This
# run's are the ones after the first $BEFORE.
wait_for_record() {
  local record start=$SECONDS
  until record=$(records 2>/dev/null | tail -n "+$((BEFORE + 1))" | grep "\"alertname\":\"$ALERT\"" |
    grep "\"status\":\"$1\",\"starts_at\":\"$2" | head -n 1) && [ -n "$record" ]; do
    [ $((SECONDS - start)) -lt "$DEADLINE_SECONDS" ] || return 1
    sleep 0.5
  done
  echo "$record"
}

switch_off() {
  k delete configmap "$SWITCH" --ignore-not-found >/dev/null
}

# quiet: the test alert is over, for Prometheus and for Alertmanager.
quiet() {
  k get --raw "$SERVICES/lab-prometheus:http-web/proxy/api/v1/query?query=ALERTS%7Balertname%3D%22$ALERT%22%7D" 2>/dev/null |
    grep '"result":\[\]' >/dev/null &&
    [ "$(k get --raw "$SERVICES/lab-alertmanager:http-web/proxy/api/v2/alerts?filter=alertname%3D%22$ALERT%22" 2>/dev/null)" = "[]" ]
}

# last_status: how the test alert stands, by the sink's last record of it.
last_status() {
  field status "$(records 2>/dev/null | grep "\"alertname\":\"$ALERT\"" | tail -n 1)"
}

# Start only once an earlier run's alert is over, and its end delivered.
# Alertmanager looks at an alert every 10 s (group_interval). One that ends
# and fires again in between looks unchanged, so nothing is sent, and this
# run would wait in vain. An end that isn't sent within two such ticks never
# will be: Alertmanager was restarted, and doesn't know the alert any more.
start_quiet() {
  local start=$SECONDS
  if [ -n "$(k get configmap "$SWITCH" --ignore-not-found --output name)" ]; then
    echo "  the switch was still on, from an earlier run: turning it off first"
    switch_off
  fi
  until quiet; do
    [ $((SECONDS - start)) -lt "$DEADLINE_SECONDS" ] ||
      die "$ALERT was already firing, and still is after ${DEADLINE_SECONDS}s. See docs/runbooks/$ALERT.md"
    sleep 1
  done
  start=$SECONDS
  while [ "$(last_status)" = firing ] && [ $((SECONDS - start)) -lt 20 ]; do sleep 1; done
}

check_annotations() {
  local record=$1 severity name value
  severity=$(field severity "$record")
  if [ "$severity" = ticket ]; then
    pass "severity: ticket"
  else
    fail "severity: expected ticket, got '$severity'"
  fi
  for name in summary runbook_url dashboard_url; do
    value=$(field "$name" "$record")
    if [ -n "$value" ]; then
      pass "$name: $value"
    else
      fail "$name: the alert has none"
    fi
  done
}

# Whoever gets the alert has only this link, so the page itself is opened.
check_runbook() {
  local url=$1 code
  [ -n "$url" ] || return 0
  code=$(curl --silent --location --max-time 20 --output /dev/null --write-out '%{http_code}' "$url") || true
  case $code in
    200) pass "the runbook opens" ;;
    404) fail "the runbook isn't published: its page answers 404. The link is to branch main on GitHub, so push the file there first" ;;
    000) fail "couldn't reach the runbook's page. Is this machine online?" ;;
    *) fail "the runbook's page answers $code, not 200" ;;
  esac
}

# While no alert fires, the Journeys dashboard's two alert panels show a 0,
# and with a mistake in their queries they would show the same. Now that one
# fires, they must count it.
check_alert_panels() {
  local queries panel expr query value
  if ! queries=$(cd "$ROOT/tools" && uv run --locked dashboards queries --slos "$ROOT/reliability/slos" | grep $'^Journeys\tAlerts '); then
    fail "couldn't list the alert panels' queries (uv run dashboards queries --slos ../reliability/slos, in tools/)"
    return
  fi
  while IFS=$'\t' read -r _ panel expr; do
    query=$(printf '%s' "scalar(sum($expr))" | perl -pe 's/([^A-Za-z0-9._~-])/sprintf("%%%02X", ord $1)/ge')
    value=$(k get --raw "$SERVICES/lab-prometheus:http-web/proxy/api/v1/query?query=$query" 2>/dev/null |
      sed -n 's/.*"result":\[[^,]*,"\([^"]*\)"\].*/\1/p') || value=""
    if [ "$value" -gt 0 ] 2>/dev/null; then
      pass "dashboard Journeys, panel \"$panel\": shows the alert"
    else
      fail "dashboard Journeys, panel \"$panel\": doesn't show the alert (got ${value:-an error}): $expr"
    fi
  done <<<"$queries"
}

kubectl --context "$CONTEXT" get --raw /readyz >/dev/null 2>&1 ||
  die "the cluster doesn't answer on context $CONTEXT. Run 'make up' first."

echo "Switch on"
start_quiet
BEFORE=$(records | wc -l) || die "the alert sink doesn't answer. Run 'make up' first."
trap switch_off EXIT
on=$(now)
k create configmap "$SWITCH" >/dev/null
if ! firing=$(wait_for_record firing ""); then
  die "the alert didn't reach the alert sink within ${DEADLINE_SECONDS}s. docs/runbooks/$ALERT.md says where to look"
fi
starts_at=$(field starts_at "$firing")
started=$(seconds "$starts_at")
received=$(seconds "$(field received_at "$firing")")
pass "delivered $(between "$on" "$received") after the switch: Prometheus fired it after $(between "$on" "$started"), and it took $(between "$started" "$received") more to arrive"
check_annotations "$firing"
check_runbook "$(field runbook_url "$firing")"
check_alert_panels

echo "Switch off"
off=$(now)
switch_off
if ! resolved=$(wait_for_record resolved "$starts_at"); then
  die "the alert's end didn't reach the alert sink within ${DEADLINE_SECONDS}s. docs/runbooks/$ALERT.md says where to look"
fi
ended=$(seconds "$(field ends_at "$resolved")")
received=$(seconds "$(field received_at "$resolved")")
pass "its end delivered $(between "$off" "$received") after the switch: Prometheus ended it after $(between "$off" "$ended"), and it took $(between "$ended" "$received") more to arrive"

if [ "$FAILURES" -gt 0 ]; then
  die "$FAILURES check(s) failed"
fi
echo "Every check passed."
