# SPDX-License-Identifier: Apache-2.0
"""数据本体端到端验收（需已启动后端 + Celery worker）。

覆盖：查询历史 → 异步编译（15 阶段）→ 指标按源过滤 → 图谱 → 三种导出 → 三种导入（幂等）。

用法：
    API_BASE=http://127.0.0.1:3001 PROJECT_ID=723 SOURCE_ID=4 \
        python scripts/data_ontology_acceptance.py
"""

from __future__ import annotations

import json
import os
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.api.auth import create_access_token  # noqa: E402

API_BASE = os.environ.get("API_BASE", "http://127.0.0.1:3001").rstrip("/")
BASE = f"{API_BASE}/api/data-ontology"
PROJECT_ID = int(os.environ.get("PROJECT_ID", "723"))
SOURCE_ID = int(os.environ.get("SOURCE_ID", "4"))
USER = os.environ.get("SMOKE_USER", "admin")
TIMEOUT = int(os.environ.get("SMOKE_TIMEOUT", "1800"))

H = {"Authorization": f"Bearer {create_access_token({'sub': USER})}"}
STAGES = (
    "catalog",
    "junction",
    "terms",
    "vectors",
    "families",
    "extensions",
    "relationships",
    "default_joins",
    "unmatched_fk",
    "metrics",
    "bridge_metrics",
    "history_metrics",
    "attribute_descriptions",
    "metric_vectors",
    "snapshot",
)

_ok = True


def check(label: str, condition: bool, detail: object = "") -> None:
    global _ok
    _ok = _ok and bool(condition)
    print(f"[{'PASS' if condition else 'FAIL'}] {label}{f' — {detail}' if detail else ''}")


def get(path: str, **params):
    return requests.get(f"{BASE}{path}", headers=H, params=params or None, timeout=180)


def post(path: str, payload=None, query=None):
    return requests.post(
        f"{BASE}{path}", headers=H, json=payload, params=query or None, timeout=180
    )


def main() -> int:
    print(f"== 1. 记录一条查询历史（驱动 source=history 指标） ==")
    r = post(
        f"/sources/{SOURCE_ID}/query-history",
        {
            "sql_text": 'SELECT SUM("Invoice"."Total") AS Archived Refund Amount FROM "Invoice"',
            "question": "历史里问过的退款总额",
        },
    )
    check("记录查询历史", r.status_code == 200, r.text[:80])

    print("\n== 2. 异步编译 ==")
    queued = post(f"/sources/{SOURCE_ID}/compile", query={"run_metrics": True, "async": True})
    run_id = queued.json()["run_id"]
    run = {}
    deadline = time.time() + TIMEOUT
    while time.time() < deadline:
        run = get(f"/runs/{run_id}").json()
        if run.get("status") in ("completed", "failed"):
            break
        time.sleep(3)
    names = [s["name"] for s in run.get("stages", [])]
    print("stages:", names)
    check("编译成功", run.get("status") == "completed", str(run.get("error"))[:150])
    for name in STAGES:
        check(f"阶段 {name}", name in names)
    stats = run.get("stats") or {}
    print("stats:", json.dumps(stats, ensure_ascii=False))
    check("向量索引 > 0", stats.get("vectors", 0) > 0, stats.get("vectors"))
    check("关系 > 0", stats.get("relationships", 0) > 0, stats.get("relationships"))

    print("\n== 3. 指标按源过滤 ==")
    metrics = get(f"/projects/{PROJECT_ID}/metrics", source_id=SOURCE_ID).json()
    by_source: dict[str, int] = {}
    for metric in metrics:
        by_source[metric["source"]] = by_source.get(metric["source"], 0) + 1
    print("metrics by source:", by_source)
    check("指标按源返回", len(metrics) > 0, len(metrics))

    print("\n== 4. 图谱 ==")
    graph = get(f"/projects/{PROJECT_ID}/graph", source_id=SOURCE_ID).json()
    kinds: dict[str, int] = {}
    for node in graph.get("nodes", []):
        kinds[node["kind"]] = kinds.get(node["kind"], 0) + 1
    print("nodes:", len(graph.get("nodes", [])), kinds, "edges:", len(graph.get("edges", [])))
    check("图谱有表节点", kinds.get("table", 0) > 0)
    check("图谱有边", len(graph.get("edges", [])) > 0)

    print("\n== 5. 三种导出 ==")
    docs: dict[str, str] = {}
    for fmt, path in (
        ("model", f"/projects/{PROJECT_ID}/export/model"),
        ("ossie", f"/projects/{PROJECT_ID}/export/ossie"),
        ("r2rml", f"/projects/{PROJECT_ID}/export/r2rml"),
    ):
        resp = get(path, source_id=SOURCE_ID)
        docs[fmt] = (resp.json() or {}).get("content", "") if resp.status_code == 200 else ""
        check(f"{fmt} 导出", bool(docs[fmt]), f"{len(docs[fmt])} 字节")
    check("模型文档版本", "data-ontology-model.v1" in docs["model"])
    check("Ossie 版本", "data-ontology-ossie.v1" in docs["ossie"])
    check(
        "Ossie 含 ontology/mapping",
        "ontology:" in docs["ossie"] and "mapping:" in docs["ossie"],
    )
    check("R2RML 有 joinCondition", "rr:joinCondition" in docs["r2rml"])

    print("\n== 6. 三种导入（幂等） ==")
    for fmt, content in docs.items():
        resp = post(
            f"/projects/{PROJECT_ID}/import",
            {"format": fmt, "content": content},
            query={"source_id": SOURCE_ID},
        )
        body = resp.json() if resp.status_code == 200 else {"detail": resp.text[:300]}
        print(f"  {fmt} -> {resp.status_code} {json.dumps(body, ensure_ascii=False)[:260]}")
        check(f"{fmt} 导入", resp.status_code == 200, str(body)[:160])
        if resp.status_code == 200:
            check(f"{fmt} 未重复建关系", body.get("relationships_created", 0) == 0)
            check(f"{fmt} 无未匹配表", not body.get("unmatched_tables"))

    print("\n结果:", "全部通过" if _ok else "有失败项")
    return 0 if _ok else 1


if __name__ == "__main__":
    sys.exit(main())
