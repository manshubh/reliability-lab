#!/usr/bin/env bash
# Do on this machine what a workflow in .github/workflows does on GitHub, in the
# same order: a new lab, then the stages named here, up to the first failure;
# then, whatever failed, the evidence is saved and the lab deleted. So a
# failure there can be worked on here, and a change to one of these targets is
# tried before it is pushed. A game day that failed is reported all the same: the
# report is what explains it.
#
# `make rehearse` runs it with the stages of smoke.yml, `make rehearse-baseline`
# with those of baseline.yml, `make rehearse-gameday` with those of gameday.yml, and
# `make test-workflows` fails when a pair is no longer the same. Unlike a runner,
# this machine may have a lab already, so that is deleted first.
#
# usage: rehearse.sh STAGE...
set -uo pipefail

# shellcheck source=cluster/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/cluster/common.sh"
cd "$ROOT" || exit 1
[ $# -gt 0 ] || die "name the stages, such as: up smoke"

failed=""
for target in down "$@"; do
  # After any other failure, there is nothing to report.
  if [ -n "$failed" ] && [ "$failed $target" != "gameday report" ]; then continue; fi
  echo
  echo "### make $target"
  # The first failure is the one to name: it may have caused the ones after it.
  make "$target" || failed=${failed:-$target}
done
for target in snapshot down; do
  echo
  echo "### make $target"
  make "$target" || failed=${failed:-$target}
done

echo
[ -z "$failed" ] || die "make $failed failed. What it left is in evidence/$LAB_RUN_ID."
# Not "everything passed". A broken promise can be a warning, and a missed target
# always is: neither fails its stage.
echo "Every stage ran to its end. What they found is in evidence/$LAB_RUN_ID."
case " $* " in
  # The title of the baseline's page. Its warning has long scrolled away.
  *" baseline "*) sed -n '1s/^# //p' "evidence/$LAB_RUN_ID/baseline/summary.md" ;;
esac
