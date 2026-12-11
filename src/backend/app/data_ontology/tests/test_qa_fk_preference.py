# SPDX-License-Identifier: Apache-2.0
"""同一对表有多条外键时的选择：问答链路要走「同名外键」那条。"""

from __future__ import annotations

import pandas as pd

from app.data_ontology.qa import StructuredQA


class _Connector:
    dialect = "sqlite"

    def qualify(self, schema, table):
        return f'"{table}"'

    def quote_column(self, name):
        return f'"{name}"'

    def query_df(self, sql):  # pragma: no cover - 本文件用不到
        return pd.DataFrame({"v": []})


def _qa(tables, relationships):
    qa = object.__new__(StructuredQA)
    qa.project_id = 1
    qa.source = type("S", (), {"id": 1, "name": "demo"})()
    qa.connector = _Connector()
    qa.dialect = "sqlite"
    qa.warnings = []
    qa._tables = tables
    qa._terms = []
    qa._relationships = relationships
    qa._metrics = []
    qa.llm = None
    return qa


def _table(name, columns):
    return {
        "id": 1,
        "schema": "main",
        "name": name,
        "row_count": 100,
        "term_name": name,
        "description": None,
        "columns": [
            {
                "name": col,
                "data_type": "TEXT",
                "is_pk": col == "InvoiceID",
                "fk": fk,
                "business_name": None,
                "description": None,
            }
            for col, fk in columns
        ],
    }


def test_prefers_foreign_key_named_like_target_pk() -> None:
    """Invoices 同时有 CustomerID / BillToCustomerID 两条外键，应选同名那条。"""
    tables = {
        "sales_invoices": _table(
            "sales_invoices",
            [("InvoiceID", None), ("CustomerID", "sales_customers.CustomerID"),
             ("BillToCustomerID", "sales_customers.CustomerID")],
        ),
        "sales_customers": _table("sales_customers", [("CustomerID", None)]),
        "sales_invoicelines": _table(
            "sales_invoicelines",
            [("InvoiceLineID", None), ("InvoiceID", "sales_invoices.InvoiceID")],
        ),
    }
    # 编译期只留下了带前缀那条语义关系
    relationships = [
        {
            "source_table": "sales_invoices",
            "source_column": "BillToCustomerID",
            "target_table": "sales_customers",
            "target_column": "CustomerID",
            "method": "declared",
            "use_in_join_paths": True,
        }
    ]
    qa = _qa(tables, relationships)
    graph = qa._relationship_graph()
    nodes, edges, skeleton = qa._build_skeleton(
        ["sales_invoicelines", "sales_customers"], graph
    )

    assert set(nodes) == {"sales_invoicelines", "sales_invoices", "sales_customers"}
    assert 'JOIN "sales_customers" AS t3 ON t3."CustomerID" = t2."CustomerID"' in skeleton
    assert "BillToCustomerID" not in skeleton


def test_catalog_fk_edges_supplement_semantic_relationships() -> None:
    """语义关系为空时（指标/关系阶段没跑），目录 FK 仍能让问答连起来。"""
    tables = {
        "sales_invoices": _table(
            "sales_invoices", [("InvoiceID", None), ("CustomerID", "sales_customers.CustomerID")]
        ),
        "sales_customers": _table("sales_customers", [("CustomerID", None)]),
    }
    qa = _qa(tables, [])
    graph = qa._relationship_graph()
    assert graph["sales_invoices"][0]["to"] == "sales_customers"
