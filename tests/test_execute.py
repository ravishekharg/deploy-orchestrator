import threading
import time

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from test_graph import dags, g_from, reach

from orch.execute import run_dag, summary
from orch.graph import CycleError


class Recorder:
    """A fake deploy: checks ordering and concurrency as it runs, fails the services it is told to."""

    def __init__(self, g, fail=(), seconds=0.002):
        self.g, self.fail, self.seconds = g, set(fail), seconds
        self.lock = threading.Lock()
        self.done: set[str] = set()
        self.started: list[str] = []
        self.running = self.peak = 0
        self.violations: list[str] = []

    def __call__(self, name):
        with self.lock:
            missing = self.g.deps[name] - self.done
            if missing:
                self.violations.append(f"{name} started before {sorted(missing)}")
            self.started.append(name)
            self.running += 1
            self.peak = max(self.peak, self.running)
        time.sleep(self.seconds)
        with self.lock:
            self.running -= 1
            if name in self.fail:
                raise RuntimeError(f"{name} failed its rollout")
            self.done.add(name)


@settings(max_examples=60, deadline=None)
@given(dags(), st.integers(1, 4))
def test_every_service_waits_for_its_dependencies_and_slots_are_respected(g, workers):
    rec = Recorder(g)
    out = run_dag(g, rec, workers)
    assert rec.violations == []
    assert rec.peak <= workers
    assert {n for n, o in out.items() if o.status == "ok"} == set(g.deps)
    assert sorted(rec.started) == sorted(g.deps)              # each deployed exactly once


@settings(max_examples=60, deadline=None)
@given(st.data())
def test_a_failure_skips_exactly_its_dependents(data):
    g = data.draw(dags())
    fail = set(data.draw(st.lists(st.sampled_from(sorted(g.deps)), max_size=3)))
    out = run_dag(g, Recorder(g, fail), workers=3)
    r = reach(g)                                               # r[n] = everything n depends on, transitively
    blocked = {n for n in g.deps if r[n] & fail}               # depends on a failing service somewhere
    assert {n for n, o in out.items() if o.status == "skipped"} == blocked
    assert {n for n, o in out.items() if o.status == "failed"} == fail - blocked
    assert {n for n, o in out.items() if o.status == "ok"} == set(g.deps) - fail - blocked
    for n in blocked:                                          # the reason names a failed dependency it reaches
        assert out[n].blocked_by and set(out[n].blocked_by) <= (r[n] & fail)


def test_dag_does_not_wait_for_an_unrelated_slow_service():
    # waves: [db, cache] then [api]; api only needs cache, so it shouldn't wait for slow db
    g = g_from({"db": [], "cache": [], "api": ["cache"]})
    slow = {"db": 0.4, "cache": 0.05, "api": 0.05}
    out = run_dag(g, lambda n: time.sleep(slow[n]), workers=3)
    assert out["api"].start < out["db"].end - 0.2
    assert summary(out)["total_seconds"] < 0.55                # waves would take db + api = 0.45 at best


def test_cycle_is_rejected_before_anything_is_deployed():
    g = g_from({"a": ["b"], "b": ["a"]})
    called = []
    with pytest.raises(CycleError):
        run_dag(g, called.append)
    assert called == []


def test_summary_lists_failed_and_skipped():
    g = g_from({"db": [], "api": ["db"], "web": ["api"], "docs": []})
    out = run_dag(g, Recorder(g, fail={"db"}), workers=2)
    s = summary(out)
    assert s["failed"] == ["db"] and s["skipped"] == ["api", "web"] and s["ok"] == 1
    assert out["web"].blocked_by == ["db"]
