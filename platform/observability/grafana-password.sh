#!/usr/bin/env bash
# Print the password of Grafana's admin user, which platform/observability/
# up.sh generated for this cluster. Run it with `make grafana-password`.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

kubectl --context "$CONTEXT" get --raw /readyz >/dev/null 2>&1 ||
  die "the lab cluster isn't running, so there is no Grafana password. Run 'make up' first."
encoded=$(kubectl --context "$CONTEXT" --namespace monitoring get secret grafana-admin \
  --output jsonpath='{.data.admin-password}' 2>/dev/null) ||
  die "there is no secret grafana-admin in namespace monitoring yet. Run 'make up'."
# The Secret holds it base64-encoded.
printf '%s' "$encoded" | base64 --decode
echo
