# SPDX-License-Identifier: Apache-2.0
"""S1 目录摄取与画像的单元测试（纯 SQLite，不依赖平台数据库）。"""

from __future__ import annotations

import sqlite3

import pandas as pd

from app.data_ontology.catalog import (
    containment,
    extract_catalog,
    fk_base_name,
    infer_date_format,
    looks_like_fk_name,
    normalize_value,
    profile_table,
)
from app.data_ontology.connectors import SQLiteConnector, build_sqlite_from_file


def test_build_sqlite_from_csv(tmp_path):
    csv_path = tmp_path / "customers.csv"
    pd.DataFrame(
        {
            "customer_id": [1, 2, 3],
            "name": ["Alice", "Bob", "Cathy"],
            "created": ["2024-01-01", "2024-02-01", "2024-03-01"],
        }
    ).to_csv(csv_path, index=False)
    db_path = str(tmp_path / "data.sqlite")

    tables = build_sqlite_from_file(str(csv_path), db_path)

    assert tables == ["customers"]
    connector = SQLiteConnector(db_path)
    meta = extract_catalog(connector)
    assert len(meta) == 1
    assert meta[0].name == "customers"
    assert {c.name for c in meta[0].columns} == {"customer_id", "name", "created"}


def test_profile_uniqueness_and_date_format(tmp_path):
    csv_path = tmp_path / "orders.csv"
    pd.DataFrame(
        {
            "order_id": [1, 2, 3, 4],
            "customer_id": [1, 1, 2, 2],
            "order_date": ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"],
            "status": ["paid", "paid", "open", "open"],
        }
    ).to_csv(csv_path, index=False)
    db_path = str(tmp_path / "data.sqlite")
    build_sqlite_from_file(str(csv_path), db_path)
    connector = SQLiteConnector(db_path)
    table = extract_catalog(connector)[0]

    profiles = profile_table(connector, table, key_columns={"order_id", "customer_id"})

    assert profiles["order_id"].is_unique is True
    assert profiles["customer_id"].is_unique is False
    assert profiles["customer_id"].distinct_ratio == 0.5
    assert profiles["order_date"].format == "yyyy-MM-dd"
    assert profiles["status"].sample_values
    # key 列落 distinct_values，用于后续外键值包含
    assert profiles["customer_id"].distinct_values == [1, 2]


def test_containment_and_name_helpers():
    assert containment([1, 2], [1, 2, 3]) == 1.0
    assert containment([1, 9], [1, 2, 3]) == 0.5
    assert containment([], [1]) is None
    assert normalize_value("  A   b ") == "a b"

    assert looks_like_fk_name("customer_id")
    assert looks_like_fk_name("customerId")
    assert not looks_like_fk_name("id")
    assert not looks_like_fk_name("amount")
    assert fk_base_name("customer_id") == "customer"
    assert fk_base_name("customerId") == "customer"


def test_infer_date_format_ambiguity():
    assert infer_date_format(["2024-01-01", "2024-01-02", "2024-01-03"]) == "yyyy-MM-dd"
    # 全部 <= 12 的 dd/MM/yyyy 无法判定日/月，宁可不给格式
    assert infer_date_format(["01/02/2024", "03/04/2024", "05/06/2024"]) is None
    assert infer_date_format(["13/02/2024", "14/03/2024", "15/04/2024"]) == "dd/MM/yyyy"


def test_extract_declared_foreign_keys(tmp_path):
    db_path = str(tmp_path / "fk.sqlite")
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute(
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, "
            "FOREIGN KEY(customer_id) REFERENCES customers(id))"
        )
        conn.execute("INSERT INTO customers VALUES (1,'A'),(2,'B')")
        conn.execute("INSERT INTO orders VALUES (1,1),(2,2)")
    connector = SQLiteConnector(db_path)
    tables = {t.name: t for t in extract_catalog(connector)}

    assert tables["customers"].pk == ["id"]
    assert tables["orders"].fks[0].source_column == "customer_id"
    assert tables["orders"].fks[0].target_table == "customers"
    assert tables["orders"].fks[0].target_column == "id"
    assert tables["orders"].row_count == 2
