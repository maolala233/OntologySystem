"""R32: 问答关键词检索改用 MySQL FULLTEXT(ngram) 索引

原 `_keyword_sources` 每次问答最多读 5000 条切片、在 Python 里做词项匹配，
文档一多会变慢且 5000 条之后的切片永远召回不到。这里给 document_chunks.text
建 ngram 全文索引，问答侧直接 MATCH 取 top-K；SQLite 等方言不建（代码自动回退旧扫描）。

Revision ID: b1c2d3e4f5a6
Revises: f3a4b5c6d7e8
Create Date: 2026-12-08
"""
from alembic import op
import sqlalchemy as sa

revision: str = "b1c2d3e4f5a6"
down_revision: str | None = "f3a4b5c6d7e8"
branch_labels = None
depends_on = None

INDEX_NAME = "ft_document_chunks_text"


def _has_index() -> bool:
    row = op.get_bind().execute(
        sa.text("SELECT COUNT(*) FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = 'document_chunks' "
                "AND index_name = :i"),
        {"i": INDEX_NAME},
    ).scalar()
    return bool(row and row > 0)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "mysql":
        return  # SQLite 单测/本地兜底：代码里走旧扫描
    if _has_index():
        return
    op.execute(
        f"ALTER TABLE document_chunks ADD FULLTEXT INDEX {INDEX_NAME} (text) "
        "WITH PARSER ngram"
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "mysql":
        return
    if _has_index():
        op.execute(f"ALTER TABLE document_chunks DROP INDEX {INDEX_NAME}")
