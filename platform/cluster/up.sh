#!/usr/bin/env bash
# Bring the lab cluster, its local registry and its image caches to the
# desired state, and create the namespace the app lives in: create what is
# missing, start what is stopped, and leave alone what already works. Safe to
# run again at any time.
#
# Run it with `make up`, which puts the pinned kind and kubectl first on PATH.
# Host ports: LAB_GATEWAY_PORT (default 8080), LAB_GRAFANA_PORT (default 3000)
# and LAB_PROMETHEUS_PORT (default 9090). They only take effect when the cluster
# is created.
set -euo pipefail

# shellcheck source=common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

GATEWAY_PORT=${LAB_GATEWAY_PORT:-8080}
GRAFANA_PORT=${LAB_GRAFANA_PORT:-3000}
PROMETHEUS_PORT=${LAB_PROMETHEUS_PORT:-9090}

# Read the pins first, so a missing one stops the run before it changes
# anything.
NODE_IMAGE=$(pin kind_node_image)
REGISTRY_IMAGE=$(pin registry_image)

# Not `grep -q`: it stops reading at the first match, and with pipefail the
# writer's resulting broken pipe would count as a failure.
cluster_exists() {
  kind get clusters 2>/dev/null | grep -x "$CLUSTER" >/dev/null
}

# container_state NAME: running, exited, ... or nothing when there is no such
# container. `docker container inspect`, because a plain `docker inspect`
# also finds volumes, and each cache's volume has its container's name.
container_state() {
  docker container inspect --format '{{.State.Status}}' "$1" 2>/dev/null || true
}

# port_in_use PORT: true when something on this machine accepts connections
# on 127.0.0.1:PORT. bash's /dev/tcp needs no extra tool on macOS or Linux.
port_in_use() {
  (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null
}

check_port_number() {
  case $2 in
    '' | *[!0-9]*) die "$1 must be a port number, got '$2'" ;;
  esac
  if [ "$2" -lt 1 ] || [ "$2" -gt 65535 ]; then
    die "$1 must be between 1 and 65535, got $2"
  fi
}

# check_port_free PORT HINT: fail with HINT when PORT is taken.
check_port_free() {
  if port_in_use "$1"; then
    die "127.0.0.1:$1 is already in use. Stop whatever listens there, $2"
  fi
}

preflight() {
  local out repeated
  check_port_number LAB_GATEWAY_PORT "$GATEWAY_PORT"
  check_port_number LAB_GRAFANA_PORT "$GRAFANA_PORT"
  check_port_number LAB_PROMETHEUS_PORT "$PROMETHEUS_PORT"
  repeated=$(printf '%s\n' "$GATEWAY_PORT" "$GRAFANA_PORT" "$PROMETHEUS_PORT" "$REGISTRY_PORT" | sort | uniq -d)
  if [ -n "$repeated" ]; then
    die "LAB_GATEWAY_PORT, LAB_GRAFANA_PORT, LAB_PROMETHEUS_PORT and the registry's $REGISTRY_PORT must all differ"
  fi

  command -v docker >/dev/null || die "docker isn't installed. Install a Docker-compatible runtime (see README)."
  command -v kind >/dev/null || die "kind isn't on PATH. Run this through 'make up'."
  if ! out=$(docker info --format '{{.ServerVersion}}' 2>&1); then
    echo "$out" >&2
    die "Docker isn't reachable. Start your Docker runtime and try again."
  fi

  # Ports are only bound when the cluster or the registry is created. Checking
  # them first turns a Docker error halfway through into a clear message.
  if ! cluster_exists; then
    check_port_free "$GATEWAY_PORT" "or pick another port, for example: LAB_GATEWAY_PORT=18080 make up"
    check_port_free "$GRAFANA_PORT" "or pick another port, for example: LAB_GRAFANA_PORT=13000 make up"
    check_port_free "$PROMETHEUS_PORT" "or pick another port, for example: LAB_PROMETHEUS_PORT=19090 make up"
  fi
  if [ -z "$(container_state "$REGISTRY")" ]; then
    check_port_free "$REGISTRY_PORT" "as the registry's port is fixed: image names contain it."
  fi
  echo "    Docker $out"
}

# kind.yaml holds the default host ports. Swap in the chosen ones and hand the
# result to kind on stdin, so the file in the repository stays the one source.
# t: a line that was changed is done. Without it, a port set to another one's
# default, such as LAB_GRAFANA_PORT=9090, would be swapped a second time.
cluster_config() {
  sed -e "s/hostPort: 8080$/hostPort: $GATEWAY_PORT/" -e t \
    -e "s/hostPort: 3000$/hostPort: $GRAFANA_PORT/" -e t \
    -e "s/hostPort: 9090$/hostPort: $PROMETHEUS_PORT/" \
    "$ROOT/platform/cluster/kind.yaml"
}

create_cluster() {
  if cluster_exists; then
    echo "    cluster '$CLUSTER' already exists (to change its ports or version: make down, then make up)"
    record fact cluster existing
    return
  fi
  local config port
  config=$(cluster_config)
  # If kind.yaml's defaults drift from the ones above, the swap silently does
  # nothing. Catch that rather than create a cluster on the wrong ports.
  for port in "$GATEWAY_PORT" "$GRAFANA_PORT" "$PROMETHEUS_PORT"; do
    grep -q "hostPort: $port$" <<<"$config" || die "couldn't set hostPort $port in kind.yaml"
  done
  echo "    host ports: gateway $GATEWAY_PORT, Grafana $GRAFANA_PORT, Prometheus $PROMETHEUS_PORT"
  kind create cluster --name "$CLUSTER" --image "$NODE_IMAGE" --config=- <<<"$config"
  record fact cluster created
}

# Docker brings kind's nodes back after a crash or a Docker restart, but a
# node someone stopped (an experiment, say) stays stopped. Start any such.
start_stopped_nodes() {
  local stopped
  stopped=$(docker ps --all --filter "label=io.x-k8s.kind.cluster=$CLUSTER" \
    --filter status=exited --filter status=created --format '{{.Names}}')
  if [ -z "$stopped" ]; then
    echo "    every node is running"
    return
  fi
  # Word splitting is wanted: one container name per word.
  # shellcheck disable=SC2086
  docker start $stopped
}

wait_for_nodes() {
  local tries=0
  # A control plane that has just started takes a few seconds to answer, and
  # kubectl wait gives up at once when the connection is refused.
  until kubectl --context "$CONTEXT" get --raw /readyz >/dev/null 2>&1; do
    tries=$((tries + 1))
    [ "$tries" -lt 60 ] || die "the API server didn't answer within 2 minutes"
    sleep 2
  done
  kubectl --context "$CONTEXT" wait --for=condition=Ready nodes --all --timeout=180s
}

start_registry() {
  case $(container_state "$REGISTRY") in
    running)
      echo "    registry '$REGISTRY' is already running"
      ;;
    "")
      # On kind's network, the nodes reach the registry by its container name.
      # unless-stopped brings it back after Docker restarts, like the nodes.
      docker run --detach --name "$REGISTRY" --network "$NETWORK" \
        --publish "127.0.0.1:$REGISTRY_PORT:5000" --restart unless-stopped \
        "$REGISTRY_IMAGE"
      ;;
    *)
      docker start "$REGISTRY"
      ;;
  esac
}

# One pull-through cache per upstream registry (CACHES in common.sh): the
# same registry image as above, in proxy mode. It answers a pull from what it
# has stored, and fetches and stores what it hasn't. The storage is a named
# volume, which outlives the container: `make down` removes the containers
# and keeps the volumes, so the next cluster pulls from this machine instead
# of the internet. No host ports: only the nodes use them, over kind's network.
#
# Nothing expires (TTL 0). Every image is pinned by digest, and what a digest
# names can't change, so cached content never goes stale; with a TTL, the
# cache would delete each image a fixed time after first fetching it, used or
# not, and download the same bytes again. Instead, the size of each cache is
# printed here on every run, so growth is seen, and `make clean` empties them.
#
# How much they hold is recorded before the nodes pull anything, as it says how
# much is left to download, and so is how much disk is free.
start_caches() {
  local name registry upstream size stored=0
  while read -r name registry upstream; do
    case $(container_state "$name") in
      running) ;;
      "")
        docker run --detach --name "$name" --network "$NETWORK" --restart unless-stopped \
          --volume "$name:/var/lib/registry" \
          --env "REGISTRY_PROXY_REMOTEURL=$upstream" --env REGISTRY_PROXY_TTL=0 \
          "$REGISTRY_IMAGE" >/dev/null
        ;;
      *)
        docker start "$name" >/dev/null
        ;;
    esac
    size=$(docker exec "$name" du -sk /var/lib/registry | cut -f1)
    stored=$((stored + size))
    echo "    $name: $registry, $((size / 1024)) MiB stored"
  done <<<"$CACHES"
  record fact image_cache_bytes "$((stored * 1024))"
  # From inside a node, whose /var is a Docker volume: on macOS, Docker's
  # disk is in a VM, and this machine's own df can't see it.
  record fact disk_free_bytes "$(docker exec "$CLUSTER-control-plane" df -B1 --output=avail /var | tail -n 1 | tr -d ' ')"
}

# write_hosts_toml NODE REGISTRY CONTENT: tell NODE's containerd how to reach
# REGISTRY. containerd reads these files at each pull, so no restart is needed.
write_hosts_toml() {
  local dir="/etc/containerd/certs.d/$2"
  docker exec "$1" mkdir -p "$dir"
  printf '%s\n' "$3" | docker exec -i "$1" cp /dev/stdin "$dir/hosts.toml"
}

# Make the image name localhost:5001/... work everywhere. On the laptop,
# localhost:5001 is the published registry port. Inside a node container,
# localhost is the node itself, so containerd is told to fetch from the
# registry container instead.
#
# Then send each upstream registry's pulls through its cache. `server` is the
# registry itself: containerd tries the cache first and falls back to the
# server when the cache doesn't answer, so a stopped cache slows a pull
# down but never breaks it. The cache can only pull, never push.
point_nodes_at_registries() {
  local node name registry upstream
  for node in $(kind get nodes --name "$CLUSTER"); do
    write_hosts_toml "$node" "localhost:$REGISTRY_PORT" "[host.\"http://$REGISTRY:5000\"]"
    while read -r name registry upstream; do
      write_hosts_toml "$node" "$registry" "server = \"$upstream\"

[host.\"http://$name:5000\"]
  capabilities = [\"pull\", \"resolve\"]"
    done <<<"$CACHES"
    echo "    $node"
  done
}

publish_registry_config() {
  kubectl --context "$CONTEXT" apply -f "$ROOT/platform/cluster/local-registry-hosting.yaml"
}

# The namespace the services, their database and their routes share. It
# comes first, so that every later step can install into it.
apply_app_namespace() {
  apply_files "$ROOT/platform/cluster/app-namespace.yaml"
}

# The ports the cluster really has, which differ from the requested ones when
# it was created earlier with other values.
show_endpoints() {
  local gateway grafana prometheus
  gateway=$(docker port "$CLUSTER-control-plane" 30080/tcp)
  grafana=$(docker port "$CLUSTER-control-plane" 30300/tcp)
  prometheus=$(docker port "$CLUSTER-control-plane" 30090/tcp) ||
    die "cluster '$CLUSTER' has no port for Prometheus: it was created before the lab had one. Create it again: make down, then make up."
  echo
  echo "Cluster '$CLUSTER' is ready (kubectl context $CONTEXT)."
  echo "  gateway     http://$gateway"
  echo "  Grafana     http://$grafana"
  echo "  Prometheus  http://$prometheus"
  echo "  registry    localhost:$REGISTRY_PORT"
}

step "check prerequisites" preflight
step "create the cluster" create_cluster
step "start stopped nodes" start_stopped_nodes
step "wait for nodes to be Ready" wait_for_nodes
step "start the registry" start_registry
step "start the image caches" start_caches
step "point nodes at the registries" point_nodes_at_registries
step "publish the registry's location" publish_registry_config
step "apply the app namespace" apply_app_namespace
show_endpoints
summary
