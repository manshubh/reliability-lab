#!/usr/bin/env bash
# Check that every image the lab runs, or builds its own from, is pinned by
# digest: those in the charts and the manifests as `make up` renders them, the
# Dockerfiles' and ko's base images, and those in platform/versions.yaml. The
# rules are in tools/repo-checks/src/repo_checks/images.py.
#
# `make lint-images` runs it, with the pinned tools first on PATH and Helm's
# directories inside the repository. It needs no cluster and no Helm plugin.
# The first run downloads the charts, which later runs read from .cache/.
set -euo pipefail

# shellcheck source=cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/cluster/common.sh"

RENDERED=.cache/images

for tool in helm helmfile kubectl uv; do
  command -v "$tool" >/dev/null || die "$tool isn't on PATH. Run this through 'make lint-images'."
done
[ -n "${HELMFILE_CACHE_HOME:-}" ] || die "HELMFILE_CACHE_HOME isn't set. Run this through 'make lint-images'."
cd "$ROOT"
mkdir -p "$RENDERED"

fetch_chaos_mesh_chart
# Without the charts' tests: they are pods that only `helm test` would run.
helmfile --quiet --file platform/helmfile.yaml template --skip-tests >"$RENDERED/charts.yaml"
kubectl kustomize app/deploy/base >"$RENDERED/app-deploy-base.yaml"
kubectl kustomize app/deploy/migrate >"$RENDERED/app-deploy-migrate.yaml"

files=("$RENDERED/charts.yaml" "$RENDERED/app-deploy-base.yaml" "$RENDERED/app-deploy-migrate.yaml"
  app/.ko.yaml platform/versions.yaml)
while read -r f; do files+=("$f"); done < <(platform_manifests && repo_files '*Dockerfile')

uv run --project tools --locked repo-checks images "${files[@]}"
