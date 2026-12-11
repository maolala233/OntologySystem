"""MySQL 真实库 smoke：建演示库 → API 接入 → 扫描 → 编译 → 校验。

用法（在 src/backend 下）：
  MYSQL_HOST=192.168.209.128 MYSQL_PORT=3309 MYSQL_PASSWORD=... \
  PROJECT_ID=723 python scripts/data_ontology_mysql_smoke.py

会在源库创建并覆盖数据库 `ontology_demo`（仅供测试）。
"""

from __future__ import annotations

import os
import sys

import pymysql
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.api.auth import create_access_token  # noqa: E402

BASE = os.environ.get("ONTOLOGY_API", "http://127.0.0.1:3001")
PROJECT_ID = int(os.environ.get("PROJECT_ID", "723"))
HOST = os.environ.get("MYSQL_HOST", "192.168.209.128")
PORT = int(os.environ.get("MYSQL_PORT", "3309"))
USER = os.environ.get("MYSQL_USER", "root")
PASSWORD = os.environ.get("MYSQL_PASSWORD", "password")


def prepare_database() -> None:
    conn = pymysql.connect(
        host=HOST, port=PORT, user=USER, password=PASSWORD, charset="utf8mb4", autocommit=True
    )
    cur = conn.cursor()
    cur.execute("DROP DATABASE IF EXISTS ontology_demo")
    cur.execute("CREATE DATABASE ontology_demo CHARACTER SET utf8mb4")
    cur.execute("USE ontology_demo")
    cur.execute(
        "CREATE TABLE customers (customer_id INT PRIMARY KEY, name VARCHAR(64), email VARCHAR(128))"
    )
    cur.execute(
        "CREATE TABLE orders (order_id INT PRIMARY KEY, customer_id INT, amount DECIMAL(10,2), "
        "order_date DATE, FOREIGN KEY (customer_id) REFERENCES customers(customer_id))"
    )
    cur.execute(
        "INSERT INTO customers VALUES (1,'Alice','alice@example.com'),(2,'Bob','bob@example.com'),"
        "(3,'Cathy','cathy@example.com')"
    )
    cur.execute(
        "INSERT INTO orders VALUES (11,1,100.00,'2024-01-01'),(12,1,200.00,'2024-01-02'),"
        "(13,2,50.00,'2024-01-03')"
    )
    conn.close()


def main() -> None:
    prepare_database()
    headers = {"Authorization": f"Bearer {create_access_token({'sub': 'admin'})}"}
    base = f"{BASE}/api/data-ontology"

    resp = requests.post(
        f"{base}/projects/{PROJECT_ID}/sources/db",
        headers=headers,
        json={
            "name": "MySQL Demo",
            "host": HOST,
            "port": PORT,
            "user": USER,
            "password": PASSWORD,
            "database": "ontology_demo",
        },
        timeout=120,
    )
    resp.raise_for_status()
    source_id = resp.json()["id"]

    catalog = requests.get(f"{base}/sources/{source_id}/catalog", headers=headers, timeout=60).json()
    email = next(
        c
        for t in catalog["tables"]
        if t["table"] == "customers"
        for c in t["columns"]
        if c["name"] == "email"
    )
    customer_id = next(
        c
        for t in catalog["tables"]
        if t["table"] == "customers"
        for c in t["columns"]
        if c["name"] == "customer_id"
    )
    assert email["is_pii"] is True and email["sample_values"] == []
    assert customer_id["sample_values"] and all(str(v).isdigit() for v in customer_id["sample_values"])

    compile_resp = requests.post(
        f"{base}/sources/{source_id}/compile",
        headers=headers,
        params={"run_metrics": "true"},
        timeout=1800,
    )
    compile_resp.raise_for_status()
    result = compile_resp.json()
    print("compile", result)

    terms = requests.get(
        f"{base}/projects/{PROJECT_ID}/terms", headers=headers,
        params={"source_id": source_id}, timeout=60,
    ).json()
    rels = requests.get(
        f"{base}/projects/{PROJECT_ID}/relationships", headers=headers,
        params={"source_id": source_id}, timeout=60,
    ).json()
    assert len(terms) == 2, terms
    assert any(
        r["source_table"] == "orders" and r["source_column"] == "customer_id"
        and r["target_table"] == "customers"
        for r in rels
    ), rels
    print("MYSQL smoke OK")


if __name__ == "__main__":
    main()
