"""Run a release as a dependency graph instead of in waves.

A wave barrier makes every service in wave k+1 wait for the slowest service in wave k, even when its own
dependencies were Ready long ago. `run_dag` starts each service the moment all of its dependencies have
succeeded, with at most `workers` deploys at once, picking the service with the longest remaining chain first
(the same priority the planner uses, so the real run follows the plan).

Failures are contained: when a deploy fails, every service that (transitively) depends on it is skipped, and
everything else carries on. The result says which services failed, which were skipped, and because of what.
"""
from __future__ import annotations

import concurrent.futures as cf
import heapq
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from orch.graph import Graph


@dataclass
class Outcome:
    status: str                                   # "ok" | "failed" | "skipped"
    start: float | None = None                    # seconds since the release started
    end: float | None = None
    error: str = ""
    blocked_by: list[str] = field(default_factory=list)   # failed dependencies (skipped services only)


def run_dag(g: Graph, deploy: Callable[[str], None], workers: int = 6,
            clock: Callable[[], float] = time.monotonic) -> dict[str, Outcome]:
    """Deploy every service of `g` with `deploy(name)`; an exception from it means that deploy failed.

    Guarantees: a service starts only after all its dependencies succeeded; never more than `workers` run at once;
    a failure skips exactly the services that depend on it, transitively.
    """
    if workers < 1:
        raise ValueError("workers must be >= 1")
    order = g.topological_order()                  # raises CycleError before anything is deployed
    rank = g.upward_rank()
    rev = g.dependents()
    waiting = {n: len(ds) for n, ds in g.deps.items()}
    ready = [(-rank[n], n) for n in order if waiting[n] == 0]
    heapq.heapify(ready)
    out: dict[str, Outcome] = {}
    t0 = clock()

    def run(name: str) -> None:
        out[name].start = round(clock() - t0, 2)
        deploy(name)

    def skip_dependents(failed: str) -> None:
        stack = [failed]
        while stack:
            for m in rev[stack.pop()]:
                o = out.setdefault(m, Outcome("skipped"))
                if o.status == "skipped" and failed not in o.blocked_by:
                    o.blocked_by.append(failed)
                    stack.append(m)

    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        running: dict[cf.Future, str] = {}
        while ready or running:
            while ready and len(running) < workers:
                _, n = heapq.heappop(ready)
                if n in out:                       # skipped because a dependency failed
                    continue
                out[n] = Outcome("running")
                running[pool.submit(run, n)] = n
            if not running:
                break
            done, _ = cf.wait(running, return_when=cf.FIRST_COMPLETED)
            for f in done:
                n = running.pop(f)
                o = out[n]
                o.end = round(clock() - t0, 2)
                if f.exception() is None:
                    o.status = "ok"
                    for m in rev[n]:
                        waiting[m] -= 1
                        if waiting[m] == 0 and m not in out:
                            heapq.heappush(ready, (-rank[m], m))
                else:
                    o.status, o.error = "failed", str(f.exception())[:500]
                    skip_dependents(n)
    for o in out.values():
        o.blocked_by.sort()
    return out


def summary(out: dict[str, Outcome]) -> dict:
    by = {s: sorted(n for n, o in out.items() if o.status == s) for s in ("ok", "failed", "skipped")}
    ends = [o.end for o in out.values() if o.end is not None]
    return {"total_seconds": max(ends, default=0.0), "ok": len(by["ok"]), "failed": by["failed"],
            "skipped": by["skipped"]}
