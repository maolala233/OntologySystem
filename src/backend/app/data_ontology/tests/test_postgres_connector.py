# SPDX-License-Identifier: Apache-2.0
"""PostgresConnector 离线单测：用假的 psycopg2 模块，不需要真实 PostgreSQL。

覆盖点：
- 标识符引用（含名字里带双引号）；
- execute_readonly 的静态校验（写操作、多次语句、注释/字面量绕过）与行数截断；
- schema 参数落到 SQL 里（"schema"."table"）；
- list_tables 的 information_schema 解析（列类型、主键、外键、行数估算）。
"""

from __future__ import annotations

import sys
import types
from typing import Any

import pandas as pd
import pytest

from app.data_ontology.postgres_connector import (
    APPLICATION_NAME,
    SESSION_OPTIONS,
    PostgresConfig,
    PostgresConnector,
    _validate_readonly_sql,
)

# --------------------------------------------------------------------------
# 假 psycopg2 / 假连接与游标
# --------------------------------------------------------------------------


class _FakeRealDictCursor:
    """RealDictCursor 的替身，只用于断言 connect() 是否把它传给了 psycopg2。"""


class _FakeCursor:
    """极简游标：按 SQL 里的特征子串取回预置结果，并记录全部执行的 SQL。"""

    def __init__(self, connection: _FakeConnection):
        self.connection = connection
        self.description: list[Any] = []
        self._rows: list[Any] = []
        self._closed = False

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *exc_info: Any) -> bool:
        self._closed = True
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        normalized = " ".join(str(sql).split())
        self.connection.executed.append((normalized, params))
        for needle in self.connection.fail_needles:
            if needle.lower() in normalized.lower():
                self.connection.fail_needles.remove(needle)
                raise RuntimeError(f"模拟 DBAPI 失败：{needle}")
        if normalized.upper().startswith(("SET ", "BEGIN")):
            self.description = []
            self._rows = []
            return
        for needle, columns, rows in self.connection.responses:
            if needle.lower() in normalized.lower():
                self.description = [(name,) for name in columns]
                self._rows = list(rows)
                return
        self.description = [(name,) for name in self.connection.columns]
        self._rows = list(self.connection.rows)

    def fetchall(self) -> list[Any]:
        return self._rows

    def fetchmany(self, size: int | None = None) -> list[Any]:
        if size is None:
            return self._rows
        return self._rows[: int(size)]

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def close(self) -> None:
        self._closed = True


class _FakeConnection:
    """假连接：responses 是 (特征子串, 列名, 行) 三元组列表。"""

    def __init__(
        self,
        responses: list[tuple[str, list[str], list[Any]]] | None = None,
        columns: list[str] | None = None,
        rows: list[Any] | None = None,
        fail_needles: list[str] | None = None,
    ):
        self.responses = list(responses or [])
        self.columns = list(columns or [])
        self.rows = list(rows or [])
        self.fail_needles = list(fail_needles or [])
        self.executed: list[tuple[str, Any]] = []
        self.closed = False

    def cursor(self, *args: Any, **kwargs: Any) -> _FakeCursor:
        return _FakeCursor(self)

    def __enter__(self) -> _FakeConnection:
        return self

    def __exit__(self, *exc_info: Any) -> bool:
        self.closed = True
        return False

    def close(self) -> None:
        self.closed = True

    def sqls(self) -> list[str]:
        return [sql for sql, _ in self.executed]


def _install_fake_psycopg2(monkeypatch: pytest.MonkeyPatch, connection: _FakeConnection) -> list[dict[str, Any]]:
    """把假的 psycopg2 / psycopg2.extras 装进 sys.modules，返回 connect() 的入参记录。"""
    calls: list[dict[str, Any]] = []
    module = types.ModuleType("psycopg2")
    extras = types.ModuleType("psycopg2.extras")

    def connect(**kwargs: Any) -> _FakeConnection:
        calls.append(kwargs)
        return connection

    module.connect = connect  # type: ignore[attr-defined]
    module.extras = extras  # type: ignore[attr-defined]
    module.Error = RuntimeError  # type: ignore[attr-defined]
    extras.RealDictCursor = _FakeRealDictCursor  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psycopg2", module)
    monkeypatch.setitem(sys.modules, "psycopg2.extras", extras)
    return calls


def _connector(**kwargs: Any) -> PostgresConnector:
    base: dict[str, Any] = {
        "host": "pg.example",
        "port": 5432,
        "user": "readonly",
        "password": "secret",
        "database": "biz",
    }
    base.update(kwargs)
    return PostgresConnector(**base)


# --------------------------------------------------------------------------
# (a) 标识符引用
# --------------------------------------------------------------------------


def test_qualify_and_quote_column() -> None:
    connector = _connector()
    assert connector.dialect == "postgres"
    assert connector.qualify("sales", "invoices") == '"sales"."invoices"'
    assert connector.qualify(None, "orders") == '"orders"'
    assert connector.quote_column("id") == '"id"'


def test_quote_escapes_inner_double_quotes() -> None:
    connector = _connector()
    assert connector.quote_column('we"ird') == '"we""ird"'
    assert connector.qualify('sa"les', 'in"voices') == '"sa""les"."in""voices"'
    # 空名也不能拼出裸标识符
    assert connector.quote_column("") == '""'


def test_qualify_falls_back_to_configured_schema() -> None:
    connector = _connector(schema="sales")
    assert connector.qualify(None, "orders") == '"sales"."orders"'
    assert connector.qualify("audit", "orders") == '"audit"."orders"'
    # 显式空串按“未指定”处理
    assert connector.qualify("  ", "orders") == '"sales"."orders"'


# --------------------------------------------------------------------------
# (b) execute_readonly 静态校验
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE t SET a = 1",
        "delete from t",
        "SELECT 1; DROP TABLE t",
        "SELECT 1; DELETE FROM t",
        "/* 前置注释 */ DELETE FROM t",
        "-- 注释行不会让后面的写操作漏检\nUPDATE t SET a = 1",
        "WITH x AS (SELECT 1) UPDATE t SET a = 1",
        "SELECT 1; -- 注释\nTRUNCATE t",
        "INSERT INTO t VALUES (1)",
        "CREATE TABLE t (id int)",
        "GRANT SELECT ON t TO u",
        "COPY t FROM '/tmp/x.csv'",
        "CALL do_something()",
        "DO $$ BEGIN NULL; END $$",
        "EXPLAIN SELECT 1",
        "   ",
    ],
)
def test_validate_rejects_write_and_multi_statement(sql: str) -> None:
    with pytest.raises(ValueError):
        _validate_readonly_sql(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "  select * from public.invoices  ",
        "WITH x AS (SELECT 1) SELECT * FROM x",
        "SELECT 1;",
        "SELECT 1 -- ; DROP TABLE t",
        "/* 只是注释 */ WITH x AS (SELECT 1) SELECT * FROM x",
        # 字面量里的分号/关键字不应被误判
        "SELECT 'a;b' AS v",
        "SELECT * FROM t WHERE note = 'drop table t'",
    ],
)
def test_validate_accepts_readonly(sql: str) -> None:
    assert _validate_readonly_sql(sql) == sql


def test_execute_readonly_rejects_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _FakeConnection()
    calls = _install_fake_psycopg2(monkeypatch, connection)
    connector = _connector()
    with pytest.raises(ValueError):
        connector.execute_readonly("SELECT 1; DROP TABLE t")
    assert calls == []
    assert connection.executed == []


def test_execute_readonly_accepts_cte_and_stays_readonly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _FakeConnection(columns=["x"], rows=[(1,)])
    _install_fake_psycopg2(monkeypatch, connection)
    connector = _connector()
    columns, rows = connector.execute_readonly("WITH x AS (SELECT 1 AS x) SELECT * FROM x")
    assert columns == ["x"]
    assert rows == [[1]]
    sqls = connection.sqls()
    assert sqls[0] == "SET TRANSACTION READ ONLY"
    assert any(sql.startswith("SET LOCAL statement_timeout") for sql in sqls)
    assert sqls[-1] == "WITH x AS (SELECT 1 AS x) SELECT * FROM x"


# --------------------------------------------------------------------------
# (c) 行数上限截断
# --------------------------------------------------------------------------


def test_execute_readonly_truncates_to_max_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _FakeConnection(
        columns=["id", "name"],
        rows=[(1, "a"), (2, "b"), (3, "c"), (4, "d"), (5, "e")],
    )
    _install_fake_psycopg2(monkeypatch, connection)
    connector = _connector()
    columns, rows = connector.execute_readonly("SELECT id, name FROM t", max_rows=2)
    assert columns == ["id", "name"]
    assert rows == [[1, "a"], [2, "b"]]


def test_execute_readonly_zero_rows_returns_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _FakeConnection(columns=["id"], rows=[(1,)])
    _install_fake_psycopg2(monkeypatch, connection)
    connector = _connector()
    columns, rows = connector.execute_readonly("SELECT id FROM t", max_rows=0)
    assert columns == ["id"]
    assert rows == []


# --------------------------------------------------------------------------
# (d) schema 落到 SQL
# --------------------------------------------------------------------------


def test_sample_table_and_distinct_values_use_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def fake_query_df(self: PostgresConnector, sql: str, params: Any = ()) -> pd.DataFrame:
        seen.append(sql)
        return pd.DataFrame({"v": []})

    monkeypatch.setattr(PostgresConnector, "query_df", fake_query_df)
    connector = _connector()

    connector.sample_table("invoices", limit=5, schema="sales")
    assert '"sales"."invoices"' in seen[-1]
    assert "LIMIT 5" in seen[-1]

    connector.distinct_values("invoices", "status", schema="sales")
    assert '"sales"."invoices"' in seen[-1]
    assert '"status"' in seen[-1]

    # 不传 schema 且配置无 schema：退化到非限定名（依赖 search_path）
    connector.sample_table("invoices")
    assert '"invoices"' in seen[-1]
    assert '"sales"' not in seen[-1]

    scoped = _connector(schema="crm")
    scoped.sample_table("contacts")
    assert '"crm"."contacts"' in seen[-1]


def test_join_probe_uses_configured_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _FakeConnection(columns=["hit"], rows=[{"hit": 1}])
    _install_fake_psycopg2(monkeypatch, connection)
    connector = _connector(schema="sales")
    assert connector.join_returns_rows("invoices", "customer_id", "customers", "id") is True
    sql = next(sql for sql in connection.sqls() if "JOIN" in sql)
    assert '"sales"."invoices"' in sql
    assert '"sales"."customers"' in sql


def test_join_probe_retries_with_text_cast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _FakeConnection(
        columns=["hit"],
        rows=[{"hit": 1}],
        fail_needles=["ON a."],
    )
    _install_fake_psycopg2(monkeypatch, connection)
    connector = _connector()
    assert connector.join_returns_rows("a", "x", "b", "y") is True
    sqls = [sql for sql in connection.sqls() if "JOIN" in sql]
    assert len(sqls) == 2
    assert 'CAST(a."x" AS TEXT)' in sqls[1]


# --------------------------------------------------------------------------
# connect() 入参
# --------------------------------------------------------------------------


def test_connect_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = _FakeConnection()
    calls = _install_fake_psycopg2(monkeypatch, connection)
    connector = _connector(port="5433", connect_timeout="5")

    connector.connect()
    plain = calls[-1]
    assert plain["host"] == "pg.example"
    assert plain["port"] == 5433
    assert plain["dbname"] == "biz"
    assert plain["client_encoding"] == "UTF8"
    assert plain["application_name"] == APPLICATION_NAME
    assert plain["options"] == SESSION_OPTIONS
    assert "statement_timeout=60000" in plain["options"]
    assert "default_transaction_read_only=on" in plain["options"]
    assert plain["connect_timeout"] == 5
    assert "cursor_factory" not in plain

    connector.connect(dict_rows=True)
    assert calls[-1]["cursor_factory"] is _FakeRealDictCursor


# --------------------------------------------------------------------------
# list_tables：information_schema + pg_class 解析
# --------------------------------------------------------------------------


def _metadata_responses() -> list[tuple[str, list[str], list[Any]]]:
    return [
        (
            "information_schema.schemata",
            ["schema_name"],
            [{"schema_name": "public"}, {"schema_name": "sales"}],
        ),
        (
            "information_schema.tables",
            ["table_schema", "table_name"],
            [
                {"table_schema": "public", "table_name": "customers"},
                {"table_schema": "sales", "table_name": "invoices"},
                {"table_schema": "sales", "table_name": "invoice_lines"},
                {"table_schema": "sales", "table_name": "orphan_no_columns"},
            ],
        ),
        (
            "constraint_type = 'PRIMARY KEY'",
            ["table_schema", "table_name", "column_name"],
            [
                {"table_schema": "public", "table_name": "customers", "column_name": "id"},
                {"table_schema": "sales", "table_name": "invoices", "column_name": "id"},
            ],
        ),
        (
            "information_schema.columns",
            [
                "table_schema",
                "table_name",
                "column_name",
                "data_type",
                "character_maximum_length",
                "ordinal_position",
                "is_nullable",
            ],
            [
                {
                    "table_schema": "public",
                    "table_name": "customers",
                    "column_name": "id",
                    "data_type": "integer",
                    "character_maximum_length": None,
                    "ordinal_position": 1,
                    "is_nullable": "NO",
                },
                {
                    "table_schema": "public",
                    "table_name": "customers",
                    "column_name": "name",
                    "data_type": "character varying",
                    "character_maximum_length": 64,
                    "ordinal_position": 2,
                    "is_nullable": "YES",
                },
                {
                    "table_schema": "sales",
                    "table_name": "invoices",
                    "column_name": "id",
                    "data_type": "integer",
                    "character_maximum_length": None,
                    "ordinal_position": 1,
                    "is_nullable": "NO",
                },
                {
                    "table_schema": "sales",
                    "table_name": "invoices",
                    "column_name": "customer_id",
                    "data_type": "integer",
                    "character_maximum_length": None,
                    "ordinal_position": 2,
                    "is_nullable": "YES",
                },
                {
                    "table_schema": "sales",
                    "table_name": "invoice_lines",
                    "column_name": "line_no",
                    "data_type": "integer",
                    "character_maximum_length": None,
                    "ordinal_position": 1,
                    "is_nullable": "NO",
                },
            ],
        ),
        (
            "referential_constraints",
            [
                "table_schema",
                "table_name",
                "column_name",
                "target_schema",
                "target_table",
                "target_column",
            ],
            [
                # 同 schema 外键：保留
                {
                    "table_schema": "sales",
                    "table_name": "invoice_lines",
                    "column_name": "invoice_id",
                    "target_schema": "sales",
                    "target_table": "invoices",
                    "target_column": "id",
                },
                # 跨 schema 外键：只保留表名会对错目标，直接不收录
                {
                    "table_schema": "sales",
                    "table_name": "invoices",
                    "column_name": "customer_id",
                    "target_schema": "public",
                    "target_table": "customers",
                    "target_column": "id",
                },
            ],
        ),
        (
            "pg_class",
            ["table_schema", "table_name", "row_count"],
            [
                {"table_schema": "public", "table_name": "customers", "row_count": 42},
                {"table_schema": "sales", "table_name": "invoices", "row_count": -1},
            ],
        ),
    ]


def test_list_tables_reads_information_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _FakeConnection(responses=_metadata_responses())
    _install_fake_psycopg2(monkeypatch, connection)
    tables = _connector().list_tables()

    by_key = {(table.schema, table.name): table for table in tables}
    # 无列信息的表被跳过，其余 3 张保留
    assert ("sales", "orphan_no_columns") not in by_key
    assert set(by_key) == {
        ("public", "customers"),
        ("sales", "invoices"),
        ("sales", "invoice_lines"),
    }

    customers = by_key[("public", "customers")]
    assert customers.table_type == "table"
    assert customers.pk == ["id"]
    assert customers.fks == []
    assert customers.row_count == 42
    assert [c.name for c in customers.columns] == ["id", "name"]
    id_col = customers.columns[0]
    assert (id_col.data_type, id_col.ordinal, id_col.is_nullable, id_col.is_pk) == (
        "INTEGER",
        1,
        False,
        True,
    )
    assert customers.columns[1].data_type == "VARCHAR(64)"
    assert customers.columns[1].is_nullable is True

    invoices = by_key[("sales", "invoices")]
    assert invoices.row_count is None  # reltuples=-1：统计未收集
    # 跨 schema 外键不收录
    assert invoices.fks == []

    lines = by_key[("sales", "invoice_lines")]
    assert lines.pk == []
    assert [(fk.source_column, fk.target_table, fk.target_column) for fk in lines.fks] == [
        ("invoice_id", "invoices", "id")
    ]


def test_list_tables_honours_configured_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _FakeConnection(responses=_metadata_responses())
    _install_fake_psycopg2(monkeypatch, connection)
    _connector(schema="sales").list_tables()
    # 指定 schema 时不再扫 information_schema.schemata
    assert not any("information_schema.schemata" in sql for sql in connection.sqls())
    schema_params = [params for sql, params in connection.executed if "ANY(%s)" in sql]
    assert schema_params and all(item == (["sales"],) for item in schema_params)


def test_list_tables_degrades_without_pg_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [item for item in _metadata_responses() if item[0] != "pg_class"]
    connection = _FakeConnection(responses=responses, fail_needles=["pg_class"])
    _install_fake_psycopg2(monkeypatch, connection)
    tables = _connector().list_tables()
    assert tables
    assert all(table.row_count is None for table in tables)


# --------------------------------------------------------------------------
# 配置归一化与探活
# --------------------------------------------------------------------------


def test_config_from_dict_normalizes() -> None:
    config = PostgresConfig.from_dict(
        {
            "host": "pg.example",
            "port": "6543",
            "user": "ro",
            "password": "p",
            "database": "biz",
            "connect_timeout": "3",
            "dialect": "postgres",  # 未知键忽略
        }
    )
    assert config.port == 6543
    assert config.connect_timeout == 3
    assert config.schema is None
    assert PostgresConfig.from_dict({"host": "h", "schema": "  "}).schema is None
    assert PostgresConfig.from_dict({"host": "h", "schema": " sales "}).schema == "sales"
    assert PostgresConfig.from_dict(None).port == 5432


def test_health_check_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = _FakeConnection(
        columns=["version"],
        rows=[{"version": "PostgreSQL 16.2 (Debian 16.2-1) on x86_64-pc-linux-gnu"}],
    )
    _install_fake_psycopg2(monkeypatch, connection)
    ok, detail = _connector().health_check()
    assert ok is True
    assert detail == "PostgreSQL 16.2"


def test_health_check_failure_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = types.ModuleType("psycopg2")
    extras = types.ModuleType("psycopg2.extras")

    def connect(**kwargs: Any) -> Any:
        raise RuntimeError("connection refused")

    module.connect = connect  # type: ignore[attr-defined]
    module.extras = extras  # type: ignore[attr-defined]
    extras.RealDictCursor = _FakeRealDictCursor  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psycopg2", module)
    monkeypatch.setitem(sys.modules, "psycopg2.extras", extras)

    ok, detail = _connector().health_check()
    assert ok is False
    assert "connection refused" in detail
