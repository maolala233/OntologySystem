# SPDX-License-Identifier: Apache-2.0
"""MySQL 只读连接器（首期真实库接入）。

约束：
- 连接后执行 `SET SESSION TRANSACTION READ ONLY`，只允许 SELECT；
- 只读 information_schema / 采样 / DISTINCT / JOIN 探测；
- 不建表、不写入源库。
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pandas as pd

from app.data_ontology.connectors import (
    SAMPLE_LIMIT,
    ColumnMeta,
    ForeignKeyMeta,
    TableMeta,
)


def _quote(name: str) -> str:
    return "`" + str(name or "").replace("`", "``") + "`"


@dataclasses.dataclass
class MySQLConfig:
    host: str
    port: int
    user: str
    password: str
    database: str
    connect_timeout: int = 8


class MySQLConnector:
    dialect = "mysql"

    def __init__(
        self,
        host: str,
        port: int = 3306,
        user: str = "root",
        password: str = "",
        database: str = "",
        connect_timeout: int = 8,
    ):
        self.config = MySQLConfig(
            host=host,
            port=int(port),
            user=user,
            password=password,
            database=database,
            connect_timeout=int(connect_timeout),
        )

    def connect(self, *, dict_rows: bool = False):
        import pymysql

        conn = pymysql.connect(
            host=self.config.host,
            port=self.config.port,
            user=self.config.user,
            password=self.config.password,
            database=self.config.database,
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor
            if dict_rows
            else pymysql.cursors.Cursor,
            connect_timeout=self.config.connect_timeout,
            read_timeout=120,
            autocommit=True,
        )
        with conn.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION READ ONLY")
        return conn

    def qualify(self, schema: str | None, table: str) -> str:
        return f"{_quote(schema or self.config.database)}.{_quote(table)}"

    def quote_column(self, name: str) -> str:
        return _quote(name)

    def query_df(self, sql: str, params: Any = ()) -> pd.DataFrame:
        with self.connect() as conn:
            return pd.read_sql_query(sql, conn, params=params)

    def list_tables(self) -> list[TableMeta]:
        schema = self.config.database
        with self.connect(dict_rows=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT TABLE_NAME, TABLE_TYPE, TABLE_ROWS FROM information_schema.TABLES "
                    "WHERE TABLE_SCHEMA=%s AND TABLE_TYPE IN ('BASE TABLE','VIEW') "
                    "ORDER BY TABLE_NAME",
                    (schema,),
                )
                table_rows = cur.fetchall()
                tables: list[TableMeta] = []
                for row in table_rows:
                    name = row["TABLE_NAME"]
                    cur.execute(
                        "SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, ORDINAL_POSITION, COLUMN_KEY "
                        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s "
                        "ORDER BY ORDINAL_POSITION",
                        (schema, name),
                    )
                    columns = [
                        ColumnMeta(
                            name=c["COLUMN_NAME"],
                            data_type=str(c["DATA_TYPE"] or "").upper() or "TEXT",
                            ordinal=int(c["ORDINAL_POSITION"] or 0),
                            is_nullable=str(c["IS_NULLABLE"]).upper() == "YES",
                            is_pk=str(c["COLUMN_KEY"]).upper() == "PRI",
                        )
                        for c in cur.fetchall()
                    ]
                    cur.execute(
                        "SELECT COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME "
                        "FROM information_schema.KEY_COLUMN_USAGE "
                        "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND REFERENCED_TABLE_NAME IS NOT NULL",
                        (schema, name),
                    )
                    fks = [
                        ForeignKeyMeta(
                            source_column=f["COLUMN_NAME"],
                            target_table=f["REFERENCED_TABLE_NAME"],
                            target_column=f["REFERENCED_COLUMN_NAME"],
                        )
                        for f in cur.fetchall()
                    ]
                    tables.append(
                        TableMeta(
                            schema=schema,
                            name=name,
                            table_type="view"
                            if str(row["TABLE_TYPE"]).upper() == "VIEW"
                            else "table",
                            columns=columns,
                            pk=[c.name for c in columns if c.is_pk],
                            fks=fks,
                            row_count=int(row["TABLE_ROWS"] or 0) or None,
                        )
                    )
                return tables

    def sample_table(self, table: str, limit: int = SAMPLE_LIMIT) -> pd.DataFrame:
        return self.query_df(
            f"SELECT * FROM {self.qualify(None, table)} LIMIT {int(limit)}"
        )

    def distinct_values(
        self, table: str, column: str, limit: int | None = 200
) -> list[Any]:
        sql = (
            f"SELECT DISTINCT {_quote(column)} AS v FROM {self.qualify(None, table)} "
            f"WHERE {_quote(column)} IS NOT NULL"
        )
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        try:
            df = self.query_df(sql)
            return df["v"].tolist()
        except Exception:  # noqa: BLE001
            return []

    def join_returns_rows(
        self, left_table: str, left_col: str, right_table: str, right_col: str
    ) -> bool:
        left = self.qualify(None, left_table)
        right = self.qualify(None, right_table)
        sql = (
            f"SELECT 1 AS hit FROM {left} a JOIN {right} b "
            f"ON a.{_quote(left_col)} = b.{_quote(right_col)} LIMIT 1"
        )
        try:
            with self.connect(dict_rows=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(sql)
                    return cur.fetchone() is not None
        except Exception:  # noqa: BLE001
            sql = (
                f"SELECT 1 AS hit FROM {left} a JOIN {right} b "
                f"ON CAST(a.{_quote(left_col)} AS CHAR) = CAST(b.{_quote(right_col)} AS CHAR) "
                f"LIMIT 1"
            )
            try:
                with self.connect(dict_rows=True) as conn:
                    with conn.cursor() as cur:
                        cur.execute(sql)
                        return cur.fetchone() is not None
            except Exception:  # noqa: BLE001
                return False
