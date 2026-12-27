#!/usr/bin/env bash
# Bring Chaos Mesh, the tool that injects the lab's faults, to the desired
# state on the running cluster: its CRDs, its controller, and its daemon on
# every worker. It may only touch the pods in namespace app (see
# chaos-mesh-values.yaml). Each step changes only what differs, so it is safe
# to run again at any time.
#
# `make up` runs it after platform/data/up.sh and before app/deploy/up.sh, with
# the pinned tools first on PATH and Helm's directories inside the repository.
# It needs namespace app, which platform/cluster/up.sh creates.
set -euo pipefail

# shellcheck source=../cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../cluster/common.sh"

CHAOS_DIR=$ROOT/platform/chaos

# A fault that is only ever sent as a server-side dry run, which goes through
# Chaos Mesh's webhooks but creates nothing. If it were ever created all the
# same, it would find no pod.
WEBHOOK_PROBE='apiVersion: chaos-mesh.org/v1alpha1
kind: PodChaos
metadata:
  name: webhook-probe
  namespace: app
spec:
  action: pod-kill
  mode: one
  selector:
    labelSelectors:
      app.kubernetes.io/name: webhook-probe'

apply_namespace() {
  apply_files "$CHAOS_DIR/namespace.yaml"
}

# Taken out of the chart, so that they always fit it. Helm would install them
# once and never upgrade them, which is why helmfile leaves them out (skipCRDs
# in platform/helmfile.yaml). They outlive an uninstall.
install_crds() {
  local crds=$ROOT/.cache/chaos/crds.yaml
  fetch_chaos_mesh_chart
  mkdir -p "$(dirname "$crds")"
  helm show crds "$CHAOS_MESH_CHART" >"$crds"
  apply_files "$crds"
  # Each CRD's name is the first one in it. One name per word.
  # shellcheck disable=SC2046
  wait_for_crds $(sed -n 's/^  name: \(.*\.chaos-mesh\.org\)$/\1/p' "$crds")
}

# helmfile, for this area's release only.
HELMFILE=(helmfile --file "$ROOT/platform/helmfile.yaml" --selector name=chaos-mesh)

# The chart makes new certificates each time it is rendered, and a random word
# in both pod templates, so that the pods restart and read them. This matches
# those lines.
RANDOM_LINES='^ *(rollme|caBundle|ca\.crt|tls\.crt|tls\.key): '

# unchanged: true when the chart, as it is rendered now, is what was installed
# last, apart from the random lines. The other releases leave this question to
# helm-diff, which can hide such lines but still counts them as a change: every
# make up would then replace the certificates and restart every pod. If a new
# version of the chart makes something else random, that is what happens again,
# which is slower but never wrong.
unchanged() {
  local helm=(helm --kube-context "$CONTEXT" --namespace chaos-mesh) installed rendered
  # A first install that failed, or an upgrade, is to be tried again.
  "${helm[@]}" status chaos-mesh --output json 2>/dev/null | grep '"status":"deployed"' >/dev/null || return 1
  installed=$("${helm[@]}" get manifest chaos-mesh | grep -vE "$RANDOM_LINES") || return 1
  rendered=$("${HELMFILE[@]}" --quiet template | grep -vE "$RANDOM_LINES") || return 1
  [ "$installed" = "$rendered" ]
}

# The wait allows for the image pulls (PULL_TIMEOUT in common.sh).
install_chaos_mesh() {
  if unchanged; then
    echo "    unchanged, so it keeps its certificates and its pods"
  else
    "${HELMFILE[@]}" apply --suppress-output-line-regex "$RANDOM_LINES"
  fi
  kubectl --context "$CONTEXT" --namespace chaos-mesh rollout status --timeout="$PULL_TIMEOUT" \
    deployment/chaos-controller-manager daemonset/chaos-daemon
}

# Every fault passes through the controller's webhooks as it is applied, and
# they fail closed. The controller has no readiness probe, so its pod counts as
# ready before it answers. Until then, applying a fault fails, so retry a dry
# run until one is accepted.
wait_for_webhooks() {
  local out start=$SECONDS
  until out=$(kubectl --context "$CONTEXT" apply --dry-run=server --output name \
    --filename - <<<"$WEBHOOK_PROBE" 2>&1); do
    [ $((SECONDS - start)) -lt 120 ] || die "Chaos Mesh still refuses a fault after 2 minutes: $out
Its controller may be gone, or scaled down, which make up doesn't notice. To start it: kubectl --context $CONTEXT --namespace chaos-mesh scale deployment/chaos-controller-manager --replicas=1"
    sleep 1
  done
  echo "    Chaos Mesh's webhooks accept a fault"
}

step "check prerequisites" check_prerequisites
step "apply the namespace" apply_namespace
step "install Chaos Mesh's CRDs" install_crds
step "install Chaos Mesh" install_chaos_mesh
step "wait for its webhooks" wait_for_webhooks
summary
