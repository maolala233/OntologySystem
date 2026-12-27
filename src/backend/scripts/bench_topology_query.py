#!/usr/bin/env python3
"""Read-only topology query benchmark (no project mutations, no model cost).

Example:
  python scripts/bench_topology_query.py --project-id 411 \
    --anchor 个案查询服务数据库 --resource-type 宿主机 --target-type 数据库 \
    --target zhhtonyw12esx02 --warm 20 --runs 200 --concurrency 5 --cold 10 \
    --output /path/out.json
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.infrastructure.database import SessionLocal
from app.services import topology_query as tq


def pct(values, p):
    if not values:
        return None
    vals = sorted(values)
    return round(vals[max(0, math.ceil(p * len(vals)) - 1)], 4)


def summary(values):
    return {
        "n": len(values), "min": round(min(values), 4), "median": round(statistics.median(values), 4),
        "p95": pct(values, 0.95), "max": round(max(values), 4),
    }


def run_once(fn, *, user_id=1, token_id=0):
    t0 = time.perf_counter()
    out = fn()
    return (time.perf_counter() - t0) * 1000, out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project-id", type=int, required=True)
    ap.add_argument("--anchor", required=True)
    ap.add_argument("--target", default=None)
    ap.add_argument("--resource-type", default="宿主机")
    ap.add_argument("--target-type", default="数据库")
    ap.add_argument("--kind", default="数据库")
    ap.add_argument("--warm", type=int, default=20)
    ap.add_argument("--runs", type=int, default=200)
    ap.add_argument("--concurrency", type=int, default=5)
    ap.add_argument("--cold", type=int, default=10)
    ap.add_argument("--output", required=True)
    ns = ap.parse_args()

    def objects_call():
        with SessionLocal() as db:
            return tq.query_objects(db, ns.project_id, {
                "kind": ns.kind, "limit": 20, "_uid": 1, "_tid": 0,
            })["total"]

    def shared_call():
        with SessionLocal() as db:
            return tq.query_relationships(db, ns.project_id, {
                "anchor": ns.anchor, "mode": "shared", "resource_type": ns.resource_type,
                "target_type": ns.target_type, "max_hops": 6, "limit": 100,
                "_uid": 1, "_tid": 0,
            })["status"]

    def path_call():
        if not ns.target:
            return None
        with SessionLocal() as db:
            return tq.query_relationships(db, ns.project_id, {
                "anchor": ns.anchor, "target": ns.target, "mode": "paths", "max_hops": 4,
                "limit": 100, "_uid": 1, "_tid": 0,
            })["status"]

    with SessionLocal() as db:
        snap = tq.snapshot_id(db, ns.project_id)
        base = tq.query_objects(db, ns.project_id, {"limit": 1, "_uid": 1, "_tid": 0})
    report = {
        "project_id": ns.project_id, "snapshot_id": snap,
        "object_total": base.get("total"), "anchor": ns.anchor, "target": ns.target,
        "config": vars(ns), "results": {},
    }
    fns = {"objects": objects_call, "shared": shared_call}
    if ns.target:
        fns["multi_hop"] = path_call
    for name, fn in fns.items():
        # warm
        warm_ms = [run_once(fn)[0] for _ in range(max(1, ns.warm))]
        # hot concurrency
        def timed(_):
            return run_once(fn)[0]
        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=max(1, ns.concurrency)) as pool:
            hot_ms = list(pool.map(timed, range(max(1, ns.runs))))
        wall = time.perf_counter() - t0
        # cold: clear cross-request graph index cache before each timed call
        try:
            import app.adapters.graph_paths as gp
            cache = gp._INDEX_CACHE
        except Exception:  # noqa: BLE001
            cache = None
        cold_ms = []
        for _ in range(max(0, ns.cold)):
            if cache is not None:
                cache.clear()
            cold_ms.append(run_once(fn)[0])
        report["results"][name] = {
            "warm": summary(warm_ms), "hot_concurrency": summary(hot_ms),
            "hot_wall_seconds": round(wall, 4),
            "hot_throughput_per_sec": round(len(hot_ms) / wall, 2) if wall else None,
            "cold": summary(cold_ms),
        }
    out = Path(ns.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
