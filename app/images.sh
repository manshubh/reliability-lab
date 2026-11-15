#!/usr/bin/env bash
# Build every Go service under app/cmd/ into an image for arm64 and amd64, and
# push it to the lab's registry as localhost:5001/<service>. ko reads its
# settings from app/.ko.yaml. Prints one image reference per service, by
# digest. ko builds reproducibly, so an unchanged tree gives the same digests.
#
# `make images` runs it, with the pinned tools first on PATH. `make up`
# builds the same way as it deploys (app/deploy/up.sh).
set -euo pipefail

# shellcheck source=../platform/cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../platform/cluster/common.sh"

command -v ko >/dev/null || die "ko isn't on PATH. Run this through 'make images'."
require_registry

cd "$ROOT/app"
# --base-import-paths names each image after its command (payments-sim),
# rather than after its import path with a hash added. Each command is named
# on its own: ko refuses a pattern, such as ./cmd/..., that matches several.
KO_DOCKER_REPO=localhost:$REGISTRY_PORT ko build --base-import-paths ./cmd/*
