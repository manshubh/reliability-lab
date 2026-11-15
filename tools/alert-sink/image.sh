#!/usr/bin/env bash
# Build the alert sink's image from tools/alert-sink/Dockerfile and push it to
# the lab's registry as localhost:5001/alert-sink. Prints one line on stdout,
# the image's reference by digest; Docker's progress goes to stderr.
#
# An unchanged tree gives the same digest for as long as Docker's build cache
# has the layers. Built again from nothing, the same files get a new digest,
# because the layers record when they were made: the sink is then replaced
# once, though nothing in it changed.
#
# `make images` runs it, and so does `make up`
# (platform/observability/up.sh).
set -euo pipefail

# shellcheck source=../../platform/cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../../platform/cluster/common.sh"

IMAGE=localhost:$REGISTRY_PORT/alert-sink
METADATA=$ROOT/.cache/alert-sink/image.json

docker buildx version >/dev/null 2>&1 ||
  die "docker buildx isn't installed. It comes with most Docker runtimes; see https://docs.docker.com/build/install-buildx/"
require_registry
mkdir -p "$(dirname "$METADATA")"

# --provenance=false: buildx otherwise attaches a record of the build, with
# the time in it, and every build would get a new digest.
# --builder: the one inside the Docker engine, whatever `docker buildx use`
# last picked. A builder that runs in a container can't reach localhost:5001.
# No --platform: the nodes run on this Docker engine, so its own architecture
# is the one they need.
docker buildx build --builder "$(docker context show)" --provenance=false \
  --file "$ROOT/tools/alert-sink/Dockerfile" --tag "$IMAGE" --push \
  --metadata-file "$METADATA" "$ROOT/tools" >&2

digest=$(sed -n 's/.*"containerimage.digest": *"\(sha256:[0-9a-f]*\)".*/\1/p' "$METADATA")
[ -n "$digest" ] || die "docker buildx didn't say which digest it pushed (see ${METADATA#"$ROOT"/})"
echo "$IMAGE@$digest"
