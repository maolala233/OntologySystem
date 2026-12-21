"""P0 合成小图评测脚本（可复现基线/回归）。

运行：
  cd src/backend && ../../.venv/Scripts/python.exe scripts/qa_p0_eval.py \
      --report docs/qa_p0_eval_result.json

输出：每条必测样例的通过状态、耗时、聊天生成次数、工具调用次数；汇总通过率。
模型替身对任何调用抛错，用来断言确定性题零生成/零工具调用。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.adapters import graph_paths, retrieval  # noqa: E402
from app.adapters.graph_paths import Edge, PathIndex, Vertex  # noqa: E402

PROJECT_ID = 701
DOC_ID = 9


class _EmptyQuery:
    def filter(self, *a, **k):
        return self

    def filter_by(self, **k):
        return self

    def join(self, *a, **k):
        return self

    def order_by(self, *a, **k):
        return self

    def limit(self, *a):
        return self

    def group_by(self, *a):
        return self

    def all(self):
        return []

    def first(self):
        return None

    def scalar(self):
        return None

    def count(self):
        return 0

    def yield_per(self, n):
        return iter(())

    def __iter__(self):
        return iter(())


class SilentDB:
    def __init__(self):
        self.info = {}

    def query(self, *a, **k):
        return _EmptyQuery()

    def execute(self, *a, **k):
        return _EmptyQuery()

    def get_bind(self):
        return None


class StrictLLM:
    model = "strict-no-generation"

    def __init__(self):
        self.calls = 0

    def call_llm_text(self, **kwargs):
        self.calls += 1
        raise AssertionError("确定性题不得调用模型")

    def call_llm(self, **kwargs):
        self.calls += 1
        raise AssertionError("确定性题不得调用模型")

    def call_llm_stream(self, **kwargs):
        self.calls += 1
        raise AssertionError("确定性题不得调用模型")


BASE_VERTICES = [
    (1, "A系统", "系统", {"name": "A系统"}),
    (2, "B服务", "服务", {"name": "B服务"}),
    (3, "C系统", "系统", {"name": "C系统"}),
    (4, "D数据库", "数据库", {"name": "D数据库"}),
    (5, "E数据库", "数据库", {"name": "E数据库"}),
    (6, "F服务", "服务", {"name": "F服务"}),
    (7, "甲部门", "部门", {"name": "甲部门"}),
    (8, "乙部门", "部门", {"name": "乙部门"}),
    (9, "G系统", "系统", {"name": "G系统"}),
]

BASE_EDGES = [
    (1, "依赖", 2, 11, "auto"),
    (2, "依赖", 4, 12, "auto"),
    (3, "依赖", 2, 13, "auto"),
    (1, "归属", 7, 14, "auto"),
    (3, "归属", 8, 15, "auto"),
    (4, "同步至", 5, 16, "auto"),
    (2, "依赖", 6, 17, "auto"),
    (6, "依赖", 2, 18, "auto"),
    (1, "依赖", 4, 19, "pending_review"),
    (9, "归属", 7, 20, "auto"),
]


def build_graph(edges=None) -> PathIndex:
    names = {i: label for i, label, _k, _p in BASE_VERTICES}
    vertices = [Vertex(i, label, kind, props, DOC_ID, 0) for i, label, kind, props in BASE_VERTICES]
    source = edges if edges is not None else BASE_EDGES
    graph_edges = [
        Edge(a, pred, b, chunk, DOC_ID, (), f"{names[a]}—{pred}→{names[b]}",
             status=status, fact_id=1000 + chunk)
        for a, pred, b, chunk, status in source
    ]
    graph = PathIndex(vertices, graph_edges, {DOC_ID: "运维台账.txt"})
    graph.freeze()
    return graph


def _claim(result, op):
    for source in result.sources:
        claims = getattr(source, "verified_claims", None)
        if isinstance(claims, dict) and claims.get("operation") == op:
            return claims
    return None


def _has(result, *words):
    return all(w in (result.answer or "") for w in words)


def _cases():
    return [
        ("A_direct_D_candidate_indirect", "A系统是否直接依赖D数据库？",
         lambda r: _has(r, "间接", "候选") and not r.failed),
        ("D_direct_A_direction", "D数据库是否依赖A系统？",
         lambda r: not r.failed and ("未查到" in r.answer or "0 条" in r.answer)),
        ("A_C_shared_direct", "A系统和C系统共同直接依赖什么？",
         lambda r: _has(r, "B服务") and bool(_claim(r, "shared_direct"))),
        ("A_to_D_shortest", "A系统到D数据库最短的已核验依赖路径是什么？",
         lambda r: _has(r, "2 跳", "B服务") and bool(_claim(r, "shortest_path"))),
        ("A_to_E_relation_type", "A系统能否沿依赖关系到达E数据库？",
         lambda r: "同步至" in r.answer and bool(_claim(r, "reachability"))
         and not _claim(r, "reachability")["reachable"]),
        ("D_failure_impact_2hops", "D数据库故障，最多两跳影响谁？",
         lambda r: _has(r, "潜在影响", "1 跳", "2 跳") and bool(_claim(r, "impact_scope"))),
        ("transitive_dependencies_B", "B服务的传递依赖有哪些？",
         lambda r: _has(r, "D数据库", "F服务") and bool(_claim(r, "transitive_dependencies"))),
        ("A_to_D_one_hop_limit", "A系统到D数据库最多查一跳的依赖路径",
         lambda r: ("限定" in r.answer or "范围内" in r.answer) and not r.failed),
        ("zero_hop_self_loop_defined", "#1是否依赖#1？",
         lambda r: not r.failed and ("同一节点" in r.answer or "0 跳" in r.answer)),
        ("missing_edge_not_reported", "A系统到D数据库最短的已核验依赖路径是什么？",
         lambda r: not r.failed and ("未查到" in r.answer or "范围内" in r.answer)),
        ("unresolved_entity_not_dropped", "A系统和X系统共同直接依赖什么？",
         lambda r: not r.failed and "X系统" in r.answer and bool(_claim(r, "unresolved_endpoint"))),
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", default="")
    args = parser.parse_args()

    db = SilentDB()
    results = []
    original = (graph_paths.project_path_index, retrieval._vector_sources, retrieval._keyword_sources)
    try:
        retrieval._vector_sources = lambda *a, **k: []
        retrieval._keyword_sources = lambda *a, **k: []
        for name, question, check in _cases():
            if name == "missing_edge_not_reported":
                graph = build_graph([e for e in BASE_EDGES if not (e[0] == 2 and e[2] == 4)])
            else:
                graph = build_graph()
            graph_paths.project_path_index = lambda _db, _q, _g=graph, **kw: _g
            llm = StrictLLM()
            query = retrieval.RetrievalQuery(project_id=PROJECT_ID, question=question, qa_mode="grounded")
            started = time.perf_counter()
            result = retrieval.query_with_reasoning(query, db=db, llm=llm)
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            has_topology = any(
                getattr(s, "topology", None) and s.topology.get("routes")
                for s in result.sources
            )
            passed = bool(check(result)) and llm.calls == 0 and not result.failed and has_topology
            results.append({
                "name": name, "question": question, "pass": passed,
                "latency_ms": elapsed_ms, "llm_calls": llm.calls,
                "generations": int((result.retrieval_log or {}).get("generations") or 0),
                "sources": len(result.sources), "has_topology": has_topology,
                "answer": result.answer[:200],
            })
    finally:
        (graph_paths.project_path_index, retrieval._vector_sources,
         retrieval._keyword_sources) = original

    passed = sum(1 for r in results if r["pass"])
    summary = {
        "total": len(results), "passed": passed, "pass_rate": round(passed / max(1, len(results)), 4),
        "topology_shown": sum(1 for r in results if r["has_topology"]),
        "topology_coverage": round(sum(1 for r in results if r["has_topology"]) / max(1, len(results)), 4),
        "llm_calls_total": sum(r["llm_calls"] for r in results),
        "generations_total": sum(r["generations"] for r in results),
        "avg_latency_ms": round(sum(r["latency_ms"] for r in results) / max(1, len(results)), 1),
        "cases": results,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.report:
        target = Path(args.report)
        if not target.is_absolute():
            target = BACKEND.parents[1] / args.report
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
