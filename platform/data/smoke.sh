#!/usr/bin/env bash
# Check the orders database end to end: the Cluster is healthy with both
# instances ready, in two different zones; the replica streams from the
# primary, and a row written on the primary can be read on the replica; and
# the credentials the operator generated for the services connect through
# orders-db-rw to the primary.
#
# `make smoke` runs it first, so that a broken database is reported as such
# before the journeys that need it fail. It prints one line per check and
# exits non-zero if any fails.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

# The Cluster in platform/data/orders-db.yaml.
DB=orders-db
# Asynchronous replication: a replica usually replays a write within
# milliseconds, but nothing guarantees it, so give it a few seconds.
REPLAY_DEADLINE_SECONDS=10
FAILURES=0

pass() { echo "  ok    $*"; }
fail() {
  echo "  FAIL  $*"
  FAILURES=$((FAILURES + 1))
}

kubectl --context "$CONTEXT" get --raw /readyz >/dev/null 2>&1 ||
  die "the cluster doesn't answer on context $CONTEXT. Run 'make up' first."

k() { kubectl --context "$CONTEXT" --namespace app "$@"; }

# local_sql POD SQL: run SQL on POD's own instance, as the postgres superuser
# over the local socket, in database postgres, and print the bare result.
# Database postgres, because no service uses it: the checks leave the
# orders database alone. Notices (such as "already exists, skipping") and
# command tags stay out of the output.
local_sql() {
  k exec "$1" --container postgres -- \
    psql --no-psqlrc --quiet --tuples-only --no-align --dbname postgres \
    --command "set client_min_messages = warning" --command "$2"
}

# instance ROLE: the name of the instance whose pod has that role (primary or
# replica), as the operator labels it.
instance() {
  k get pods --selector "cnpg.io/cluster=$DB,cnpg.io/instanceRole=$1" \
    --output jsonpath='{.items[*].metadata.name}' 2>/dev/null || true
}

check_cluster() {
  local status phase ready instances primary
  if ! status=$(k get cluster "$DB" \
    --output jsonpath='{.status.phase}|{.status.readyInstances}|{.status.instances}|{.status.currentPrimary}' 2>&1); then
    fail "$DB: no such Cluster in namespace app: $status"
    return
  fi
  IFS='|' read -r phase ready instances primary <<<"$status"
  if [ "$phase" = "Cluster in healthy state" ] && [ "$ready" = 2 ] && [ "$instances" = 2 ]; then
    pass "$DB is healthy: $ready of $instances instances ready, primary $primary"
  else
    fail "$DB isn't healthy: '$phase', ${ready:-0} of ${instances:-0} instances ready (2 expected)"
  fi
}

# Required anti-affinity on the zone label should make this so; the check
# catches a change that loosens it.
check_zones() {
  local placements pod node zone zones="" where="" count
  placements=$(k get pods --selector "cnpg.io/cluster=$DB,cnpg.io/podRole=instance" \
    --output jsonpath='{range .items[*]}{.metadata.name} {.spec.nodeName}{"\n"}{end}')
  while read -r pod node; do
    [ -n "$pod" ] || continue
    zone=$(kubectl --context "$CONTEXT" get node "$node" \
      --output jsonpath='{.metadata.labels.topology\.kubernetes\.io/zone}' 2>/dev/null) || zone=""
    zone=${zone:-unknown}
    zones="$zones$zone\n"
    where="$where, $pod in $zone"
  done <<<"$placements"
  if [ -z "$where" ]; then
    fail "the instances' zones: $DB has no instance pods"
    return
  fi
  # Distinct zones, not counting a node without the label.
  count=$(printf '%b' "$zones" | awk 'NF && $0 != "unknown" && !seen[$0]++ { n++ } END { print n + 0 }')
  if [ "$count" = 2 ]; then
    pass "the instances are in 2 different zones (${where#, })"
  else
    fail "the instances are in $count different zone(s) (${where#, }), 2 expected"
  fi
}

# The replica's walreceiver shows up on the primary as a streaming
# connection. Then a row written on the primary must reach the replica: one
# row in a table of its own, overwritten by each run.
check_replication() {
  local primary=$1 replica=$2 state token seen start
  if [ -z "$primary" ]; then
    fail "streaming replication: there is no primary"
    return
  fi
  if [ -z "$replica" ]; then
    fail "streaming replication: there is no replica"
    return
  fi
  state=$(local_sql "$primary" \
    "select state from pg_stat_replication where application_name = '$replica'" 2>&1) || state="error: $state"
  if [ "$state" = streaming ]; then
    pass "$replica streams from $primary (pg_stat_replication)"
  else
    fail "$replica doesn't stream from $primary: pg_stat_replication says '${state:-nothing}'"
  fi

  token="$(date +%s)-$$-$RANDOM"
  if ! local_sql "$primary" "create table if not exists lab_smoke (id int primary key, token text not null);
      insert into lab_smoke values (1, '$token') on conflict (id) do update set token = excluded.token" >/dev/null; then
    fail "couldn't write the check row on $primary"
    return
  fi
  start=$SECONDS
  until seen=$(local_sql "$replica" "select token from lab_smoke where id = 1" 2>/dev/null) &&
    [ "$seen" = "$token" ]; do
    if [ $((SECONDS - start)) -ge "$REPLAY_DEADLINE_SECONDS" ]; then
      fail "the row written on $primary hasn't reached $replica after ${REPLAY_DEADLINE_SECONDS}s"
      return
    fi
    sleep 1
  done
  pass "a row written on $primary can be read on $replica"
}

# What a service will do: connect with the generated Secret orders-db-app
# to the host it names, orders-db-rw, which must lead to the primary. psql
# runs in an instance's pod (the replica's, when there is one), so the check
# needs no pod of its own, and the connection still goes through the
# Service. The password never appears on a command line: it goes to the pod
# on stdin, and from there into psql's environment.
check_credentials() {
  local client=$1 fields host user dbname answer
  if [ -z "$client" ]; then
    fail "the app credentials: no instance pod to run psql in"
    return
  fi
  if ! fields=$(k get secret "$DB-app" --output jsonpath='{.data.host} {.data.username} {.data.dbname}' 2>/dev/null); then
    fail "there is no Secret $DB-app in namespace app"
    return
  fi
  read -r host user dbname <<<"$fields"
  host=$(printf '%s' "$host" | base64 --decode)
  user=$(printf '%s' "$user" | base64 --decode)
  dbname=$(printf '%s' "$dbname" | base64 --decode)
  # The script's own arguments ($1 to $3) are the host, user and database.
  # shellcheck disable=SC2016
  if ! answer=$({ k get secret "$DB-app" --output jsonpath='{.data.password}' | base64 --decode && echo; } |
    k exec --stdin "$client" --container postgres -- sh -c \
      'read -r PGPASSWORD && export PGPASSWORD &&
        exec psql --no-psqlrc --tuples-only --no-align "host=$1 user=$2 dbname=$3 connect_timeout=5" \
          --command "select current_user, current_database(), pg_is_in_recovery()"' \
      sh "$host" "$user" "$dbname" 2>&1); then
    fail "the credentials in $DB-app don't connect to $host: $answer"
    return
  fi
  if [ "$answer" = "$user|$dbname|f" ]; then
    pass "the credentials in $DB-app connect through $host to the primary, as $user to database $dbname"
  else
    fail "the credentials in $DB-app connect through $host, but got '$answer' (expected '$user|$dbname|f', f for the primary)"
  fi
}

echo "Postgres ($DB in namespace app)"
check_cluster
check_zones
PRIMARY=$(instance primary)
REPLICA=$(instance replica)
check_replication "$PRIMARY" "$REPLICA"
check_credentials "${REPLICA:-$PRIMARY}"

if [ "$FAILURES" -gt 0 ]; then
  die "$FAILURES check(s) failed"
fi
echo "Every check passed."
