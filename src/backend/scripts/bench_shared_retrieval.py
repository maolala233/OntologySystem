"""共享关系检索性能基准（指南 §7.2 建议门槛的本地口径）。

只跑确定性检索（不调 LLM），用固定问题测量：
  - shared：图索引 → 双分支共享检索（idx.sources）
  - retrieve：完整检索通道（含向量/关键词/图路径）
  - build：强制重建图索引的耗时（冷启动参考）
  - cache：新会话复用跨请求索引缓存的耗时

用法（在 src/backend 下，dev venv）：
  .venv/bin/python scripts/bench_shared_retrieval.py --project 412 --runs 20
  .venv/bin/python scripts/bench_shared_retrieval.py --project 412 \
      --runs 50 --concurrency 10 --max-p95 2000

输出 P50/P95（毫秒）、平均命中组数与索引构建/缓存命中耗时；
--max-p95 超门槛时以非零退出。
"""
from __future__ import annotations

import argparse
import multiprocessing as mp
import statistics
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

# python scripts/xxx.py 时 sys.path[0] 是 scripts/，把后端根目录补进来
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.adapters.graph_paths import project_path_index
from app.adapters.retrieval import RetrievalQuery, retrieve
from app.infrastructure.database import SessionLocal

DEFAULT_QUESTIONS = [
    "个案查询服务数据库和哪些数据库有共同关系？",
    "个案查询服务数据库和信息技术管理系统数据库有直接调用关系吗？",
]

# fork 子进程通过 COW 继承父进程已构建的索引（只读，不再连 DB）
_PROC_INDEX = None
_PROC_QUESTION = ""
_PROC_HOPS = 4


def _proc_shared(_):
    global _PROC_INDEX, _PROC_QUESTION, _PROC_HOPS
    t0 = time.perf_counter()
    hits = _PROC_INDEX.sources(_PROC_QUESTION, _PROC_HOPS)
    ms = (time.perf_counter() - t0) * 1000
    claims = next((getattr(h, "verified_claims", None) for h in hits
                   if getattr(h, "verified_claims", None)), None)
    return ms, int((claims or {}).get("groups_total") or 0)


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, round(p / 100 * (len(ordered) - 1))))
    return ordered[idx]


def _measure(index, question: str, hops: int, query: RetrievalQuery):
    """单次测量：共享检索（零 DB）+ 完整检索（独立会话，线程安全）。"""
    t0 = time.perf_counter()
    hits = index.sources(question, hops)
    shared_ms = (time.perf_counter() - t0) * 1000
    claims = next((getattr(h, "verified_claims", None) for h in hits
                   if getattr(h, "verified_claims", None)), None)
    groups = int((claims or {}).get("groups_total") or 0)
    db = SessionLocal()
    try:
        t0 = time.perf_counter()
        retrieve(query, db=db)
        retrieve_ms = (time.perf_counter() - t0) * 1000
    finally:
        db.close()
    return shared_ms, retrieve_ms, groups


def _run_synthetic(nodes: int, edges: int, runs: int) -> int:
    """合成大图压测（指南 §7.2：10 万对象/50 万边，5s 预算内返回或部分状态）。"""
    import resource

    from app.adapters.graph_paths import Edge, PathIndex, Vertex

    t0 = time.perf_counter()
    vertices = []
    for i in range(nodes):
        label = f"数据库{i}" if i % 1000 == 0 else f"对象{i}"
        kind = "微服务" if i % 1000 == 0 else "资源"
        props = {"level": 0} if i < 20 else {"level": 1}
        vertices.append(Vertex(i, label, kind, props, 1, i % 1000))
    edge_rows = []
    for j in range(edges):
        src = j % nodes
        dst = (j * 7919 + 13) % nodes
        if src == dst:
            dst = (dst + 1) % nodes
        edge_rows.append(Edge(src, "连接", dst, j % 1000))
    index = PathIndex(vertices, edge_rows, {1: "synthetic"})
    build_s = time.perf_counter() - t0
    question = "数据库0和哪些数据库有共同关系？"
    times = []
    partial = False
    for _ in range(max(1, runs)):
        t0 = time.perf_counter()
        hits = index.sources(question, 4)
        times.append((time.perf_counter() - t0) * 1000)
        for h in hits:
            claims = getattr(h, "verified_claims", None) or {}
            if claims.get("partial"):
                partial = True
    rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(f"[SYNTH] nodes={nodes} edges={edges} build={build_s:.1f}s "
          f"mem={rss_mb:.0f}MB query P50={_pct(times, 50):.0f}ms "
          f"P95={_pct(times, 95):.0f}ms partial={partial}")
    return 0 if (_pct(times, 95) <= 5000 or partial) else 1


def main() -> int:
    global _PROC_INDEX, _PROC_QUESTION, _PROC_HOPS
    ap = argparse.ArgumentParser(description="共享关系检索性能基准（零 LLM）")
    ap.add_argument("--project", type=int, default=0, help="项目 ID（合成模式可省略）")
    ap.add_argument("--questions", nargs="*", default=None, help="自定义问题（默认内置两问）")
    ap.add_argument("--runs", type=int, default=20, help="每个问题的测量次数（默认 20）")
    ap.add_argument("--hops", type=int, default=4, help="扩展跳数（默认 4）")
    ap.add_argument("--concurrency", type=int, default=1,
                    help="并发测量线程数（默认 1=顺序；指南建议 10）")
    ap.add_argument("--max-p95", type=float, default=None,
                    help="shared 检索 P95 门槛（毫秒）；超出则退出码 1")
    ap.add_argument("--synthetic-nodes", type=int, default=0,
                    help="合成大图节点数（如 100000）；设置后忽略 --project")
    ap.add_argument("--synthetic-edges", type=int, default=0,
                    help="合成大图边数（如 500000）")
    args = ap.parse_args()

    if args.synthetic_nodes:
        return _run_synthetic(args.synthetic_nodes, args.synthetic_edges or 0, args.runs)
    if not args.project:
        ap.error("非合成模式需要 --project")
    questions = args.questions or DEFAULT_QUESTIONS
    db = SessionLocal()
    shared_ms: list[float] = []
    retrieve_ms: list[float] = []
    group_counts: list[int] = []
    cache_ms: list[float] = []
    try:
        for qi, question in enumerate(questions, 1):
            query = RetrievalQuery(project_id=args.project, question=question,
                                   top_k=10, use_graph=True, use_inferred=True,
                                   max_expansion_hops=args.hops)
            t0 = time.perf_counter()
            index = project_path_index(db, query, force=True)
            build_s = time.perf_counter() - t0
            # 跨请求缓存命中：新会话、非 force，应接近 0ms
            db2 = SessionLocal()
            try:
                t0 = time.perf_counter()
                project_path_index(db2, query)
                cache_ms.append((time.perf_counter() - t0) * 1000)
            finally:
                db2.close()

            runs = max(1, args.runs)
            if args.concurrency > 1:
                # 进程级并发（fork）：子进程只读继承索引，避免 GIL 排队；
                # retrieve 仍在父进程顺序采样（子进程不碰 Milvus/DB 连接）。
                _PROC_INDEX, _PROC_QUESTION, _PROC_HOPS = index, question, args.hops
                with ProcessPoolExecutor(
                        max_workers=args.concurrency,
                        mp_context=mp.get_context("fork")) as pool:
                    proc = list(pool.map(_proc_shared, range(runs)))
                local_shared = [p[0] for p in proc]
                local_groups = [p[1] for p in proc]
                local_retrieve = []
                for _ in range(min(runs, 5)):
                    t0 = time.perf_counter()
                    retrieve(query, db=db)
                    local_retrieve.append((time.perf_counter() - t0) * 1000)
            else:
                results = [_measure(index, question, args.hops, query)
                           for _ in range(runs)]
                local_shared = [r[0] for r in results]
                local_retrieve = [r[1] for r in results]
                local_groups = [r[2] for r in results]
            shared_ms.extend(local_shared)
            retrieve_ms.extend(local_retrieve)
            group_counts.extend(local_groups)
            print(f"[Q{qi}] {question}")
            print(f"  shared   P50={_pct(local_shared, 50):.0f}ms "
                  f"P95={_pct(local_shared, 95):.0f}ms "
                  f"groups_avg={statistics.mean(local_groups):.1f}")
            print(f"  retrieve P50={_pct(local_retrieve, 50):.0f}ms "
                  f"P95={_pct(local_retrieve, 95):.0f}ms | "
                  f"index_build={build_s:.2f}s | cache_hit={cache_ms[-1]:.1f}ms")
        all_p95 = _pct(shared_ms, 95)
        print(f"[ALL] shared P50={_pct(shared_ms, 50):.0f}ms P95={all_p95:.0f}ms | "
              f"retrieve P50={_pct(retrieve_ms, 50):.0f}ms "
              f"P95={_pct(retrieve_ms, 95):.0f}ms | "
              f"runs={len(shared_ms)} concurrency={args.concurrency} "f"mode={'process' if args.concurrency > 1 else 'sequential'} "
              f"groups_avg={statistics.mean(group_counts):.1f} "
              f"cache_hit_p95={_pct(cache_ms, 95):.1f}ms")
        if args.max_p95 is not None and all_p95 > args.max_p95:
            print(f"[FAIL] shared P95 {all_p95:.0f}ms > 门槛 {args.max_p95:.0f}ms")
            return 1
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
