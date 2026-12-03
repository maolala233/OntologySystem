"""R27: qOntology 对齐 —— 抽取期 issues / 映射模板 / 列级数据规则 / CQ 元素覆盖 / 行级证据

新增：
- pipeline_issues：抽取期确定性守卫产出的问题（可按 stage/severity/code 查询）
- mapping_templates：表头签名 → 结构映射 的可复用资产（命中零 LLM）
- data_rules：列级数据规则（REQUIRED/ENUM/RANGE/FORMAT，确定性推断候选）
- cq_element_links：CQ（能力问题=建模目标）→ 类/关系 的元素级支撑关系
- provenance_records.locator：行级证据定位（表格行号/表头签名等）
- review_items.item_type += mapping_issue（未映射列/模板冲突进审核）

对在用库安全：只建新表/新列；ENUM 只追加值。

Revision ID: e2f3a4b5c6d7
Revises: c8d9e0f1a2b3
Create Date: 2026-11-30
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e2f3a4b5c6d7"
down_revision: str | None = "c8d9e0f1a2b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _table_exists(name: str) -> bool:
    row = op.get_bind().execute(
        sa.text("SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = :t"),
        {"t": name},
    ).scalar()
    return bool(row and row > 0)


def _column_exists(table: str, column: str) -> bool:
    row = op.get_bind().execute(
        sa.text("SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :t AND column_name = :c"),
        {"t": table, "c": column},
    ).scalar()
    return bool(row and row > 0)


_OLD_REVIEW_TYPES = (
    "entity_merge", "new_class", "new_predicate", "low_confidence_entity",
    "low_confidence_relation", "conflict_value", "conflict_type",
    "conflict_relationship", "missing_evidence", "conflict_axiom",
    "axiom_suggestion", "schema_match_suggestion", "cq_suggestion",
)
_NEW_REVIEW_TYPES = _OLD_REVIEW_TYPES + ("mapping_issue",)


def upgrade() -> None:
    # --- pipeline_issues：抽取期问题（确定性守卫/列规则违例/孤儿关系） ---
    if not _table_exists("pipeline_issues"):
        op.create_table(
            "pipeline_issues",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("project_id", sa.Integer(), nullable=False),
            sa.Column("task_id", sa.String(64), nullable=True),
            sa.Column("stage", sa.String(32), nullable=True),
            sa.Column("code", sa.String(64), nullable=False),
            sa.Column("severity", sa.Enum("info", "warning", "error",
                                          name="pipeline_issue_severity"),
                      nullable=False, server_default="warning"),
            sa.Column("target", sa.JSON(), nullable=True),
            sa.Column("detail", sa.Text(), nullable=True),
            sa.Column("evidence", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False,
                      server_default=sa.text("CURRENT_TIMESTAMP")),
        )
        op.create_index("idx_pissue_project", "pipeline_issues", ["project_id"])
        op.create_index("idx_pissue_stage", "pipeline_issues", ["project_id", "stage"])
        op.create_index("idx_pissue_code", "pipeline_issues", ["project_id", "code"])

    # --- mapping_templates：表头签名 → 结构映射资产（跨构建复用，命中零 LLM） ---
    if not _table_exists("mapping_templates"):
        op.create_table(
            "mapping_templates",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("scope", sa.Enum("global", "domain", "project",
                                       name="mapping_template_scope"),
                      nullable=False, server_default="project"),
            sa.Column("project_id", sa.Integer(), nullable=True),
            sa.Column("domain_id", sa.Integer(), nullable=True),
            sa.Column("signature", sa.String(1024), nullable=False),
            sa.Column("signature_hash", sa.String(64), nullable=False),
            sa.Column("fingerprint", sa.JSON(), nullable=True),
            sa.Column("fingerprint_hash", sa.String(64), nullable=True),
            sa.Column("subject_class", sa.String(128), nullable=False),
            sa.Column("key_column", sa.String(128), nullable=True),
            sa.Column("columns", sa.JSON(), nullable=False),
            sa.Column("source", sa.Enum("llm", "manual", name="mapping_template_source"),
                      nullable=False, server_default="llm"),
            sa.Column("status", sa.Enum("candidate", "active", "disabled",
                                        name="mapping_template_status"),
                      nullable=False, server_default="candidate"),
            sa.Column("hit_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_used_at", sa.DateTime(), nullable=True),
            sa.Column("created_by", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False,
                      server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("updated_at", sa.DateTime(), nullable=False,
                      server_default=sa.text("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP")),
        )
        op.create_index("idx_mtpl_project", "mapping_templates", ["project_id"])
        op.create_index("idx_mtpl_sig", "mapping_templates", ["signature_hash"])
        op.create_index("uk_mtpl_scope_sig", "mapping_templates",
                        ["scope", "project_id", "signature_hash", "fingerprint_hash"], unique=True)

    # --- data_rules：列级数据规则（确定性推断候选） ---
    if not _table_exists("data_rules"):
        op.create_table(
            "data_rules",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("project_id", sa.Integer(), nullable=False),
            sa.Column("rule_type", sa.Enum("REQUIRED", "ENUM", "RANGE", "FORMAT",
                                           name="data_rule_type"),
                      nullable=False),
            sa.Column("target_class", sa.String(128), nullable=True),
            sa.Column("target_column", sa.String(128), nullable=False),
            sa.Column("operator", sa.String(8), nullable=True),
            sa.Column("value", sa.Text(), nullable=True),
            sa.Column("level", sa.Enum("INFO", "WARNING", "ERROR", name="data_rule_level"),
                      nullable=False, server_default="WARNING"),
            sa.Column("failure_message", sa.String(255), nullable=True),
            sa.Column("evidence", sa.JSON(), nullable=True),
            sa.Column("source", sa.Enum("column_profile", "llm", "manual",
                                        name="data_rule_source"),
                      nullable=False, server_default="column_profile"),
            sa.Column("status", sa.Enum("candidate", "active", "disabled",
                                        name="data_rule_status"),
                      nullable=False, server_default="candidate"),
            sa.Column("violation_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_evaluated_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False,
                      server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("updated_at", sa.DateTime(), nullable=False,
                      server_default=sa.text("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP")),
        )
        op.create_index("idx_drule_project", "data_rules", ["project_id"])
        op.create_index("idx_drule_class", "data_rules", ["project_id", "target_class"])

    # --- cq_element_links：CQ（建模目标）→ 类/关系 的支撑关系 ---
    if not _table_exists("cq_element_links"):
        op.create_table(
            "cq_element_links",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("project_id", sa.Integer(), nullable=False),
            sa.Column("cq_id", sa.Integer(), nullable=False),
            sa.Column("element_type", sa.Enum("class", "relation",
                                              name="cq_element_type"), nullable=False),
            sa.Column("element_label", sa.String(255), nullable=False),
            sa.Column("match_method", sa.Enum("lexical", "llm", "manual",
                                              name="cq_match_method"),
                      nullable=False, server_default="lexical"),
            sa.Column("score", sa.Numeric(4, 3), nullable=True),
            sa.Column("evidence", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False,
                      server_default=sa.text("CURRENT_TIMESTAMP")),
        )
        op.create_index("idx_cqel_project", "cq_element_links", ["project_id"])
        op.create_index("idx_cqel_cq", "cq_element_links", ["cq_id"])
        op.create_index("uk_cqel", "cq_element_links",
                        ["project_id", "cq_id", "element_type", "element_label"], unique=True)

    # --- provenance_records.locator：行级证据定位 ---
    if not _column_exists("provenance_records", "locator"):
        op.add_column("provenance_records",
                      sa.Column("locator", sa.JSON(), nullable=True))

    # --- review_items.item_type += mapping_issue ---
    op.alter_column(
        "review_items", "item_type",
        existing_type=sa.Enum(*_OLD_REVIEW_TYPES, name="review_item_type"),
        type_=sa.Enum(*_NEW_REVIEW_TYPES, name="review_item_type"),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        "review_items", "item_type",
        existing_type=sa.Enum(*_NEW_REVIEW_TYPES, name="review_item_type"),
        type_=sa.Enum(*_OLD_REVIEW_TYPES, name="review_item_type"),
        existing_nullable=False,
    )
    if _column_exists("provenance_records", "locator"):
        op.drop_column("provenance_records", "locator")
    for name in ("cq_element_links", "data_rules", "mapping_templates", "pipeline_issues"):
        if _table_exists(name):
            op.drop_table(name)
