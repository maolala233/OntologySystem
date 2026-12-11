# SPDX-License-Identifier: Apache-2.0
"""数据源连接器（首期：文件型 → SQLite；库型预留）。

只依赖标准库 sqlite3 + pandas，不引入新的服务端进程。
"""

from __future__ import annotations

import dataclasses
import os
import re
import sqlite3
from collections.abc import Iterable
from typing import Any

import pandas as pd

#: 与 auto-ontology 对齐的采样上限。
SAMPLE_LIMIT = 1000


@dataclasses.dataclass
class ColumnMeta:
    name: str
    data_type: str
    ordinal: int
    is_nullable: bool
    is_pk: bool = False


@dataclasses.dataclass
class ForeignKeyMeta:
    source_column: str
    target_table: str
    target_column: str


@dataclasses.dataclass
class TableMeta:
    schema: str
    name: str
    table_type: str
    columns: list[ColumnMeta]
    pk: list[str]
    fks: list[ForeignKeyMeta]
    row_count: int | None = None
    description: str | None = None


def quote_identifier(name: str, dialect: str = "sqlite") -> str:
    """标识符引用（SQLite/DuckDB 用双引号）。"""
    safe = str(name or "").replace('"', '""')
    return f'"{safe}"'


def _safe_table_name(name: str) -> str:
    """把 sheet 名/文件名归一成可查询的表名。"""
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "_", str(name or "").strip())
    cleaned = cleaned.strip("_")
    return cleaned or "table"


class SQLiteConnector:
    """对单个 SQLite 文件的只读封装。"""

    dialect = "sqlite"

    def __init__(self, path: str):
        self.path = path
        if not os.path.exists(path):
            raise FileNotFoundError(path)

    # -- 基础 ----------------------------------------------------------
    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def qualify(self, schema: str | None, table: str) -> str:
        return quote_identifier(table, self.dialect)

    def quote_column(self, name: str) -> str:
        return quote_identifier(name, self.dialect)

    def query_df(self, sql: str, params: Iterable[Any] = ()) -> pd.DataFrame:
        with self.connect() as conn:
            return pd.read_sql_query(sql, conn, params=list(params))

    def list_tables(self) -> list[TableMeta]:
        tables: list[TableMeta] = []
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT name, type FROM sqlite_master "
                "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            ).fetchall()
            for row in rows:
                name = row["name"]
                cols = self._columns(conn, name)
                pk = self._primary_key(conn, name)
                fks = self._foreign_keys(conn, name)
                count = self._row_count(conn, name)
                tables.append(
                    TableMeta(
                        schema="main",
                        name=name,
                        table_type=row["type"],
                        columns=cols,
                        pk=pk,
                        fks=fks,
                        row_count=count,
                    )
                )
        return tables

    def _columns(self, conn: sqlite3.Connection, table: str) -> list[ColumnMeta]:
        rows = conn.execute(f"PRAGMA table_info({quote_identifier(table)})").fetchall()
        cols: list[ColumnMeta] = []
        for r in rows:
            cols.append(
                ColumnMeta(
                    name=r["name"],
                    data_type=str(r["type"] or "").upper() or "TEXT",
                    ordinal=int(r["cid"]),
                    is_nullable=not bool(r["notnull"]),
                    is_pk=bool(r["pk"]),
                )
            )
        return cols

    def _primary_key(self, conn: sqlite3.Connection, table: str) -> list[str]:
        rows = conn.execute(f"PRAGMA table_info({quote_identifier(table)})").fetchall()
        return [r["name"] for r in rows if r["pk"]]

    def _foreign_keys(self, conn: sqlite3.Connection, table: str) -> list[ForeignKeyMeta]:
        rows = conn.execute(
            f"PRAGMA foreign_key_list({quote_identifier(table)})"
        ).fetchall()
        out = []
        for r in rows:
            out.append(
                ForeignKeyMeta(
                    source_column=r["from"],
                    target_table=r["table"],
                    target_column=r["to"],
                )
            )
        return out

    def _row_count(self, conn: sqlite3.Connection, table: str) -> int | None:
        try:
            return int(
                conn.execute(
                    f"SELECT COUNT(*) AS c FROM {quote_identifier(table)}"
                ).fetchone()["c"]
            )
        except Exception:  # noqa: BLE001 — 统计失败不影响目录
            return None

    # -- 采样与数据验证 -------------------------------------------------
    def sample_table(self, table: str, limit: int = SAMPLE_LIMIT) -> pd.DataFrame:
        return self.query_df(
            f"SELECT * FROM {quote_identifier(table)} LIMIT ?", (limit,)
        )

    def distinct_values(
        self, table: str, column: str, limit: int | None = 200
    ) -> list[Any]:
        """列的非空 distinct 值；limit=None 时取全列（用于值包含复核）。"""
        try:
            sql = (
                f"SELECT DISTINCT {quote_identifier(column)} AS v "
                f"FROM {quote_identifier(table)} "
                f"WHERE {quote_identifier(column)} IS NOT NULL"
            )
            params: tuple[Any, ...] = ()
            if limit is not None:
                sql += " LIMIT ?"
                params = (limit,)
            df = self.query_df(sql, params)
            return df["v"].tolist()
        except Exception:  # noqa: BLE001
            return []

    def join_returns_rows(
        self, left_table: str, left_col: str, right_table: str, right_col: str
    ) -> bool:
        sql = (
            f"SELECT 1 AS hit FROM {quote_identifier(left_table)} a "
            f"JOIN {quote_identifier(right_table)} b "
            f"ON a.{quote_identifier(left_col)} = b.{quote_identifier(right_col)} "
            f"LIMIT 1"
        )
        try:
            with self.connect() as conn:
                return conn.execute(sql).fetchone() is not None
        except Exception:  # noqa: BLE001
            # 类型不兼容时按文本再试一次（对齐 auto-ontology 的 cast 重试）
            try:
                sql_text = (
                    f"SELECT 1 AS hit FROM {quote_identifier(left_table)} a "
                    f"JOIN {quote_identifier(right_table)} b "
                    f"ON CAST(a.{quote_identifier(left_col)} AS TEXT) "
                    f"= CAST(b.{quote_identifier(right_col)} AS TEXT) LIMIT 1"
                )
                with self.connect() as conn:
                    return conn.execute(sql_text).fetchone() is not None
            except Exception:  # noqa: BLE001
                return False


def _ensure_dir(path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)


def build_sqlite_from_file(source_file: str, db_path: str) -> list[str]:
    """CSV/XLSX → SQLite（每个 sheet/文件一张表），返回表名。

    只读打开源文件；写库仅在 db_path，互相隔离。
    """
    _ensure_dir(db_path)
    lower = source_file.lower()
    tables: list[str] = []
    with sqlite3.connect(db_path) as conn:
        if lower.endswith((".xlsx", ".xls")):
            sheets = pd.read_excel(source_file, sheet_name=None, dtype=object)
            for sheet_name, df in sheets.items():
                if df is None or df.empty:
                    continue
                name = _safe_table_name(sheet_name)
                df.columns = [str(c) for c in df.columns]
                df.to_sql(name, conn, if_exists="replace", index=False)
                tables.append(name)
        elif lower.endswith((".csv", ".txt")):
            df = pd.read_csv(source_file)
            if df.empty:
                return []
            name = _safe_table_name(os.path.splitext(os.path.basename(source_file))[0])
            df.columns = [str(c) for c in df.columns]
            df.to_sql(name, conn, if_exists="replace", index=False)
            tables.append(name)
        else:
            raise ValueError(f"不支持的文件类型: {source_file}")
    return tables
