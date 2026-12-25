# What the lab needs, measured

The lab has to fit on a free GitHub runner, and leave room there for load and for failures. This page says what it needs with nobody using it, measured on 24 December 2026 at commit `8bde19a`. `make budget` took every number; [Running the lab](running.md#what-the-lab-costs-to-run) explains how it measures.

| At rest | Must stay free | On GitHub's runners | On a laptop |
| --- | ---: | ---: | ---: |
| Memory | 30% | 74–75% | 60% |
| CPU | 20% | 90–93% | 86% |

**Both targets are met with room to spare.** The lab uses about 4 GiB of memory and less than half a core of a runner. The room left is for the load generator, the fault injection and the gradual rollouts still to come. Load costs CPU above all, so CPU is the number to watch, although it looks like the easy one today.

## On GitHub's runners

Three runs of the [`smoke`](../.github/workflows/smoke.yml) workflow, six labs, each built from nothing on a fresh machine with 4 CPUs. All of them passed every check.

| Run | Runner | Processor | `make up` | Memory used | Memory free | Busy cores | CPU free |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| [1](https://github.com/manshubh/reliability-lab/actions/runs/51546644531) | x64 | Intel Xeon 6975P-C (AWS) | 9 min 57 s | 3.96 of 15.3 GiB | 74.2% | 0.34 | 91.4% |
| [2](https://github.com/manshubh/reliability-lab/actions/runs/51546666813) | x64 | Intel Xeon 6975P-C (AWS) | 8 min 11 s | 3.96 of 15.3 GiB | 74.2% | 0.28 | 92.9% |
| [3](https://github.com/manshubh/reliability-lab/actions/runs/51546688204) | x64 | AMD EPYC 9V45 (Azure) | 8 min 38 s | 3.98 of 15.6 GiB | 74.5% | 0.37 | 90.7% |
| [1](https://github.com/manshubh/reliability-lab/actions/runs/51546644531) | arm64 | Neoverse-N2 (Azure) | 7 min 01 s | 3.89 of 15.6 GiB | 75.0% | 0.40 | 90.1% |
| [2](https://github.com/manshubh/reliability-lab/actions/runs/51546666813) | arm64 | Neoverse-N2 (Azure) | 8 min 07 s | 3.87 of 15.6 GiB | 75.1% | 0.40 | 89.9% |
| [3](https://github.com/manshubh/reliability-lab/actions/runs/51546688204) | arm64 | Neoverse-N2 (Azure) | 7 min 44 s | 3.89 of 15.6 GiB | 75.0% | 0.40 | 90.0% |

A whole job, from the checkout to the deleted lab, took 14 to 17 minutes. Six of those are `make budget`, which has to watch the lab for a while.

GitHub deletes a run after 90 days, with its pages and its artifacts, here on 24 March 2027. The links end then, which is why the numbers are on this page and not only behind them.

## On a laptop

An Apple M5 with macOS 27.2.1, where OrbStack's VM has 4 CPUs and 9.8 GiB of memory.

| Image caches | `make up` | Memory used | Memory free | Busy cores | CPU free |
| --- | ---: | ---: | ---: | ---: | ---: |
| full | 6 min 15 s | 3.95 GiB | 59.6% | 0.54 | 86.4% |
| empty | 6 min 29 s | 3.94 GiB | 59.6% | 0.57 | 85.8% |

The run with empty caches came ten hours before the other, on code that differs from `8bde19a` only in a comment, the README and the workflow file. "Empty" means after `make clean`: the image of the cluster's nodes and Go's build cache were still there, so a first run on a new laptop takes longer.

## Who uses it

| Namespace | Memory on a runner | CPU cores on a runner | Memory on the laptop | CPU cores on the laptop |
| --- | ---: | ---: | ---: | ---: |
| `kube-system` | 1,024–1,054 MiB | 0.060–0.082 | 1,081 MiB | 0.099 |
| `monitoring` | 970–1,006 MiB | 0.077–0.097 | 1,058 MiB | 0.140 |
| `app`, with its database | 208–214 MiB | 0.038–0.054 | 213 MiB | 0.048 |
| `gateway` | 54–55 MiB | 0.001 | 75 MiB | 0.006 |
| `cnpg-system` | 36–38 MiB | 0.002–0.003 | 45 MiB | 0.004 |
| `local-path-storage` | 8 MiB | under 0.001 | 12 MiB | 0.001 |
| **All containers** | **2,306–2,364 MiB** | **0.178–0.236** | **2,484 MiB** | **0.297** |

The rest of the 4 GiB is outside the containers: the kernel, the kubelets, containerd and Docker. Kubernetes and the monitoring take 87% of the containers' memory, and the services with their database 9%: most of the lab is there to run the system and to watch it.

On disk, the four nodes hold about 8 GB, the image caches 1 GB and the lab's registry 0.1 GB. The runners still had 79 to 102 GB free, so nothing has to be deleted from them first.

## Where the time of `make up` goes

| Part | On a runner | On the laptop, full caches |
| --- | ---: | ---: |
| Cluster, registry and caches | 50–63 s | 37 s |
| Metrics, alerts and logs | 112–146 s, once 248 s | 106 s |
| Gateway | 60–76 s | 79 s |
| Database | 65–88 s | 80 s |
| Building and deploying the services | 93–166 s | 70 s |

About half of it is waiting: for Prometheus to find each new part and scrape it, and for Postgres and Loki to be ready. A faster machine would hardly shorten that. The longest piece of work is building the images, 68 to 87 seconds on a runner.

The 248 seconds are one download. In run 1 on x64, a Helm chart that takes a few seconds in every other run took two minutes to arrive. It stays in the table, because it can happen again: every new lab depends on other people's registries.

## Reading these numbers

- **Don't compare one run with one other.** Two runners with the same processor differed by a fifth in busy cores, 0.28 and 0.34, with the same lab at rest. Memory is steadier: all six are within 3%.
- **Look at the processor first.** GitHub gives out several models under one label, from two clouds, and a busy core of one isn't worth a busy core of another. `budget.json` records which one it was.
- **At rest means at rest.** These numbers say what is left for load, not how much load fits.

To measure again, start the `smoke` workflow three times or more from the Actions tab, or with `gh workflow run smoke.yml`. On a laptop: `make down && make up && make budget`.
