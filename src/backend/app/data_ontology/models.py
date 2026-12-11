# SPDX-License-Identifier: Apache-2.0
"""数据本体存储模型（MySQL 生产 / SQLite 单测）。

本模块使用**独立的 Declarative Base**，与文档本体的 Base 分开：
- 生产：Alembic 建表，业务 Session 直接可用；
- 单测：`Base.metadata.create_all(sqlite://)` 只建本包 10 张表，不触碰既有表。
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import declarative_base

Base = declarative_base()


def new_uuid() -> str:
    return str(uuid.uuid4())


class DataSource(Base):
    __tablename__ = "data_sources"

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False, index=True)
    name = Column(String(128), nullable=False)
    kind = Column(String(16), nullable=False, server_default="file")  # file|db
    dialect = Column(String(32), nullable=False, server_default="sqlite")
    file_path = Column(String(512), nullable=True)  # sqlite 文件或原始上传件
    dsn_encrypted = Column(Text, nullable=True)  # 预留：库型数据源连接串（加密）
    status = Column(String(16), nullable=False, server_default="ready")
    last_scan_at = Column(DateTime, nullable=True)
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


class DataCatalogTable(Base):
    __tablename__ = "data_catalog_tables"
    __table_args__ = (
        UniqueConstraint("source_id", "schema_name", "table_name", name="uq_data_table"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    source_id = Column(
        Integer, ForeignKey("data_sources.id", ondelete="CASCADE"), nullable=False
    )
    schema_name = Column(String(128), nullable=False, server_default="")
    table_name = Column(String(255), nullable=False)
    table_type = Column(String(16), nullable=False, server_default="table")
    pk = Column(JSON, nullable=True)  # 主键列名数组
    description = Column(Text, nullable=True)
    row_count = Column(Integer, nullable=True)
    is_junction = Column(Boolean, nullable=False, server_default="0")
    extension_of_table_id = Column(Integer, nullable=True)  # 扩展表 → 父表 id
    scanned_at = Column(DateTime, default=datetime.datetime.utcnow)


class DataCatalogColumn(Base):
    __tablename__ = "data_catalog_columns"
    __table_args__ = (
        UniqueConstraint("table_id", "column_name", name="uq_data_column"),
        Index("ix_data_column_table", "table_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    table_id = Column(
        Integer,
        ForeignKey("data_catalog_tables.id", ondelete="CASCADE"),
        nullable=False,
    )
    column_name = Column(String(255), nullable=False)
    display_name = Column(String(255), nullable=True)
    data_type = Column(String(64), nullable=True)
    ordinal = Column(Integer, nullable=True)
    is_nullable = Column(Boolean, nullable=True)
    sample_values = Column(JSON, nullable=True)
    distinct_values = Column(JSON, nullable=True)
    is_unique = Column(Boolean, nullable=True)
    distinct_ratio = Column(Float, nullable=True)
    format = Column(String(64), nullable=True)
    description = Column(Text, nullable=True)
    is_pii = Column(Boolean, nullable=False, server_default="0")
    is_not_useful = Column(Boolean, nullable=False, server_default="0")
    fk_target_table = Column(String(255), nullable=True)
    fk_target_column = Column(String(255), nullable=True)


class SemTerm(Base):
    __tablename__ = "sem_terms"
    __table_args__ = (
        UniqueConstraint("project_id", "source_id", "name", name="uq_sem_term_name"),
    )

    id = Column(String(36), primary_key=True, default=new_uuid)
    project_id = Column(Integer, nullable=False, index=True)
    source_id = Column(Integer, nullable=False, index=True)
    name = Column(String(255), nullable=False)
    name_normalized = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    synonyms = Column(JSON, nullable=True)
    concept_uri = Column(String(512), nullable=False)  # 预留：urn:onto:{project}:concept/{term_id}
    class_id = Column(Integer, nullable=True)  # 预留：结合时填入 OWL Class id，当前恒 NULL
    generation_status = Column(String(16), nullable=False, server_default="generated")
    generation_note = Column(Text, nullable=True)
    certified = Column(Boolean, nullable=False, server_default="0")
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


class SemTableTerm(Base):
    """REPRESENTS：物理表 → Term（增量编译“只处理无 Term 的表”的依据）。"""

    __tablename__ = "sem_table_terms"

    table_id = Column(
        Integer,
        ForeignKey("data_catalog_tables.id", ondelete="CASCADE"),
        primary_key=True,
    )
    term_id = Column(
        String(36),
        ForeignKey("sem_terms.id", ondelete="CASCADE"),
        primary_key=True,
    )


class SemTermFamily(Base):
    """同一 schema 的多份副本（OLD_/NEW_ 等前缀）归为一个家族。"""

    __tablename__ = "sem_term_families"

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False, index=True)
    source_id = Column(Integer, nullable=False, index=True)
    schema_name = Column(String(128), nullable=False, server_default="")
    prefix = Column(String(64), nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


class SemTermFamilyMember(Base):
    __tablename__ = "sem_term_family_members"

    family_id = Column(
        Integer,
        ForeignKey("sem_term_families.id", ondelete="CASCADE"),
        primary_key=True,
    )
    table_id = Column(
        Integer,
        ForeignKey("data_catalog_tables.id", ondelete="CASCADE"),
        primary_key=True,
    )
    term_id = Column(String(36), nullable=True)
    base_name = Column(String(255), nullable=False)


class SemColumnAttribute(Base):
    __tablename__ = "sem_column_attributes"
    __table_args__ = (
        UniqueConstraint(
            "term_id", "table_id", "source_column", name="uq_sem_attr_column"
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    term_id = Column(
        String(36), ForeignKey("sem_terms.id", ondelete="CASCADE"), nullable=False
    )
    table_id = Column(Integer, nullable=False, index=True)
    source_column = Column(String(255), nullable=False)
    name = Column(String(255), nullable=False)
    display_name = Column(String(255), nullable=True)
    datatype = Column(String(64), nullable=True)
    description = Column(Text, nullable=True)
    certified = Column(Boolean, nullable=False, server_default="0")


class SemRelationship(Base):
    __tablename__ = "sem_relationships"
    __table_args__ = (
        UniqueConstraint(
            "source_column_id", "target_attribute_id", name="uq_sem_rel"
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False, index=True)
    source_column_id = Column(Integer, nullable=False, index=True)
    target_attribute_id = Column(Integer, nullable=False, index=True)
    method = Column(String(24), nullable=False, server_default="declared")
    containment = Column(Float, nullable=True)
    vector_distance = Column(Float, nullable=True)
    join_verified = Column(Boolean, nullable=True)
    rationale = Column(Text, nullable=True)
    use_in_join_paths = Column(Boolean, nullable=False, server_default="1")
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


class SemMetric(Base):
    __tablename__ = "sem_metrics"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_sem_metric_name"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False, index=True)
    # 指标归属数据源：历史 SQL / 桥表指标没有 owner_term，只能靠它按源过滤
    source_id = Column(Integer, nullable=True, index=True)
    owner_term_id = Column(String(36), nullable=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    expression = Column(Text, nullable=False)
    source = Column(String(16), nullable=False, server_default="manual")
    certified = Column(Boolean, nullable=False, server_default="0")
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


class DataCompileRun(Base):
    __tablename__ = "data_compile_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False, index=True)
    source_id = Column(Integer, nullable=False, index=True)
    status = Column(String(16), nullable=False, server_default="running")
    stages = Column(JSON, nullable=True)
    stats = Column(JSON, nullable=True)
    error = Column(Text, nullable=True)
    started_at = Column(DateTime, default=datetime.datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)


class DataReviewItem(Base):
    __tablename__ = "data_review_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False, index=True)
    item_type = Column(String(32), nullable=False)  # term_mapping|new_term|fk_inference|metric_suggestion|schema_drift
    payload = Column(JSON, nullable=True)
    reason = Column(String(255), nullable=True)
    priority = Column(String(16), nullable=False, server_default="medium")
    status = Column(String(16), nullable=False, server_default="pending")
    decided_by = Column(Integer, nullable=True)
    decided_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


class DataOntologyVersion(Base):
    __tablename__ = "data_ontology_versions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False, index=True)
    version_no = Column(Integer, nullable=False)
    kind = Column(String(16), nullable=False, server_default="snapshot")
    snapshot_key = Column(String(512), nullable=True)
    snapshot_json = Column(Text().with_variant(LONGTEXT, "mysql"), nullable=True)
    checksum = Column(String(64), nullable=True)
    stats = Column(JSON, nullable=True)
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    __table_args__ = (
        UniqueConstraint("project_id", "version_no", name="uq_data_version"),
    )


class DataQueryHistory(Base):
    __tablename__ = "data_query_history"

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False, index=True)
    source_id = Column(Integer, nullable=False, index=True)
    sql_text = Column(Text, nullable=False)
    question = Column(String(512), nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


class DataOutboxEvent(Base):
    __tablename__ = "data_outbox_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False, index=True)
    event_type = Column(String(64), nullable=False)
    payload = Column(JSON, nullable=True)
    status = Column(String(16), nullable=False, server_default="pending")
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
