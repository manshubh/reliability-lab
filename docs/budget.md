# What the lab needs, measured

The lab has to fit on a free GitHub runner, and leave room there for failures. This page says what it needs with nobody using it, and what it needs under [the baseline load](running.md#the-baseline-load), 40 requests a second. Unless it says otherwise, it was measured on the evening of 25 December 2026 (UTC) at commit `8057230`: at rest by `make budget`, under load by `make baseline`. [Running the lab](running.md#what-the-lab-costs-to-run) explains how they measure.

| | Must stay free, at rest | On a runner, at rest | On a laptop, at rest | On a runner, under load |
| --- | ---: | ---: | ---: | ---: |
| Memory | 30% | 74–75% | 63% | 71% at the least |
| CPU | 20% | 87–92% | 88% | 82–89% |

**Both targets are met with room to spare.** They are for the lab at rest: it uses about 4 GiB of memory then, and 0.32 to 0.53 of a runner's 4 cores. Under load, 0.44 to 0.70 cores are busy on average, and at most 4.6 GiB of memory are in use, the load generator included. So the load takes about 4% of a runner's CPU, and about as much of its memory. The rest is for [the faults](running.md#faults), and for the gradual rollouts still to come.

**Chaos Mesh, which makes the faults, isn't in the tables on this page.** It came later. [One run](https://github.com/manshubh/reliability-lab/actions/runs/52158683470) of the `smoke` workflow has measured the lab with it, on 28 December 2026 at commit `62b12ad`. At rest, it took 64 MiB of memory on the x64 runner and 66 MiB on the arm64 one, and next to no CPU: 0.002 and 0.001 cores. `make up` took 8 min 59 s and 7 min 8 s. The first is about a minute longer than in the table below, and the second about a minute shorter, so this run can't say how much time it adds.

## At rest, on GitHub's runners

Three runs of the [`smoke`](../.github/workflows/smoke.yml) workflow, six labs, each built from nothing on a fresh machine with 4 CPUs. All of them passed every check.

| Run | Runner | Processor | `make up` | Memory used | Memory free | Busy cores | CPU free |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| [1](https://github.com/manshubh/reliability-lab/actions/runs/51838259131) | x64 | Intel Xeon 6975P-C (AWS) | 7 min 45 s | 3.96 of 15.3 GiB | 74.2% | 0.32 | 92.0% |
| [2](https://github.com/manshubh/reliability-lab/actions/runs/51838262707) | x64 | AMD EPYC 7763 (Azure) | 8 min 03 s | 3.97 of 15.6 GiB | 74.6% | 0.53 | 86.8% |
| [3](https://github.com/manshubh/reliability-lab/actions/runs/51838265885) | x64 | Intel Xeon 6975P-C (AWS) | 7 min 48 s | 3.96 of 15.3 GiB | 74.2% | 0.34 | 91.6% |
| [1](https://github.com/manshubh/reliability-lab/actions/runs/51838259131) | arm64 | Neoverse-N2 (Azure) | 8 min 19 s | 3.91 of 15.6 GiB | 74.9% | 0.42 | 89.5% |
| [2](https://github.com/manshubh/reliability-lab/actions/runs/51838262707) | arm64 | Neoverse-N2 (Azure) | 8 min 01 s | 3.87 of 15.6 GiB | 75.2% | 0.41 | 89.7% |
| [3](https://github.com/manshubh/reliability-lab/actions/runs/51838265885) | arm64 | Neoverse-N2 (Azure) | 8 min 09 s | 3.87 of 15.6 GiB | 75.2% | 0.42 | 89.6% |

A whole job, from the checkout to the deleted lab, took 15 to 16 minutes. Six of those are `make budget`, which has to watch the lab for a while.

GitHub deletes a run after 90 days, with its pages and its artifacts, here on 25 March 2027. The links end then, which is why the numbers are on this page and not only behind them.

## At rest, on a laptop

An Apple M5 with macOS 27.2.1, where OrbStack's VM has 4 CPUs and 9.8 GiB of memory. With full image caches, `make up` took 6 min 21 s. The lab used 3.66 GiB, which leaves 62.6% of the memory free, and 0.47 cores, which leaves 88.3% of the CPU.

## Under the baseline load

Twelve labs got the load for 30 minutes: ten on runners, by the [`baseline`](../.github/workflows/baseline.yml) workflow, and two on the laptop. They are the runs that [the targets rest on](slos.md#what-the-targets-rest-on). Busy and stolen cores are averages over the whole 30 minutes. Stolen is the CPU time that the host gave to another machine, as far as it tells. Where several labs had the same processor, the lowest and the highest are given. "-" means that no lab was measured at rest on that processor.

| Processor | Labs | Busy cores at rest | Busy cores under load | In the busiest minute | Stolen | Memory free, at the least |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| AMD EPYC 9V74 (Azure) | 2 | - | 0.56–0.61 | 0.60–0.67 | 0.00 | 11.0–11.1 GiB |
| Intel Xeon 6975P-C (AWS) | 1 | 0.32–0.34 | 0.44 | 0.49 | 0.00 | 10.8 GiB |
| Intel Xeon Platinum 8573C (Azure) | 2 | - | 0.59–0.62 | 0.61–0.64 | 0.00 | 11.0 GiB |
| Neoverse-N2 (Azure) | 5 | 0.41–0.42 | 0.53–0.70 | 0.56–0.67, once 1.86 | 0.00 | 11.1 GiB |
| Apple M5, the laptop | 2 | 0.47 | 0.52 | 0.56–0.64 | 0.00 | 5.7–5.8 GiB |

- **On a runner, the load generator is in these numbers.** k6 runs next to the lab there, on the same four CPUs. On the laptop it runs outside of Docker's machine, so it isn't in them. In an earlier run there, it took 3% of a core and up to 290 MB of memory.
- **On the laptop, don't subtract the lab at rest from the lab under load.** At rest, it took anything from 0.30 to 0.57 cores there on 24 and 25 December, and nobody knows why. This load makes less of a difference than that. What it costs is in [the containers' own counters](#who-uses-it).

**So with the load running, a runner still had at least 2.1 cores and 10.8 GiB of memory for faults.** The 2.1 cores come from one lab alone, `arm64-3`: its databases used about eight times their usual CPU time for two minutes, for the same work, and less extra in a few shorter bumps. Nobody knows why, and every promise was kept. The nine others never had less than 3.3 cores left. The 30% and the 20% don't apply here, as they are for a lab at rest.

## Who uses it

On GitHub's runners:

| Namespace | Memory at rest | Memory under load | CPU cores at rest | CPU cores under load |
| --- | ---: | ---: | ---: | ---: |
| `kube-system` | 1,019–1,103 MiB | 997–1,059 MiB | 0.063–0.093 | 0.066–0.086 |
| `monitoring` | 958–983 MiB | 989–1,038 MiB | 0.081–0.119 | 0.084–0.107 |
| `app`, with its database | 208–212 MiB | 258–286 MiB | 0.054–0.093 | 0.133–0.275 |
| `gateway` | 54–56 MiB | 117–119 MiB | 0.001–0.002 | 0.023–0.034 |
| `cnpg-system` | 38–39 MiB | 38–42 MiB | 0.002–0.004 | 0.002–0.003 |
| `local-path-storage` | 8–9 MiB | 8 MiB | under 0.001 | under 0.001 |
| **All containers** | **2,302–2,398 MiB** | **2,431–2,532 MiB** | **0.203–0.310** | **0.307–0.488** |

The highest CPU numbers under load, 0.275 and 0.488, are those of `arm64-3`. The nine others came to 0.197 and 0.418 at most.

On the laptop:

| Namespace | Memory at rest | Memory under load | CPU cores at rest | CPU cores under load |
| --- | ---: | ---: | ---: | ---: |
| `kube-system` | 1,080 MiB | 1,056–1,060 MiB | 0.082 | 0.061–0.062 |
| `monitoring` | 1,067 MiB | 1,073–1,074 MiB | 0.112 | 0.093–0.098 |
| `app`, with its database | 211 MiB | 299–311 MiB | 0.047 | 0.104–0.107 |
| `gateway` | 71 MiB | 129–131 MiB | 0.003 | 0.020 |
| `cnpg-system` | 49 MiB | 47–48 MiB | 0.003 | 0.003 |
| `local-path-storage` | 11 MiB | 12–13 MiB | 0.001 | 0.001 |
| **All containers** | **2,489 MiB** | **2,620–2,634 MiB** | **0.248** | **0.285–0.286** |

These are averages too, under load over the last 29 minutes: without the first, in which everything warms up. The rest is outside the containers: the kernel, the kubelets, containerd and Docker, and under load on a runner also k6. Nothing here can tell these apart.

At rest, Kubernetes and the monitoring take 86 to 87% of the containers' memory, and the services with their database 9%: most of the lab is there to run the system and to watch it. The load shows in `app` and `gateway`. In the first, most of it is the database, whose larger pod took up to 197 MiB. In the second it is k6's 840 open connections: each of the gateway's two pods took up to 74 MiB.

On disk, the four nodes hold about 8 GB at rest, the image caches 1 GB and the lab's registry 0.1 GB. The runners still had 78 to 101 GB free, so nothing has to be deleted from them first.

## Where the time of `make up` goes

| Part | On a runner | On the laptop, full caches |
| --- | ---: | ---: |
| Cluster, registry and caches | 52–59 s | 32 s |
| Metrics, alerts and logs | 112–137 s | 116 s |
| Gateway | 61–86 s | 82 s |
| Database | 68–92 s | 84 s |
| Building and deploying the services | 130–158 s | 66 s |

Between 43 and 66% of it is waiting, mostly for Prometheus to find each new part and scrape it, and for Postgres and Loki to be ready. A faster machine would hardly shorten that. The longest piece of work is building the images, 73 to 134 seconds on a runner.

It can take longer. On 24 December 2026, a Helm chart that usually takes a few seconds took two minutes to arrive: every new lab depends on other people's registries.

## Reading these numbers

- **Don't compare one run with one other.** Under the same load, two runners with the same processor (Neoverse-N2) had 0.53 and 0.63 busy cores, not counting `arm64-3`. Memory is steadier: at rest, all six runners are within 3%.
- **Look at the processor first.** GitHub gives out several models under one label, from two clouds, and a busy core of one isn't worth a busy core of another. `budget.json` and `run.json` record which one it was.
- **It fits, but nobody knows how much more would.** 40 requests a second is what the lab got, not the most that it can take.

To measure again, start the `smoke` workflow three times or more from the Actions tab, or with `gh workflow run smoke.yml`, and `baseline` once, which makes ten labs. On a laptop: `make down && make up && make budget`, then `make baseline`.

Each baseline run's page has the busy and the stolen cores and the least free memory, and [`make judge-baselines`](running.md#kept-runs-side-by-side) puts the cores of several runs side by side. The rest comes from [its recording](running.md#what-prometheus-measured-kept): `make open-baseline RUN=evidence/<run>`, and there, for the moment when the traffic ended:

```promql
sum by (namespace) (rate(container_cpu_usage_seconds_total{container!=""}[29m]))
sum by (namespace) (avg_over_time(container_memory_working_set_bytes{container!=""}[29m]))
```
