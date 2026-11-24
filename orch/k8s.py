"""Kubernetes side: infer the dependency graph from manifests, annotate Argo CD sync waves, deploy wave by wave.

Inference: a workload depends on another service when its container env values or args mention that Service's
DNS name (`payments`, `payments.shop`, `payments.shop.svc.cluster.local`, with or without scheme/port).
Annotations override or add:  orch/depends-on: "a,b"   orch/deploy-seconds: "90"
"""
from __future__ import annotations

import concurrent.futures as cf
import pathlib
import re
import subprocess
import time
from collections.abc import Iterable

import yaml

from orch import execute
from orch.graph import Graph

WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet"}
# A DNS-label-shaped hostname: group 1 is the first label (the Service name), optionally followed by
# ".namespace.svc.cluster.local"-style labels and a ":port". The lookbehind stops matches in the middle of a word,
# so "my-payments" doesn't match "payments".
HOST = re.compile(r"(?<![\w.-])([a-z0-9]([-a-z0-9]*[a-z0-9])?)(?:\.[a-z0-9-]+)*(?::\d+)?")


def load_docs(paths: Iterable[pathlib.Path]) -> list[dict]:
    docs = []
    for p in paths:
        files = sorted(p.rglob("*.yaml")) + sorted(p.rglob("*.yml")) if p.is_dir() else [p]
        for f in files:
            docs += [d for d in yaml.safe_load_all(f.read_text(encoding="utf-8")) if d]
    return docs


def _strings(container: dict) -> list[str]:
    out = [e.get("value", "") for e in container.get("env", []) or [] if isinstance(e.get("value"), str)]
    return out + [a for a in (container.get("args") or []) + (container.get("command") or []) if isinstance(a, str)]


def infer_graph(docs: list[dict]) -> Graph:
    workloads = {d["metadata"]["name"]: d for d in docs if d.get("kind") in WORKLOADS}
    services = {d["metadata"]["name"] for d in docs if d.get("kind") == "Service"}
    known = services | set(workloads)
    g = Graph()
    for name, w in workloads.items():
        ann = w["metadata"].get("annotations") or {}
        deps: set[str] = {x.strip() for x in ann.get("orch/depends-on", "").split(",") if x.strip()}
        spec = w["spec"]["template"]["spec"]
        for c in (spec.get("containers") or []) + (spec.get("initContainers") or []):
            for s in _strings(c):
                # strip "http://" etc. so the host is at the start, then keep only hosts that are real
                # Services/workloads in these manifests (random words in args are ignored)
                for m in HOST.finditer(s.split("://", 1)[-1]):
                    host = m.group(1)
                    if host in known and host != name:
                        deps.add(host)
        # keep only dependencies we can deploy ourselves (an external Service has no workload to order)
        g.add(name, deps & set(workloads), float(ann.get("orch/deploy-seconds", 60)))
    return g


def annotate_sync_waves(docs: list[dict], g: Graph) -> list[dict]:
    """Copy of the manifests with argocd.argoproj.io/sync-wave on every workload and its Service."""
    wave_of = {n: i for i, w in enumerate(g.waves()) for n in w}
    out = []
    for d in docs:
        d = yaml.safe_load(yaml.safe_dump(d))                        # deep copy
        name = d.get("metadata", {}).get("name")
        if d.get("kind") in WORKLOADS | {"Service"} and name in wave_of:
            d["metadata"].setdefault("annotations", {})["argocd.argoproj.io/sync-wave"] = str(wave_of[name])
        out.append(d)
    return out


def deploy_waves(g: Graph, manifest_dir: pathlib.Path, namespace: str, timeout: int = 300) -> dict:
    """kubectl apply one wave at a time; within a wave, wait for all rollouts in parallel."""
    results: dict[str, dict] = {}
    t0 = time.monotonic()

    def rollout(svc: str) -> tuple[str, float, float]:
        start = time.monotonic() - t0
        subprocess.run(["kubectl", "apply", "-n", namespace, "-f", str(manifest_dir / f"{svc}.yaml")],
                       check=True, capture_output=True)
        subprocess.run(["kubectl", "-n", namespace, "rollout", "status", f"deploy/{svc}", f"--timeout={timeout}s"],
                       check=True, capture_output=True)
        return svc, start, time.monotonic() - t0

    for i, wave in enumerate(g.waves()):
        with cf.ThreadPoolExecutor(max_workers=len(wave)) as pool:
            for svc, start, end in pool.map(rollout, wave):
                results[svc] = {"wave": i, "start": round(start, 2), "ready": round(end, 2)}
    return {"services": results, "total_seconds": round(time.monotonic() - t0, 2)}


def deploy_dag(g: Graph, manifest_dir: pathlib.Path, namespace: str, workers: int = 6, timeout: int = 300,
               rollback: bool = False) -> dict:
    """Start each service as soon as its own dependencies are Ready (no wave barrier), `workers` at a time.

    A failed rollout skips everything that depends on it; with `rollback`, the failed Deployment is also
    returned to its previous revision (`kubectl rollout undo`), so what was running before keeps serving.
    """
    rolled_back: dict[str, str] = {}

    def deploy(svc: str) -> None:
        subprocess.run(["kubectl", "apply", "-n", namespace, "-f", str(manifest_dir / f"{svc}.yaml")],
                       check=True, capture_output=True, text=True)
        r = subprocess.run(["kubectl", "-n", namespace, "rollout", "status", f"deploy/{svc}",
                            f"--timeout={timeout}s"], capture_output=True, text=True)
        if r.returncode != 0:
            if rollback:
                u = subprocess.run(["kubectl", "-n", namespace, "rollout", "undo", f"deploy/{svc}"],
                                   capture_output=True, text=True)
                # a first deploy has no previous revision to return to: say so instead of pretending
                rolled_back[svc] = "undone" if u.returncode == 0 else "no previous revision"
            raise RuntimeError((r.stderr or r.stdout).strip() or f"rollout of {svc} did not finish")

    out = execute.run_dag(g, deploy, workers)
    services = {n: {"status": o.status, "start": o.start, "ready": o.end if o.status == "ok" else None,
                    "error": o.error, "blocked_by": o.blocked_by, "rollback": rolled_back.get(n)}
                for n, o in sorted(out.items())}
    return {"services": services, **execute.summary(out)}
