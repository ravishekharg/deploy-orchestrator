# deploy-orchestrator: architecture

## 1. Context

Teams that release dozens of microservices together hit the same questions every time:
- In what order must things go?
- What can go in parallel?
- How long will the release take?
- If one service breaks, what else is affected?

Usually the answer lives in someone's head or in a hand-written list of waves, which drifts from reality. `orch` derives it from the dependency graph itself, either declared in `services.yaml` or inferred from the Kubernetes manifests. It answers those questions with standard graph algorithms, then performs the release in that order.

```mermaid
flowchart LR
  subgraph inputs
    sy["services.yaml<br/>(declared)"]
    km["Kubernetes manifests<br/>(env, args, annotations)"]
  end
  sy --> G["Graph<br/>deps + durations"]
  km -- "k8s.infer_graph" --> G
  G --> check["check<br/>Tarjan SCC: cycles"]
  G --> plan["plan<br/>waves, critical path,<br/>list schedule, Gantt"]
  G --> impact["impact<br/>BFS on reversed graph"]
  G --> argocd["argocd<br/>sync-wave annotations"]
  G --> matrix["matrix<br/>CI job fan-out"]
  G --> deploy["deploy<br/>waves | dag executor"]
  deploy --> K8s[("Kubernetes<br/>kubectl apply + rollout status")]
```

## 2. Components

| Module | Responsibility |
|---|---|
| `orch/graph.py` | The `Graph` (service → dependencies, deploy-time estimates) and every algorithm on it. Pure Python, no I/O. |
| `orch/k8s.py` | Infers the graph from manifests, annotates Argo CD sync waves, and runs the two deploy strategies through `kubectl`. |
| `orch/execute.py` | The dependency-driven executor (`run_dag`): a thread pool with N slots, a priority queue of ready services, and failure containment. It knows nothing about Kubernetes, because the deploy action is passed in, which is what makes it property-testable. |
| `orch/report.py` | Markdown release plan with a Mermaid Gantt chart. |
| `orch/generate.py` | A reproducible sample estate: 30 services, 50 edges, with manifests whose init containers really wait for their dependencies. |
| `orch/cli.py` | The `orch` command. |

## 3. Graph model and inference

An edge `A → B` means **A depends on B**: B must be Ready before A starts.

Inference from manifests (`k8s.infer_graph`):
- A workload depends on another when one of its env values, args or commands mentions that Service's DNS name in any form: `payments`, `payments.shop`, `payments.shop.svc.cluster.local`, with or without a scheme or port.
- `orch/depends-on: "a,b"` adds dependencies that the code can't show, such as a queue consumer.
- `orch/deploy-seconds` sets the duration estimate.
- Only edges to workloads in the same set are kept, so external hosts are ignored.

Inference round-trips: the generated estate's declared graph is recovered exactly from its YAML (tested).

## 4. Algorithms

| Question | Algorithm | Cost | Notes |
|---|---|---|---|
| Cycles | Tarjan's SCC, iterative | O(V+E) | Iterative so deep graphs don't hit Python's recursion limit. Each non-trivial SCC is reported with a concrete cycle path. |
| Order and waves | Kahn's algorithm by levels | O(V+E) | Wave = the longest dependency chain to the node, so every service sits in the earliest wave possible. |
| Fastest release, unlimited slots | Critical path: DP over topological order | O(V+E) | `finish[n] = duration[n] + max(finish[deps])`. |
| Fastest release, N slots | List scheduling with priority = upward rank | O((V+E) log V) | Upward rank = the longest remaining chain to the end of the release. Ready services wait in a max-heap, running ones in a min-heap of finish times. Scheduling with N slots is NP-hard in general; this heuristic is checked against the lower bound `max(critical path, total work / N)`. |
| Blast radius | BFS on the reversed graph | O(V+E) | What must be retested and redeployed after a change. |
| Redundant edges | Transitive reduction via reachability sets | O(V·(V+E)) | Edges removable without changing the order (10 found in the sample estate). |

## 5. Deploy strategies

### Waves (`--strategy waves`, the default)
Apply wave *k*, wait for every rollout in it in parallel, then start wave *k+1*. It's simple and matches Argo CD sync waves, but every service waits for the **slowest service of the previous wave**, even when its own dependencies were Ready long before.

### Dependency-driven (`--strategy dag`)

```mermaid
sequenceDiagram
  participant E as run_dag
  participant Q as ready heap (by upward rank)
  participant P as thread pool (N slots)
  participant K as kubectl
  E->>Q: services with no dependencies
  loop until nothing ready or running
    E->>P: start the highest-rank ready services, up to N
    P->>K: apply, then rollout status --timeout
    K-->>P: Ready / failed
    P-->>E: first completed
    alt success
      E->>Q: dependents whose dependencies are now all Ready
    else failure
      E->>E: mark every transitive dependent "skipped (blocked by X)"
      opt --rollback
        P->>K: rollout undo (if there is a previous revision)
      end
    end
  end
```

- **Guarantees:**
  - A service starts only after all of its dependencies succeeded.
  - Never more than N deploys run at once.
  - A failure skips **exactly** its transitive dependents, and independent branches carry on.
  - A cycle is rejected before anything is deployed.
  - All of this is property-tested on random graphs against brute-force reachability.
- **Why the same priority as the planner:** the real run then follows the plan's schedule, so the plan's predicted time is a fair estimate of the real one.
- **Rollback:** `kubectl rollout undo` returns the Deployment to its previous ReplicaSet. With the default rolling update (`maxUnavailable` 0 for one replica), the old pod never stopped serving, so a bad image costs a timeout, not an outage. A first deploy has no previous revision, and the result says so (`"no previous revision"`) instead of claiming a rollback.
- **Exit code** is 1 if anything failed, so CI marks the release red. `failure-result.json` lists what failed, what was skipped and why.

## 6. Integrations

- **Argo CD:** `orch argocd` writes `argocd.argoproj.io/sync-wave` on each workload and its Service, so GitOps syncs in dependency order without a hand-kept list.
- **CI fan-out:** `orch matrix` emits one job list per wave, which GitHub Actions uses as a matrix. The repository's own CI uses it.
- **CI gate:** `orch check` exits 1 and prints the cycle, so a pull request that adds a cycle fails.

## 7. Failure modes and limits

| Situation | Behaviour |
|---|---|
| A cycle in the input | `check`, `plan` and `deploy` refuse it and print the cycle path. Nothing is deployed. |
| A rollout hangs (bad image, failing probe) | `rollout status --timeout` fails, and the dependents are skipped. With `--rollback`, the service is undone. |
| A wrong duration estimate | Only the plan's predicted time is wrong. Correctness never depends on durations, only ordering does. |
| Hidden dependencies (shared database, queues) | Not inferable from the manifests: declare them with `orch/depends-on`. |
| `orch` itself is interrupted mid-release | Re-running is safe: `kubectl apply` is idempotent, and finished rollouts return immediately. |
| Very large estates | The algorithms are linear or near-linear, except redundant-edge detection (O(V·(V+E))), which is fine for hundreds of services. |

## 8. Testing

| Level | What it proves |
|---|---|
| Property tests (Hypothesis, random DAGs and digraphs) | Tarjan's SCCs equal mutual reachability; waves respect every edge and are earliest-possible; the critical path equals exhaustive enumeration; the schedule respects slots and dependencies and sits within its bounds; the blast radius equals reverse reachability; removing redundant edges keeps the same order; the dag executor's ordering, slot limit and exact failure containment |
| Unit | Inference from env, args and annotations; Argo CD annotations; CLI commands; cycle rejection |
| End to end on kind (CI, every push) | 30 real services whose init containers block until their dependencies answer over HTTP. Waves vs everything at once vs dag; then a broken release of `payments`: it fails, it is rolled back, exactly its 4 dependents are skipped, and the previous version keeps serving |

## 9. Results

See the README for the latest CI numbers. On 2026-11-01 the 30-service kind estate deployed in 18.8 s with `--strategy dag`, 27.0 s with waves and 20.0 s all at once (21 of 30 pods blocked waiting); a broken `payments` release failed alone, was rolled back, and skipped exactly its 4 dependents. The release plan for the sample estate: one at a time 42m54s, plain waves 9m19s, list scheduling with 6 slots 8m48s, lower bound 8m09s.

## 10. Next steps

- Helm releases as graph nodes (chart dependencies plus the values that name other services).
- Canary per service inside the dag run, using Argo Rollouts analysis instead of plain `rollout status`.
- Feed real deploy durations from past runs back into the estimates, for better schedules over time.
