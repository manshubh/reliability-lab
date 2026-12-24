"""The measurements as a short page, for a person: the machine, the two targets, who uses what."""

from typing import Any

_SLOWEST = 5


def render(budget: dict[str, Any]) -> str:
    sections = [
        _header(budget["run"], budget["machine"]),
        _targets(budget["targets"], budget["at_rest"]),
        _setup(budget["setup"]),
        _usage(budget["at_rest"]),
        _storage(budget["images"], budget["disk"]),
    ]
    return "\n\n".join(sections) + "\n"


def missed(targets: list[dict[str, Any]]) -> list[str]:
    """One sentence for each target that wasn't met."""
    return [
        f"{target['name']}: {_percent(target['value'])}, the target is at least "
        f"{_percent(target['minimum'])}"
        for target in targets
        if not target["met"]
    ]


def _header(run: dict[str, Any], machine: dict[str, Any]) -> str:
    where = f"[in GitHub Actions]({run['url']})" if run["url"] else "on this machine"
    changes = ", with uncommitted changes" if run["dirty"] else ""
    model = machine["cpu_model"] or "Unknown CPU"
    hosts = [machine["os"], machine["cloud"], machine["product_name"], machine["runner_image"]]
    host = ", ".join(filter(None, hosts))
    return f"""\
# What the lab needs: {run["id"]}

Measured {where} at commit `{run["commit"][:12]}`{changes}, {_minute(run["started"])} UTC.

{model} ({machine["architecture"]}), {host}. \
Docker {machine["docker_version"]} on {machine["docker_os"]} has \
{machine["cpus"]} CPUs and {_gib(machine["memory_bytes"])} of memory."""


def _targets(targets: list[dict[str, Any]], at_rest: dict[str, Any]) -> str:
    memory, cpu = at_rest["memory"], at_rest["cpu"]
    details = {
        "Memory free": f"{_gib(memory['used_bytes'])} of {_gib(memory['total_bytes'])} used",
        "CPU free": f"{cpu['busy_cores']:.2f} of {cpu['count']} cores busy, "
        f"{cpu['busiest_minute_cores']:.2f} in the busiest minute, "
        f"{cpu['steal_cores']:.2f} taken by the host",
    }
    rows = [
        f"| {t['name']} | at least {_percent(t['minimum'])} | {_percent(t['value'])} "
        f"| {'met' if t['met'] else '**missed**'} | {details[t['name']]} |"
        for t in targets
    ]
    return "\n".join(
        [
            f"## At rest, over {at_rest['window_seconds']} s",
            "",
            "| Target | Wanted | Measured | | |",
            "| --- | --- | --- | --- | --- |",
            *rows,
        ]
    )


def _setup(setup: dict[str, Any] | None) -> str:
    title = "## Setup\n\n"
    if setup is None:
        return title + "Not measured: the last `make up` left no record of its steps."
    if not setup["finished"]:
        died = next(s for s in setup["steps"] if s["seconds"] is None)
        return title + (
            f"**The last `make up` didn't finish.** It stopped in `{died['script']}`, "
            f'in the step "{died["name"]}".'
        )
    if not setup["fresh_cluster"]:
        return title + (
            f"**Not a setup time.** The last `make up` found a cluster and only updated it, "
            f"in {_duration(setup['seconds'])}. For a setup time, run `make down`, then `make up`."
        )
    slowest = sorted(setup["steps"], key=lambda s: s["seconds"], reverse=True)[:_SLOWEST]
    return title + "\n".join(
        [
            f"`make up` took **{_duration(setup['seconds'])}** for a new cluster. The image "
            f"caches held {_gb(setup['image_cache_bytes_before_pulls'])} when it began to pull, "
            f"and {_gb(setup['disk_free_bytes_before_pulls'])} of disk were free. "
            "Its slowest steps:",
            "",
            "| Step | Script | Time |",
            "| --- | --- | ---: |",
            *(f"| {s['name']} | `{s['script']}` | {_duration(s['seconds'])} |" for s in slowest),
        ]
    )


def _usage(at_rest: dict[str, Any]) -> str:
    namespaces, prometheus = at_rest["namespaces"], at_rest["prometheus"]
    memory = sum(n["memory_bytes"] for n in namespaces)
    cores = sum(n["cpu_cores"] for n in namespaces)
    rows = [(n["namespace"], n["memory_bytes"], n["cpu_cores"]) for n in namespaces]
    return "\n".join(
        [
            "## Who uses it",
            "",
            "| Namespace | Memory | CPU cores |",
            "| --- | ---: | ---: |",
            *(f"| {name} | {_mib(used)} | {cpu:.3f} |" for name, used, cpu in rows),
            f"| **All containers** | **{_mib(memory)}** | **{cores:.3f}** |",
            "",
            "The rest of what is used is outside the containers: the kernel, the kubelets, "
            "containerd and Docker. "
            f"Prometheus stores {prometheus['samples_per_second']:,.0f} samples a second, "
            f"{prometheus['grafana_samples_per_second']:,.0f} of them Grafana's own metrics.",
        ]
    )


def _storage(images: dict[str, Any], disk: dict[str, Any]) -> str:
    nodes, caches = disk["nodes_bytes"], disk["caches_bytes"]
    unpinned = ", ".join(f"`{image}`" for image in images["unpinned"])
    pinned = (
        f"**Running without a digest:** {unpinned}."
        if unpinned
        else "Every image that isn't part of the kind node image runs by digest."
    )
    return (
        "## Disk and images\n\n"
        f"{_gb(disk['free_bytes'])} of {_gb(disk['total_bytes'])} free. "
        f"The {len(nodes)} nodes take {_gb(sum(nodes.values()))}, the image caches "
        f"{_gb(sum(caches.values()))} and the lab's registry {_gb(disk['registry_bytes'])}. "
        f"{pinned}"
    )


def _minute(moment: str) -> str:
    return moment[:16].replace("T", " ")


def _percent(share: float) -> str:
    return f"{share:.1%}"


def _gib(size: float) -> str:
    return f"{size / 2**30:.1f} GiB"


def _mib(size: float) -> str:
    return f"{size / 2**20:,.0f} MiB"


def _gb(size: float) -> str:
    return f"{size / 1e9:.1f} GB"


def _duration(seconds: int) -> str:
    minutes, rest = divmod(seconds, 60)
    return f"{minutes} min {rest} s" if minutes else f"{rest} s"
