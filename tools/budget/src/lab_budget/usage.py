"""What the lab uses at rest, from Prometheus: memory, CPU, and who takes how much."""

from collections import defaultdict
from collections.abc import Mapping
from typing import Any

from lab_budget.lab import Ask, LabError

# What a CPU does when it isn't working: nothing, waiting for a disk, and
# waiting for the hypervisor, which has given the core to another machine.
_NOT_BUSY = ("idle", "iowait", "steal")


def at_rest(ask: Ask, seconds: int) -> dict[str, Any]:
    """Everything averaged over the last `seconds`."""
    # Every kind node is a container on the same machine, so all the
    # node-exporters report the same CPUs and memory. One of them is enough,
    # and adding them up would count the machine four times.
    machine = min(ask("node_memory_MemTotal_bytes"), key=lambda s: s.labels["instance"])
    node = f'instance="{machine.labels["instance"]}"'
    window = f"[{seconds}s]"

    [available] = ask(f"avg_over_time(node_memory_MemAvailable_bytes{{{node}}}{window})")
    modes = ask(f"sum by (mode) (rate(node_cpu_seconds_total{{{node}}}{window}))")
    [cores] = ask(f'count(node_cpu_seconds_total{{{node},mode="idle"}})')
    # Every minute that lies within the window, one starting every 5 s.
    [busiest] = ask(
        f'max_over_time(sum(rate(node_cpu_seconds_total{{{node},mode!~"{"|".join(_NOT_BUSY)}"}}'
        f"[1m]))[{max(seconds - 60, 5)}s:5s])"
    )
    pods = by_pod(ask, window)
    [ingested] = ask(f"sum(rate(prometheus_tsdb_head_samples_appended_total{window}))")
    [grafana] = ask(
        f'sum(sum_over_time(scrape_samples_post_metric_relabeling{{job="grafana"}}{window}))'
    )
    return {
        "window_seconds": seconds,
        "memory": memory(machine.value, available.value),
        "cpu": cpu({s.labels["mode"]: s.value for s in modes}, int(cores.value), busiest.value),
        "namespaces": by_namespace(pods),
        "pods": pods,
        "prometheus": {
            "samples_per_second": round(ingested.value, 1),
            "grafana_samples_per_second": round(grafana.value / seconds, 1),
        },
    }


def memory(total: float, available: float) -> dict[str, Any]:
    return {
        "total_bytes": round(total),
        "used_bytes": round(total - available),
        "free_share": round(available / total, 4),
    }


def busy(modes: Mapping[str, float]) -> float:
    """The cores at work, from the cores spent in each mode on average.

    That is the sum of the working modes, never 1 - idle: in OrbStack's VM the
    idle counter runs slow, and the lab at rest would look several times
    busier than it is.
    """
    missing = {"user", "system", *_NOT_BUSY} - modes.keys()
    if missing:
        raise LabError(f"node-exporter reports no CPU time for mode {', '.join(sorted(missing))}")
    return sum(cores for mode, cores in modes.items() if mode not in _NOT_BUSY)


def cpu(modes: Mapping[str, float], count: int, busiest: float) -> dict[str, Any]:
    """The CPU's use.

    Stolen time isn't the lab's doing, but the lab can't have it either, so it
    isn't free.
    """
    working = busy(modes)
    return {
        "count": count,
        "busy_cores": round(working, 3),
        "steal_cores": round(modes["steal"], 3),
        "iowait_cores": round(modes["iowait"], 3),
        "busiest_minute_cores": round(busiest, 3),
        "free_share": round(1 - (working + modes["steal"]) / count, 4),
    }


def by_pod(ask: Ask, window: str) -> list[dict[str, Any]]:
    """Each pod's containers, added up, the largest first."""
    pod = "sum by (namespace, pod)"
    working_set = ask(
        f'{pod} (avg_over_time(container_memory_working_set_bytes{{container!=""}}{window}))'
    )
    cores = {
        (s.labels["namespace"], s.labels["pod"]): s.value
        for s in ask(
            f'{pod} (rate(container_cpu_usage_seconds_total{{container!=""}}{window}))',
        )
    }
    pods = []
    for sample in working_set:
        namespace, name = sample.labels["namespace"], sample.labels["pod"]
        if (namespace, name) not in cores:
            raise LabError(
                f"Prometheus has no CPU time for pod {name} in {namespace}. If it has only just "
                "started, the lab isn't at rest: run this again."
            )
        pods.append(
            {
                "namespace": namespace,
                "pod": name,
                "memory_bytes": round(sample.value),
                "cpu_cores": round(cores[namespace, name], 4),
            }
        )
    return sorted(pods, key=lambda p: p["memory_bytes"], reverse=True)


def by_namespace(pods: list[dict[str, Any]]) -> list[dict[str, Any]]:
    totals: dict[str, dict[str, float]] = defaultdict(lambda: {"memory_bytes": 0, "cpu_cores": 0})
    for pod in pods:
        for key in ("memory_bytes", "cpu_cores"):
            totals[pod["namespace"]][key] += pod[key]
    return [
        {
            "namespace": name,
            "memory_bytes": total["memory_bytes"],
            "cpu_cores": round(total["cpu_cores"], 4),
        }
        for name, total in sorted(
            totals.items(), key=lambda item: item[1]["memory_bytes"], reverse=True
        )
    ]
