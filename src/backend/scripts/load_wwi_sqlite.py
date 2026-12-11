# SPDX-License-Identifier: Apache-2.0
"""把 NVIDIA auto-ontology-eval 的 WWI（Wide World Importers）数据集灌进 SQLite。

用途：本机没有 PostgreSQL 时，用同一份 DDL + CSV 在 SQLite 上验证结构化本体
构建与问答链路（表名统一成 `schema_table` 小写形式，外键按 05_fkeys.sql 还原）。

用法：
    python scripts/load_wwi_sqlite.py \
        --src ../auto-ontology-eval/datasets/wideworldimporters \
        --out temp/wwi.sqlite
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
from pathlib import Path

import pandas as pd

TYPE_MAP = {
    "integer": "INTEGER",
    "int": "INTEGER",
    "bigint": "INTEGER",
    "smallint": "INTEGER",
    "bit": "INTEGER",
    "numeric": "REAL",
    "decimal": "REAL",
    "real": "REAL",
    "double precision": "REAL",
    "money": "REAL",
    "date": "TEXT",
    "timestamp": "TEXT",
    "timestamp without time zone": "TEXT",
    "time": "TEXT",
    "varchar": "TEXT",
    "character varying": "TEXT",
    "nvarchar": "TEXT",
    "char": "TEXT",
    "character": "TEXT",
    "text": "TEXT",
    "ntext": "TEXT",
    "geography": "TEXT",
    "varbinary": "BLOB",
    "image": "BLOB",
}

CREATE_RE = re.compile(
    r"CREATE TABLE\s+(?P<name>[A-Za-z_][\w]*\.[A-Za-z_][\w]*)\s*\((?P<body>.*?)\n\);",
    re.S | re.I,
)
FK_RE = re.compile(
    r"ALTER TABLE\s+(?:ONLY\s+)?(?P<child>[\w.]+)\s+ADD CONSTRAINT\s+\S+\s+"
    r"FOREIGN KEY\s*\((?P<col>[^)]+)\)\s+REFERENCES\s+(?P<parent>[\w.]+)\s*\((?P<pcol>[^)]+)\)",
    re.S | re.I,
)
PK_RE = re.compile(r"PRIMARY KEY\s*\((?P<cols>[^)]+)\)", re.I)
IDENT = re.compile(r"^[A-Za-z_]\w*$")


def sqlite_name(qualified: str) -> str:
    schema, _, table = qualified.partition(".")
    return f"{schema}_{table}".lower() if table else qualified.lower()


def strip_ident(name: str) -> str:
    return name.strip().strip('"').strip("`").replace('"', "")


def parse_type(raw: str) -> str:
    text = raw.strip().lower()
    text = re.sub(r"\([^)]*\)", "", text).strip()
    return TYPE_MAP.get(text, "TEXT")


def parse_columns(body: str) -> tuple[list[tuple[str, str]], list[str]]:
    """返回 [(列名, 类型)] 与主键列名列表；跳过表级约束行。"""
    columns: list[tuple[str, str]] = []
    pk: list[str] = []
    for line in body.splitlines():
        line = line.strip().rstrip(",")
        if not line or line.startswith("--"):
            continue
        if line.upper().startswith(("CONSTRAINT", "PRIMARY KEY", "FOREIGN KEY", "UNIQUE", "CHECK")):
            match = PK_RE.search(line)
            if match:
                pk = [strip_ident(c) for c in match.group("cols").split(",")]
            continue
        match = re.match(r'^("?[^"\s]+"?)\s+(.+)$', line)
        if not match:
            continue
        name = strip_ident(match.group(1))
        if not IDENT.match(name):
            continue
        rest = match.group(2)
        columns.append((name, parse_type(rest.split()[0] if rest.split() else "text")))
    return columns, pk


def build_schema(
    ddl_dir: Path, skip_archive: bool
) -> tuple[dict[str, list[tuple[str, str]]], dict[str, list[str]], dict[str, list[tuple[str, str, str]]]]:
    tables: dict[str, list[tuple[str, str]]] = {}
    pks: dict[str, list[str]] = {}
    fks: dict[str, list[tuple[str, str, str]]] = {}
    for path in sorted(ddl_dir.glob("*.sql")):
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.name.startswith("03"):
            for match in CREATE_RE.finditer(text):
                name = sqlite_name(match.group("name"))
                if skip_archive and name.endswith("_archive"):
                    continue
                columns, pk = parse_columns(match.group("body"))
                if not columns:
                    continue
                tables[name] = columns
                if pk:
                    pks[name] = pk
        elif path.name.startswith("05"):
            for match in FK_RE.finditer(text):
                child = sqlite_name(match.group("child"))
                parent = sqlite_name(match.group("parent"))
                col = strip_ident(match.group("col"))
                pcol = strip_ident(match.group("pcol"))
                fks.setdefault(child, []).append((col, parent, pcol))
    return tables, pks, fks


def create_tables(
    conn: sqlite3.Connection,
    tables: dict[str, list[tuple[str, str]]],
    pks: dict[str, list[str]],
    fks: dict[str, list[tuple[str, str, str]]],
) -> None:
    for name, columns in tables.items():
        lines = [f'  "{col}" {dtype}' for col, dtype in columns]
        if pks.get(name):
            cols = ", ".join(f'"{c}"' for c in pks[name])
            lines.append(f"  PRIMARY KEY ({cols})")
        for col, parent, pcol in fks.get(name, []):
            if parent not in tables:
                continue
            if not any(c.lower() == col.lower() for c, _ in columns):
                continue
            parent_cols = {c.lower() for c, _ in tables[parent]}
            if pcol.lower() not in parent_cols:
                continue
            lines.append(
                f'  FOREIGN KEY ("{col}") REFERENCES "{parent}"("{pcol}")'
            )
        conn.execute(f'CREATE TABLE IF NOT EXISTS "{name}" (\n' + ",\n".join(lines) + "\n)")


def load_csv(
    conn: sqlite3.Connection, name: str, csv_path: Path, columns: list[tuple[str, str]]
) -> int:
    frame = pd.read_csv(csv_path, dtype=str, keep_default_na=False, na_values=[""])
    keep = [c for c, _ in columns if c in frame.columns]
    if not keep:
        return 0
    frame = frame[keep]
    frame.columns = keep
    # SQLite 单条语句最多 999 个绑定变量，按列数折算每批行数
    batch = max(1, min(2000, 900 // max(1, len(keep))))
    frame.to_sql(
        name, conn, if_exists="append", index=False, chunksize=batch, method="multi"
    )
    return len(frame)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--src",
        default="temp/auto-ontology-eval/datasets/wideworldimporters",
        help="包含 ddl/ 与 data/ 的数据集目录",
    )
    parser.add_argument("--out", default="temp/wwi.sqlite")
    parser.add_argument(
        "--include-archive", action="store_true", help="连 *_archive 表一起导入（更慢更大）"
    )
    args = parser.parse_args()

    root = Path(args.src).resolve()
    if not (root / "ddl").exists():
        raise SystemExit(f"找不到 DDL 目录: {root / 'ddl'}")
    tables, pks, fks = build_schema(root / "ddl", skip_archive=not args.include_archive)
    print(f"表定义: {len(tables)} 张，外键约束: {sum(len(v) for v in fks.values())} 条")

    out = Path(args.out).resolve()
    os.makedirs(out.parent, exist_ok=True)
    if out.exists():
        out.unlink()
    conn = sqlite3.connect(out)
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        create_tables(conn, tables, pks, fks)
        conn.commit()

        data_dir = root / "data"
        loaded = skipped = 0
        for name in tables:
            candidates = [
                data_dir / f"{name}.csv",
                data_dir / f"{name.title()}.csv",
            ]
            # 原始 CSV 文件名形如 Sales.Invoices.csv
            schema, _, table = name.partition("_")
            candidates.append(data_dir / f"{schema.title()}.{table.title()}.csv")
            path = next((c for c in candidates if c.exists()), None)
            if path is None:
                skipped += 1
                print(f"  跳过（无 CSV）: {name}")
                continue
            rows = load_csv(conn, name, path, tables[name])
            conn.commit()
            loaded += 1
            print(f"  载入 {name}: {rows} 行")
        print(f"完成：{loaded} 张表载入，{skipped} 张跳过 → {out}")
        conn.execute("ANALYZE")
        conn.commit()
    finally:
        conn.close()
    print(f"文件大小: {out.stat().st_size / 1024 / 1024:.1f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
