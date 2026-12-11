# SPDX-License-Identifier: Apache-2.0
"""结构化数据本体问答的端到端冒烟：问题 → /ask → 与本地 SQLite 上的基准 SQL 对账。

对每个问题：调用 `POST /api/data-ontology/projects/{id}/ask`，再在数据源文件上执行
同一业务的基准 SQL，比较首个数值列（金额/计数），并打印实际生成的 SQL 与步骤。

用法：
    PROJECT_ID=3833 SOURCE_ID=11 python scripts/structured_qa_smoke.py
    PROJECT_ID=3834 SOURCE_ID=12 python scripts/structured_qa_smoke.py --lang zh
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

import requests

API_BASE = os.environ.get("API_BASE", "http://127.0.0.1:3001")
PROJECT_ID = int(os.environ.get("PROJECT_ID", "0") or 0)
SOURCE_ID = int(os.environ.get("SOURCE_ID", "0") or 0)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

#: 英文（WWI）：商品 × 州 × 月份 的销售额与行数
WWI_CASES = [
    {
        "question": (
            "What was the revenue for the stock item 'USB food flash drive - sushi roll' "
            "in Pennsylvania in June 2015, and how many invoice lines made it up?"
        ),
        "expect": {"revenue": 588.80, "lines": 3},
        "ground_truth": """
            SELECT ROUND(SUM(il.extendedprice), 2) AS revenue, COUNT(*) AS lines
            FROM sales_invoicelines il
            JOIN sales_invoices i ON il.invoiceid = i.invoiceid
            JOIN warehouse_stockitems si ON il.stockitemid = si.stockitemid
            JOIN sales_customers c ON i.customerid = c.customerid
            JOIN application_cities ct ON c.deliverycityid = ct.cityid
            JOIN application_stateprovinces sp ON ct.stateprovinceid = sp.stateprovinceid
            WHERE si.stockitemname = 'USB food flash drive - sushi roll'
              AND sp.stateprovincename = 'Pennsylvania'
              AND i.invoicedate >= '2015-06-01' AND i.invoicedate < '2015-07-01'
        """,
    },
    {
        "question": "How many invoices were issued to customers in California in 2014?",
        "expect": {"invoices": None},
        "ground_truth": """
            SELECT COUNT(*) AS invoices
            FROM sales_invoices i
            JOIN sales_customers c ON i.customerid = c.customerid
            JOIN application_cities ct ON c.deliverycityid = ct.cityid
            JOIN application_stateprovinces sp ON ct.stateprovinceid = sp.stateprovinceid
            WHERE sp.stateprovincename = 'California'
              AND i.invoicedate >= '2014-01-01' AND i.invoicedate < '2015-01-01'
        """,
    },
]

#: 中文（电商 demo）：城市 × 品类 × 月份
ZH_CASES = [
    {
        "question": "2015年6月南京的数码产品销售额是多少？",
        "expect": {"销售额": 4878.44},
        "ground_truth": """
            SELECT ROUND(SUM(d."小计"), 2) AS 销售额
            FROM "订单明细" d
            JOIN "订单" o ON d."订单ID" = o."订单ID"
            JOIN "客户" c ON o."客户ID" = c."客户ID"
            JOIN "商品" p ON d."商品ID" = p."商品ID"
            WHERE c."城市" = '南京' AND p."品类" = '数码'
              AND o."下单日期" >= '2015-06-01' AND o."下单日期" < '2015-07-01'
        """,
    },
    {
        "question": "2015年下半年上海的图书类订单有多少笔？",
        "expect": {"订单数": None},
        "ground_truth": """
            SELECT COUNT(DISTINCT o."订单ID") AS 订单数
            FROM "订单" o
            JOIN "客户" c ON o."客户ID" = c."客户ID"
            JOIN "订单明细" d ON d."订单ID" = o."订单ID"
            JOIN "商品" p ON d."商品ID" = p."商品ID"
            WHERE c."城市" = '上海' AND p."品类" = '图书'
              AND o."下单日期" >= '2015-07-01' AND o."下单日期" < '2016-01-01'
        """,
    },
]


def _token() -> str:
    from app.api.auth import create_access_token

    return create_access_token({"sub": os.environ.get("SMOKE_USER", "admin")})


def _source_file(source_id: int) -> str:
    from app.data_ontology.models import DataSource
    from app.infrastructure.database import SessionLocal

    db = SessionLocal()
    try:
        source = db.query(DataSource).filter(DataSource.id == source_id).first()
        if source is None or not source.file_path:
            raise SystemExit(f"数据源 {source_id} 不存在或不是文件型")
        return source.file_path
    finally:
        db.close()


def _ground_truth(path: str, sql: str) -> dict[str, object]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(sql).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def _close(a: object, b: object, tolerance: float = 0.01) -> bool:
    try:
        return abs(float(a) - float(b)) <= tolerance  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(a).strip() == str(b).strip()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lang", choices=["en", "zh"], default="en")
    args = parser.parse_args()
    if not PROJECT_ID or not SOURCE_ID:
        raise SystemExit("请设置 PROJECT_ID / SOURCE_ID 环境变量")

    cases = ZH_CASES if args.lang == "zh" else WWI_CASES
    path = _source_file(SOURCE_ID)
    headers = {"Authorization": f"Bearer {_token()}"}
    url = f"{API_BASE}/api/data-ontology/projects/{PROJECT_ID}/ask"

    failures = 0
    print(f"数据源文件: {path}\n问答接口: {url}\n")
    for index, case in enumerate(cases, 1):
        truth = _ground_truth(path, case["ground_truth"])
        print(f"[{index}] {case['question']}")
        print(f"    基准结果: {truth}")
        try:
            response = requests.post(
                url, headers=headers, json={"question": case["question"], "source_id": SOURCE_ID}, timeout=600
            )
        except requests.RequestException as exc:
            print(f"    ✗ 请求失败: {exc}")
            failures += 1
            continue
        if response.status_code != 200:
            print(f"    ✗ HTTP {response.status_code}: {response.text[:300]}")
            failures += 1
            continue
        payload = response.json()
        print(f"    答案: {payload['answer']}")
        print(f"    SQL : {payload['sql']}")
        for step in payload["steps"]:
            mark = {"ok": "✓", "warn": "!", "error": "✗"}.get(step["status"], "·")
            print(f"      {mark} {step['name']}: {step.get('detail') or ''}")

        # 对账：把基准结果的每个数值都在问答返回的行里找一遍（容忍列名不同）
        returned = [
            value
            for row in payload.get("rows", [])
            for value in row
            if isinstance(value, (int, float))
        ]
        matched = [
            key
            for key, expected in truth.items()
            if any(_close(expected, value) for value in returned)
        ]
        if len(matched) == len(truth):
            print(f"    ✅ 与基准一致（{', '.join(truth)}）\n")
        else:
            print(f"    ✗ 与基准不一致：命中 {matched} / {list(truth)}\n")
            failures += 1

    print(f"结果：{len(cases) - failures}/{len(cases)} 通过")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
