# SPDX-License-Identifier: Apache-2.0
"""PostgreSQL 只读连接器（与 MySQLConnector 同构的第二类真实库接入）。

约束：
- 连接层强制只读事务（``default_transaction_read_only=on``）+ 60s 语句超时；
- 元数据只读 ``information_schema`` / ``pg_class``，不对业务表做 COUNT(*)；
- ``execute_readonly`` 先做 SQL 静态校验，连接层再兜一层只读；
- 不建表、不写入源库；采样/探针失败只降级并记 warning，不污染目录。
"""

from __future__ import annotations

import dataclasses
import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any

import pandas as pd

from app.data_ontology.connectors import (
    SAMPLE_LIMIT,
    ColumnMeta,
    ForeignKeyMeta,
    TableMeta,
)

logger = logging.getLogger(__name__)

#: 会话参数（双保险之一：只读事务 + 60s 语句超时）。
SESSION_OPTIONS = "-c statement_timeout=60000 -c default_transaction_read_only=on"

#: 连接上标注的应用名，方便 DBA 在 pg_stat_activity 里识别。
APPLICATION_NAME = "ontology-data-ontology"

#: ``execute_readonly`` 静态校验禁止的写操作关键字（按词边界、大小写不敏感）。
FORBIDDEN_KEYWORDS = (
    "insert",
    "update",
    "delete",
    "drop",
    "alter",
    "create",
    "grant",
    "revoke",
    "truncate",
    "copy",
    "call",
    "do",
)

_FORBIDDEN_RE = re.compile(
    r"\b(?:" + "|".join(FORBIDDEN_KEYWORDS) + r")\b",
    re.IGNORECASE,
)


def _quote(name: str | None) -> str:
    """Postgres 标识符引用：双引号包裹，内部双引号成对转义。"""
    return '"' + str(name or "").replace('"', '""') + '"'


def _clean_schema(schema: str | None) -> str | None:
    """schema 归一化：空白串按 None 处理（None 表示读全部非系统 schema）。"""
    text = str(schema or "").strip()
    return text or None


def _normalize_pg_type(row: Mapping[str, Any]) -> str:
    """information_schema.columns.data_type → 大写；带长度的字符类型拼成 VARCHAR(n)。"""
    base = str(row.get("data_type") or "").upper() or "TEXT"
    length = row.get("character_maximum_length")
    if length is not None:
        try:
            return f"VARCHAR({int(length)})"
        except (TypeError, ValueError):
            return base
    return base


def _strip_comments(sql: str) -> str:
    """把 ``--`` 行注释与 ``/* ... */`` 块注释替换成空格（字符串字面量原样保留）。

    注释替换成空格而不是直接删除，避免把两侧 token 粘连成新的关键字；
    单/双引号内的内容按引号规则跳过，因此 ``'--'`` 这类字面量不会被误删。
    """
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        two = sql[i : i + 2]
        if two == "--":
            i += 2
            while i < n and sql[i] not in "\r\n":
                i += 1
            out.append(" ")
            continue
        if two == "/*":
            i += 2
            while i < n and sql[i : i + 2] != "*/":
                i += 1
            i = min(i + 2, n)
            out.append(" ")
            continue
        ch = sql[i]
        if ch in ("'", '"'):
            out.append(ch)
            i += 1
            while i < n:
                cur = sql[i]
                out.append(cur)
                if cur == ch:
                    # '' / "" 是转义后的引号，不算闭合
                    if i + 1 < n and sql[i + 1] == ch:
                        out.append(sql[i + 1])
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _mask_literals(sql: str) -> str:
    """把单引号字符串字面量的内容替换成空格（引号本身保留）。"""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        if sql[i] != "'":
            out.append(sql[i])
            i += 1
            continue
        out.append("'")
        i += 1
        while i < n:
            if sql[i] == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    out.append("  ")
                    i += 2
                    continue
                out.append("'")
                i += 1
                break
            out.append(" ")
            i += 1
    return "".join(out)


def _validate_readonly_sql(sql: str) -> str:
    """只读 SQL 静态校验：单条、SELECT/WITH 开头、无写操作关键字。

    先去掉注释、再屏蔽字符串字面量，然后才做分号/关键字/开头判定，
    因此注释与字面量既不能藏写操作，也不会被误伤。
    校验通过时原样返回入参 SQL。
    """
    raw = str(sql or "")
    if not raw.strip():
        raise ValueError("SQL 不能为空")
    body = _mask_literals(_strip_comments(raw)).strip()
    while body.endswith(";"):
        body = body[:-1].rstrip()
    if not body:
        raise ValueError("SQL 不能为空")
    if ";" in body:
        raise ValueError("只允许执行单条只读 SQL 语句（分号后不允许再有内容）")
    hit = _FORBIDDEN_RE.search(body)
    if hit:
        raise ValueError(f"只读查询不允许包含写操作关键字：{hit.group(0).upper()}")
    if not re.match(r"(?is)^(select|with)\b", body):
        raise ValueError("只允许以 SELECT 或 WITH 开头的只读查询")
    return raw


@dataclasses.dataclass
class PostgresConfig:
    """PG 连接参数（与 MySQLConfig 同构，多一个可选 schema）。"""

    host: str
    port: int = 5432
    user: str = "postgres"
    password: str = ""
    database: str = ""
    schema: str | None = None
    connect_timeout: int = 8

    def __post_init__(self) -> None:
        """归一化：端口/超时转 int，空白 schema 视为 None（=读全部非系统 schema）。"""
        self.host = str(self.host or "")
        self.port = int(self.port or 5432)
        self.user = str(self.user or "")
        self.password = str(self.password or "")
        self.database = str(self.database or "")
        self.schema = _clean_schema(self.schema)
        self.connect_timeout = int(self.connect_timeout or 8)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> PostgresConfig:
        """从连接配置 dict 构造；未知键忽略（便于上层直接传库里的 JSON）。"""
        payload = dict(data or {})
        known = {field.name for field in dataclasses.fields(cls)}
        unknown = sorted(set(payload) - known)
        if unknown:
            logger.debug("[data-ontology] 忽略未知 PG 连接参数：%s", ", ".join(unknown))
        return cls(
            host=payload.get("host", ""),
            port=payload.get("port", 5432),
            user=payload.get("user", "postgres"),
            password=payload.get("password", ""),
            database=payload.get("database", ""),
            schema=payload.get("schema"),
            connect_timeout=payload.get("connect_timeout", 8),
        )


class PostgresConnector:
    """单个 PostgreSQL 库的只读封装（列目录 / 采样 / DISTINCT / JOIN 探测）。"""

    dialect = "postgres"

    def __init__(
        self,
        host: str,
        port: int = 5432,
        user: str = "postgres",
        password: str = "",
        database: str = "",
        schema: str | None = None,
        connect_timeout: int = 8,
    ):
        self.config = PostgresConfig(
            host=host,
            port=int(port),
            user=user,
            password=password,
            database=database,
            schema=schema,
            connect_timeout=int(connect_timeout),
        )

    # -- 基础 ----------------------------------------------------------
    def connect(self, *, dict_rows: bool = False):
        """建立只读连接：只读事务 + 60s statement_timeout + UTF8。"""
        import psycopg2
        import psycopg2.extras

        kwargs: dict[str, Any] = {
            "host": self.config.host,
            "port": self.config.port,
            "user": self.config.user,
            "password": self.config.password,
            "dbname": self.config.database,
            "connect_timeout": self.config.connect_timeout,
            "client_encoding": "UTF8",
            "application_name": APPLICATION_NAME,
            "options": SESSION_OPTIONS,
        }
        if dict_rows:
            kwargs["cursor_factory"] = psycopg2.extras.RealDictCursor
        return psycopg2.connect(**kwargs)

    def qualify(self, schema: str | None, table: str) -> str:
        """限定名：有 schema（入参或配置）时 ``"schema"."table"``，否则 ``"table"``。"""
        target = _clean_schema(schema) or self.config.schema
        if target:
            return f"{_quote(target)}.{_quote(table)}"
        return _quote(table)

    def quote_column(self, name: str) -> str:
        return _quote(name)

    def query_df(self, sql: str, params: Iterable[Any] = ()) -> pd.DataFrame:
        """执行查询并转 DataFrame；DBAPI 异常原样抛给上层。"""
        with self.connect() as conn:
            return pd.read_sql_query(sql, conn, params=params)

    # -- 目录 ----------------------------------------------------------
    def list_tables(self) -> list[TableMeta]:
        """读指定 schema 或全部非系统 schema 的 BASE TABLE 元数据。

        列/主键/外键/行数估算各一批查询完成；单表元数据组装失败只跳过该表并
        warning，不影响其余表；行数用 pg_class.reltuples 估算，拿不到就 None
        （绝不对业务表做 COUNT(*)）。
        """
        with self.connect(dict_rows=True) as conn:
            with conn.cursor() as cur:
                schemas = self._target_schemas(cur)
                if not schemas:
                    return []
                names = self._table_names(cur, schemas)
                pk_map = self._primary_keys(cur, schemas)
                columns = self._columns(cur, schemas, pk_map)
                fk_map = self._foreign_keys(cur, schemas)
                estimates = self._row_estimates(cur, schemas)
        tables: list[TableMeta] = []
        for schema, name in names:
            try:
                cols = columns.get((schema, name)) or []
                if not cols:
                    logger.warning("[data-ontology] 跳过无列信息的 PG 表 %s.%s", schema, name)
                    continue
                tables.append(
                    TableMeta(
                        schema=schema,
                        name=name,
                        table_type="table",
                        columns=cols,
                        pk=[c.name for c in cols if c.is_pk],
                        fks=fk_map.get((schema, name), []),
                        row_count=estimates.get((schema, name)),
                    )
                )
            except Exception as exc:  # noqa: BLE001 — 单表失败只跳过，不阻断目录
                logger.warning("[data-ontology] 读取 PG 表元数据失败 %s.%s：%s", schema, name, exc)
                continue
        return tables

    def _target_schemas(self, cur) -> list[str]:
        """要扫描的 schema 列表：配置项优先，否则全部非系统 schema。"""
        if self.config.schema:
            return [self.config.schema]
        cur.execute(
            "SELECT schema_name FROM information_schema.schemata "
            "WHERE schema_name NOT IN ('pg_catalog','information_schema') "
            "AND schema_name NOT LIKE 'pg_toast%' "
            "AND schema_name NOT LIKE 'pg_temp%' "
            "ORDER BY schema_name"
        )
        return [str(row["schema_name"]) for row in cur.fetchall()]

    def _table_names(self, cur, schemas: list[str]) -> list[tuple[str, str]]:
        """只取 BASE TABLE（视图/外部表不进目录，对齐 MySQLConnector 的主表口径）。"""
        cur.execute(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_type = 'BASE TABLE' AND table_schema = ANY(%s) "
            "ORDER BY table_schema, table_name",
            (schemas,),
        )
        return [(str(row["table_schema"]), str(row["table_name"])) for row in cur.fetchall()]

    def _columns(
        self,
        cur,
        schemas: list[str],
        pk_map: Mapping[tuple[str, str], set[str]],
    ) -> dict[tuple[str, str], list[ColumnMeta]]:
        cur.execute(
            "SELECT table_schema, table_name, column_name, data_type, "
            "character_maximum_length, ordinal_position, is_nullable "
            "FROM information_schema.columns "
            "WHERE table_schema = ANY(%s) "
            "ORDER BY table_schema, table_name, ordinal_position",
            (schemas,),
        )
        out: dict[tuple[str, str], list[ColumnMeta]] = {}
        for row in cur.fetchall():
            key = (str(row["table_schema"]), str(row["table_name"]))
            column = ColumnMeta(
                name=str(row["column_name"]),
                data_type=_normalize_pg_type(row),
                ordinal=int(row["ordinal_position"] or 0),
                is_nullable=str(row["is_nullable"]).upper() == "YES",
                is_pk=str(row["column_name"]) in pk_map.get(key, set()),
            )
            out.setdefault(key, []).append(column)
        return out

    def _primary_keys(self, cur, schemas: list[str]) -> dict[tuple[str, str], set[str]]:
        """主键列；拿不到（权限/字典差异）按无主键降级，不影响目录。"""
        try:
            cur.execute(
                "SELECT kcu.table_schema, kcu.table_name, kcu.column_name "
                "FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage kcu "
                "ON tc.constraint_schema = kcu.constraint_schema "
                "AND tc.constraint_name = kcu.constraint_name "
                "WHERE tc.constraint_type = 'PRIMARY KEY' "
                "AND tc.table_schema = ANY(%s) "
                "ORDER BY kcu.table_schema, kcu.table_name, kcu.ordinal_position",
                (schemas,),
            )
            rows = cur.fetchall()
        except Exception as exc:  # noqa: BLE001 — 主键缺失只降级
            logger.warning("[data-ontology] 读取 PG 主键失败，按无主键处理：%s", exc)
            return {}
        out: dict[tuple[str, str], set[str]] = {}
        for row in rows:
            key = (str(row["table_schema"]), str(row["table_name"]))
            out.setdefault(key, set()).add(str(row["column_name"]))
        return out

    def _foreign_keys(self, cur, schemas: list[str]) -> dict[tuple[str, str], list[ForeignKeyMeta]]:
        """外键（source_column/target_table/target_column）。

        与 MySQLConnector 一致：``target_table`` 只保留表名、不带 schema，
        因此只收录指向同一 schema 的外键，交给目录在同一 schema 内解析。
        """
        try:
            cur.execute(
                "SELECT tc.table_schema, tc.table_name, kcu.column_name, "
                "kcu2.table_schema AS target_schema, kcu2.table_name AS target_table, "
                "kcu2.column_name AS target_column "
                "FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage kcu "
                "ON tc.constraint_schema = kcu.constraint_schema "
                "AND tc.constraint_name = kcu.constraint_name "
                "JOIN information_schema.referential_constraints rc "
                "ON tc.constraint_schema = rc.constraint_schema "
                "AND tc.constraint_name = rc.constraint_name "
                "JOIN information_schema.key_column_usage kcu2 "
                "ON kcu2.constraint_schema = rc.unique_constraint_schema "
                "AND kcu2.constraint_name = rc.unique_constraint_name "
                "AND kcu2.ordinal_position = kcu.position_in_unique_constraint "
                "WHERE tc.constraint_type = 'FOREIGN KEY' "
                "AND tc.table_schema = ANY(%s) "
                "ORDER BY tc.table_schema, tc.table_name, kcu.ordinal_position",
                (schemas,),
            )
            rows = cur.fetchall()
        except Exception as exc:  # noqa: BLE001 — 外键缺失只降级
            logger.warning("[data-ontology] 读取 PG 外键失败，按无外键处理：%s", exc)
            return {}
        out: dict[tuple[str, str], list[ForeignKeyMeta]] = {}
        for row in rows:
            key = (str(row["table_schema"]), str(row["table_name"]))
            if str(row["target_schema"]) != key[0]:
                # 跨 schema 外键不带 schema 会对错目标表，直接不收录
                continue
            out.setdefault(key, []).append(
                ForeignKeyMeta(
                    source_column=str(row["column_name"]),
                    target_table=str(row["target_table"]),
                    target_column=str(row["target_column"]),
                )
            )
        return out

    def _row_estimates(self, cur, schemas: list[str]) -> dict[tuple[str, str], int]:
        """pg_class.reltuples 估算行数（统计信息未收集时 reltuples<0 → 不收录）。"""
        try:
            cur.execute(
                "SELECT n.nspname AS table_schema, c.relname AS table_name, "
                "c.reltuples::bigint AS row_count "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.relkind IN ('r','p','m') AND n.nspname = ANY(%s)",
                (schemas,),
            )
            rows = cur.fetchall()
        except Exception as exc:  # noqa: BLE001 — 估算拿不到就 None，不阻断目录
            logger.warning("[data-ontology] 读取 PG 行数估算失败，按未知处理：%s", exc)
            return {}
        out: dict[tuple[str, str], int] = {}
        for row in rows:
            value = row["row_count"]
            if value is None:
                continue
            count = int(value)
            if count >= 0:
                out[(str(row["table_schema"]), str(row["table_name"]))] = count
        return out

    # -- 采样与数据验证 -------------------------------------------------
    def sample_table(
        self,
        table: str,
        limit: int = SAMPLE_LIMIT,
        *,
        schema: str | None = None,
    ) -> pd.DataFrame:
        """采样一张表；``schema`` 不传时用配置 schema（None → 依赖 search_path）。"""
        return self.query_df(f"SELECT * FROM {self.qualify(schema, table)} LIMIT {int(limit)}")

    def distinct_values(
        self,
        table: str,
        column: str,
        limit: int | None = 200,
        *,
        schema: str | None = None,
    ) -> list[Any]:
        """列的非空 distinct 值；limit=None 时取全列。探针失败按空集处理并 warning。"""
        sql = (
            f"SELECT DISTINCT {_quote(column)} AS v "
            f"FROM {self.qualify(schema, table)} "
            f"WHERE {_quote(column)} IS NOT NULL"
        )
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        try:
            df = self.query_df(sql)
            return df["v"].tolist()
        except Exception as exc:  # noqa: BLE001 — 探针失败不阻断编译
            logger.warning("[data-ontology] PG distinct 采样失败 %s.%s：%s", table, column, exc)
            return []

    def join_returns_rows(self, left_table: str, left_col: str, right_table: str, right_col: str) -> bool:
        """两表按列 JOIN 是否有命中；类型不兼容时 CAST 到 TEXT 再试一次。"""
        left = self.qualify(None, left_table)
        right = self.qualify(None, right_table)
        sql = f"SELECT 1 AS hit FROM {left} a JOIN {right} b ON a.{_quote(left_col)} = b.{_quote(right_col)} LIMIT 1"
        try:
            with self.connect(dict_rows=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(sql)
                    return cur.fetchone() is not None
        except Exception as exc:  # noqa: BLE001 — 类型不兼容时按文本重试
            logger.warning("[data-ontology] PG JOIN 探测失败，改按文本重试：%s", exc)
        sql_text = (
            f"SELECT 1 AS hit FROM {left} a JOIN {right} b "
            f"ON CAST(a.{_quote(left_col)} AS TEXT) = CAST(b.{_quote(right_col)} AS TEXT) "
            f"LIMIT 1"
        )
        try:
            with self.connect(dict_rows=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(sql_text)
                    return cur.fetchone() is not None
        except Exception as exc:  # noqa: BLE001 — 两次都不行按无命中
            logger.warning("[data-ontology] PG JOIN 文本重试失败：%s", exc)
            return False

    # -- 只读查询与探活 -------------------------------------------------
    def execute_readonly(self, sql: str, max_rows: int = 500) -> tuple[list[str], list[list]]:
        """执行用户 SQL（单条 SELECT/WITH），返回 (列名, 行)。

        静态校验不通过直接 ``ValueError``；连接层再开只读事务兜底，
        结果最多 ``max_rows`` 行。
        """
        checked = _validate_readonly_sql(sql)
        limit = max(int(max_rows or 0), 0)
        with self.connect() as conn:
            with conn.cursor() as cur:
                # 连接已带 default_transaction_read_only=on，这里再显式声明只读事务
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute("SET LOCAL statement_timeout = 60000")
                cur.execute(checked)
                columns = [str(getattr(desc, "name", None) or desc[0]) for desc in (cur.description or [])]
                if limit <= 0:
                    return columns, []
                rows = cur.fetchmany(limit)
                return columns, [list(row) for row in rows]

    def health_check(self) -> tuple[bool, str]:
        """探活：连一下并回读 ``SELECT version()`` 的简短信息。"""
        try:
            with self.connect(dict_rows=True) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT version() AS version")
                    row = cur.fetchone()
            raw = ""
            if isinstance(row, Mapping):
                raw = str(row.get("version") or "")
            elif row:
                raw = str(row[0])
            tokens = raw.split()
            detail = " ".join(tokens[:2]) if tokens else ""
            return True, detail or "postgres ok"
        except Exception as exc:  # noqa: BLE001 — 探活本身以 (False, 原因) 返回
            logger.warning("[data-ontology] PostgreSQL 探活失败：%s", exc)
            return False, str(exc)[:300]
