from typing import Any

from lab_budget.storage import images

DIGEST = "@sha256:" + "0f1e2d3c" * 8


def pod(image: str, image_id: str) -> dict[str, Any]:
    return {
        "spec": {"containers": [{"name": "main", "image": image}]},
        "status": {"containerStatuses": [{"name": "main", "imageID": image_id}]},
    }


def test_only_an_image_that_was_pulled_without_a_digest_is_unpinned() -> None:
    pods = {
        "items": [
            pod(f"example.com/api:1{DIGEST}", f"example.com/api{DIGEST}"),
            # Pulled by its tag. The runtime knows the digest; the manifest
            # didn't ask for it.
            pod("example.com/tagged:1", f"example.com/tagged{DIGEST}"),
            # In the node image from the start.
            pod("registry.k8s.io/etcd:3.6", DIGEST.removeprefix("@")),
            pod("registry.k8s.io/kube-proxy:v1", f"docker.io/library/import-2026-08-26{DIGEST}"),
            # Not started yet, so nothing is known about its image.
            {
                "spec": {"containers": [{"name": "main", "image": "example.com/pending:1"}]},
                "status": {},
            },
        ]
    }
    nodes = {
        "items": [
            {
                "metadata": {"name": "lab-worker"},
                "status": {"images": [{"sizeBytes": 100}, {"sizeBytes": 20}]},
            }
        ]
    }
    found = images(pods, nodes)
    assert found["unpinned"] == ["example.com/pending:1", "example.com/tagged:1"]
    assert found["bytes_per_node"] == {"lab-worker": 120}
    assert [i["image"] for i in found["running"] if i["from_node_image"]] == [
        "registry.k8s.io/etcd:3.6",
        "registry.k8s.io/kube-proxy:v1",
    ]
    assert [i["image"] for i in found["running"] if i["digest"]] == [f"example.com/api:1{DIGEST}"]


def test_init_containers_count_too() -> None:
    with_init = pod(f"example.com/api:1{DIGEST}", f"example.com/api{DIGEST}")
    with_init["spec"]["initContainers"] = [{"name": "init", "image": "example.com/init:1"}]
    with_init["status"]["initContainerStatuses"] = [
        {"name": "init", "imageID": f"example.com/init{DIGEST}"}
    ]
    assert images({"items": [with_init]}, {"items": []})["unpinned"] == ["example.com/init:1"]
