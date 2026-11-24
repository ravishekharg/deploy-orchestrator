"""Dependency-graph algorithms for releasing many microservices in the right order.

An edge  A -> B  means "A depends on B": B must be deployed (and healthy) before A.

| Question                                   | Algorithm                                    | Cost        |
|--------------------------------------------|----------------------------------------------|-------------|
| Is there a dependency cycle? Which one?    | Tarjan's strongly connected components       | O(V + E)    |
| In which order / waves can we deploy?      | Kahn's topological sort, wave = longest path | O(V + E)    |
| Fastest possible release (unlimited slots) | critical path: DP over topological order     | O(V + E)    |
| Fastest release with N parallel slots      | list scheduling by longest remaining path    | O((V+E) log V) |
| What does changing X affect?               | BFS on the reversed graph (dependents)       | O(V + E)    |
| Which declared dependencies are redundant? | transitive reduction via reachability        | O(V * (V + E)) |
"""
from __future__ import annotations

import heapq
from collections import deque
from dataclasses import dataclass, field


class CycleError(ValueError):
    def __init__(self, cycles: list[list[str]]) -> None:
        self.cycles = cycles
        super().__init__("dependency cycles: " + "; ".join(" -> ".join(c + [c[0]]) for c in cycles))


@dataclass
class Graph:
    deps: dict[str, set[str]] = field(default_factory=dict)        # service -> services it depends on
    duration: dict[str, float] = field(default_factory=dict)       # estimated deploy seconds

    @classmethod
    def from_dict(cls, services: dict[str, dict]) -> Graph:
        missing = {d for spec in services.values() for d in spec.get("depends_on", [])} - set(services)
        if missing:                                  # check first: add() would silently create them
            raise ValueError(f"unknown dependencies: {sorted(missing)}")
        g = cls()
        for name, spec in services.items():
            g.add(name, spec.get("depends_on", []), float(spec.get("deploy_seconds", 60)))
        return g

    def add(self, name: str, depends_on: list[str] | set[str] = (), duration: float = 60.0) -> None:
        self.deps.setdefault(name, set()).update(depends_on)
        self.duration[name] = duration
        for d in depends_on:
            self.deps.setdefault(d, set())
            self.duration.setdefault(d, 60.0)

    @property
    def nodes(self) -> list[str]:
        return sorted(self.deps)

    def dependents(self) -> dict[str, set[str]]:
        rev: dict[str, set[str]] = {n: set() for n in self.deps}
        for n, ds in self.deps.items():
            for d in ds:
                rev[d].add(n)
        return rev

    # ---------------------------------------------------------------- cycles
    def strongly_connected_components(self) -> list[list[str]]:
        """Tarjan's algorithm, iterative (no recursion limit on big graphs).

        Idea: do a depth-first search and number nodes in visit order (`index`). `low[v]` is the smallest index
        reachable from v while staying inside the current DFS path. If low[v] == index[v], nothing below v can
        reach back above it, so v and everything pushed on the stack after it form one strongly connected
        component (SCC). Any SCC with more than one service is a dependency cycle.
        """
        index: dict[str, int] = {}          # visit order of each node
        low: dict[str, int] = {}            # lowest index reachable from the node's DFS subtree
        on_stack: set[str] = set()          # nodes still on the current DFS path (not yet assigned to an SCC)
        stack: list[str] = []
        sccs: list[list[str]] = []
        counter = 0
        for root in self.nodes:
            if root in index:
                continue
            # `work` replaces recursion: each entry is (node, iterator over its remaining dependencies),
            # so we can pause a node, descend into a child, and resume where we left off.
            work = [(root, iter(sorted(self.deps[root])))]
            index[root] = low[root] = counter
            counter += 1
            stack.append(root)
            on_stack.add(root)
            while work:
                v, it = work[-1]
                advanced = False
                for w in it:
                    if w not in index:
                        # unvisited child: number it and "recurse" into it (resume v later)
                        index[w] = low[w] = counter
                        counter += 1
                        stack.append(w)
                        on_stack.add(w)
                        work.append((w, iter(sorted(self.deps[w]))))
                        advanced = True
                        break
                    if w in on_stack:
                        # back edge to a node on the current path: v can reach upward
                        low[v] = min(low[v], index[w])
                if advanced:
                    continue
                # all children of v done: "return" from v and pass its low-link up to the parent
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[v])
                if low[v] == index[v]:
                    # v is the root of an SCC: pop the stack down to v, that set is the component
                    comp = []
                    while True:
                        w = stack.pop()
                        on_stack.discard(w)
                        comp.append(w)
                        if w == v:
                            break
                    sccs.append(sorted(comp))
        return sccs

    def cycles(self) -> list[list[str]]:
        """One concrete cycle per non-trivial SCC (or self-dependency), for a readable error."""
        out = []
        for comp in self.strongly_connected_components():
            members = set(comp)
            if len(comp) == 1 and comp[0] not in self.deps[comp[0]]:
                continue                             # a single service that doesn't depend on itself: no cycle
            # Inside an SCC every node can reach every other, so following any in-SCC edge must eventually
            # revisit a node; the path from that node back to itself is a concrete cycle to show the user.
            start, path, seen = comp[0], [comp[0]], {comp[0]}
            node = start
            while True:                              # walk inside the SCC until we return to a visited node
                nxt = min(d for d in self.deps[node] if d in members)
                if nxt in seen:
                    out.append(path[path.index(nxt):])
                    break
                path.append(nxt)
                seen.add(nxt)
                node = nxt
        return out

    # ---------------------------------------------------------------- ordering
    def waves(self) -> list[list[str]]:
        """Kahn's algorithm by levels: wave k holds services whose longest dependency chain has length k."""
        cyc = self.cycles()
        if cyc:
            raise CycleError(cyc)                    # a cycle has no valid order; fail with the exact cycle
        indeg = {n: len(ds) for n, ds in self.deps.items()}   # dependencies not yet deployed
        rev = self.dependents()
        current = sorted(n for n, d in indeg.items() if d == 0)  # wave 0: services with no dependencies
        out = []
        while current:
            out.append(current)
            nxt = []
            for n in current:
                # "deploy" n: each service that depends on n has one dependency fewer outstanding
                for m in rev[n]:
                    indeg[m] -= 1
                    if indeg[m] == 0:                # all of m's dependencies are in earlier waves
                        nxt.append(m)
            current = sorted(nxt)                    # sorted so the plan is deterministic run to run
        return out

    def topological_order(self) -> list[str]:
        return [n for w in self.waves() for n in w]

    def critical_path(self) -> tuple[float, list[str]]:
        """Longest duration-weighted chain = minimum release time with unlimited parallel deploys."""
        # Dynamic programming in topological order: when we reach n, every dependency's earliest finish time is
        # already known. n can start when its LAST dependency finishes; remember which one that was (`prev`).
        finish: dict[str, float] = {}
        prev: dict[str, str | None] = {}
        for n in self.topological_order():
            start, p = 0.0, None
            for d in self.deps[n]:
                if finish[d] > start:
                    start, p = finish[d], d
            finish[n] = start + self.duration[n]
            prev[n] = p
        # The service that finishes last ends the release; walking `prev` back from it gives the critical path.
        end = max(finish, key=lambda n: (finish[n], n))
        path = [end]
        while prev[path[-1]] is not None:
            path.append(prev[path[-1]])
        return finish[end], path[::-1]

    def wave_makespan(self) -> float:
        """Release time when each wave waits for its slowest member (what plain sync waves do)."""
        return sum(max(self.duration[n] for n in w) for w in self.waves())

    def schedule(self, workers: int) -> tuple[float, dict[str, tuple[float, float]]]:
        """List scheduling with `workers` parallel deploy slots.

        Priority = length of the longest remaining chain from the service to the end of the release
        ("upward rank"): services on the critical path go first. Ready services wait in a max-heap,
        running deploys in a min-heap of finish times.
        """
        if workers < 1:
            raise ValueError("workers must be >= 1")
        order = self.topological_order()
        rev = self.dependents()
        rank = self.upward_rank()
        remaining = {n: len(ds) for n, ds in self.deps.items()}   # unfinished dependencies per service
        # heapq is a min-heap, so the rank is negated to pop the highest-priority (longest chain) service first
        ready = [(-rank[n], n) for n in order if remaining[n] == 0]
        heapq.heapify(ready)
        running: list[tuple[float, str]] = []      # (finish time, service): the earliest finisher is on top
        times: dict[str, tuple[float, float]] = {}
        now = 0.0                                  # simulated clock: jumps from one finish event to the next
        while ready or running:
            # 1. fill every free slot with the most critical ready service
            while ready and len(running) < workers:
                _, n = heapq.heappop(ready)
                times[n] = (now, now + self.duration[n])
                heapq.heappush(running, (now + self.duration[n], n))
            # 2. advance time to the next deploy that finishes
            now, done = heapq.heappop(running)
            finished = [done]
            while running and running[0][0] == now:      # everything finishing at the same instant
                finished.append(heapq.heappop(running)[1])
            # 3. finished services unblock their dependents; any with no unfinished dependency becomes ready
            for f in finished:
                for m in rev[f]:
                    remaining[m] -= 1
                    if remaining[m] == 0:
                        heapq.heappush(ready, (-rank[m], m))
        return max(e for _, e in times.values()), times   # makespan = when the last deploy finishes

    def upward_rank(self) -> dict[str, float]:
        """Longest duration-weighted chain from each service to the end of the release (itself included)."""
        rev = self.dependents()
        rank: dict[str, float] = {}
        # Reverse topological order visits dependents before the services they depend on, so each rank[m]
        # is ready when we need it: rank = own duration + the longest chain of anything waiting on us.
        for n in reversed(self.topological_order()):
            rank[n] = self.duration[n] + max((rank[m] for m in rev[n]), default=0.0)
        return rank

    def lower_bound(self, workers: int) -> float:
        """No schedule can beat this: it is at least the critical path (dependencies force that chain to run in
        sequence) and at least the total work divided by the number of slots (slots can't do more than that)."""
        return max(self.critical_path()[0], sum(self.duration.values()) / workers)

    # ---------------------------------------------------------------- impact
    def blast_radius(self, changed: list[str]) -> list[str]:
        """Every service that (transitively) depends on a changed one, in BFS order by distance."""
        # BFS over the REVERSED edges: from a changed service, step to everything that depends on it, then to
        # what depends on those, and so on. The queue gives nearest-first order; `seen` stops revisits.
        rev = self.dependents()
        seen = set(changed)
        q = deque(changed)
        out = []
        while q:
            n = q.popleft()
            for m in sorted(rev[n]):
                if m not in seen:
                    seen.add(m)
                    out.append(m)
                    q.append(m)
        return out

    def redundant_edges(self) -> list[tuple[str, str]]:
        """Edges A->B where A also reaches B through another dependency (removable without changing order)."""
        # reach[n] = everything n depends on, directly or indirectly. Built in topological order, so the sets of
        # n's dependencies are complete when n is processed: reach[n] = union of (d + reach[d]) over n's deps.
        reach: dict[str, set[str]] = {}
        for n in self.topological_order():
            r: set[str] = set()
            for d in self.deps[n]:
                r |= {d} | reach[d]
            reach[n] = r
        out = []
        # A -> B is redundant when another direct dependency C of A already reaches B: the order is unchanged
        # without the edge (e.g. orders -> auth is implied by orders -> payments -> auth).
        for a, ds in self.deps.items():
            for b in ds:
                if any(b in reach[c] for c in ds if c != b):
                    out.append((a, b))
        return sorted(out)
