#!/usr/bin/env bash
# Do on this machine what .github/workflows/smoke.yml does on GitHub, in the
# same order: a new lab, its checks and its measurements, up to the first
# failure; then, whatever happened, the evidence is saved and the lab deleted.
# So a failure there can be worked on here, and a change to one of these
# targets is tried before it is pushed.
#
# `make rehearse` runs it. Unlike a runner, this machine may have a lab
# already, so that is deleted first.
set -uo pipefail

# shellcheck source=cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/cluster/common.sh"
cd "$ROOT" || exit 1

failed=""
for target in down up smoke budget; do
  echo
  echo "### make $target"
  if ! make "$target"; then
    failed=$target
    break
  fi
done
for target in snapshot down; do
  echo
  echo "### make $target"
  # The first failure is the one to report: it may have caused this one.
  make "$target" || failed=${failed:-$target}
done

echo
[ -z "$failed" ] || die "make $failed failed. What it left is in evidence/$LAB_RUN_ID."
echo "Everything passed. The run's files are in evidence/$LAB_RUN_ID."
