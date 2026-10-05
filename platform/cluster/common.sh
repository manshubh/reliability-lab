# shellcheck shell=bash
# Shared by the lab's scripts: the names of what the lab creates, and a few
# small helpers. Sourced, not run.
#
# The scripts run on macOS's bash 3.2 as well as on Linux's bash 5, so they
# stick to features the older one has.

# The names are used by the scripts that source this file, not here.
# shellcheck disable=SC2034

# Everything the lab creates is named after the cluster, so `docker ps` shows
# at a glance what belongs to it.
CLUSTER=lab
# The kubeconfig context kind creates for the cluster. Every kubectl call names
# it, never relying on the current context: a lab script must not act on some
# other cluster just because someone switched context.
CONTEXT=kind-$CLUSTER
REGISTRY=lab-registry
# 5001 rather than the registry's usual 5000, which macOS takes for AirPlay
# Receiver. Fixed, because image names will contain it.
REGISTRY_PORT=5001
# The Docker network kind puts its nodes on. Other kind clusters share it.
NETWORK=kind

# Pull-through caches, one per registry the lab's images come from. A new
# cluster's nodes start empty, so without them every image would be
# downloaded again for every cluster. One line per cache: its container name
# (its volume has the same name), the registry it stands in for, and that
# registry's endpoint. Images named docker.io/... are served from
# registry-1.docker.io.
CACHES="lab-cache-docker docker.io https://registry-1.docker.io
lab-cache-quay quay.io https://quay.io
lab-cache-ghcr ghcr.io https://ghcr.io
lab-cache-k8s registry.k8s.io https://registry.k8s.io"

# How long a wait for new pods allows for their image pulls. The first run on
# a machine downloads every image the lab uses, which takes tens of minutes
# on a slow link; later clusters get them from the caches in seconds.
PULL_TIMEOUT=30m

# The repository root, so the scripts work from any directory.
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
# Downloads are kept here, ignored by git, so a second run doesn't fetch them
# again. The Makefile puts Helm's and helmfile's state here too.
DOWNLOADS=$ROOT/.cache/downloads

die() {
  echo "error: $*" >&2
  exit 1
}

# download URL FILE: fetch URL into FILE. A failed or interrupted download
# never leaves a partial FILE behind, and the next run resumes it.
download() {
  local progress=--silent
  # A progress bar for people; logs get only errors.
  if [ -t 2 ]; then progress=--progress-bar; fi
  echo "    downloading $1"
  mkdir -p "$(dirname "$2")"
  curl --fail --location --retry 3 --continue-at - "$progress" --show-error \
    --output "$2.part" "$1" || die "couldn't download $1. Check your connection and run this again."
  mv "$2.part" "$2"
}

# sha256 FILE: print FILE's SHA-256. shasum ships with macOS and Ubuntu alike.
sha256() {
  shasum -a 256 "$1" | awk '{ print $1 }'
}

# pin KEY: print the value of KEY from platform/versions.yaml, or fail.
pin() {
  local value
  value=$(awk -v key="$1:" '$1 == key { print $2; exit }' "$ROOT/platform/versions.yaml")
  if [ -z "$value" ]; then
    echo "error: '$1' is missing from platform/versions.yaml" >&2
    return 1
  fi
  echo "$value"
}

# step NAME COMMAND...: run COMMAND as one named, timed step. `summary` then
# prints every step's time. Whole seconds (bash's SECONDS) are precise enough
# for steps that take from nothing to a few minutes.
STEP_NAMES=()
STEP_TIMES=()
step() {
  local name=$1 start=$SECONDS took
  shift
  echo "==> $name"
  "$@"
  took=$((SECONDS - start))
  echo "    took ${took}s"
  STEP_NAMES+=("$name")
  STEP_TIMES+=("$took")
}

summary() {
  local i
  echo
  echo "Step times:"
  for i in "${!STEP_NAMES[@]}"; do
    printf '  %-32s %4ss\n' "${STEP_NAMES[$i]}" "${STEP_TIMES[$i]}"
  done
  printf '  %-32s %4ss\n' "total" "$SECONDS"
}
