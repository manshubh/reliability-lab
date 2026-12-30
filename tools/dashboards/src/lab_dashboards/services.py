"""The Services dashboard: if users aren't OK, why?

Causes, from the outside in: what each service answers, what its calls to
others get back, then what they share: the database's connections, the job
queue, the pods and the nodes.
"""

from collections.abc import Sequence

from lab_dashboards.panels import (
    A_FEW_PERCENT,
    AQUA,
    BAD,
    BLUE,
    COUNT,
    GOOD,
    NEUTRAL,
    ORANGE,
    PARTLY,
    PER_SECOND,
    RED,
    REQUESTS_PER_SECOND,
    SECONDS,
    SHARE,
    VIOLET,
    YELLOW,
    Panel,
    Query,
    State,
    bands,
    dashed,
    error_ratio,
    lines,
    quantile,
)

SERVICES = {"api": BLUE, "orders": ORANGE, "worker": AQUA, "payments-sim": VIOLET}

# The states of a job and the outcomes of an attempt, in one color where they
# say the same thing. River's names for them.
JOBS = {
    "available": BLUE,
    "interrupted": BLUE,
    "running": AQUA,
    "completed": AQUA,
    "retryable": YELLOW,
    "retried": YELLOW,
    "scheduled": VIOLET,
    "snoozed": VIOLET,
    "discarded": RED,
    "cancelled": NEUTRAL,
}

# Where api's answers about the catalog came from.
ANSWERS = {"hit": AQUA, "miss": BLUE, "stale": YELLOW}

NODES = {
    "lab-control-plane": VIOLET,
    "lab-worker": BLUE,
    "lab-worker2": ORANGE,
    "lab-worker3": AQUA,
    "VM": NEUTRAL,
}

# The Deployments that serve users: the services and the gateway.
SERVING = 'namespace=~"app|gateway"'


def panels() -> Sequence[Panel]:
    """In reading order: left to right, then down. Widths add up to 24 per row."""
    return [
        lines(
            "Requests by service",
            "Requests each service answered. The worker isn't here: it takes jobs, not "
            "requests. A service that drops to 0 while its callers don't is out of reach.",
            unit=REQUESTS_PER_SECOND,
            queries=[Query("sum by (job) (rate(http_server_requests_total[1m]))", "{{job}}")],
            colors=SERVICES,
            axis_to=1,
            width=8,
        ),
        lines(
            "Errors by service",
            "Share of each service's requests that it answered with a 5xx. 0% is healthy. "
            "A gap means no requests. When several rise together, start with the one the "
            "others call.",
            unit=SHARE,
            queries=[
                Query(
                    error_ratio("http_server_requests_total", by="job", errors='code=~"5.."'),
                    "{{job}}",
                ),
            ],
            colors=SERVICES,
            axis_to=A_FEW_PERCENT,
            width=8,
        ),
        lines(
            "p99 latency by service",
            "How long each service took over its slowest 1% of requests. A service that is "
            "slow because of one it calls shows here and in the calls' p99 below.",
            unit=SECONDS,
            queries=[
                Query(quantile(0.99, "http_server_request_duration_seconds", by="job"), "{{job}}"),
            ],
            colors=SERVICES,
            axis_to=0.1,
            width=8,
        ),
        lines(
            "Calls between services",
            "Calls each service made to another, counted by the caller, so they count even "
            "when no answer came.",
            unit=REQUESTS_PER_SECOND,
            queries=[
                Query(
                    "sum by (job, peer) (rate(http_client_requests_total[1m]))",
                    "{{job}} to {{peer}}",
                ),
            ],
            colors=SERVICES,
            axis_to=1,
            width=8,
        ),
        lines(
            "Call errors",
            "Share of those calls that failed: a 5xx, a timeout or no connection at all. 0% "
            "is healthy. Errors here and none in the called service's own panel mean the "
            "calls don't reach it, or its answers come too late.",
            unit=SHARE,
            queries=[
                Query(
                    error_ratio(
                        "http_client_requests_total",
                        by="job, peer",
                        errors='code=~"5..|timeout|error"',
                    ),
                    "{{job}} to {{peer}}",
                ),
            ],
            colors=SERVICES,
            axis_to=A_FEW_PERCENT,
            width=8,
        ),
        lines(
            "p99 latency of calls",
            "How long the slowest 1% of those calls took, as the caller saw it, timeouts "
            "included. A line stuck near the caller's timeout means the other side hangs.",
            unit=SECONDS,
            queries=[
                Query(
                    quantile(0.99, "http_client_request_duration_seconds", by="job, peer"),
                    "{{job}} to {{peer}}",
                ),
            ],
            colors=SERVICES,
            axis_to=0.1,
            width=8,
        ),
        lines(
            "Catalog answers",
            "Where api got the answers for users who browse. Hit: from memory, less than 2 "
            "minutes old. Miss: from the database, as memory had none so fresh. All are "
            "misses right after a restart, and when the cache is switched off. Stale: an "
            "older one from memory, as the database was slow or failed. 0 stale is healthy.",
            unit=REQUESTS_PER_SECOND,
            queries=[
                Query("sum by (outcome) (rate(catalog_cache_requests_total[1m]))", "{{outcome}}"),
            ],
            colors=ANSWERS,
            axis_to=1,
            width=8,
        ),
        lines(
            "Database pool in use",
            "Share of its connections to Postgres that a pod is using, for each service's "
            "busiest pod: each pod has a pool of its own. At 100%, the next request has to "
            "wait for a connection.",
            unit=SHARE,
            queries=[
                Query(
                    'max by (job) (db_pool_connections{state="in_use"}'
                    " / ignoring (state) db_pool_connections_max)",
                    "{{job}}",
                ),
            ],
            colors=SERVICES,
            axis_to=1,
            width=8,
        ),
        dashed(
            lines(
                "Database pool waits",
                "Requests per second that found no idle connection: those that got one after "
                "a wait, and those that gave up waiting (dashed). A few are normal, as a pool "
                "opens connections when it needs them. Many mean the pool is too small or "
                "queries are slow; giving up means no connection came in time.",
                unit=PER_SECOND,
                queries=[
                    Query("sum by (job) (rate(db_pool_acquire_waits_total[1m]))", "{{job}}"),
                    Query(
                        "sum by (job) (rate(db_pool_acquires_canceled_total[1m]))",
                        "{{job}} gave up",
                    ),
                ],
                colors=SERVICES,
                axis_to=1,
                width=8,
            ),
            ending="gave up",
        ),
        lines(
            "Order jobs by state",
            "The process_order jobs in the queue, by state. Near 0 is healthy: a job is "
            "done in under a second. Available: due now, or within 5 seconds. Many of them, "
            "with the circuit breaker closed: the workers can't keep up, or none runs. "
            "Scheduled: put off, as the breaker is open. Retryable: failed, and will be tried "
            "again. Discarded: given up for good, so an order never completes.",
            unit=COUNT,
            queries=[Query("max by (state) (cnpg_process_order_jobs_count)", "{{state}}")],
            colors=JOBS,
            axis_to=10,
            width=12,
        ),
        lines(
            "Job attempts",
            "How the worker's attempts ended. Healthy is completed only. Retried means the "
            "attempt failed, most often because payments-sim did. Snoozed means that the job "
            "was put off, as the circuit breaker isn't closed. That uses up none of its "
            "attempts, so many of them are no reason to worry.",
            unit=PER_SECOND,
            queries=[Query("sum by (outcome) (rate(job_attempts_total[1m]))", "{{outcome}}")],
            colors=JOBS,
            axis_to=1,
            width=12,
        ),
        bands(
            "Circuit breaker",
            "Whether each worker pod calls payments-sim. Closed is healthy: every charge goes "
            "out. After several failed charges in a row the breaker opens, and the pod puts "
            "its jobs off instead. After 10 seconds it is half-open: the next charge goes out, "
            "to see whether payments-sim is back. With no order waiting, it stays half-open.",
            unit=COUNT,
            queries=[
                Query(
                    'sum by (pod, peer) (circuit_breaker_state{state="half-open"})'
                    ' + 2 * sum by (pod, peer) (circuit_breaker_state{state="open"})',
                    "{{pod}} to {{peer}}",
                ),
            ],
            states=[
                State(2, "open", BAD),
                State(1, "half-open", PARTLY),
                State(0, "closed", GOOD),
            ],
            width=24,
            height=5,
        ),
        bands(
            "Pods ready, of those wanted",
            "Whether each workload has all the pods it should have ready, some of them, or "
            "none. Green all along is healthy; a short orange piece is a pod being replaced.",
            unit=SHARE,
            queries=[
                Query(
                    f"sum by (deployment) (kube_deployment_status_replicas_ready{{{SERVING}}})"
                    f" / sum by (deployment) (kube_deployment_spec_replicas{{{SERVING}}})",
                    "{{deployment}}",
                ),
                # Postgres has no Deployment: its operator runs the pods itself. Each
                # instance has a volume of its own that outlives its pod, so the
                # volumes count the instances there should be.
                Query(
                    'sum(kube_pod_status_ready{namespace="app",pod=~"orders-db-[0-9]+",'
                    'condition="true"}) / count(kube_persistentvolumeclaim_info{'
                    'namespace="app",persistentvolumeclaim=~"orders-db-[0-9]+"})',
                    "orders-db",
                ),
            ],
            states=[State(1, "all", GOOD), State(0.01, "some", PARTLY), State(0, "none", BAD)],
            width=12,
            height=10,
        ),
        # node-exporter can't tell the nodes apart: each is a container on the
        # same VM, and it reports the VM. So a node's use is the sum of its
        # containers', and node-exporter gives the VM's.
        dashed(
            lines(
                "CPU and memory by node",
                "What the containers on each node use, as a share of the VM that all the "
                "nodes run on: CPU solid, memory dashed. The VM's own lines also count what "
                "is outside those containers, such as the kernel and the kubelets. The VM's "
                "CPU near 100% slows everything at once; its memory near 100% gets "
                "containers killed.",
                unit=SHARE,
                queries=[
                    Query(
                        'sum by (node) (rate(container_cpu_usage_seconds_total{container!=""}[1m]))'
                        " / on (node) machine_cpu_cores",
                        "{{node}} CPU",
                    ),
                    Query(
                        'sum by (node) (container_memory_working_set_bytes{container!=""})'
                        " / on (node) machine_memory_bytes",
                        "{{node}} memory",
                    ),
                    # The busy time, added up. "1 - idle" is the usual way, but in
                    # OrbStack's VM the idle counter runs slow: with the lab at
                    # rest it gave 52%, and the busy time 14%.
                    Query(
                        'sum(rate(node_cpu_seconds_total{mode!~"idle|iowait|steal"}[1m]))'
                        ' / count(node_cpu_seconds_total{mode="idle"})',
                        "VM CPU",
                    ),
                    Query(
                        "1 - avg(node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)",
                        "VM memory",
                    ),
                ],
                colors=NODES,
                axis_to=1,
                width=12,
                height=10,
            ),
            ending="memory",
        ),
    ]
