# deploy-orchestrator: code walkthrough

How to explain this project in an interview, from a 30-second summary down to individual lines. Read it next to
the code; [architecture.md](architecture.md) has the diagrams and design trade-offs.

## 1. The 30-second version

> "Teams that release 30+ microservices together always ask the same things: what order, what in parallel, how
> long, and what breaks if one service fails. I built `orch`, a Python CLI that builds the dependency graph,
> either declared or inferred from the Kubernetes manifests, and answers those with standard graph algorithms:
> Tarjan for cycles, Kahn for deploy waves, critical path and list scheduling for timing, BFS for blast radius.
> Then it actually deploys in that order. On a 30-service estate in kind, dependency-driven deploys were 30%
> faster than waves, and a broken service only skipped its own 4 dependents instead of failing the release."

## 2. File map (read in this order)

| File | Lines | What it does | Talk about it as |
|---|---|---|---|
| `orch/graph.py` | ~270 | The `Graph` and all algorithms. Pure Python, no I/O | "the brain" |
| `orch/execute.py` | ~110 | `run_dag`: real deploys on a thread pool, failure containment | "the engine" |
| `orch/k8s.py` | ~125 | Infer the graph from YAML; deploy with kubectl (waves or dag) | "the Kubernetes adapter" |
| `orch/cli.py` | ~125 | `orch plan / check / impact / argocd / matrix / deploy / generate` | "the entry point" |
| `orch/report.py` | ~40 | Markdown plan + Mermaid Gantt chart | |
| `orch/generate.py` | ~65 | Reproducible 30-service sample estate with init containers that really wait | "the test fixture" |
| `tests/` | 20 tests | Unit tests + **property tests** (Hypothesis) on random graphs | |
| `e2e/run.sh` | | kind cluster: waves vs big bang vs dag, plus a deliberately broken release | |

## 3. One request traced through the code: `orch deploy estate/k8s --strategy dag`

1. **`cli.main`** parses the arguments and calls `k8s.load_docs` → `k8s.infer_graph`.
2. **`infer_graph`** reads every Deployment/StatefulSet, scans env values, args and commands for hostnames with the
   `HOST` regex, and keeps the ones that are other workloads → `Graph.add(name, deps, duration)`.
3. **`k8s.deploy_dag`** defines a `deploy(svc)` closure (`kubectl apply` + `kubectl rollout status --timeout`,
   optionally `rollout undo`) and hands it to **`execute.run_dag`**.
4. **`run_dag`**:
   - `topological_order()` first. This raises `CycleError` *before anything is deployed* if there's a cycle.
   - `upward_rank()` gives each service its priority (longest remaining chain).
   - The main loop: fill free slots from the `ready` heap → `cf.wait(FIRST_COMPLETED)` → on success, unblock
     dependents; on failure, `skip_dependents` marks the whole downstream "skipped, blocked by X".
5. Back in the CLI: the result is written to JSON, and the **exit code is 1 if anything failed** (CI goes red).

Key design point to say out loud: *`run_dag` takes the deploy action as a function argument*. That's why it can be
tested with fake deploys (property tests on random graphs) and used with real `kubectl` unchanged.

## 4. Deep dives (pick one when asked "explain the most interesting part")

### a) Cycle detection: Tarjan's strongly connected components (`graph.py`)

- DFS that numbers nodes in visit order (`index`) and tracks `low` = the smallest index reachable from the subtree
  while still on the current path.
- When `low[v] == index[v]`, v is the root of a component: pop the stack down to v. A component with more than one
  service (or a self-dependency) is a cycle.
- **Why iterative:** Python's recursion limit (~1000) would crash on a deep dependency chain. The `work` list of
  `(node, iterator)` pairs is the call stack made explicit.
- **Why Tarjan and not plain DFS colouring:** colouring says "a cycle exists". Tarjan gives *every* cycle group in
  one O(V+E) pass, so the error message names the exact services: `a -> b -> c -> a`.

### b) Deploy waves: Kahn's algorithm by levels

- In-degree = number of unfinished dependencies. Wave 0 = in-degree 0.
- "Deploying" a wave decrements its dependents' counts; anything reaching 0 joins the next wave.
- Each service lands in the **earliest possible wave** (its longest dependency chain).

### c) Scheduling with N slots: list scheduling by upward rank

- Optimal scheduling with limited slots is **NP-hard**, so I used the standard heuristic: always start the ready
  service with the **longest remaining chain** (critical path first).
- Two heaps: `ready` (max-heap by rank, via negated values) and `running` (min-heap by finish time).
- I check the heuristic against a **lower bound**: `max(critical path, total work / N)`. On the sample estate:
  8m48s vs a bound of 8m09s, so within ~8% of optimal.

### d) Failure containment (`execute.py`)

- On failure, a DFS over the *reversed* graph marks every transitive dependent `skipped` with `blocked_by`.
- Independent branches keep going. The result says exactly what failed, what was skipped, and why.
- `--rollback` runs `kubectl rollout undo`; for a first deploy it honestly reports "no previous revision".

## 5. Questions you'll likely get (with short answers)

| Question | Answer |
|---|---|
| Complexity? | Everything is O(V+E) or O((V+E) log V); redundant-edge detection is O(V·(V+E)), fine for hundreds of services. |
| Why not just Argo CD sync waves? | I generate them (`orch argocd`). But waves make every service wait for the slowest one in the previous wave; the dag strategy removes that barrier (18.8 s vs 27.0 s in CI). |
| How do you know it's correct? | Hypothesis property tests on random DAGs: order respects every edge, never more than N at once, a failure skips exactly the transitive dependents (checked against brute-force reachability). Plus e2e on kind, where init containers would hang if the order were wrong. |
| What if the inferred graph misses a dependency? | Hidden ones (shared DB, queues) can't be seen in manifests, so `orch/depends-on` annotations add them. |
| What if `orch` crashes mid-release? | Re-run it: `kubectl apply` is idempotent and finished rollouts return immediately. |
| Why threads, not asyncio? | The work is waiting on `kubectl` subprocesses (I/O-bound), and a thread pool is simplest with `concurrent.futures.wait(FIRST_COMPLETED)`. |
| What would you add next? | Read real deploy durations from past runs instead of estimates; canary/health gates per service; resume from a result file. |

## 6. Practise before the interview

1. Run the tests: `pip install -e ".[dev]" && pytest -q` (20 tests).
2. `orch generate --out /tmp/e && orch plan /tmp/e/services.yaml --workers 3`. Compare the makespan for 3 vs 6 slots.
3. Add a cycle to `services.yaml` (make `postgres` depend on `web-bff`) and run `orch check`. Read the error.
4. **Small change to make yourself:** add `orch impact --format markdown`, or make `--workers 0` mean "unlimited"
   (hint: `schedule()` with `workers = len(g.deps)`).
