"""Chinook 真实数据 smoke：建库 → 扫描 → 编译 → 校验。

数据来自 auto-ontology 仓库：
  dev_tools/fixtures/sql/chinook.sql（11 表、11 条声明外键）

两种模式：
  SMOKE_MODE=fk   （默认）保留外键声明：10 Term / 53 属性 / 11 declared / 0 inferred
  SMOKE_MODE=nofk         去掉外键声明：11 Term / 64 属性 / 0 declared / 11 inferred

用法（在 src/backend 下）：
  AUTO_ONTOLOGY_SQL=D:/python_code/auto-ontology/dev_tools/fixtures/sql/chinook.sql \
  PROJECT_ID=723 SMOKE_MODE=nofk python scripts/data_ontology_chinook_smoke.py
"""

from __future__ import annotations

import datetime
import os
import re
import sqlite3
import sys

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.api.auth import create_access_token  # noqa: E402

BASE = os.environ.get("ONTOLOGY_API", "http://127.0.0.1:3001")
PROJECT_ID = int(os.environ.get("PROJECT_ID", "723"))
MODE = os.environ.get("SMOKE_MODE", "fk").lower()
SQL = os.environ.get(
    "AUTO_ONTOLOGY_SQL",
    r"D:\python_code\auto-ontology\dev_tools\fixtures\sql\chinook.sql",
)
DB = os.path.join(
    os.getcwd(), "temp", "chinook.sqlite" if MODE == "fk" else "chinook_nofk.sqlite"
)


def build_db() -> None:
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    if os.path.exists(DB):
        os.remove(DB)
    with open(SQL, "r", encoding="utf-8", errors="ignore") as handle:
        script = handle.read()
    if MODE == "nofk":
        lines = [
            line
            for line in script.splitlines()
            if "FOREIGN KEY" not in line.upper()
            and not line.strip().upper().startswith("ON DELETE")
        ]
        script = re.sub(r",\s*\n\s*\);", "\n);", "\n".join(lines))
    conn = sqlite3.connect(DB)
    conn.executescript(script)
    conn.commit()
    conn.close()


def main() -> None:
    if not os.path.exists(SQL):
        raise SystemExit(f"找不到 Chinook SQL: {SQL}")
    build_db()

    import pymysql

    mysql = pymysql.connect(
        host=os.environ.get("MYSQL_HOST", "192.168.209.128"),
        port=int(os.environ.get("MYSQL_PORT", "3309")),
        user="root",
        password=os.environ.get("MYSQL_PASSWORD", "password"),
        database=os.environ.get("MYSQL_DATABASE", "ontology_db"),
        charset="utf8mb4",
        autocommit=True,
    )
    cur = mysql.cursor()
    name = "Chinook (smoke fk)" if MODE == "fk" else "Chinook (smoke nofk)"
    cur.execute(
        "SELECT id FROM data_sources WHERE project_id=%s AND name=%s ORDER BY id DESC LIMIT 1",
        (PROJECT_ID, name),
    )
    row = cur.fetchone()
    if row is None:
        cur.execute(
            "INSERT INTO data_sources (project_id, name, kind, dialect, file_path, status, created_by, created_at) "
            "VALUES (%s, %s, 'file', 'sqlite', %s, 'ready', 1, %s)",
            (PROJECT_ID, name, DB, datetime.datetime.utcnow()),
        )
        source_id = cur.lastrowid
    else:
        source_id = row[0]

    headers = {"Authorization": f"Bearer {create_access_token({'sub': 'admin'})}"}
    base = f"{BASE}/api/data-ontology"
    params = {"source_id": source_id}

    requests.post(f"{base}/sources/{source_id}/reset", headers=headers, timeout=120).raise_for_status()
    scan = requests.post(f"{base}/sources/{source_id}/scan", headers=headers, timeout=600)
    scan.raise_for_status()
    print("scan", scan.json())

    compile_resp = requests.post(
        f"{base}/sources/{source_id}/compile",
        headers=headers,
        params={"run_metrics": "true" if MODE == "fk" else "false"},
        timeout=1800,
    )
    compile_resp.raise_for_status()
    print("compile", compile_resp.json())

    terms = requests.get(f"{base}/projects/{PROJECT_ID}/terms", headers=headers, params=params, timeout=120).json()
    rels = requests.get(f"{base}/projects/{PROJECT_ID}/relationships", headers=headers, params=params, timeout=120).json()
    metrics = requests.get(f"{base}/projects/{PROJECT_ID}/metrics", headers=headers, params=params, timeout=120).json()
    bundle = requests.get(f"{base}/projects/{PROJECT_ID}/mapping-bundle", headers=headers, params=params, timeout=120).json()

    declared = [r for r in rels if r["method"] == "declared"]
    inferred = [r for r in rels if r["method"] != "declared"]
    print(
        f"mode={MODE} terms={len(terms)} properties={len(bundle['properties'])} "
        f"declared={len(declared)} inferred={len(inferred)} metrics={len(metrics)}"
    )
    for r in inferred:
        print(
            f"  - {r['source_table']}.{r['source_column']} -> "
            f"{r['target_table']}.{r['target_column']} [{r['method']}] "
            f"containment={r['containment']} join={r['join_verified']}"
        )

    if MODE == "fk":
        assert len(terms) == 10, len(terms)
        assert len(bundle["properties"]) == 53, len(bundle["properties"])
        assert len(declared) == 11, len(declared)
        assert len(inferred) == 0, inferred
        assert all("group by" not in (m["expression"] or "").lower() for m in metrics)
    else:
        # 复合主键且全列为键 → 自动识别 junction（PlaylistTrack 不建 Term）
        assert len(terms) == 10, len(terms)
        assert len(bundle["properties"]) == 62, len(bundle["properties"])
        assert len(declared) == 0, len(declared)
        assert len(inferred) >= 10, f"inferred {len(inferred)}"
        assert all(r["join_verified"] for r in inferred)
    print("Chinook smoke OK")


if __name__ == "__main__":
    main()
