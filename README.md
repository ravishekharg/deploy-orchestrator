# deploy-orchestrator

`orch` turns a microservice estate into a **safe, fast release plan** using graph algorithms, then deploys it to
Kubernetes in that order. It answers the questions every team releasing dozens of services runs into:
*Is there a circular dependency? What can go in parallel? What is the fastest possible release? If I change
`payments`, what else must be retested?*

The dependency graph comes from a `services.yaml` or is **inferred from Kubernetes manifests** (env vars and args
that reference another Service's DNS name, plus `orch/depends-on` annotations).

| Question | Algorithm | Complexity |
|---|---|---|
| Circular dependencies, and the exact cycle | **Tarjan's strongly connected components** (iterative) | O(V + E) |
| Deploy order and parallel waves | **Kahn's topological sort** by levels (wave = longest dependency chain) | O(V + E) |
| Fastest possible release | **critical path**: dynamic programming over the topological order | O(V + E) |
| Fastest release with N parallel deploy slots | **list scheduling**, priority = longest remaining path (max-heap of ready services, min-heap of running ones) | O((V + E) log V) |
| What does a change affect? | **BFS on the reversed graph** (blast radius) | O(V + E) |
| Which declared dependencies are redundant? | **transitive reduction** via reachability sets | O(V·(V + E)) |

## Results

Measured in CI (GitHub-hosted `ubuntu-24.04`, kind with 1 control plane + 2 workers; every run repeats it).

**Release plan for the sample estate** (30 services, 50 dependencies, deploy times 30–240 s):

| Strategy | Release time |
|---|---|
| One service at a time | 42m54s |
| Plain sync waves (each wave waits for its slowest service) | 9m19s |
| **Critical-path list scheduling, 6 parallel slots** | **8m48s** |
| Lower bound for 6 slots | 8m09s |

The plan also flagged 10 declared dependencies that are already implied by others (e.g. `orders -> auth` when
`orders` already reaches `auth` through another service). Full report with Gantt chart:
[`examples/release-plan.md`](examples/release-plan.md).

**Real deployment on Kubernetes:** 30 services whose init containers block until every dependency answers over
HTTP.

CI run of 2026-11-01 (all three in separate namespaces of the same cluster):

| | Total time | Pods that had to wait for a dependency | Longest wait | Pod time spent blocked |
|---|---|---|---|---|
| **`orch deploy --strategy dag`** (no wave barrier, 6 slots, critical path first) | **18.8 s** | **0 of 30** | 1 s | — |
| `orch deploy` (5 waves, rollouts in parallel within a wave) | 27.0 s | 0 of 30 | 1 s | — |
| Everything applied at once | 20.0 s | 21 of 30 | 14 s | 164 s |

The dependency-driven run was the fastest and still kept every pod from waiting: it is 30% faster than waves
because no service waits for an unrelated slow one in the previous wave. (An earlier run measured waves at 41 s and
big bang at 48 s with 24 pods waiting; shared CI runners vary, the ordering of the three doesn't.) With real
services the big-bang penalty is larger: a pod that starts before its database usually crash-loops and backs off
instead of waiting politely.

**A broken release, contained:** the same estate redeployed with `payments` pointing at an image that doesn't
exist, `--strategy dag --rollback --timeout 45`:

| | Result |
|---|---|
| Failed | `payments` only (rollout timed out) |
| Skipped, because they depend on it | `orders`, `recommendations`, `returns`, `reviews`: exactly its blast radius |
| Everything else | applied (25 services) |
| `payments` afterwards | rolled back (`kubectl rollout undo`), image `hashicorp/http-echo:1.0`, 1/1 Ready: the old version never stopped serving |
| Exit code | 1, with `failure-result.json` naming the failed service and why each one was skipped |

All 10 checks passed, and a cyclic `services.yaml` was rejected by `orch check`.

## Outputs

```bash
orch generate --out estate                              # sample 30-service estate (services.yaml + manifests)
orch check estate/services.yaml                         # CI gate: exit 1 and print the cycle
orch plan estate/k8s --workers 6                        # waves, critical path, schedule, Gantt chart (Markdown)
orch impact estate/services.yaml --changed postgres     # blast radius
orch argocd estate/k8s --out annotated/                 # argocd.argoproj.io/sync-wave on every workload + Service
orch matrix estate/services.yaml                        # CI matrix: one job list per wave
orch deploy estate/k8s --namespace shop                 # kubectl apply wave by wave, rollouts in parallel per wave
orch deploy estate/k8s --strategy dag --workers 6 --rollback   # no wave barrier; a failure is contained and undone
```

- **Argo CD:** the annotated manifests make Argo CD sync in dependency order (each wave must be healthy before the
  next starts).
- **CI fan-out:** the workflow builds its job matrix from `orch matrix`; the `build-wave` jobs run wave by wave.
- **Direct deploy:** `orch deploy` applies each wave and waits for all of its rollouts in parallel.
- **Dependency-driven deploy:** `orch deploy --strategy dag` drops the wave barrier. A service starts as soon as its
  own dependencies are Ready, at most N at a time, critical path first (the planner's priority). When a rollout
  fails, exactly the services that depend on it are skipped, independent branches carry on, and with `--rollback`
  the failed Deployment returns to the revision that was serving. It exits 1 and writes a JSON report of what
  failed and why the rest was skipped. Design: [`docs/architecture.md`](docs/architecture.md). Code walkthrough for explaining it: [`docs/code-walkthrough.md`](docs/code-walkthrough.md).

## Tests

- Property-based tests against **brute-force references** on random graphs: Tarjan's SCCs equal mutual
  reachability, every reported cycle is real, waves respect every edge and place each service as early as
  possible, the critical path equals the best chain found by exhaustive enumeration, the schedule never runs more
  than N deploys at once and never starts a service before its dependencies finish, and it sits between the lower
  bound and the sequential time (and is optimal when slots are unlimited). Removing the reported redundant edges
  leaves reachability and waves unchanged.
- Manifest inference round-trips: the generated estate's declared dependencies are recovered exactly from its
  Kubernetes YAML.
- **End to end on kind:** 30 real services (each with init containers that wait until its dependencies answer
  over HTTP) deployed by `orch deploy`, then the same estate applied all at once in another namespace for
  comparison, then again with `--strategy dag`. Then a broken release of `payments` (an image that doesn't
  exist): it must fail, be rolled back to the version that was serving, and skip exactly its 4 dependents. A
  cyclic input must fail the gate.
- The dag executor is property-tested on random graphs: no service starts before its dependencies, never more than
  N at once, and any set of failures skips exactly their transitive dependents.
