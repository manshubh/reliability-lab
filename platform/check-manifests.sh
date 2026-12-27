#!/usr/bin/env bash
# Check every Kubernetes manifest in the repository against the JSON schema of
# its kind, at the cluster's Kubernetes version, without needing a cluster:
# the app's manifests and the dashboards' ConfigMaps as `make up` renders
# them, the alerts, and the platform's plain manifests. -strict also
# fails on a field the schema doesn't know, which the API server would
# otherwise drop without a word, so a misspelt field fails here instead of
# quietly doing nothing.
#
# `make lint-kubernetes` runs it, with the pinned tools first on PATH. The
# schemas come from two repositories, each pinned to a commit in
# platform/versions.yaml, and Chaos Mesh's from its chart. The first run
# downloads the ones it needs into .cache/kubeconform, which later runs read
# instead.
set -euo pipefail

# shellcheck source=cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/cluster/common.sh"

KUBERNETES_SCHEMAS=$(pin kubernetes_schemas_commit)
CRD_SCHEMAS=$(pin crd_schemas_commit)
# The cluster's version is the node image's tag: kindest/node:v1.36.4@sha256:...
NODE_IMAGE=$(pin kind_node_image)
KUBERNETES_VERSION=${NODE_IMAGE#*:v}
KUBERNETES_VERSION=${KUBERNETES_VERSION%@*}

CACHE=$ROOT/.cache/kubeconform
mkdir -p "$CACHE"

for tool in kubectl kubeconform; do
  command -v "$tool" >/dev/null || die "$tool isn't on PATH. Run this through 'make lint-kubernetes'."
done
cd "$ROOT"

# The app's manifests as make up renders them, before ko writes in the image
# digests (an image reference is just a string to the schema): the services
# and the migrate Job.
kubectl kustomize "$ROOT/app/deploy/base" >"$CACHE/app-deploy-base.yaml"
kubectl kustomize "$ROOT/app/deploy/migrate" >"$CACHE/app-deploy-migrate.yaml"
# The dashboards' ConfigMaps, as make up renders them.
kubectl kustomize "$ROOT/reliability/dashboards" >"$CACHE/reliability-dashboards.yaml"

# The catalog of CRDs doesn't have Chaos Mesh's, so the schema of the one kind
# used here comes from the chart: a CRD has it inside. The API server refuses a
# field that the schema doesn't list. kubeconform does so only if the schema says
# `additionalProperties: false`, so that is added to every object.
fetch_chaos_mesh_chart
tar -xzOf "$CHAOS_MESH_CHART" chaos-mesh/crds/chaos-mesh.org_networkchaos.yaml |
  kubectl patch --local --filename - --type=json --patch='[]' \
    --output jsonpath='{.spec.versions[0].schema.openAPIV3Schema}' |
  sed 's/"properties":{/"additionalProperties":false,&/g' >"$CACHE/networkchaos_v1alpha1.json"

files=("$CACHE/app-deploy-base.yaml" "$CACHE/app-deploy-migrate.yaml" "$CACHE/reliability-dashboards.yaml"
  "$ROOT"/reliability/alerts/*.yaml)
while read -r f; do files+=("$f"); done < <(platform_manifests)

kubeconform -strict -summary -kubernetes-version "$KUBERNETES_VERSION" -cache "$CACHE" \
  -schema-location "https://raw.githubusercontent.com/yannh/kubernetes-json-schema/$KUBERNETES_SCHEMAS/{{.NormalizedKubernetesVersion}}-standalone{{.StrictSuffix}}/{{.ResourceKind}}{{.KindSuffix}}.json" \
  -schema-location "https://raw.githubusercontent.com/datreeio/CRDs-catalog/$CRD_SCHEMAS/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json" \
  -schema-location "$CACHE/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json" \
  "${files[@]}"
