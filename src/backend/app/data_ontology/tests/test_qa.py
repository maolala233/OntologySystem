# SPDX-License-Identifier: Apache-2.0
"""结构化问答链路的离线单测：SQL 校验 / 连接树 / 过滤值核对 / 兜底成文。

不连数据库、不调 LLM：用 object.__new__ 绕过 __init__，直接注入表元数据与假连接器。
"""

from __future__ import annotations

import pandas as pd
import pytest

from app.data_ontology import qa as qa_module
from app.data_ontology.qa import QAError, StructuredQA, detect_language, validate_readonly_sql


class FakeConnector:
    dialect = "sqlite"

    def __init__(self, values: dict[str, list[str]] | None = None):
        self.values = values or {}
        self.queries: list[str] = []

    def qualify(self, schema: str | None, table: str) -> str:
        return f'"{table}"'

    def quote_column(self, name: str) -> str:
        return f'"{name}"'

    def query_df(self, sql: str) -> pd.DataFrame:
        self.queries.append(sql)
        for column, values in self.values.items():
            if f'"{column}"' in sql:
                return pd.DataFrame({"v": values})
        return pd.DataFrame({"v": []})


def make_qa(tables: dict[str, dict], relationships: list[dict], connector=None) -> StructuredQA:
    qa = object.__new__(StructuredQA)
    qa.project_id = 1
    qa.source = type("S", (), {"id": 1, "name": "demo"})()
    qa.connector = connector or FakeConnector()
    qa.dialect = qa.connector.dialect
    qa.warnings = []
    qa._tables = tables
    qa._terms = []
    qa._relationships = relationships
    qa._metrics = []
    qa.llm = None
    return qa


def table(name: str, columns: list[str], row_count: int = 100) -> dict:
    return {
        "id": hash(name) % 1000,
        "schema": "main",
        "name": name,
        "row_count": row_count,
        "term_name": name.title(),
        "description": None,
        "columns": [
            {"name": col, "data_type": "TEXT", "is_pk": False, "fk": None,
             "business_name": None, "description": None}
            for col in columns
        ],
    }


def rel(left: str, left_col: str, right: str, right_col: str, use: bool = True) -> dict:
    return {
        "source_table": left,
        "source_column": left_col,
        "target_table": right,
        "target_column": right_col,
        "method": "declared",
        "use_in_join_paths": use,
    }


# ---------------------------------------------------------------------------
# SQL 校验
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "select * from t",
        "WITH x AS (SELECT 1 AS a) SELECT a FROM x",
        "```sql\nSELECT a FROM t\n```",
        "SELECT a FROM t;",
    ],
)
def test_validate_readonly_sql_accepts_select(sql: str) -> None:
    assert validate_readonly_sql(sql).lower().startswith(("select", "with"))


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE t SET a = 1",
        "DELETE FROM t",
        "DROP TABLE t",
        "SELECT 1; DELETE FROM t",
        "SELECT * FROM t FOR UPDATE",
        "",
        "   ",
    ],
)
def test_validate_readonly_sql_rejects_writes(sql: str) -> None:
    with pytest.raises(QAError):
        validate_readonly_sql(sql)


def test_validate_readonly_sql_allows_write_words_in_literals() -> None:
    # 只是字符串里的词，不该被当写操作拒掉
    assert "delete" in validate_readonly_sql(
        "SELECT * FROM t WHERE note = 'please delete later'"
    )


def test_detect_language() -> None:
    assert detect_language("南京数码产品销售额是多少") == "zh"
    assert detect_language("Revenue for USB drive in Pennsylvania") == "en"


# ---------------------------------------------------------------------------
# 连接树 / JOIN 骨架
# ---------------------------------------------------------------------------
def test_steiner_tree_uses_intermediate_table() -> None:
    tables = {
        "invoicelines": table("invoicelines", ["invoiceid", "stockitemid"], 2000),
        "invoices": table("invoices", ["invoiceid", "customerid"], 200),
        "customers": table("customers", ["customerid", "cityid"], 50),
        "cities": table("cities", ["cityid"], 30),
        "stockitems": table("stockitems", ["stockitemid"], 40),
    }
    relationships = [
        rel("invoicelines", "invoiceid", "invoices", "invoiceid"),
        rel("invoices", "customerid", "customers", "customerid"),
        rel("customers", "cityid", "cities", "cityid"),
        rel("invoicelines", "stockitemid", "stockitems", "stockitemid"),
    ]
    qa = make_qa(tables, relationships)
    graph = qa._relationship_graph()
    nodes, edges, skeleton = qa._build_skeleton(["invoicelines", "cities"], graph)

    assert nodes[0] == "invoicelines"  # 行数最多的当根
    assert set(nodes) == {"invoicelines", "invoices", "customers", "cities"}
    assert len(edges) == 3
    assert 'FROM "invoicelines" AS t1' in skeleton
    assert 'JOIN "invoices" AS t2' in skeleton
    assert 'ON t2."invoiceid" = t1."invoiceid"' in skeleton


def test_steiner_tree_ignores_unreachable_table() -> None:
    tables = {
        "a": table("a", ["id"]),
        "b": table("b", ["id"]),
        "lonely": table("lonely", ["id"]),
    }
    qa = make_qa(tables, [rel("a", "id", "b", "id")])
    graph = qa._relationship_graph()
    nodes, edges, _ = qa._build_skeleton(["a", "b", "lonely"], graph)

    assert "lonely" not in nodes
    assert any("lonely" in w for w in qa.warnings)
    assert len(edges) == 1


def test_relationship_respects_use_in_join_paths() -> None:
    tables = {"a": table("a", ["id"]), "b": table("b", ["id"])}
    qa = make_qa(tables, [rel("a", "id", "b", "id", use=False)])
    assert qa._relationship_graph() == {}


def test_join_direction_is_normalised() -> None:
    """关系方向与遍历方向相反时，ON 两侧的列要跟着换。"""
    tables = {"a": table("a", ["id"]), "b": table("b", ["a_id"])}
    qa = make_qa(tables, [rel("b", "a_id", "a", "id")])
    graph = qa._relationship_graph()
    _, _, skeleton = qa._build_skeleton(["a", "b"], graph)
    assert 'JOIN "b" AS t2 ON t2."a_id" = t1."id"' in skeleton


# ---------------------------------------------------------------------------
# 过滤值核对
# ---------------------------------------------------------------------------
def test_validate_literals_rewrites_to_real_value() -> None:
    tables = {
        "stateprovinces": table("stateprovinces", ["stateprovincename"]),
        "invoices": table("invoices", ["invoiceid"]),
    }
    qa = make_qa(
        tables,
        [rel("invoices", "invoiceid", "stateprovinces", "stateprovincename")],
        connector=FakeConnector({"stateprovincename": ["Pennsylvania"]}),
    )
    sql = 'SELECT 1 FROM "stateprovinces" t1 WHERE t1."stateprovincename" = \'pennsylvania\''
    fixed, step = qa._validate_literals(sql, {"stateprovinces": "t1", "invoices": "t2"})

    assert "'Pennsylvania'" in fixed
    assert step.status == "ok"
    assert step.data["corrections"][0]["replaced_by"] == "Pennsylvania"


def test_validate_literals_reports_missing_value() -> None:
    tables = {"cities": table("cities", ["cityname"])}
    qa = make_qa(tables, [], connector=FakeConnector({"cityname": []}))
    sql = 'SELECT 1 FROM "cities" t1 WHERE t1."cityname" = \'Nowhere\''
    _, step = qa._validate_literals(sql, {"cities": "t1"})

    assert step.status == "warn"
    assert step.data["missing"][0]["value"] == "Nowhere"


def test_validate_literals_without_literals_is_ok() -> None:
    qa = make_qa({"t": table("t", ["a"])}, [])
    _, step = qa._validate_literals('SELECT "a" FROM "t"', {"t": "t1"})
    assert step.status == "ok"
    assert "无需核对" in step.detail


# ---------------------------------------------------------------------------
# 兜底成文（LLM 不可用时也要给出可读结论）
# ---------------------------------------------------------------------------
def test_fallback_answer_single_value() -> None:
    qa = make_qa({}, [])
    assert qa._fallback_answer("营收是多少", ["revenue"], [[588.8]], []) == "revenue：588.8"
    assert qa._fallback_answer("what is revenue", ["revenue"], [[588.8]], []) == "revenue: 588.8"


def test_fallback_answer_empty_rows() -> None:
    qa = make_qa({}, [])
    assert "没有返回数据" in qa._fallback_answer("营收是多少", ["revenue"], [], [])
    assert "no rows" in qa._fallback_answer("what is revenue", ["revenue"], [], [])


def test_fallback_answer_multi_rows() -> None:
    qa = make_qa({}, [])
    text = qa._fallback_answer(
        "哪个城市卖得最好", ["city", "revenue"], [["南京", 100], ["苏州", 80]], []
    )
    assert "共 2 行" in text
    assert "南京" in text


def test_execute_appends_limit_and_uses_readonly() -> None:
    class ReadonlyConnector(FakeConnector):
        def __init__(self):
            super().__init__()
            self.calls: list[tuple[str, int]] = []

        def execute_readonly(self, sql: str, max_rows: int = 500):
            self.calls.append((sql, max_rows))
            return ["a"], [[1]]

    connector = ReadonlyConnector()
    qa = make_qa({}, [], connector=connector)
    columns, rows, elapsed = qa._execute("SELECT 1", 50)

    assert columns == ["a"] and rows == [[1]]
    assert connector.calls[0][0].strip().endswith("LIMIT 50")
    assert elapsed >= 0


def test_execute_keeps_existing_limit() -> None:
    class ReadonlyConnector(FakeConnector):
        def __init__(self):
            super().__init__()
            self.calls: list[str] = []

        def execute_readonly(self, sql: str, max_rows: int = 500):
            self.calls.append(sql)
            return ["a"], []

    connector = ReadonlyConnector()
    qa = make_qa({}, [], connector=connector)
    qa._execute("SELECT 1 LIMIT 5", 50)
    assert connector.calls[0].count("LIMIT") == 1


def test_keyword_recall_matches_term_and_column() -> None:
    tables = {
        "invoicelines": table("invoicelines", ["extendedprice"]),
        "colors": table("colors", ["colorname"]),
    }
    qa = make_qa(tables, [])
    hits = qa._keyword_tables("USB drive revenue by extendedprice")
    assert "invoicelines" in hits
    assert "colors" not in hits


def test_module_exports_default_max_rows() -> None:
    assert qa_module.DEFAULT_MAX_ROWS >= 50
