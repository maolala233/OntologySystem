# SPDX-License-Identifier: Apache-2.0
"""数据本体构建编排（对应 auto-ontology：目录摄取 → 单表语义 → 跨表关系 → 指标）。

所有写入只发生在 data_* / sem_* 表；不触碰文档本体的 entities/relations/versions。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import re
import shutil
import unicodedata
import uuid
from collections import defaultdict
from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError

from app.data_ontology import config
from app.data_ontology.catalog import (
    containment,
    detect_pii_columns,
    extract_catalog,
    fk_base_name,
    looks_like_fk_name,
    profile_table,
)
from app.data_ontology.connectors import SQLiteConnector, build_sqlite_from_file
from app.data_ontology.llm import invoke_json
from app.data_ontology.models import (
    DataCatalogColumn,
    DataCatalogTable,
    DataCompileRun,
    DataOntologyVersion,
    DataOutboxEvent,
    DataQueryHistory,
    DataReviewItem,
    DataSource,
    SemColumnAttribute,
    SemMetric,
    SemRelationship,
    SemTableTerm,
    SemTerm,
    SemTermFamily,
    SemTermFamilyMember,
)
from app.data_ontology.mysql_connector import MySQLConnector
from app.data_ontology.prompts import (
    COLUMN_DESC_JSON_SCHEMA,
    COLUMN_DESC_SYSTEM,
    FK_JSON_SCHEMA,
    FK_SYSTEM,
    METRIC_JSON_SCHEMA,
    METRIC_SYSTEM,
    TERM_JSON_SCHEMA,
    TERM_SYSTEM,
    column_desc_user_prompt,
    fk_user_prompt,
    metric_user_prompt,
    term_user_prompt,
)

logger = logging.getLogger(__name__)

#: 编译阶段顺序（前端进度条按这个顺序渲染，pending/running/done/skipped 四态）
COMPILE_STAGES = (
    "catalog",
    "junction",
    "terms",
    "vectors",
    "families",
    "extensions",
    "relationships",
    "default_joins",
    "unmatched_fk",
    "metrics",
    "bridge_metrics",
    "history_metrics",
    "attribute_descriptions",
    "metric_vectors",
    "snapshot",
)

_NUMERIC_HINTS = ("INT", "REAL", "FLOA", "DOUB", "NUM", "DEC", "MONEY")
_FORBIDDEN_SQL = ("insert", "update", "delete", "drop", "alter", "create", "grant")

# SQL 关键字：用来截断 ``AS <别名>`` 的别名，避免把 FROM/WHERE 吃进指标名
_ALIAS_STOPWORDS = frozenset(
    {
        "from", "where", "group", "order", "having", "limit", "offset", "join",
        "on", "using", "union", "intersect", "except", "and", "or", "as",
        "inner", "left", "right", "full", "cross", "window", "qualify",
    }
)


def _sql_alias_name(sql_text: str) -> str | None:
    """取 SELECT 里第一个 ``AS <别名>`` 的完整别名（可含空格，遇关键字即止）。

    别名可能是中文（``AS 订单总数``）也可能带引号（``AS "Average Deal Duration (Days)"``）——
    早期正则只认 ASCII，于是这些查询取不到名字、一路退回到 ``COUNT "t1"."订单ID"``
    这种表达式（2026-12-11 修）。
    """
    quoted = re.search(r'\bAS\b\s+["`]([^"`]{1,80})["`]', sql_text, re.IGNORECASE)
    if quoted:
        return quoted.group(1).strip() or None
    match = re.search(
        r"\bAS\b\s+([A-Za-z0-9_\u4e00-\u9fff][A-Za-z0-9_ \u4e00-\u9fff]*)",
        sql_text,
        re.IGNORECASE,
    )
    if match is None:
        return None
    words: list[str] = []
    for word in match.group(1).split():
        if word.casefold() in _ALIAS_STOPWORDS:
            break
        words.append(word)
    return " ".join(words) or None


#: 看起来不像「指标名」的串：SQL 片段（引号 / 星号 / 带表别名的列引用）、函数开头、
#: 裸表别名（t1、a2）。括号不算——`Average Deal Duration (Days)` 这种别名是正经名字。
_NOT_A_METRIC_NAME = re.compile(
    r"""["'`*]|[A-Za-z_]\w*\.[A-Za-z_]\w*|^(select|count|sum|avg|min|max|cast|coalesce|round)\b|^[a-z]{1,3}\d{0,2}$""",
    re.IGNORECASE,
)


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _readable_metric_name(sql_text: str, question: str | None, fallback: str) -> str:
    """给「历史 SQL 沉淀」的指标起一个能看的名字（2026-12-11）。

    这类指标的名字来自 SQL 本身：早期取 ``AS`` 别名（正则还只认 ASCII，中文别名取不到），
    取不到就直接拼表达式，于是图谱上长出 ``t1``、``COUNT "t1"."订单ID"`` 这样的节点。
    规则改成：可读别名 > 当时那句提问（截断）> 兜底。
    """
    alias = _sql_alias_name(sql_text)
    if alias and not _NOT_A_METRIC_NAME.search(alias):
        return alias
    text = re.sub(r"\s+", " ", str(question or "")).strip()
    if text and not _NOT_A_METRIC_NAME.search(text):
        return text if len(text) <= 24 else f"{text[:23]}…"
    return fallback


class DataOntologyError(RuntimeError):
    pass


def _utcnow() -> datetime.datetime:
    return datetime.datetime.utcnow()


def _normalize_name(name: str) -> str:
    text = unicodedata.normalize("NFKC", str(name or "")).strip().casefold()
    return " ".join(text.split())


def _is_numeric(data_type: str | None) -> bool:
    upper = str(data_type or "").upper()
    return any(hint in upper for hint in _NUMERIC_HINTS)


def _is_key_column(table: DataCatalogTable, column: DataCatalogColumn) -> bool:
    """外键目标必须是主键，或名字像键的唯一列（id/uuid/*_id/*key）。

    仅“采样唯一”不够：地址、邮编这类业务属性也可能唯一，值相同不等于外键。
    """
    pk_names = {str(p).casefold() for p in (table.pk or [])}
    cname = column.column_name.casefold()
    if cname in pk_names:
        return True
    if not column.is_unique:
        return False
    return (
        cname in {"id", "uuid"}
        or cname.endswith("_id")
        or cname.endswith("id")
        or cname.endswith("_key")
        or cname.endswith("key")
    )


def _name_tokens(name: str) -> list[str]:
    return [t for t in re.split(r"[^A-Za-z0-9]+", str(name or "").upper()) if t]


def _strip_prefix_name(column_name: str, prefix: str) -> str:
    upper = str(column_name or "").upper()
    lead = f"{prefix.upper()}_"
    return upper[len(lead):].casefold() if upper.startswith(lead) else upper.casefold()


def _jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if (a or b) else 0.0


def _strip_table_prefix(table_name: str, prefix: str) -> str:
    upper = str(table_name or "").upper()
    lead = f"{prefix.upper()}_"
    return upper[len(lead):].casefold() if upper.startswith(lead) else upper.casefold()


def _family_edge_signature(
    table: DataCatalogTable,
    prefix: str,
    columns_by_table: dict[int, list[DataCatalogColumn]],
) -> set[tuple[str, str, str]]:
    """声明外键的归一化签名（去掉副本前缀），用于家族镜像边证据。"""
    signatures: set[tuple[str, str, str]] = set()
    for column in columns_by_table[table.id]:
        if not column.fk_target_table:
            continue
        signatures.add(
            (
                _strip_prefix_name(column.column_name, prefix),
                _strip_table_prefix(column.fk_target_table, prefix),
                _strip_prefix_name(column.fk_target_column or "", prefix),
            )
        )
    return signatures


def _table_label(table: DataCatalogTable) -> str:
    return f"{table.schema_name}.{table.table_name}" if table.schema_name else table.table_name


class DataOntologyService:
    """一个项目内的数据本体构建服务。"""

    def __init__(self, db: Any, llm: Any = None, data_dir: str | None = None, vector: Any = None):
        self.db = db
        self.llm = llm
        # 数据源副本必须落在 uploads/temp 之外：core.config 的定时清理会按"目录超限"
        # 删最旧文件，放在 uploads/data_ontology 里的 SQLite 会被当成垃圾删掉
        # （2026-12-11 实测：145MB 的 WWI 库在编译中途被清走，编译报 FileNotFoundError）。
        self.data_dir = data_dir or config.store_dir()
        if vector is None:
            try:
                from app.data_ontology.vector import DataVectorIndex
                from app.data_ontology.vector import enabled as vector_enabled

                if vector_enabled():
                    vector = DataVectorIndex()
            except Exception:  # noqa: BLE001
                vector = None
        self.vector = vector

    # ------------------------------------------------------------------
    # 数据源
    # ------------------------------------------------------------------
    def create_file_source(
        self,
        project_id: int,
        name: str,
        file_path: str,
        created_by: int | None = None,
    ) -> DataSource:
        """CSV/XLSX → 独立 SQLite 库，登记为数据源。"""
        if not os.path.exists(file_path):
            raise DataOntologyError(f"文件不存在: {file_path}")
        target_dir = os.path.join(self.data_dir, str(project_id))
        os.makedirs(target_dir, exist_ok=True)
        db_path = os.path.join(target_dir, f"{uuid.uuid4().hex}.sqlite")
        try:
            tables = build_sqlite_from_file(file_path, db_path)
        except Exception as exc:  # noqa: BLE001
            raise DataOntologyError(f"文件解析失败: {exc}") from exc
        if not tables:
            raise DataOntologyError("文件没有可用数据表")
        source = DataSource(
            project_id=project_id,
            name=name[:128] or os.path.basename(file_path),
            kind="file",
            dialect="sqlite",
            file_path=db_path,
            status="ready",
            created_by=created_by,
        )
        self.db.add(source)
        self.db.commit()
        self.db.refresh(source)
        logger.info(
            "[data-ontology] 数据源 #%s 创建完成：%s（%d 张表）",
            source.id,
            source.name,
            len(tables),
        )
        return source

    def create_sqlite_source(
        self,
        project_id: int,
        name: str,
        uploaded_path: str,
        created_by: int | None = None,
    ) -> tuple[DataSource, int]:
        """接入已有 SQLite 文件（只读复制到数据目录，不改原件）。"""
        if not os.path.exists(uploaded_path):
            raise DataOntologyError(f"文件不存在: {uploaded_path}")
        target_dir = os.path.join(self.data_dir, str(project_id))
        os.makedirs(target_dir, exist_ok=True)
        target = os.path.join(target_dir, f"{uuid.uuid4().hex}.sqlite")
        shutil.copyfile(uploaded_path, target)
        try:
            tables = SQLiteConnector(target).list_tables()
        except Exception as exc:  # noqa: BLE001
            raise DataOntologyError(f"不是有效的 SQLite 文件: {exc}") from exc
        if not tables:
            raise DataOntologyError("SQLite 文件没有可读表")
        source = DataSource(
            project_id=project_id,
            name=name[:128] or os.path.basename(uploaded_path),
            kind="file",
            dialect="sqlite",
            file_path=target,
            status="ready",
            created_by=created_by,
        )
        self.db.add(source)
        self.db.commit()
        self.db.refresh(source)
        return source, len(tables)

    def list_sources(self, project_id: int) -> list[DataSource]:        return (
            self.db.query(DataSource)
            .filter(DataSource.project_id == project_id)
            .order_by(DataSource.id.desc())
            .all()
        )

    def get_source(self, source_id: int) -> DataSource:
        source = self.db.query(DataSource).filter(DataSource.id == source_id).first()
        if source is None:
            raise DataOntologyError(f"数据源不存在: {source_id}")
        return source

    def delete_source(self, source_id: int) -> None:
        """删除数据源并清理它的全部派生数据。

        只删 data_sources 一行会留下孤儿 Term/关系/指标（页面上表现为“来源为空”的
        重复 Term），所以这里按依赖顺序把目录、语义层、运行记录、查询历史一起清掉。
        """
        source = self.get_source(source_id)
        table_ids = [
            row[0]
            for row in self.db.query(DataCatalogTable.id)
            .filter(DataCatalogTable.source_id == source_id)
            .all()
        ]
        term_ids = [
            row[0]
            for row in self.db.query(SemTerm.id).filter(SemTerm.source_id == source_id).all()
        ]
        column_ids = (
            [
                row[0]
                for row in self.db.query(DataCatalogColumn.id)
                .filter(DataCatalogColumn.table_id.in_(table_ids))
                .all()
            ]
            if table_ids
            else []
        )
        attribute_ids = (
            [
                row[0]
                for row in self.db.query(SemColumnAttribute.id)
                .filter(SemColumnAttribute.table_id.in_(table_ids))
                .all()
            ]
            if table_ids
            else []
        )
        # 关系：本源的列做起点，或本源属性做终点（跨源边也要断，否则会指向已删的行）
        rel_filter = []
        if column_ids:
            rel_filter.append(SemRelationship.source_column_id.in_(column_ids))
        if attribute_ids:
            rel_filter.append(SemRelationship.target_attribute_id.in_(attribute_ids))
        if rel_filter:
            self.db.query(SemRelationship).filter(or_(*rel_filter)).delete(
                synchronize_session=False
            )
        if owner_filter := (term_ids or None):
            self.db.query(SemMetric).filter(
                or_(SemMetric.source_id == source_id, SemMetric.owner_term_id.in_(owner_filter))
            ).delete(synchronize_session=False)
        else:
            self.db.query(SemMetric).filter(SemMetric.source_id == source_id).delete(
                synchronize_session=False
            )
        family_ids = [
            row[0]
            for row in self.db.query(SemTermFamily.id)
            .filter(SemTermFamily.source_id == source_id)
            .all()
        ]
        if family_ids:
            self.db.query(SemTermFamilyMember).filter(
                SemTermFamilyMember.family_id.in_(family_ids)
            ).delete(synchronize_session=False)
            self.db.query(SemTermFamily).filter(SemTermFamily.id.in_(family_ids)).delete(
                synchronize_session=False
            )
        if attribute_ids:
            self.db.query(SemColumnAttribute).filter(
                SemColumnAttribute.id.in_(attribute_ids)
            ).delete(synchronize_session=False)
        if term_ids:
            self.db.query(SemTableTerm).filter(
                or_(SemTableTerm.term_id.in_(term_ids), SemTableTerm.table_id.in_(table_ids))
            ).delete(synchronize_session=False)
            self.db.query(SemTerm).filter(SemTerm.id.in_(term_ids)).delete(
                synchronize_session=False
            )
        elif table_ids:
            self.db.query(SemTableTerm).filter(
                SemTableTerm.table_id.in_(table_ids)
            ).delete(synchronize_session=False)
        if column_ids:
            self.db.query(DataCatalogColumn).filter(
                DataCatalogColumn.id.in_(column_ids)
            ).delete(synchronize_session=False)
        self.db.query(DataCatalogTable).filter(
            DataCatalogTable.source_id == source_id
        ).delete(synchronize_session=False)
        self.db.query(DataCompileRun).filter(DataCompileRun.source_id == source_id).delete(
            synchronize_session=False
        )
        self.db.query(DataQueryHistory).filter(
            DataQueryHistory.source_id == source_id
        ).delete(synchronize_session=False)
        self.db.delete(source)
        self.db.commit()
        logger.info(
            "[data-ontology] 删除数据源 %s：tables=%s terms=%s attributes=%s",
            source_id,
            len(table_ids),
            len(term_ids),
            len(attribute_ids),
        )

    def _connector_for(self, source: DataSource):
        """按数据源类型返回只读连接器。"""
        if source.dialect in ("mysql", "postgres", "postgresql"):
            from app.core.security import decrypt_str

            config = json.loads(decrypt_str(source.dsn_encrypted))
            if source.dialect == "mysql":
                return MySQLConnector(**config)
            from app.data_ontology.postgres_connector import (
                PostgresConfig,
                PostgresConnector,
            )

            return PostgresConnector(**PostgresConfig.from_dict(config))
        if not source.file_path or not os.path.exists(source.file_path):
            raise DataOntologyError(
                f"数据源「{source.name}」的文件已丢失，请重新上传后再试"
            )
        return SQLiteConnector(source.file_path)

    #: 数据库型数据源支持的方言 → (默认端口, 连接器工厂)
    _DB_DIALECTS = {"mysql": 3306, "postgres": 5432, "postgresql": 5432}

    def create_db_source(
        self,
        project_id: int,
        name: str,
        config: dict[str, Any],
        created_by: int | None = None,
        *,
        dialect: str = "mysql",
    ) -> tuple[DataSource, int]:
        """库型只读数据源（MySQL / PostgreSQL），连接信息 AES 加密存储。"""
        from app.core.security import encrypt_str

        dialect = (dialect or "mysql").strip().lower()
        if dialect == "postgresql":
            dialect = "postgres"
        if dialect not in ("mysql", "postgres"):
            raise DataOntologyError(f"不支持的数据库类型: {dialect}")
        normalized = {
            "host": str(config.get("host") or ""),
            "port": int(config.get("port") or self._DB_DIALECTS[dialect]),
            "user": str(config.get("user") or ""),
            "password": str(config.get("password") or ""),
            "database": str(config.get("database") or ""),
            "connect_timeout": int(config.get("connect_timeout") or 8),
        }
        schema = config.get("schema") or None
        if schema:
            normalized["schema"] = str(schema)
        if not normalized["host"] or not normalized["user"] or not normalized["database"]:
            raise DataOntologyError("host/user/database 不能为空")
        connector = (
            MySQLConnector(**normalized)
            if dialect == "mysql"
            else __import__(
                "app.data_ontology.postgres_connector", fromlist=["PostgresConnector"]
            ).PostgresConnector(**normalized)
        )
        tables = connector.list_tables()
        if not tables:
            raise DataOntologyError("数据库没有可读表")
        source = DataSource(
            project_id=project_id,
            name=name[:128] or normalized["database"],
            kind="db",
            dialect=dialect,
            dsn_encrypted=encrypt_str(
                json.dumps(normalized, ensure_ascii=False)
            ).decode("utf-8"),
            status="ready",
            created_by=created_by,
        )
        self.db.add(source)
        self.db.commit()
        self.db.refresh(source)
        return source, len(tables)

    # ------------------------------------------------------------------
    # 目录摄取与画像
    # ------------------------------------------------------------------
    def scan_source(
        self, source_id: int, *, generate_descriptions: bool = True
    ) -> dict[str, Any]:
        """抽取表/列/键 + 列画像，幂等 upsert。"""
        source = self.get_source(source_id)
        if source.dialect == "sqlite" and (
            not source.file_path or not os.path.exists(source.file_path)
        ):
            raise DataOntologyError("数据源文件缺失，请重新上传")
        connector = self._connector_for(source)
        tables = extract_catalog(connector)

        stats = {"tables": 0, "columns": 0, "profiled": 0, "pii": 0, "described": 0}
        for meta in tables:
            table = self._upsert_table(source, meta)
            stats["tables"] += 1
            pii_names = detect_pii_columns(meta.columns)
            key_columns = set(meta.pk) | {fk.source_column for fk in meta.fks}
            profiles = profile_table(
                connector,
                meta,
                key_columns=key_columns or None,
                skip_columns=pii_names,
            )
            fk_by_col = {fk.source_column: fk for fk in meta.fks}
            existing = {
                c.column_name: c
                for c in self.db.query(DataCatalogColumn)
                .filter(DataCatalogColumn.table_id == table.id)
                .all()
            }
            seen: set[str] = set()
            for col in meta.columns:
                prof = profiles.get(col.name)
                row = existing.get(col.name)
                if row is None:
                    row = DataCatalogColumn(table_id=table.id, column_name=col.name)
                    self.db.add(row)
                row.data_type = col.data_type
                row.ordinal = col.ordinal
                row.is_nullable = col.is_nullable
                row.is_pii = col.name in pii_names
                if row.is_pii:
                    # PII 值不离库：不采样、不落画像
                    row.sample_values = []
                    row.distinct_values = []
                    row.is_unique = None
                    row.distinct_ratio = None
                    row.format = None
                    stats["pii"] += 1
                elif prof is not None:
                    row.sample_values = prof.sample_values
                    row.distinct_values = prof.distinct_values
                    row.is_unique = prof.is_unique
                    row.distinct_ratio = prof.distinct_ratio
                    row.format = prof.format
                    stats["profiled"] += 1
                fk = fk_by_col.get(col.name)
                if fk is not None:
                    row.fk_target_table = fk.target_table
                    row.fk_target_column = fk.target_column
                seen.add(col.name)
                stats["columns"] += 1
            for name, row in existing.items():
                if name not in seen:
                    self.db.delete(row)
            self.db.flush()
            if generate_descriptions and self.llm is not None:
                column_rows = (
                    self.db.query(DataCatalogColumn)
                    .filter(DataCatalogColumn.table_id == table.id)
                    .order_by(DataCatalogColumn.ordinal)
                    .all()
                )
                stats["described"] += self._fill_column_descriptions(
                    table, column_rows
                )
        source.last_scan_at = _utcnow()
        source.status = "ready"
        self.db.commit()
        logger.info("[data-ontology] 扫描完成 source=%s stats=%s", source_id, stats)
        return {**stats, "source_id": source_id}

    def _fill_column_descriptions(
        self,
        table: DataCatalogTable,
        columns: list[DataCatalogColumn],
    ) -> int:
        candidates = [
            c for c in columns if not c.description and not c.is_pii
        ]
        if not candidates:
            return 0
        payload = invoke_json(
            self.llm,
            COLUMN_DESC_SYSTEM,
            column_desc_user_prompt(
                table.table_name,
                [
                    {
                        "name": c.column_name,
                        "data_type": c.data_type,
                        "sample_values": c.sample_values or [],
                    }
                    for c in candidates
                ],
            ),
            COLUMN_DESC_JSON_SCHEMA,
        )
        if not payload:
            return 0
        allowed = {c.column_name for c in candidates}
        by_name = {c.column_name: c for c in candidates}
        written = 0
        for item in payload.get("descriptions") or []:
            name = str(item.get("column_name") or "").strip()
            text = str(item.get("description") or "").strip()
            if name not in allowed or not text:
                continue
            by_name[name].description = text[:500]
            written += 1
        return written

    def _upsert_table(self, source: DataSource, meta) -> DataCatalogTable:
        table = (
            self.db.query(DataCatalogTable)
            .filter(
                DataCatalogTable.source_id == source.id,
                DataCatalogTable.schema_name == meta.schema,
                DataCatalogTable.table_name == meta.name,
            )
            .first()
        )
        if table is None:
            table = DataCatalogTable(
                source_id=source.id,
                schema_name=meta.schema,
                table_name=meta.name,
            )
            self.db.add(table)
            self.db.flush()
        table.table_type = meta.table_type
        table.pk = list(meta.pk or [])
        table.row_count = meta.row_count
        table.scanned_at = _utcnow()
        return table

    def catalog_tree(self, source_id: int) -> dict[str, Any]:
        source = self.get_source(source_id)
        tables = (
            self.db.query(DataCatalogTable)
            .filter(DataCatalogTable.source_id == source.id)
            .order_by(DataCatalogTable.schema_name, DataCatalogTable.table_name)
            .all()
        )
        result = []
        for table in tables:
            columns = (
                self.db.query(DataCatalogColumn)
                .filter(DataCatalogColumn.table_id == table.id)
                .order_by(DataCatalogColumn.ordinal)
                .all()
            )
            result.append(
                {
                    "id": table.id,
                    "schema": table.schema_name,
                    "table": table.table_name,
                    "type": table.table_type,
                    "pk": table.pk or [],
                    "row_count": table.row_count,
                    "is_junction": bool(table.is_junction),
                    "columns": [
                        {
                            "id": c.id,
                            "name": c.column_name,
                            "data_type": c.data_type,
                            "is_nullable": c.is_nullable,
                            "sample_values": c.sample_values or [],
                            "is_unique": c.is_unique,
                            "distinct_ratio": c.distinct_ratio,
                            "format": c.format,
                            "description": c.description,
                            "is_pii": bool(c.is_pii),
                            "is_not_useful": bool(c.is_not_useful),
                            "fk_target": (
                                f"{c.fk_target_table}.{c.fk_target_column}"
                                if c.fk_target_table
                                else None
                            ),
                        }
                        for c in columns
                    ],
                }
            )
        return {
            "source": {
                "id": source.id,
                "name": source.name,
                "kind": source.kind,
                "dialect": source.dialect,
                "status": source.status,
                "last_scan_at": source.last_scan_at.isoformat()
                if source.last_scan_at
                else None,
            },
            "tables": result,
        }

    # ------------------------------------------------------------------
    # 单表语义编译
    # ------------------------------------------------------------------
    def create_compile_run(self, source_id: int) -> DataCompileRun:
        source = self.get_source(source_id)
        run = DataCompileRun(
            project_id=source.project_id,
            source_id=source.id,
            status="running",
            stages=[],
            stats={},
        )
        self.db.add(run)
        self.db.commit()
        self.db.refresh(run)
        return run

    def get_run(self, run_id: int) -> DataCompileRun:
        run = self.db.query(DataCompileRun).filter(DataCompileRun.id == run_id).first()
        if run is None:
            raise DataOntologyError(f"构建记录不存在: {run_id}")
        return run

    def latest_run(self, source_id: int) -> DataCompileRun | None:
        return (
            self.db.query(DataCompileRun)
            .filter(DataCompileRun.source_id == source_id)
            .order_by(DataCompileRun.id.desc())
            .first()
        )

    @staticmethod
    def _metric_source_counts(metric_rows: list[dict]) -> dict[str, int]:
        """指标按来源分档（表 / 桥表 / 历史 SQL），前端好分块展示。"""
        counts: dict[str, int] = defaultdict(int)
        for row in metric_rows:
            counts[str(row.get("source") or "table")] += 1
        return dict(counts)

    def _source_attributes(self, source: DataSource) -> list[SemColumnAttribute]:
        """该数据源下的属性行（SemColumnAttribute 没有 project_id，只能经 Term 归属）。"""
        term_ids = [
            t.id
            for t in self.db.query(SemTerm)
            .filter(SemTerm.source_id == source.id)
            .all()
        ]
        if not term_ids:
            return []
        return (
            self.db.query(SemColumnAttribute)
            .filter(SemColumnAttribute.term_id.in_(term_ids))
            .all()
        )

    def _vector_stage_details(
        self, source: DataSource, *, metric_only: bool = False
    ) -> dict[str, Any]:
        """语义索引阶段详情：按类型给条数 + 可读的索引条目样例。

        之前只给 ["Term","ColumnAttribute","TableKey"] 三个类型名，界面上一片空白，
        用户看不到「到底索引了什么」（2026-12-11 反馈）。
        """
        if metric_only:
            metric_rows = self.list_metrics(source.project_id, source.id)
            return {
                "by_kind": {"Metric": len(metric_rows)},
                "samples": [
                    {"kind": "指标", "label": m.get("name")}
                    for m in metric_rows[:20]
                ],
            }
        terms = (
            self.db.query(SemTerm)
            .filter(SemTerm.source_id == source.id)
            .order_by(SemTerm.name)
            .all()
        )
        attributes = self._source_attributes(source)
        return {
            "by_kind": {
                "Term": len(terms),
                "ColumnAttribute": len(attributes),
                "TableKey": 0,
            },
            "samples": [
                {"kind": "术语", "label": t.name} for t in terms[:8]
            ] + [
                {"kind": "字段", "label": a.name} for a in attributes[:8]
            ],
        }

    def _run_stage(
        self,
        run: DataCompileRun,
        name: str,
        *,
        count: int | None = None,
        details: Any = None,
        version_no: int | None = None,
        state: str = "done",
    ) -> None:
        stages = list(run.stages or [])
        # 阶段耗时（2026-12-11）：前端要按「大阶段 + 每段用时」呈现（与文档构建一致），
        # 而阶段是严格串行跑的 —— 本阶段用时 = 现在 - 上一个已结束阶段（首个阶段从 run.started_at 起算）
        now = _utcnow()
        previous = run.started_at or now
        for existing in stages:
            raw = existing.get("finished_at")
            if not raw:
                continue
            try:
                stamp = datetime.datetime.fromisoformat(str(raw))
            except ValueError:
                continue
            if stamp > previous:
                previous = stamp
        entry: dict[str, Any] = {
            "name": name,
            "state": state,
            "finished_at": now.isoformat(timespec="seconds"),
            "ms": int(max(0.0, (now - previous).total_seconds() * 1000)),
        }
        if count is not None:
            entry["count"] = count
        if details:
            entry["details"] = details
        if version_no is not None:
            entry["version"] = version_no
        # 顺序执行时原地更新，保留 pending 占位的进度顺序（前端要按序渲染进度条）
        for index, existing in enumerate(stages):
            if existing.get("name") == name:
                entry.setdefault("count", existing.get("count"))
                entry.setdefault("details", existing.get("details"))
                stages[index] = entry
                break
        else:
            stages.append(entry)
        # 把下一个还没跑的阶段标成 running，前端才能显示"正在进行的是哪一步"
        if state == "done":
            for existing in stages:
                if existing.get("state") == "pending":
                    existing["state"] = "running"
                    break
        run.stages = stages
        self.db.commit()

    def compile_source(
        self, source_id: int, *, run_metrics: bool = True, run_id: int | None = None
    ) -> dict[str, Any]:
        """逐表 Term/属性 → 跨表关系 → 指标 → 快照。"""
        source = self.get_source(source_id)
        if run_id is not None:
            run = self.get_run(run_id)
            run.status = "running"
            run.error = None
            run.stages = [{"name": name, "state": "pending"} for name in COMPILE_STAGES]
            run.stats = {}
            run.finished_at = None
            self.db.commit()
        else:
            run = self.create_compile_run(source_id)
            run.stages = [{"name": name, "state": "pending"} for name in COMPILE_STAGES]
            run.stages[0]["state"] = "running"
            self.db.commit()
        run_id_value = run.id

        stats: dict[str, Any] = {
            "tables": 0,
            "terms": 0,
            "attributes": 0,
            "skipped_tables": 0,
            "fallback_terms": 0,
            "relationships": 0,
            "metrics": 0,
            "junction_tables": 0,
            "families": 0,
            "extensions": 0,
            "default_joins": 0,
            "unmatched_attached": 0,
            "attribute_descriptions": 0,
            "bridge_metrics": 0,
            "history_metrics": 0,
            "vectors": 0,
            "metric_vectors": 0,
        }
        try:
            tables = (
                self.db.query(DataCatalogTable)
                .filter(DataCatalogTable.source_id == source.id)
                .order_by(DataCatalogTable.id)
                .all()
            )
            if not tables:
                raise DataOntologyError("目录为空，请先扫描数据源")
            columns_by_table = {
                t.id: (
                    self.db.query(DataCatalogColumn)
                    .filter(DataCatalogColumn.table_id == t.id)
                    .order_by(DataCatalogColumn.ordinal)
                    .all()
                )
                for t in tables
            }
            total_columns = sum(len(cols) for cols in columns_by_table.values())
            known_rows = [t.row_count for t in tables if t.row_count is not None]
            self._run_stage(
                run,
                "catalog",
                count=len(tables),
                # 详情按「人能读的三行数字 + 最大的几张表」给：早先是
                # {"tables": [31 个表名], "row_counts": {...}}，前端只能原样贴键名（2026-12-11 反馈）
                details={
                    "tables": len(tables),
                    "columns": total_columns,
                    "rows": sum(known_rows) if known_rows else None,
                    "samples": [
                        {
                            "table": t.table_name,
                            "columns": len(columns_by_table[t.id]),
                            "rows": t.row_count,
                        }
                        for t in sorted(
                            tables, key=lambda x: -(x.row_count or 0)
                        )[:10]
                    ],
                },
            )
            stats["junction_tables"] = self._detect_junctions(
                source, tables, columns_by_table
            )
            self._run_stage(
                run,
                "junction",
                count=stats["junction_tables"],
                details={
                    "checked": len(tables),
                    "found": stats["junction_tables"],
                    "rule": "全部列都是外键的中间表",
                },
            )
            for table in tables[: config.MAX_TABLES_PER_RUN]:
                if table.is_junction:
                    continue
                if self._term_for_table(table.id) is not None:
                    stats["skipped_tables"] += 1
                    continue
                columns = columns_by_table[table.id]
                payload = self._extract_terms(table, columns)
                if payload.get("junction"):
                    table.is_junction = True
                    stats["junction_tables"] += 1
                    continue
                written = self._write_terms(table, columns, payload)
                stats["tables"] += 1
                stats["terms"] += written["terms"]
                stats["attributes"] += written["attributes"]
                if payload.get("fallback_reason"):
                    stats["fallback_terms"] += 1

            term_names = [
                t.name
                for t in self.db.query(SemTerm)
                .filter(SemTerm.source_id == source.id)
                .order_by(SemTerm.name)
                .limit(200)
                .all()
            ]
            self._run_stage(
                run,
                "terms",
                count=stats["terms"],
                details={
                    # 增量构建时统计新产出为 0，但术语本来就在——把「复用」单独说清楚，
                    # 否则界面会出现「0 项结果」旁边挂着一串术语名（2026-12-11 反馈）
                    "created": stats["terms"],
                    "reused": stats["skipped_tables"],
                    "attributes": stats["attributes"],
                    "fallback": stats["fallback_terms"],
                    "names": term_names,
                },
            )

            stats["vectors"] = self._index_semantic(
                source, {"term", "attribute", "table_key"}
            )
            self._run_stage(
                run,
                "vectors",
                count=stats["vectors"],
                details=self._vector_stage_details(source),
            )

            stats["families"] = self._detect_families(
                source, tables, columns_by_table
            )
            family_rows = self.list_families(source.project_id, source.id)
            self._run_stage(
                run,
                "families",
                count=stats["families"],
                details={
                    "found": stats["families"],
                    "members": sum(len(f.get("members") or []) for f in family_rows),
                    "prefixes": [
                        {
                            "prefix": f.get("prefix"),
                            "members": len(f.get("members") or []),
                        }
                        for f in family_rows[:12]
                    ],
                },
            )
            # 扩展表必须在语义外键解析前判定（auto-ontology 的 C2 → C3 顺序）
            stats["extensions"] = self._detect_extensions(
                source, tables, columns_by_table
            )
            self._run_stage(
                run,
                "extensions",
                count=stats["extensions"],
                details={
                    "found": stats["extensions"],
                    "tables": [
                        t.table_name for t in tables if t.extension_of_table_id
                    ][:20],
                },
            )
            rels = self._resolve_relationships(source)
            stats["relationships"] = rels
            rel_rows = self.list_relationships(source.project_id, source.id)
            method_counts: dict[str, int] = defaultdict(int)
            for rel in rel_rows:
                method_counts[rel["method"]] += 1
            self._run_stage(
                run,
                "relationships",
                count=rels,
                details={
                    "by_method": dict(method_counts),
                    "verified": sum(1 for r in rel_rows if r.get("join_verified")),
                    "samples": [
                        {
                            "source": f"{r['source_table']}.{r['source_column']}",
                            "target": f"{r['target_table']}.{r['target_column']}",
                            "method": r.get("method"),
                        }
                        for r in rel_rows[:40]
                    ],
                },
            )
            stats["default_joins"] = self._select_default_joins(source)
            join_rows = [
                r for r in self.list_relationships(source.project_id, source.id)
                if r.get("use_in_join_paths")
            ]
            # count 用「当前生效的默认连接数」而不是「本次改了几条」：
            # 增量构建时后者的 0 会跟下面一串样例对不上（2026-12-11 反馈）
            self._run_stage(
                run,
                "default_joins",
                count=len(join_rows),
                details={
                    "count": len(join_rows),
                    "changed": stats["default_joins"],
                    "samples": [
                        {
                            "source": f"{r['source_table']}.{r['source_column']}",
                            "target": f"{r['target_table']}.{r['target_column']}",
                        }
                        for r in join_rows[:20]
                    ],
                },
            )
            stats["unmatched_attached"] = self._attach_unmatched_fk_columns(source)
            self._run_stage(
                run,
                "unmatched_fk",
                count=stats["unmatched_attached"],
                details={
                    "found": stats["unmatched_attached"],
                    "rule": "找不到对应目标表的外键列，挂回本表属性",
                },
            )
            if run_metrics:
                stats["metrics"] = self._suggest_metrics(source)
                metric_rows = self.list_metrics(source.project_id, source.id)
                self._run_stage(
                    run,
                    "metrics",
                    count=stats["metrics"],
                    details={
                        "created": stats["metrics"],
                        "total": len(metric_rows),
                        "by_source": self._metric_source_counts(metric_rows),
                        "samples": [
                            {
                                "name": m.get("name"),
                                "expression": str(m.get("expression") or "")[:180],
                                "source": m.get("source"),
                            }
                            for m in metric_rows[:40]
                        ],
                    },
                )
                stats["bridge_metrics"] = self._suggest_bridge_metrics(source)
                self._run_stage(
                    run,
                    "bridge_metrics",
                    count=stats["bridge_metrics"],
                    details={
                        "found": stats["bridge_metrics"],
                        "rule": "纯键桥表按两侧表出结构性指标",
                    },
                )
                stats["history_metrics"] = self._suggest_metrics_from_history(source)
                self._run_stage(
                    run,
                    "history_metrics",
                    count=stats["history_metrics"],
                    details={
                        "found": stats["history_metrics"],
                        "rule": "从历史问答 SQL 沉淀成可复用指标",
                    },
                )
            stats["attribute_descriptions"] = self._describe_column_attributes(
                source
            )
            described = sum(
                1
                for a in self._source_attributes(source)
                if (a.description or "").strip()
            )
            self._run_stage(
                run,
                "attribute_descriptions",
                count=stats["attribute_descriptions"],
                details={
                    "filled": stats["attribute_descriptions"],
                    "existing": described,
                    # 0 结果时前端要能说清楚"不是坏了，是本来就有/没得可写"
                    "reason": (
                        "所有字段的说明都已存在，本次无需补充"
                        if stats["attribute_descriptions"] == 0 and described
                        else None
                    ),
                },
            )
            stats["metric_vectors"] = self._index_semantic(source, {"metric"})
            stats["vectors"] += stats["metric_vectors"]
            self._run_stage(
                run,
                "metric_vectors",
                count=stats["metric_vectors"],
                details=self._vector_stage_details(source, metric_only=True),
            )

            version = self.create_version(source.project_id)
            self._run_stage(
                run,
                "snapshot",
                version_no=version.version_no,
                details={
                    "version": version.version_no,
                    "tables": len(tables),
                    "terms": (
                        self.db.query(SemTerm)
                        .filter(SemTerm.source_id == source.id)
                        .count()
                    ),
                    "metrics": (
                        self.db.query(SemMetric)
                        .filter(SemMetric.project_id == source.project_id)
                        .count()
                    ),
                },
            )
            # 未开启指标的阶段（如 require_metrics=False）标成 skipped，别一直挂着"进行中"。
            # 必须整体重新赋值：JSON 列里就地改 dict 不会被 SQLAlchemy 记为脏数据（2026-12-11 修，
            # 之前这一步其实没落库，前端会看到永远"进行中"的占位阶段）
            ended_stages = [dict(entry) for entry in (run.stages or [])]
            for entry in ended_stages:
                if entry.get("state") in ("pending", "running"):
                    entry["state"] = "skipped"
            run.stages = ended_stages
            run.status = "completed"
            run.stats = stats
            run.finished_at = _utcnow()
            self.db.commit()
            logger.info("[data-ontology] 编译完成 source=%s stats=%s", source_id, stats)
            return {**stats, "run_id": run.id, "version_no": version.version_no}
        except Exception as exc:
            self.db.rollback()
            run = self.db.query(DataCompileRun).filter(DataCompileRun.id == run_id_value).first()
            if run is not None:
                run.status = "failed"
                run.error = str(exc)[:2000]
                # 失败时保留已完成阶段与统计，前端才能看出是卡在哪一步
                run.stats = stats
                run.finished_at = _utcnow()
                self.db.commit()
            logger.exception("[data-ontology] 编译失败 source=%s", source_id)
            raise

    def _term_for_table(self, table_id: int) -> SemTerm | None:
        return (
            self.db.query(SemTerm)
            .join(SemTableTerm, SemTableTerm.term_id == SemTerm.id)
            .filter(SemTableTerm.table_id == table_id)
            .first()
        )

    # ------------------------------------------------------------------
    # Junction / 家族 / 扩展表
    # ------------------------------------------------------------------
    def _detect_junctions(
        self,
        source: DataSource,
        tables: list[DataCatalogTable],
        columns_by_table: dict[int, list[DataCatalogColumn]],
    ) -> int:
        """复合主键且所有列都是主键列的表 = 纯键桥表（junction），不建 Term。"""
        count = 0
        for table in tables:
            pk = {str(p).casefold() for p in (table.pk or [])}
            columns = {c.column_name.casefold() for c in columns_by_table[table.id]}
            if len(pk) >= 2 and columns == pk:
                table.is_junction = True
                count += 1
        self.db.commit()
        return count

    def _detect_families(
        self,
        source: DataSource,
        tables: list[DataCatalogTable],
        columns_by_table: dict[int, list[DataCatalogColumn]],
    ) -> int:
        """同 schema 下带前缀的同一 schema 副本 → Term 家族（只按列 Jaccard 判定）。"""
        groups: dict[tuple[str, str], dict[str, DataCatalogTable]] = {}
        for table in tables:
            tokens = _name_tokens(table.table_name)
            if len(tokens) < 2:
                continue
            groups.setdefault((table.schema_name, tokens[0]), {})[
                "_".join(tokens[1:])
            ] = table

        members: dict[tuple[str, str], set[str]] = {}
        keys = sorted(groups)
        for index, left in enumerate(keys):
            for right in keys[index + 1:]:
                if left[0] != right[0] or left[1] == right[1]:
                    continue
                for base in set(groups[left]) & set(groups[right]):
                    a = groups[left][base]
                    b = groups[right][base]
                    sig_a = {
                        _strip_prefix_name(c.column_name, left[1])
                        for c in columns_by_table[a.id]
                    }
                    sig_b = {
                        _strip_prefix_name(c.column_name, right[1])
                        for c in columns_by_table[b.id]
                    }
                    if _jaccard(sig_a, sig_b) < 0.8:
                        continue
                    edge_a = _family_edge_signature(a, left[1], columns_by_table)
                    edge_b = _family_edge_signature(b, right[1], columns_by_table)
                    # 两边都有外键时，必须存在镜像边证据，否则不算同一家族
                    if edge_a and edge_b and not (edge_a & edge_b):
                        continue
                    members.setdefault(left, set()).add(base)
                    members.setdefault(right, set()).add(base)

        # 替换该数据源已有家族
        family_ids = [
            f.id
            for f in self.db.query(SemTermFamily)
            .filter(SemTermFamily.source_id == source.id)
            .all()
        ]
        if family_ids:
            self.db.query(SemTermFamilyMember).filter(
                SemTermFamilyMember.family_id.in_(family_ids)
            ).delete(synchronize_session=False)
            self.db.query(SemTermFamily).filter(
                SemTermFamily.id.in_(family_ids)
            ).delete(synchronize_session=False)

        created = 0
        for (schema, prefix), bases in sorted(members.items()):
            family = SemTermFamily(
                project_id=source.project_id,
                source_id=source.id,
                schema_name=schema,
                prefix=prefix,
            )
            self.db.add(family)
            self.db.flush()
            for base in sorted(bases):
                table = groups[(schema, prefix)][base]
                term = self._term_for_table(table.id)
                self.db.add(
                    SemTermFamilyMember(
                        family_id=family.id,
                        table_id=table.id,
                        term_id=term.id if term else None,
                        base_name=base,
                    )
                )
            created += 1
        self.db.commit()
        return created

    def _detect_extensions(
        self,
        source: DataSource,
        tables: list[DataCatalogTable],
        columns_by_table: dict[int, list[DataCatalogColumn]],
    ) -> int:
        """明细/扩展表（CUSTOMER_DETAILS、DIM_CUSTOMER）→ 键指向父表，method=extension_key。"""
        if not source.file_path:
            return 0
        connector = self._connector_for(source)
        attr_rows = (
            self.db.query(SemColumnAttribute)
            .filter(SemColumnAttribute.table_id.in_([t.id for t in tables]))
            .all()
        )
        attr_by_col = {(a.table_id, a.source_column): a for a in attr_rows}
        existing = {
            (r.source_column_id, r.target_attribute_id)
            for r in self.db.query(SemRelationship)
            .filter(SemRelationship.project_id == source.project_id)
            .all()
        }
        extension_tokens = {
            "DETAIL", "DETAILS", "EXT", "EXTENSION", "DIM", "INFO",
            "EXTRA", "META", "PROFILE", "ATTR", "ATTRIBUTES",
        }
        created = 0
        for child in tables:
            if child.is_junction or len(child.pk or []) != 1:
                continue
            child_tokens = _name_tokens(child.table_name)
            if not any(token in extension_tokens for token in child_tokens):
                continue
            child_pk = str(child.pk[0])
            child_col = next(
                (
                    c
                    for c in columns_by_table[child.id]
                    if c.column_name.casefold() == child_pk.casefold()
                ),
                None,
            )
            if child_col is None:
                continue
            for parent in tables:
                if parent.id == child.id or len(parent.pk or []) != 1:
                    continue
                parent_tokens = _name_tokens(parent.table_name)
                if not parent_tokens or not set(parent_tokens).issubset(
                    set(child_tokens)
                ):
                    continue
                parent_pk = str(parent.pk[0])
                parent_col = next(
                    (
                        c
                        for c in columns_by_table[parent.id]
                        if c.column_name.casefold() == parent_pk.casefold()
                    ),
                    None,
                )
                if parent_col is None:
                    continue
                attr = attr_by_col.get((parent.id, parent_col.column_name))
                if attr is None or (child_col.id, attr.id) in existing:
                    continue
                src_vals = connector.distinct_values(
                    child.table_name, child_col.column_name
                )
                tgt_vals = connector.distinct_values(
                    parent.table_name, parent_col.column_name
                )
                share = containment(src_vals, tgt_vals)
                if share is not None and share < config.MIN_CONTAINMENT:
                    share = containment(
                        connector.distinct_values(
                            child.table_name, child_col.column_name, limit=None
                        ),
                        connector.distinct_values(
                            parent.table_name, parent_col.column_name, limit=None
                        ),
                    )
                if share is None or share < config.MIN_CONTAINMENT:
                    continue
                if not connector.join_returns_rows(
                    child.table_name,
                    child_col.column_name,
                    parent.table_name,
                    parent_col.column_name,
                ):
                    continue
                child.extension_of_table_id = parent.id
                self.db.add(
                    SemRelationship(
                        project_id=source.project_id,
                        source_column_id=child_col.id,
                        target_attribute_id=attr.id,
                        method="extension_key",
                        containment=share,
                        join_verified=True,
                        rationale=f"{child.table_name} 扩展 {parent.table_name}（键值包含 {share:.0%}）",
                    )
                )
                existing.add((child_col.id, attr.id))
                created += 1
                break
        self.db.commit()
        return created

    def _extract_terms(
        self, table: DataCatalogTable, columns: list[DataCatalogColumn]
    ) -> dict[str, Any]:
        if not columns:
            return {"terms": [], "fallback_reason": "no candidate columns"}
        # 对齐 auto-ontology：FK 列由关系表达，不进入 Term 属性；纯键表不建 Term。
        candidate_columns = [c for c in columns if not c.fk_target_table]
        if not candidate_columns:
            return {"terms": [], "junction": True, "fallback_reason": None}
        payload = invoke_json(
            self.llm,
            TERM_SYSTEM,
            term_user_prompt(
                table.table_name,
                table.description,
                [
                    {
                        "name": c.column_name,
                        "data_type": c.data_type,
                        "description": c.description,
                        "sample_values": c.sample_values,
                        "is_unique": c.is_unique,
                    }
                    for c in candidate_columns
                ],
            ),
            TERM_JSON_SCHEMA,
        )
        if not payload:
            return self._fallback_terms(
                table,
                candidate_columns,
                "model returned no structured result"
                if self.llm is not None
                else "no LLM configured",
            )
        terms = self._sanitize_terms(payload, table, candidate_columns)
        if not terms:
            return self._fallback_terms(
                table, candidate_columns, "no proposed Term survived validation"
            )
        synonyms = [str(s).strip() for s in (payload.get("synonyms") or []) if str(s).strip()]
        for term in terms:
            term["synonyms"] = synonyms
        return {"terms": terms, "fallback_reason": None}

    def _sanitize_terms(
        self,
        payload: dict[str, Any],
        table: DataCatalogTable,
        columns: list[DataCatalogColumn],
    ) -> list[dict[str, Any]]:
        allowed = {c.column_name for c in columns}
        default_name = table.table_name
        seen_names: set[str] = set()
        assigned: set[str] = set()
        terms: list[dict[str, Any]] = []
        for raw in payload.get("terms") or []:
            name = str(raw.get("name") or "").strip() or default_name
            if _normalize_name(name) in seen_names:
                name = f"{name} ({table.table_name})"
            seen_names.add(_normalize_name(name))
            attrs = []
            for item in raw.get("attributes") or []:
                source_column = str(item.get("source_column") or "").strip()
                if source_column not in allowed or source_column in assigned:
                    continue
                display = str(item.get("display_name") or "").strip() or source_column
                attrs.append({"source_column": source_column, "display_name": display})
                assigned.add(source_column)
            terms.append(
                {
                    "name": name,
                    "description": str(raw.get("description") or "").strip(),
                    "attributes": attrs,
                }
            )
        if not terms:
            return []
        # 未分配列强制挂到第一个 Term（对齐 auto-ontology）
        for col in columns:
            if col.column_name not in assigned:
                terms[0]["attributes"].append(
                    {"source_column": col.column_name, "display_name": col.column_name}
                )
                assigned.add(col.column_name)
        return [t for t in terms if t["attributes"]]

    def _fallback_terms(
        self,
        table: DataCatalogTable,
        columns: list[DataCatalogColumn],
        reason: str,
    ) -> dict[str, Any]:
        logger.warning(
            "[data-ontology] 表 %s 使用占位 Term：%s", _table_label(table), reason
        )
        return {
            "terms": [
                {
                    "name": table.table_name,
                    "description": f"表 {table.table_name} 所代表的业务实体（占位，待人工修订）",
                    "synonyms": [],
                    "attributes": [
                        {"source_column": c.column_name, "display_name": c.column_name}
                        for c in columns
                    ],
                }
            ],
            "fallback_reason": reason,
        }

    def _write_terms(
        self,
        table: DataCatalogTable,
        columns: list[DataCatalogColumn],
        payload: dict[str, Any],
    ) -> dict[str, int]:
        source = self.db.query(DataSource).filter(DataSource.id == table.source_id).first()
        project_id = source.project_id if source else 0
        col_by_name = {c.column_name: c for c in columns}
        written = {"terms": 0, "attributes": 0}
        for term_data in payload.get("terms") or []:
            name = self._unique_term_name(project_id, table.source_id, term_data["name"])
            term_id = str(uuid.uuid4())
            term = SemTerm(
                id=term_id,
                project_id=project_id,
                source_id=table.source_id,
                name=name,
                name_normalized=_normalize_name(name),
                description=term_data.get("description") or "",
                synonyms=term_data.get("synonyms") or [],
                concept_uri=f"urn:onto:{project_id}:concept/{term_id}",
                generation_status="fallback" if payload.get("fallback_reason") else "generated",
                generation_note=payload.get("fallback_reason"),
            )
            self.db.add(term)
            self.db.flush()
            self.db.add(SemTableTerm(table_id=table.id, term_id=term.id))
            for attr in term_data.get("attributes") or []:
                col = col_by_name.get(attr["source_column"])
                if col is None:
                    continue
                self.db.add(
                    SemColumnAttribute(
                        term_id=term.id,
                        table_id=table.id,
                        source_column=col.column_name,
                        name=attr.get("display_name") or col.column_name,
                        display_name=attr.get("display_name") or col.column_name,
                        datatype=col.data_type,
                        description=col.description,
                    )
                )
                written["attributes"] += 1
            written["terms"] += 1
            self._emit_outbox(
                project_id,
                "data.term.created",
                {"term_id": term_id, "table_id": table.id, "name": name},
            )
        if payload.get("fallback_reason"):
            self.db.add(
                DataReviewItem(
                    project_id=project_id,
                    item_type="new_term",
                    payload={
                        "table_id": table.id,
                        "table": _table_label(table),
                        "term_names": [t["name"] for t in payload.get("terms") or []],
                    },
                    reason=payload["fallback_reason"][:255],
                    priority="medium",
                )
            )
        self.db.commit()
        return written

    def _unique_term_name(self, project_id: int, source_id: int, name: str) -> str:
        base = str(name or "").strip() or "Term"
        candidate = base
        idx = 1
        while (
            self.db.query(SemTerm.id)
            .filter(
                SemTerm.project_id == project_id,
                SemTerm.source_id == source_id,
                SemTerm.name == candidate,
            )
            .first()
            is not None
        ):
            idx += 1
            candidate = f"{base} ({idx})"
        return candidate[:255]

    # ------------------------------------------------------------------
    # 跨表关系：声明外键 + 值包含 + join 探测
    # ------------------------------------------------------------------
    def _select_default_joins(self, source: DataSource) -> int:
        """同表对多条关系时选一条默认连接（声明 > 扩展 > join 验证 > 值包含）。"""
        tables = (
            self.db.query(DataCatalogTable)
            .filter(DataCatalogTable.source_id == source.id)
            .all()
        )
        table_ids = [t.id for t in tables]
        col_table = {
            c.id: c.table_id
            for c in self.db.query(DataCatalogColumn)
            .filter(DataCatalogColumn.table_id.in_(table_ids or [-1]))
            .all()
        }
        attr_table = {
            a.id: a.table_id
            for a in self.db.query(SemColumnAttribute)
            .filter(SemColumnAttribute.table_id.in_(table_ids or [-1]))
            .all()
        }
        rels = (
            self.db.query(SemRelationship)
            .filter(
                SemRelationship.project_id == source.project_id,
                SemRelationship.source_column_id.in_(list(col_table) or [-1]),
            )
            .all()
        )
        groups: dict[frozenset[int], list[SemRelationship]] = defaultdict(list)
        for rel in rels:
            source_table = col_table.get(rel.source_column_id)
            target_table = attr_table.get(rel.target_attribute_id)
            if source_table is None or target_table is None or source_table == target_table:
                continue
            groups[frozenset((source_table, target_table))].append(rel)

        changed = 0
        for group in groups.values():
            if len(group) <= 1:
                continue

            def score(rel: SemRelationship) -> tuple[int, int, float]:
                method_rank = {
                    "declared": 3,
                    "extension_key": 2,
                    "llm_pick": 1,
                    "value_confirmed": 1,
                    "vector_confirmed": 1,
                }.get(rel.method, 0)
                return (
                    method_rank,
                    1 if rel.join_verified else 0,
                    float(rel.containment or 0.0),
                )

            best = max(group, key=score)
            for rel in group:
                rel.use_in_join_paths = rel.id == best.id
            changed += 1
        self.db.commit()
        return changed

    def _attach_unmatched_fk_columns(self, source: DataSource) -> int:
        """没连上目标的 FK 列挂回 Term（auto-ontology 的 unmatched FK attach）。"""
        tables = (
            self.db.query(DataCatalogTable)
            .filter(DataCatalogTable.source_id == source.id)
            .all()
        )
        columns_by_table = {
            t.id: (
                self.db.query(DataCatalogColumn)
                .filter(DataCatalogColumn.table_id == t.id)
                .all()
            )
            for t in tables
        }
        attrs = (
            self.db.query(SemColumnAttribute)
            .filter(SemColumnAttribute.table_id.in_([t.id for t in tables] or [-1]))
            .all()
        )
        existing = {(a.table_id, a.source_column) for a in attrs}
        linked = {
            r.source_column_id
            for r in self.db.query(SemRelationship)
            .filter(SemRelationship.project_id == source.project_id)
            .all()
        }
        written = 0
        for table in tables:
            term = self._term_for_table(table.id)
            if term is None:
                continue
            single_pk = len(table.pk or []) == 1
            pk_names = {str(p).casefold() for p in (table.pk or [])}
            for column in columns_by_table[table.id]:
                if not (
                    column.fk_target_table or looks_like_fk_name(column.column_name)
                ):
                    continue
                if single_pk and column.column_name.casefold() in pk_names:
                    continue
                if column.id in linked:
                    continue
                if (table.id, column.column_name) in existing:
                    continue
                self.db.add(
                    SemColumnAttribute(
                        term_id=term.id,
                        table_id=table.id,
                        source_column=column.column_name,
                        name=column.column_name,
                        display_name=column.column_name,
                        datatype=column.data_type,
                        description=column.description,
                    )
                )
                existing.add((table.id, column.column_name))
                written += 1
        self.db.commit()
        return written

    def _describe_column_attributes(self, source: DataSource) -> int:
        """为尚无描述的 ColumnAttribute 生成一句话释义（LLM，失败则回退列描述）。"""
        tables = (
            self.db.query(DataCatalogTable)
            .filter(DataCatalogTable.source_id == source.id)
            .all()
        )
        table_ids = [t.id for t in tables]
        attrs = (
            self.db.query(SemColumnAttribute)
            .filter(SemColumnAttribute.table_id.in_(table_ids or [-1]))
            .all()
        )
        pending = [
            a for a in attrs if not (a.description or "").strip()
        ]
        if not pending:
            return 0
        columns = {
            (c.table_id, c.column_name): c
            for c in self.db.query(DataCatalogColumn)
            .filter(DataCatalogColumn.table_id.in_(table_ids or [-1]))
            .all()
        }
        terms = {
            t.id: t
            for t in self.db.query(SemTerm)
            .filter(SemTerm.source_id == source.id)
            .all()
        }
        groups: dict[tuple[int, str], list[SemColumnAttribute]] = defaultdict(list)
        for attr in pending:
            groups[(attr.table_id, attr.term_id)].append(attr)

        written = 0
        for (table_id, term_id), group in groups.items():
            table = next((t for t in tables if t.id == table_id), None)
            if table is None:
                continue
            term_name = terms.get(term_id).name if term_id in terms else table.table_name
            payload = None
            if self.llm is not None:
                payload = invoke_json(
                    self.llm,
                    COLUMN_DESC_SYSTEM,
                    column_desc_user_prompt(
                        table.table_name,
                        [
                            {
                                "name": a.source_column,
                                "data_type": a.datatype,
                                "sample_values": (
                                    (columns.get((a.table_id, a.source_column)).sample_values or [])
                                    if columns.get((a.table_id, a.source_column)) else []
                                ),
                            }
                            for a in group
                        ],
                    ),
                    COLUMN_DESC_JSON_SCHEMA,
                )
            by_column = {a.source_column: a for a in group}
            if payload:
                for item in payload.get("descriptions") or []:
                    name = str(item.get("column_name") or "").strip()
                    text = str(item.get("description") or "").strip()
                    if name in by_column and text:
                        by_column[name].description = text[:500]
                        written += 1
            for attr in group:
                if (attr.description or "").strip():
                    continue
                column = columns.get((attr.table_id, attr.source_column))
                attr.description = (
                    (column.description if column and column.description else None)
                    or f"{term_name} 的 {attr.name} 属性"
                )
                written += 1
        self.db.commit()
        return written

    def record_query_history(
        self, source_id: int, sql_text: str, question: str | None = None
    ) -> DataQueryHistory:
        source = self.get_source(source_id)
        row = DataQueryHistory(
            project_id=source.project_id,
            source_id=source.id,
            sql_text=sql_text[:20000],
            question=(question or "")[:512] or None,
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def list_query_history(
        self, project_id: int, source_id: int | None = None
    ) -> list[dict[str, Any]]:
        query = self.db.query(DataQueryHistory).filter(
            DataQueryHistory.project_id == project_id
        )
        if source_id is not None:
            query = query.filter(DataQueryHistory.source_id == source_id)
        return [
            {
                "id": r.id,
                "source_id": r.source_id,
                "sql_text": r.sql_text,
                "question": r.question,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in query.order_by(DataQueryHistory.id.desc()).limit(200).all()
        ]

    def _suggest_metrics_from_history(self, source: DataSource) -> int:
        """从记录的查询历史提取聚合表达式，生成 source=history 指标。"""
        rows = (
            self.db.query(DataQueryHistory)
            .filter(DataQueryHistory.source_id == source.id)
            .order_by(DataQueryHistory.id.desc())
            .limit(100)
            .all()
        )
        if not rows:
            return 0
        aggregate = re.compile(r"(SUM|AVG|COUNT|MIN|MAX)\s*\(([^)]*)\)", re.IGNORECASE)
        written = 0
        seen: set[str] = set()
        for row in rows:
            sql_text = row.sql_text.strip()
            if "select" not in sql_text.lower() or not self._valid_expression(sql_text):
                continue
            match = aggregate.search(sql_text)
            if match is None:
                continue
            name = _readable_metric_name(
                sql_text,
                row.question,
                fallback=f"历史查询 #{row.id}",
            )
            name = re.sub(r"\s+", " ", name).strip()
            if not name or name.casefold() in seen:
                continue
            seen.add(name.casefold())
            if self._add_metric_safe(
                source.project_id,
                name,
                sql_text,
                description=f"来自查询历史：{row.question or '未命名查询'}",
                source="history",
                source_id=source.id,
            ):
                written += 1
        self.db.commit()
        return written

    def _index_semantic(
        self, source: DataSource, kinds: set[str] | None = None
    ) -> int:
        """Term/ColumnAttribute/指标写入 Milvus（不可达时自动降级为 0）。

        ``kinds`` 控制写入哪几类：Term/属性要在关系解析**之前**入索引，否则同一次
        编译里向量召回拿不到任何候选；指标在指标阶段之后单独补写。
        """
        if self.vector is None:
            return 0
        kinds = kinds or {"term", "attribute", "table_key", "metric"}
        items: list[dict[str, Any]] = []
        terms: list[dict[str, Any]] = []
        if kinds & {"term", "attribute", "table_key"}:
            try:
                terms = self.list_terms(source.project_id, source.id)
            except Exception:  # noqa: BLE001
                return 0
        if kinds & {"term", "attribute"}:
            for term in terms:
                if "term" in kinds:
                    items.append(
                        {
                            "id": term["id"],
                            "label": "Term",
                            "name": term["name"],
                            "source_id": term["source_id"],
                            "text": f"Term: {term['name']}. {term.get('description') or ''}",
                        }
                    )
                if "attribute" not in kinds:
                    continue
                for attr in term["attributes"]:
                    items.append(
                        {
                            "id": attr["id"],
                            "label": "ColumnAttribute",
                            "name": attr["display_name"] or attr["name"],
                            "source_id": term["source_id"],
                            "text": (
                                f"ColumnAttribute: {attr['display_name'] or attr['name']} "
                                f"of Term {term['name']}. {attr.get('description') or ''}"
                            ),
                        }
                    )
        if "table_key" in kinds:
            # 键属性召回：一段“这张表 + 它的键列 + 字段名 + Term 描述”的文本。
            # 弱命名外键（SupportRepId、CustomerNo…）靠它匹配到目标表的主键列。
            tables = (
                self.db.query(DataCatalogTable)
                .filter(DataCatalogTable.source_id == source.id)
                .all()
            )
            term_name_by_table = {
                term["id"]: term for term in terms
            }
            links = (
                self.db.query(SemTableTerm)
                .filter(SemTableTerm.table_id.in_([t.id for t in tables] or [-1]))
                .all()
            )
            term_id_by_table = {link.table_id: link.term_id for link in links}
            for table in tables:
                term = term_name_by_table.get(term_id_by_table.get(table.id))
                columns = (
                    self.db.query(DataCatalogColumn)
                    .filter(DataCatalogColumn.table_id == table.id)
                    .order_by(DataCatalogColumn.ordinal)
                    .all()
                )
                # 不要把整张表的列名都写进文本：否则“包含该列的表”会成为最相似结果，
                # 恰好是反向信号（要的引用者，不是持有者）。
                pk_columns = {str(p) for p in (table.pk or [])}
                for pk in table.pk or []:
                    key_col = next((c for c in columns if c.column_name == pk), None)
                    samples = ", ".join(
                        str(v) for v in ((key_col.sample_values if key_col else None) or [])[:5]
                    )
                    items.append(
                        {
                            "id": f"key:{table.id}:{pk}",
                            "label": "TableKey",
                            "name": f"{table.table_name}.{pk}",
                            "source_id": source.id,
                            "text": (
                                f"Table {table.table_name} key column {pk}"
                                f"{f' sample values {samples}' if samples else ''}. "
                                f"Term {(term or {}).get('name') or table.table_name}. "
                                f"{(term or {}).get('description') or ''} "
                                f"Other key columns: {', '.join(sorted(pk_columns - {pk}))}"
                            ).strip(),
                        }
                    )
        if "metric" in kinds:
            for metric in self.list_metrics(source.project_id, source.id):
                items.append(
                    {
                        "id": metric["id"],
                        "label": "Metric",
                        "name": metric["name"],
                        "source_id": source.id,
                        "text": (
                            f"Metric: {metric['name']}. {metric.get('description') or ''}. "
                            f"SQL: {metric.get('expression') or ''}"
                        ),
                    }
                )
        try:
            return self.vector.index(source.project_id, items)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[data-ontology] 向量索引失败: %s", exc)
            return 0

    def _suggest_bridge_metrics(self, source: DataSource) -> int:
        """纯键桥表 → 结构型指标（COUNT 关联行数），source=bridgeTable。"""
        tables = (
            self.db.query(DataCatalogTable)
            .filter(DataCatalogTable.source_id == source.id)
            .all()
        )
        junctions = [t for t in tables if t.is_junction]
        if not junctions:
            return 0
        table_by_name = {t.table_name.casefold(): t for t in tables}
        relations = self.list_relationships(source.project_id, source.id)
        connector = self._connector_for(source)
        written = 0
        for junction in junctions:
            owner_terms = []
            for rel in relations:
                if (rel["source_table"] or "").casefold() != junction.table_name.casefold():
                    continue
                target_table = table_by_name.get(
                    (rel["target_table"] or "").casefold()
                )
                if target_table is None:
                    continue
                term = self._term_for_table(target_table.id)
                if term is not None:
                    owner_terms.append(term)
            if not owner_terms:
                continue
            owner = min(owner_terms, key=lambda t: t.name)
            name = f"{owner.name} 关联数"
            if self._metric_exists(source.project_id, name):
                continue
            expression = (
                f"SELECT COUNT(*) AS cnt FROM "
                f"{connector.qualify(junction.schema_name, junction.table_name)}"
            )
            if self._add_metric_safe(
                source.project_id,
                name,
                expression,
                description=f"{junction.table_name} 中 {owner.name} 的关联行数",
                source="bridgeTable",
                owner_term_id=owner.id,
                source_id=source.id,
            ):
                written += 1
        self.db.commit()
        return written

    def export_r2rml(
        self, project_id: int, source_id: int | None = None
    ) -> str:
        """R2RML 导出（Turtle）：Term→Class，属性→列，关系→RefObjectMap。"""
        from rdflib import BNode, Graph, Literal, Namespace, URIRef
        from rdflib.namespace import RDF

        rr = Namespace("http://www.w3.org/ns/r2rml#")
        graph = Graph()
        graph.bind("rr", rr)
        terms = self.list_terms(project_id, source_id)
        table_query = (
            self.db.query(DataCatalogTable)
            .join(DataSource, DataSource.id == DataCatalogTable.source_id)
            .filter(DataSource.project_id == project_id)
        )
        if source_id is not None:
            table_query = table_query.filter(DataCatalogTable.source_id == source_id)
        tables = table_query.all()
        {t.id: t for t in tables}
        links = (
            self.db.query(SemTableTerm)
            .filter(SemTableTerm.table_id.in_([t.id for t in tables] or [-1]))
            .all()
        )
        term_by_table = {link.table_id: link.term_id for link in links}
        term_by_id = {t["id"]: t for t in terms}
        relations = self.list_relationships(project_id, source_id)
        table_by_name = {t.table_name.casefold(): t for t in tables}

        def qualified(table: DataCatalogTable) -> str:
            return (
                f"{table.schema_name}.{table.table_name}"
                if table.schema_name
                else table.table_name
            )

        for table in tables:
            term_id = term_by_table.get(table.id)
            term = term_by_id.get(term_id) if term_id else None
            if term is None:
                continue
            tm = URIRef(f"urn:data:{project_id}:tm/{term_id}")
            graph.add((tm, RDF.type, rr.TriplesMap))
            logical = BNode()
            graph.add((tm, rr.logicalTable, logical))
            graph.add((logical, rr.tableName, Literal(qualified(table))))
            subject = BNode()
            graph.add((tm, rr.subjectMap, subject))
            pk = (table.pk or ["rowid"])[0]
            graph.add(
                (
                    subject,
                    rr.template,
                    Literal(f"http://example.org/{term['name']}/{{{pk}}}"),
                )
            )
            graph.add((subject, rr["class"], URIRef(term["concept_uri"])))
            for attr in term["attributes"]:
                pom = BNode()
                graph.add((tm, rr.predicateObjectMap, pom))
                graph.add(
                    (
                        pom,
                        rr.predicate,
                        URIRef(f"urn:data:{project_id}:attr/{attr['id']}"),
                    )
                )
                om = BNode()
                graph.add((pom, rr.objectMap, om))
                graph.add((om, rr.column, Literal(attr["source_column"])))
            for rel in relations:
                if (rel["source_table"] or "").casefold() != table.table_name.casefold():
                    continue
                target_table = table_by_name.get(
                    (rel["target_table"] or "").casefold()
                )
                if target_table is None:
                    continue
                target_term_id = term_by_table.get(target_table.id)
                if target_term_id is None:
                    continue
                pom = BNode()
                graph.add((tm, rr.predicateObjectMap, pom))
                graph.add(
                    (
                        pom,
                        rr.predicate,
                        URIRef(f"urn:data:{project_id}:rel/{rel['id']}"),
                    )
                )
                om = BNode()
                graph.add((pom, rr.objectMap, om))
                graph.add(
                    (om, rr.parentTriplesMap, URIRef(f"urn:data:{project_id}:tm/{target_term_id}"))
                )
                # joinCondition 必须挂在 RefObjectMap（om）上，否则 R2RML 消费者看不到
                join = BNode()
                graph.add((om, rr.joinCondition, join))
                graph.add((join, rr.child, Literal(rel["source_column"])))
                graph.add((join, rr.parent, Literal(rel["target_column"])))
        return graph.serialize(format="turtle")

    def _resolve_relationships(self, source: DataSource) -> int:
        tables = (
            self.db.query(DataCatalogTable)
            .filter(DataCatalogTable.source_id == source.id)
            .all()
        )
        table_by_id = {t.id: t for t in tables}
        columns_by_table = {
            t.id: (
                self.db.query(DataCatalogColumn)
                .filter(DataCatalogColumn.table_id == t.id)
                .all()
            )
            for t in tables
        }
        attr_rows = (
            self.db.query(SemColumnAttribute)
            .filter(SemColumnAttribute.table_id.in_([t.id for t in tables]))
            .all()
        )
        attr_by_col = {(a.table_id, a.source_column): a for a in attr_rows}
        existing = {
            (r.source_column_id, r.target_attribute_id)
            for r in self.db.query(SemRelationship)
            .filter(SemRelationship.project_id == source.project_id)
            .all()
        }
        # 重新编译前清掉本数据源旧的关系，避免上一轮的误判残留
        source_col_ids = [c.id for t in tables for c in columns_by_table[t.id]]
        if source_col_ids:
            self.db.query(SemRelationship).filter(
                SemRelationship.source_column_id.in_(source_col_ids),
                SemRelationship.method != "extension_key",
            ).delete(synchronize_session=False)
            existing = {
                (r.source_column_id, r.target_attribute_id)
                for r in self.db.query(SemRelationship)
                .filter(SemRelationship.project_id == source.project_id)
                .all()
            }
        connector = self._connector_for(source)
        family_rows = (
            self.db.query(
                SemTermFamilyMember.table_id,
                SemTermFamily.prefix,
                SemTermFamilyMember.base_name,
            )
            .join(SemTermFamily, SemTermFamily.id == SemTermFamilyMember.family_id)
            .filter(SemTermFamily.source_id == source.id)
            .all()
        )
        family_map = {
            table_id: (prefix, base) for table_id, prefix, base in family_rows
        }

        def in_other_family(a: DataCatalogTable, b: DataCatalogTable) -> bool:
            """禁止把关系连到另一份家族副本（OLD_ 指到 NEW_ 的键）。"""
            fa = family_map.get(a.id)
            fb = family_map.get(b.id)
            return bool(fa and fb and fa[1] == fb[1] and fa[0] != fb[0])

        created = 0

        def add(col_id: int, attr_id: int, method: str, **evidence) -> bool:
            if (col_id, attr_id) in existing:
                return False
            self.db.add(
                SemRelationship(
                    project_id=source.project_id,
                    source_column_id=col_id,
                    target_attribute_id=attr_id,
                    method=method,
                    containment=evidence.get("containment"),
                    vector_distance=evidence.get("vector_distance"),
                    join_verified=evidence.get("join_verified"),
                    rationale=evidence.get("rationale"),
                )
            )
            existing.add((col_id, attr_id))
            self._emit_outbox(
                source.project_id,
                "data.fk.created",
                {"source_column_id": col_id, "target_attribute_id": attr_id, "method": method},
            )
            return True

        # 1) 声明外键直通
        for table in tables:
            for col in columns_by_table[table.id]:
                if not col.fk_target_table:
                    continue
                target_table = next(
                    (
                        t
                        for t in tables
                        if t.table_name.casefold() == col.fk_target_table.casefold()
                    ),
                    None,
                )
                if target_table is None:
                    continue
                target_col = next(
                    (
                        c
                        for c in columns_by_table[target_table.id]
                        if c.column_name.casefold()
                        == (col.fk_target_column or "").casefold()
                    ),
                    None,
                )
                if target_col is None:
                    continue
                attr = attr_by_col.get((target_table.id, target_col.column_name))
                if attr is not None and add(
                    col.id, attr.id, "declared", join_verified=None, rationale="声明外键"
                ):
                    created += 1

        # 2) 推断：只接受“名字/表名匹配 + 值包含 + join 探测”的候选。
        #    不做“全唯一列值包含”兜底——小整数代理键会互相包含，产生大量伪外键；
        #    主键列不当作外键源（它标识本表行，不引用别的表）。
        linked = {c for (c, _a) in existing}
        pk_by_table = {
            t.id: {str(p).casefold() for p in (t.pk or [])} for t in tables
        }
        for table in tables:
            for col in columns_by_table[table.id]:
                if col.id in linked or not looks_like_fk_name(col.column_name):
                    continue
                if col.column_name.casefold() in pk_by_table.get(table.id, set()):
                    # 单列代理主键标识本表行，不当作外键源；复合主键成员可以是 FK 角色
                    if len(table.pk or []) <= 1:
                        continue
                base = fk_base_name(col.column_name).casefold()
                candidates: list[tuple[tuple[int, int, int], DataCatalogColumn]] = []
                candidate_ids: set[int] = set()
                vector_hits: dict[int, float] = {}
                for other in tables:
                    if other.id == table.id:
                        continue
                    if in_other_family(table, other):
                        continue
                    table_name = other.table_name.casefold()
                    table_name_base = table_name[:-1] if table_name.endswith("s") else table_name
                    table_match = (
                        table_name == base
                        or table_name_base == base
                        or table_name.endswith(base)
                    )
                    exact_table = table_name == base or table_name_base == base
                    single_pk = len(other.pk or []) == 1
                    pk_names = {str(p).casefold() for p in (other.pk or [])}
                    for cand in columns_by_table[other.id]:
                        cname = cand.column_name.casefold()
                        is_key_col = _is_key_column(other, cand)
                        if cname in (base, f"{base}id", f"{base}_id") and is_key_col:
                            score = (
                                -int(exact_table),
                                -int(single_pk and cname in pk_names),
                                -int(bool(cand.is_unique)),
                            )
                            candidates.append((score, cand))
                            candidate_ids.add(cand.id)
                        elif table_match and is_key_col and cname in ("id", "uuid", f"{base}_id", f"{base}id"):
                            score = (
                                -int(exact_table),
                                -int(single_pk and cname in pk_names),
                                -int(bool(cand.is_unique)),
                            )
                            candidates.append((score, cand))
                            candidate_ids.add(cand.id)
                if self.vector is not None:
                    try:
                        query_text = f"{col.column_name} " + " ".join(
                            str(v) for v in (col.sample_values or [])[:5]
                        )
                        attr_index = {str(a.id): a for a in attr_rows}
                        for hit in self.vector.search(
                            source.project_id,
                            query_text,
                            top_k=10,
                            kinds={"ColumnAttribute"},
                        ):
                            attr = attr_index.get(str(hit.get("id")))
                            if attr is None or attr.table_id == table.id:
                                continue
                            target_table = table_by_id.get(attr.table_id)
                            if target_table is None or in_other_family(table, target_table):
                                continue
                            target_col = next(
                                (
                                    c
                                    for c in columns_by_table[attr.table_id]
                                    if c.column_name == attr.source_column
                                ),
                                None,
                            )
                            if target_col is None or not _is_key_column(
                                target_table, target_col
                            ):
                                continue
                            if target_col.id in candidate_ids:
                                continue
                            candidates.append(((-2, -1, -1), target_col))
                            candidate_ids.add(target_col.id)
                            vector_hits[target_col.id] = hit.get("score")
                        # 键属性召回：直接召回到“目标表的主键列”，比召回属性更贴近外键语义
                        for hit in self.vector.search(
                            source.project_id,
                            query_text,
                            top_k=8,
                            kinds={"TableKey"},
                        ):
                            key_id = str(hit.get("id") or "")
                            if not key_id.startswith("key:"):
                                continue
                            try:
                                _, raw_table_id, raw_column = key_id.split(":", 2)
                                key_table_id = int(raw_table_id)
                            except ValueError:
                                continue
                            target_table = table_by_id.get(key_table_id)
                            if target_table is None or target_table.id == table.id:
                                continue
                            if in_other_family(table, target_table):
                                continue
                            target_col = next(
                                (
                                    c
                                    for c in columns_by_table[target_table.id]
                                    if c.column_name == raw_column
                                ),
                                None,
                            )
                            if target_col is None or not _is_key_column(
                                target_table, target_col
                            ):
                                continue
                            if target_col.id in candidate_ids:
                                continue
                            candidates.append(((-1, -1, -1), target_col))
                            candidate_ids.add(target_col.id)
                            vector_hits[target_col.id] = hit.get("score")
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "[data-ontology] 向量召回失败 %s.%s",
                            table.table_name,
                            col.column_name,
                            exc_info=True,
                        )
                for _score, cand in sorted(candidates, key=lambda item: item[0]):
                    attr = attr_by_col.get((cand.table_id, cand.column_name))
                    if attr is None:
                        continue
                    target_table = _table_of(cand, tables)
                    if target_table is None:
                        continue
                    src_vals = col.distinct_values or connector.distinct_values(
                        table.table_name, col.column_name
                    )
                    tgt_vals = cand.distinct_values or connector.distinct_values(
                        target_table.table_name, cand.column_name
                    )
                    share = containment(src_vals, tgt_vals)
                    if share is not None and share < config.MIN_CONTAINMENT:
                        # 存储/探测值可能被 200 上限截断：大表用全列复核
                        if len(src_vals or []) >= config.KEY_DISTINCT_VALUES_LIMIT or len(
                            tgt_vals or []
                        ) >= config.KEY_DISTINCT_VALUES_LIMIT:
                            src_full = connector.distinct_values(
                                table.table_name, col.column_name, limit=None
                            )
                            tgt_full = connector.distinct_values(
                                target_table.table_name, cand.column_name, limit=None
                            )
                            share = containment(src_full, tgt_full)
                    if share is None or share < config.MIN_CONTAINMENT:
                        continue
                    if not connector.join_returns_rows(
                        table.table_name,
                        col.column_name,
                        target_table.table_name,
                        cand.column_name,
                    ):
                        continue
                    if add(
                        col.id,
                        attr.id,
                        "vector_confirmed" if cand.id in vector_hits else "value_confirmed",
                        containment=share,
                        join_verified=True,
                        vector_distance=vector_hits.get(cand.id),
                        rationale=(
                            f"向量召回（距离 {vector_hits[cand.id]:.3f}）+ 值包含率 {share:.0%}，join 返回行"
                            if cand.id in vector_hits
                            else f"值包含率 {share:.0%}，join 返回行"
                        ),
                    ):
                        created += 1
                        linked.add(col.id)
                        break

        # 3) LLM 选目标：补名字规则抓不到的弱命名/无命名外键（含自引用）
        if self.llm is not None:
            for table in tables:
                pk_names_self = {str(p).casefold() for p in (table.pk or [])}
                unresolved = [
                    c
                    for c in columns_by_table[table.id]
                    if c.id not in linked
                    and not c.fk_target_table
                    and not (
                        len(table.pk or []) == 1
                        and c.column_name.casefold() in pk_names_self
                    )
                ]
                if not unresolved:
                    continue
                key_candidates = []
                seen_keys = set()
                for other in tables:
                    if in_other_family(table, other):
                        continue
                    for cand in columns_by_table[other.id]:
                        cname = cand.column_name.casefold()
                        if not _is_key_column(other, cand):
                            continue
                        if other.id == table.id and cname == table.table_name.casefold():
                            continue
                        key = (other.table_name, cand.column_name)
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)
                        key_candidates.append(
                            {
                                "table": other.table_name,
                                "column": cand.column_name,
                                "data_type": cand.data_type,
                                "sample_values": cand.sample_values or [],
                            }
                        )
                key_candidates = key_candidates[:40]
                if not key_candidates:
                    continue
                payload = invoke_json(
                    self.llm,
                    FK_SYSTEM,
                    fk_user_prompt(
                        table.table_name,
                        [
                            {
                                "name": c.column_name,
                                "data_type": c.data_type,
                                "sample_values": c.sample_values or [],
                            }
                            for c in unresolved
                        ],
                        key_candidates,
                    ),
                    FK_JSON_SCHEMA,
                )
                for proposal in (payload or {}).get("proposals") or []:
                    source_column = str(proposal.get("source_column") or "")
                    column = next(
                        (c for c in unresolved if c.column_name == source_column), None
                    )
                    if column is None or column.id in linked:
                        continue
                    target_table = next(
                        (
                            t
                            for t in tables
                            if t.table_name.casefold()
                            == str(proposal.get("target_table") or "").casefold()
                        ),
                        None,
                    )
                    if target_table is None:
                        continue
                    if in_other_family(table, target_table):
                        continue
                    target_col = next(
                        (
                            c
                            for c in columns_by_table[target_table.id]
                            if c.column_name.casefold()
                            == str(proposal.get("target_column") or "").casefold()
                        ),
                        None,
                    )
                    if target_col is None or target_col.column_name == column.column_name:
                        continue
                    if not _is_key_column(target_table, target_col):
                        continue
                    attr = attr_by_col.get((target_table.id, target_col.column_name))
                    if attr is None:
                        continue
                    src_vals = column.distinct_values or connector.distinct_values(
                        table.table_name, column.column_name
                    )
                    tgt_vals = target_col.distinct_values or connector.distinct_values(
                        target_table.table_name, target_col.column_name
                    )
                    share = containment(src_vals, tgt_vals)
                    if share is not None and share < config.MIN_CONTAINMENT and (
                        len(src_vals or []) >= config.KEY_DISTINCT_VALUES_LIMIT
                        or len(tgt_vals or []) >= config.KEY_DISTINCT_VALUES_LIMIT
                    ):
                        share = containment(
                            connector.distinct_values(
                                table.table_name, column.column_name, limit=None
                            ),
                            connector.distinct_values(
                                target_table.table_name, target_col.column_name, limit=None
                            ),
                        )
                    if share is None or share < config.MIN_CONTAINMENT:
                        continue
                    if not connector.join_returns_rows(
                        table.table_name,
                        column.column_name,
                        target_table.table_name,
                        target_col.column_name,
                    ):
                        continue
                    if add(
                        column.id,
                        attr.id,
                        "llm_pick",
                        containment=share,
                        join_verified=True,
                        rationale=str(
                            proposal.get("reason")
                            or "LLM 选定目标 + 值包含/join 验证"
                        ),
                    ):
                        created += 1
                        linked.add(column.id)
        self.db.commit()
        return created

    # ------------------------------------------------------------------
    # 指标
    # ------------------------------------------------------------------
    def _suggest_metrics(self, source: DataSource) -> int:
        created = 0
        terms = (
            self.db.query(SemTerm)
            .filter(SemTerm.source_id == source.id)
            .all()
        )
        for term in terms:
            link = (
                self.db.query(SemTableTerm)
                .filter(SemTableTerm.term_id == term.id)
                .first()
            )
            if link is None:
                continue
            columns = (
                self.db.query(DataCatalogColumn)
                .filter(DataCatalogColumn.table_id == link.table_id)
                .all()
            )
            if len(columns) < 3 or not any(_is_numeric(c.data_type) for c in columns):
                continue
            table = (
                self.db.query(DataCatalogTable)
                .filter(DataCatalogTable.id == link.table_id)
                .first()
            )
            payload = invoke_json(
                self.llm,
                METRIC_SYSTEM,
                metric_user_prompt(
                    term.name,
                    _table_label(table),
                    [
                        {
                            "name": c.column_name,
                            "data_type": c.data_type,
                            "description": c.description,
                        }
                        for c in columns
                    ],
                ),
                METRIC_JSON_SCHEMA,
            )
            if not payload:
                continue
            for item in payload.get("metrics") or []:
                expression = str(item.get("expression") or "").strip()
                if not self._valid_expression(expression):
                    continue
                name = str(item.get("name") or "").strip()
                if not name or self._metric_exists(source.project_id, name):
                    continue
                if self._add_metric_safe(
                    source.project_id,
                    name,
                    expression,
                    description=str(item.get("description") or "").strip(),
                    source="table",
                    owner_term_id=term.id,
                    source_id=source.id,
                ):
                    created += 1
        self.db.commit()
        return created

    def _valid_expression(self, expression: str) -> bool:
        if not expression or len(expression) > 4000:
            return False
        lower = expression.lower()
        if "select" not in lower:
            return False
        if "group by" in lower or " over (" in lower:
            return False
        return not any(word in lower for word in _FORBIDDEN_SQL)

    def _metric_exists(self, project_id: int, name: str) -> bool:
        return (
            self.db.query(SemMetric.id)
            .filter(SemMetric.project_id == project_id, SemMetric.name == name)
            .first()
            is not None
        )

    def _metrics_for_term(self, project_id: int, term_id: str) -> int:
        return (
            self.db.query(SemMetric.id)
            .filter(
                SemMetric.project_id == project_id,
                SemMetric.owner_term_id == term_id,
            )
            .count()
        )

    def _add_metric_safe(
        self,
        project_id: int,
        name: str,
        expression: str,
        *,
        description: str = "",
        source: str = "table",
        owner_term_id: str | None = None,
        source_id: int | None = None,
    ) -> bool:
        """写一条指标；重名/约束冲突只丢这一条，不拖垮整轮编译。

        用 SAVEPOINT 而不是 rollback()：rollback 会连带丢弃同一事务里其它已写的
        指标/关系，历史上正是一次重名把整次 compile 打成 failed。
        """
        if not name or not expression:
            return False
        if self._metric_exists(project_id, name):
            return False
        # 同一份 SQL 换个名字也是同一条指标：重复编译时 LLM 会给同义名字，
        # 不按表达式去重的话指标页每次编译都会翻倍。顺手把 source_id 为空的
        # 历史遗留行认领到当前数据源，否则它在按源过滤的列表里永远看不见。
        normalized = " ".join(expression.split()).casefold()
        for existing_id, existing_expression, existing_source_id in (
            self.db.query(SemMetric.id, SemMetric.expression, SemMetric.source_id)
            .filter(SemMetric.project_id == project_id)
            .all()
        ):
            if (
                existing_expression
                and " ".join(str(existing_expression).split()).casefold() == normalized
            ):
                if existing_source_id is None and source_id is not None:
                    self.db.query(SemMetric).filter(SemMetric.id == existing_id).update(
                        {"source_id": source_id}, synchronize_session=False
                    )
                    logger.info(
                        "[data-ontology] 认领无归属指标 %s → source %s",
                        existing_id,
                        source_id,
                    )
                return False
        if owner_term_id and self._metrics_for_term(project_id, owner_term_id) >= config.MAX_METRICS_PER_TERM:
            logger.info(
                "[data-ontology] Term %s 指标已达上限 %s，跳过 %s",
                owner_term_id,
                config.MAX_METRICS_PER_TERM,
                name,
            )
            return False
        try:
            with self.db.begin_nested():
                self.db.add(
                    SemMetric(
                        project_id=project_id,
                        source_id=source_id,
                        owner_term_id=owner_term_id,
                        name=name[:255],
                        description=description,
                        expression=expression,
                        source=source,
                    )
                )
            return True
        except IntegrityError:
            logger.warning("[data-ontology] 指标重名/约束冲突跳过：%s", name)
            return False

    def add_metric(
        self,
        project_id: int,
        name: str,
        expression: str,
        description: str = "",
        owner_term_id: str | None = None,
    ) -> SemMetric:
        if not self._valid_expression(expression):
            raise DataOntologyError("表达式必须是只读 SELECT")
        metric = SemMetric(
            project_id=project_id,
            owner_term_id=owner_term_id,
            name=name[:255],
            description=description,
            expression=expression,
            source="manual",
        )
        self.db.add(metric)
        self.db.commit()
        self.db.refresh(metric)
        return metric

    # ------------------------------------------------------------------
    # 查询 / 映射包 / 版本
    # ------------------------------------------------------------------
    def list_terms(self, project_id: int, source_id: int | None = None) -> list[dict[str, Any]]:
        query = self.db.query(SemTerm).filter(SemTerm.project_id == project_id)
        if source_id is not None:
            query = query.filter(SemTerm.source_id == source_id)
        terms = query.order_by(SemTerm.name).all()
        source_names = {
            s.id: s.name
            for s in self.db.query(DataSource)
            .filter(DataSource.id.in_([t.source_id for t in terms] or [-1]))
            .all()
        }
        out = []
        for term in terms:
            attrs = (
                self.db.query(SemColumnAttribute)
                .filter(SemColumnAttribute.term_id == term.id)
                .order_by(SemColumnAttribute.id)
                .all()
            )
            out.append(
                {
                    "id": term.id,
                    "name": term.name,
                    "source_id": term.source_id,
                    "source_name": source_names.get(term.source_id),
                    "description": term.description,
                    "synonyms": term.synonyms or [],
                    "concept_uri": term.concept_uri,
                    "class_id": term.class_id,
                    "generation_status": term.generation_status,
                    "certified": bool(term.certified),
                    "attributes": [
                        {
                            "id": a.id,
                            "name": a.name,
                            "display_name": a.display_name,
                            "source_column": a.source_column,
                            "table_id": a.table_id,
                            "datatype": a.datatype,
                            "description": a.description,
                            "certified": bool(a.certified),
                        }
                        for a in attrs
                    ],
                }
            )
        return out

    def list_relationships(self, project_id: int, source_id: int | None = None) -> list[dict[str, Any]]:
        rels = (
            self.db.query(SemRelationship)
            .filter(SemRelationship.project_id == project_id)
            .order_by(SemRelationship.id)
            .all()
        )
        if source_id is not None:
            table_ids = [
                t.id
                for t in self.db.query(DataCatalogTable)
                .filter(DataCatalogTable.source_id == source_id)
                .all()
            ]
            col_ids = {
                c.id
                for c in self.db.query(DataCatalogColumn)
                .filter(DataCatalogColumn.table_id.in_(table_ids or [-1]))
                .all()
            }
            rels = [r for r in rels if r.source_column_id in col_ids]
        attrs = {
            a.id: a
            for a in self.db.query(SemColumnAttribute)
            .filter(SemColumnAttribute.id.in_([r.target_attribute_id for r in rels] or [-1]))
            .all()
        }
        columns = {
            c.id: c
            for c in self.db.query(DataCatalogColumn)
            .filter(DataCatalogColumn.id.in_([r.source_column_id for r in rels] or [-1]))
            .all()
        }
        tables = {
            t.id: t
            for t in self.db.query(DataCatalogTable)
            .filter(
                DataCatalogTable.id.in_(
                    [c.table_id for c in columns.values()] + [a.table_id for a in attrs.values()]
                )
            )
            .all()
        } if columns or attrs else {}
        out = []
        for rel in rels:
            col = columns.get(rel.source_column_id)
            attr = attrs.get(rel.target_attribute_id)
            out.append(
                {
                    "id": rel.id,
                    "source_column_id": rel.source_column_id,
                    "source_table": tables.get(col.table_id).table_name if col and tables.get(col.table_id) else None,
                    "source_column": col.column_name if col else None,
                    "target_attribute_id": rel.target_attribute_id,
                    "target_attribute": attr.name if attr else None,
                    "target_column": attr.source_column if attr else None,
                    "target_table": tables.get(attr.table_id).table_name if attr and tables.get(attr.table_id) else None,
                    "method": rel.method,
                    "containment": rel.containment,
                    "vector_distance": rel.vector_distance,
                    "join_verified": rel.join_verified,
                    "use_in_join_paths": bool(rel.use_in_join_paths),
                    "rationale": rel.rationale,
                }
            )
        return out

    def list_reviews(
        self, project_id: int, status: str | None = None
    ) -> list[dict[str, Any]]:
        query = self.db.query(DataReviewItem).filter(
            DataReviewItem.project_id == project_id
        )
        if status:
            query = query.filter(DataReviewItem.status == status)
        rows = query.order_by(DataReviewItem.id.desc()).limit(200).all()
        return [
            {
                "id": r.id,
                "item_type": r.item_type,
                "payload": r.payload or {},
                "reason": r.reason,
                "priority": r.priority,
                "status": r.status,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]

    def decide_review(
        self,
        project_id: int,
        item_id: int,
        action: str,
        decided_by: int | None = None,
    ) -> dict[str, Any]:
        item = (
            self.db.query(DataReviewItem)
            .filter(
                DataReviewItem.id == item_id,
                DataReviewItem.project_id == project_id,
            )
            .first()
        )
        if item is None:
            raise DataOntologyError(f"审核项不存在: {item_id}")
        if action not in ("approve", "reject"):
            raise DataOntologyError("action 必须是 approve/reject")
        item.status = "approved" if action == "approve" else "rejected"
        item.decided_by = decided_by
        item.decided_at = _utcnow()
        if item.status == "approved" and item.item_type == "new_term":
            names = list((item.payload or {}).get("term_names") or [])
            if names:
                self.db.query(SemTerm).filter(
                    SemTerm.project_id == project_id,
                    SemTerm.name.in_(names),
                ).update({"certified": True}, synchronize_session=False)
        self.db.commit()
        return {"id": item.id, "status": item.status}

    def graph_view(
        self, project_id: int, source_id: int | None = None
    ) -> dict[str, Any]:
        """语义图谱：表 → Term → 属性/指标/关系/家族。"""
        terms = self.list_terms(project_id, source_id)
        families = self.list_families(project_id, source_id)
        metrics = self.list_metrics(project_id, source_id)
        relationships = self.list_relationships(project_id, source_id)

        table_query = (
            self.db.query(DataCatalogTable)
            .join(DataSource, DataSource.id == DataCatalogTable.source_id)
            .filter(DataSource.project_id == project_id)
        )
        if source_id is not None:
            table_query = table_query.filter(DataCatalogTable.source_id == source_id)
        tables = table_query.all()
        table_by_id = {t.id: t for t in tables}
        table_by_name = {t.table_name.casefold(): t for t in tables}

        term_by_id = {t["id"]: t for t in terms}
        links = (
            self.db.query(SemTableTerm)
            .filter(SemTableTerm.table_id.in_([t.id for t in tables] or [-1]))
            .all()
        )
        table_term = {link.table_id: link.term_id for link in links}

        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        node_ids: set[str] = set()

        def add_node(node_id: str, label: str, kind: str, **meta: Any) -> None:
            if node_id in node_ids:
                return
            node_ids.add(node_id)
            nodes.append({"id": node_id, "label": label, "kind": kind, **meta})

        for table in tables:
            add_node(
                f"table:{table.id}",
                f"{table.schema_name + '.' if table.schema_name else ''}{table.table_name}",
                "table",
                row_count=table.row_count,
                is_junction=bool(table.is_junction),
            )
        for term in terms:
            add_node(
                f"term:{term['id']}",
                term["name"],
                "term",
                status=term["generation_status"],
                certified=term["certified"],
            )
        for term in terms:
            for attr in term["attributes"]:
                add_node(
                    f"attr:{attr['id']}",
                    attr["display_name"] or attr["name"],
                    "attribute",
                    datatype=attr["datatype"],
                    description=attr["description"],
                )
                edges.append(
                    {
                        "id": f"attr-edge:{attr['id']}",
                        "source": f"term:{term['id']}",
                        "target": f"attr:{attr['id']}",
                        "label": "属性",
                        "kind": "attribute",
                    }
                )
        for table_id, term_id in table_term.items():
            if table_id in table_by_id and term_id in term_by_id:
                edges.append(
                    {
                        "id": f"rep:{table_id}:{term_id}",
                        "source": f"table:{table_id}",
                        "target": f"term:{term_id}",
                        "label": "表示",
                        "kind": "represents",
                    }
                )
        for rel in relationships:
            source_table = (
                table_by_name.get((rel["source_table"] or "").casefold())
                if rel["source_table"]
                else None
            )
            target_table = (
                table_by_name.get((rel["target_table"] or "").casefold())
                if rel["target_table"]
                else None
            )
            if source_table is None or target_table is None:
                continue
            edges.append(
                {
                    "id": f"fk:{rel['id']}",
                    "source": f"table:{source_table.id}",
                    "target": f"table:{target_table.id}",
                    "label": f"{rel['method']}",
                    "kind": "fk",
                }
            )
        for metric in metrics:
            add_node(
                f"metric:{metric['id']}",
                metric["name"],
                "metric",
                source=metric["source"],
                certified=metric["certified"],
            )
            if metric.get("owner_term_id"):
                edges.append(
                    {
                        "id": f"metric-edge:{metric['id']}",
                        "source": f"term:{metric['owner_term_id']}",
                        "target": f"metric:{metric['id']}",
                        "label": "指标",
                        "kind": "metric",
                    }
                )
        for family in families:
            add_node(
                f"family:{family['id']}",
                f"{family['prefix']} {family['schema']}".strip(),
                "family",
            )
            for member in family["members"]:
                if member.get("term_id") and member["term_id"] in term_by_id:
                    edges.append(
                        {
                            "id": f"family:{family['id']}:{member['term_id']}",
                            "source": f"family:{family['id']}",
                            "target": f"term:{member['term_id']}",
                            "label": "家族",
                            "kind": "family",
                        }
                    )
        return {"nodes": nodes, "edges": edges}

    def list_metrics(self, project_id: int, source_id: int | None = None) -> list[dict[str, Any]]:
        query = self.db.query(SemMetric).filter(SemMetric.project_id == project_id)
        if source_id is not None:
            term_ids = [
                t.id
                for t in self.db.query(SemTerm)
                .filter(SemTerm.project_id == project_id, SemTerm.source_id == source_id)
                .all()
            ]
            # 历史 SQL / 桥表指标没有 owner_term，靠 source_id 归属；
            # 老数据（R44 之前）source_id 为空，回退按 owner_term 判断。
            query = query.filter(
                or_(
                    SemMetric.source_id == source_id,
                    and_(
                        SemMetric.source_id.is_(None),
                        SemMetric.owner_term_id.in_(term_ids or [""]),
                    ),
                )
            )
        return [
            {
                "id": m.id,
                "name": m.name,
                "description": m.description,
                "expression": m.expression,
                "source": m.source,
                "source_id": m.source_id,
                "owner_term_id": m.owner_term_id,
                "certified": bool(m.certified),
            }
            for m in query.order_by(SemMetric.id).all()
        ]

    def list_families(
        self, project_id: int, source_id: int | None = None
    ) -> list[dict[str, Any]]:
        query = self.db.query(SemTermFamily).filter(
            SemTermFamily.project_id == project_id
        )
        if source_id is not None:
            query = query.filter(SemTermFamily.source_id == source_id)
        families = query.order_by(SemTermFamily.id).all()
        if not families:
            return []
        member_rows = (
            self.db.query(SemTermFamilyMember)
            .filter(SemTermFamilyMember.family_id.in_([f.id for f in families]))
            .all()
        )
        tables = {
            t.id: t
            for t in self.db.query(DataCatalogTable)
            .filter(DataCatalogTable.id.in_([m.table_id for m in member_rows] or [-1]))
            .all()
        }
        terms = {
            t.id: t
            for t in self.db.query(SemTerm)
            .filter(SemTerm.id.in_([m.term_id for m in member_rows if m.term_id] or [""]))
            .all()
        }
        out = []
        for family in families:
            members = [
                {
                    "table": tables[m.table_id].table_name
                    if m.table_id in tables
                    else None,
                    "base_name": m.base_name,
                    "term_id": m.term_id,
                    "term_name": terms[m.term_id].name if m.term_id in terms else None,
                }
                for m in member_rows
                if m.family_id == family.id
            ]
            out.append(
                {
                    "id": family.id,
                    "schema": family.schema_name,
                    "prefix": family.prefix,
                    "members": members,
                }
            )
        return out

    def export_bundle(self, project_id: int, source_id: int | None = None) -> dict[str, Any]:
        """映射包（预留结合接缝）：现在无消费者，未来对齐只读它。"""
        terms = self.list_terms(project_id, source_id)
        return {
            "schema_version": "mapping-bundle.v1",
            "project_id": project_id,
            "concepts": [
                {
                    "term_id": t["id"],
                    "concept_uri": t["concept_uri"],
                    "name": t["name"],
                    "synonyms": t["synonyms"],
                    "description": t["description"],
                    "class_ref": t["class_id"],
                    "confidence": None,
                }
                for t in terms
            ],
            "properties": [
                {
                    "attribute_id": a["id"],
                    "term_id": t["id"],
                    "name": a["name"],
                    "source_column": a["source_column"],
                    "table_id": a["table_id"],
                    "datatype": a["datatype"],
                    "description": a["description"],
                }
                for t in terms
                for a in t["attributes"]
            ],
            "relations": self.list_relationships(project_id, source_id),
            "metrics": self.list_metrics(project_id, source_id),
            "families": self.list_families(project_id, source_id),
        }

    def reset_source_semantic(self, source_id: int) -> dict[str, int]:
        """清空一个数据源的语义层（Term/属性/关系/指标），目录与版本保留。"""
        source = self.get_source(source_id)
        tables = (
            self.db.query(DataCatalogTable)
            .filter(DataCatalogTable.source_id == source.id)
            .all()
        )
        table_ids = [t.id for t in tables]
        col_ids = [
            c.id
            for c in self.db.query(DataCatalogColumn)
            .filter(DataCatalogColumn.table_id.in_(table_ids or [-1]))
            .all()
        ]
        term_ids = [
            t.id
            for t in self.db.query(SemTerm)
            .filter(SemTerm.source_id == source.id)
            .all()
        ]
        counts = {
            "relationships": self.db.query(SemRelationship)
            .filter(SemRelationship.source_column_id.in_(col_ids or [-1]))
            .delete(synchronize_session=False),
            "attributes": self.db.query(SemColumnAttribute)
            .filter(SemColumnAttribute.table_id.in_(table_ids or [-1]))
            .delete(synchronize_session=False),
            "table_terms": self.db.query(SemTableTerm)
            .filter(SemTableTerm.table_id.in_(table_ids or [-1]))
            .delete(synchronize_session=False),
            "metrics": self.db.query(SemMetric)
            .filter(SemMetric.owner_term_id.in_(term_ids or [""]))
            .delete(synchronize_session=False),
            "terms": self.db.query(SemTerm)
            .filter(SemTerm.source_id == source.id)
            .delete(synchronize_session=False),
        }
        self.db.commit()
        return counts

    def create_version(self, project_id: int, kind: str = "snapshot", created_by: int | None = None) -> DataOntologyVersion:
        bundle = self.export_bundle(project_id)
        snapshot = json.dumps(bundle, ensure_ascii=False, default=str)
        checksum = hashlib.sha256(snapshot.encode("utf-8")).hexdigest()
        current = (
            self.db.query(func.max(DataOntologyVersion.version_no))
            .filter(DataOntologyVersion.project_id == project_id)
            .scalar()
        )
        version = DataOntologyVersion(
            project_id=project_id,
            version_no=int(current or 0) + 1,
            kind=kind,
            snapshot_key=None,
            snapshot_json=snapshot,
            checksum=checksum,
            stats={
                "terms": len(bundle["concepts"]),
                "attributes": len(bundle["properties"]),
                "relations": len(bundle["relations"]),
                "metrics": len(bundle["metrics"]),
            },
            created_by=created_by,
        )
        self.db.add(version)
        self.db.flush()
        return version

    # ------------------------------------------------------------------
    # 预留接缝：独立 outbox（当前无消费者）
    # ------------------------------------------------------------------
    def _emit_outbox(self, project_id: int, event_type: str, payload: dict[str, Any]) -> None:
        self.db.add(
            DataOutboxEvent(
                project_id=project_id,
                event_type=event_type,
                payload=payload,
            )
        )


def _table_of(column: DataCatalogColumn, tables: list[DataCatalogTable]) -> DataCatalogTable | None:
    return next((t for t in tables if t.id == column.table_id), None)
