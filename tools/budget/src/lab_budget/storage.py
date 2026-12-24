"""The images the lab runs, and the room it takes on the disk."""

from typing import Any

from lab_budget import lab


def images(pods: dict[str, Any], nodes: dict[str, Any]) -> dict[str, Any]:
    """Every image running, from kubectl's list of pods, and each node's store of them."""
    # Reference to whether it came inside the kind node image.
    running: dict[str, bool] = {}
    for pod in pods["items"]:
        spec, status = pod["spec"], pod["status"]
        ids = {
            container["name"]: container["imageID"]
            for key in ("initContainerStatuses", "containerStatuses")
            for container in status.get(key, [])
        }
        for container in [*spec.get("initContainers", []), *spec["containers"]]:
            # Without a status, the container hasn't started: nothing is known
            # about its image, so it is taken for one that was pulled.
            running[container["image"]] = _preloaded(ids.get(container["name"], ""))
    return {
        "running": [
            {"image": image, "digest": "@sha256:" in image, "from_node_image": preloaded}
            for image, preloaded in sorted(running.items())
        ],
        # `make lint-images` keeps this list empty.
        "unpinned": sorted(
            image
            for image, preloaded in running.items()
            if "@sha256:" not in image and not preloaded
        ),
        # As the kubelet reports them: compressed, as they were pulled.
        "bytes_per_node": {
            node["metadata"]["name"]: sum(image["sizeBytes"] for image in node["status"]["images"])
            for node in nodes["items"]
        },
    }


def _preloaded(image_id: str) -> bool:
    """Whether an image was loaded into the node image when kind built it.

    The runtime names an image that it pulled by its repository and digest,
    even one pulled by its tag. One loaded from a file has no repository to
    name: it has only its ID, or the name containerd's import made up.
    """
    return image_id.startswith(("sha256:", "docker.io/library/import-"))


def disk() -> dict[str, Any]:
    """The room on Docker's file system, and what each part of the lab takes of it."""
    free, total = lab.docker_disk()
    return {
        "free_bytes": free,
        "total_bytes": total,
        # /var is a volume that holds nearly all a node writes: its images,
        # unpacked, and its pods' data and logs.
        "nodes_bytes": _sizes(lab.NODE_FILTER, "/var"),
        "caches_bytes": _sizes(lab.CACHE_FILTER, "/var/lib/registry"),
        "registry_bytes": lab.bytes_under(lab.REGISTRY, "/var/lib/registry"),
    }


def _sizes(selection: str, path: str) -> dict[str, int]:
    return {name: lab.bytes_under(name, path) for name in lab.containers(selection)}
