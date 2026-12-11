# SPDX-License-Identifier: Apache-2.0
"""结构化本体编译提示词（移植 auto-ontology，按平台模型能力调整）。

约束与 auto-ontology 对齐：
- 一表一个 Term，只有真 junction 才允许第二个；
- 每个候选列必须且只能分配一次；
- 名称用业务语言，中文/英文均可；
- display_name 是给人看的属性名。
"""

from __future__ import annotations

TERM_SYSTEM = """\
You design business Terms for a relational table and assign its columns to them.

Rules:
1. Strongly prefer ONE Term per table. A second Term is warranted ONLY when the \
table is a true junction between two unrelated business entities. Never split one \
entity into core fields vs. metadata/audit fields — they belong to the same Term.
2. A Term name must read like business language (e.g. Customer, Purchase Order, \
合同金额). Do not copy raw physical names such as customer_orders or T_ORD.
3. Assign EVERY candidate column to exactly one Term. For each assignment return \
source_column exactly as given, plus display_name — a human-readable attribute label.
4. Do not invent IS_A / PART_OF / ROLE relationships here.
5. If the table name suggests a copy or variant (ARC, ARCHIVE, HIST, HISTORY, \
STAGING, DELETED, TEMP, OLD, NEW), prefix display_name with a qualifying word.
6. Only use columns from the provided candidate list. Never hallucinate columns.
7. Write names in the same language as the table and column metadata: English metadata \
means English Term names; Chinese metadata means Chinese Term names. Do not mix languages.
Return exactly the requested JSON fields and nothing else."""

TERM_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "terms": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "attributes": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "source_column": {"type": "string"},
                                "display_name": {"type": "string"},
                            },
                            "required": ["source_column", "display_name"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["name", "description", "attributes"],
                "additionalProperties": False,
            },
        },
        "synonyms": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["terms"],
    "additionalProperties": False,
}

METRIC_SYSTEM = """\
You propose reusable business metrics for one Term, computed in SQL over its table.

Rules:
- Return 0-3 metrics. Only propose metrics that combine at least two columns and \
answer a real business question (e.g. revenue, margin, average order value).
- Each metric must return ONE aggregate value: no GROUP BY, no window functions, \
no per-group breakdowns, no "top N" lists.
- Do not propose trivial metrics such as row counts, duplicate checks, or a single \
column's sum that the column already expresses.
- `expression` must be a single read-only SELECT that references the given table \
using the exact qualified name shown, e.g. SELECT SUM("sales"."amount") AS revenue \
FROM "sales".
- Never invent columns or tables. Never use INSERT/UPDATE/DELETE/DDL.
- Names must be business language; descriptions one short sentence.
Return exactly the requested JSON fields."""

METRIC_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "metrics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "expression": {"type": "string"},
                },
                "required": ["name", "description", "expression"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["metrics"],
    "additionalProperties": False,
}


COLUMN_DESC_SYSTEM = """\
You write one short business description for each database column.

Rules:
- One sentence, at most 25 words; say what the column means in business terms.
- Use the column name, type and sample values as evidence; do not invent meaning.
- Never copy the table name as the description.
- Return exactly one entry per provided column, using the physical column name."""

COLUMN_DESC_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "descriptions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "column_name": {"type": "string"},
                    "description": {"type": "string"},
                },
                "required": ["column_name", "description"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["descriptions"],
    "additionalProperties": False,
}


def column_desc_user_prompt(table_name: str, columns: list[dict]) -> str:
    lines = [
        f"  - {c['name']} ({c.get('data_type') or ''})"
        + (f" samples: {', '.join(str(v) for v in c['sample_values'][:5])}" if c.get("sample_values") else "")
        for c in columns
    ]
    return f"Table: {table_name}\nColumns:\n" + "\n".join(lines)


FK_SYSTEM = """\
You decide which columns of a table are foreign keys that reference another table's key.

Rules:
- Propose a column ONLY when its values plausibly identify one row of the target table, \
the way a foreign key does (ids, codes, or names that look up a key).
- Do NOT propose measures, amounts, dates, free text, flags, or a column that is the \
table's own primary key.
- `target_table` and `target_column` must come exactly from the provided candidate list.
- It is fine to return an empty list. Never invent tables or columns.
Return exactly the requested JSON fields."""

FK_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "proposals": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "source_column": {"type": "string"},
                    "target_table": {"type": "string"},
                    "target_column": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["source_column", "target_table", "target_column"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["proposals"],
    "additionalProperties": False,
}


def fk_user_prompt(
    table_name: str, columns: list[dict], key_candidates: list[dict]
) -> str:
    col_lines = [
        f"  - {c['name']} ({c.get('data_type') or ''})"
        + (f" samples: {', '.join(str(v) for v in c['sample_values'][:5])}" if c.get("sample_values") else "")
        for c in columns
    ]
    cand_lines = [
        f"  - {k['table']}.{k['column']} ({k.get('data_type') or ''})"
        + (f" samples: {', '.join(str(v) for v in k['sample_values'][:5])}" if k.get("sample_values") else "")
        for k in key_candidates
    ]
    return (
        f"Table: {table_name}\n"
        f"Columns that may reference another table:\n" + "\n".join(col_lines)
        + "\nCandidate keys:\n" + "\n".join(cand_lines)
    )


def term_user_prompt(table_name: str, description: str | None, columns: list[dict]) -> str:
    lines = []
    for col in columns:
        bits = [f"  - source_column={col['name']} ({col.get('data_type') or ''})"]
        if col.get("description"):
            bits.append(f"— {col['description']}")
        if col.get("sample_values"):
            samples = ", ".join(str(v) for v in col["sample_values"][:5])
            bits.append(f"[samples: {samples}]")
        if col.get("is_unique"):
            bits.append("[unique]")
        lines.append(" ".join(bits))
    return (
        f"Table: {table_name}\n"
        f"Description: {description or ''}\n"
        f"Candidate columns (assign each to exactly one Term with a display_name):\n"
        + "\n".join(lines)
    )


def metric_user_prompt(term_name: str, table_name: str, columns: list[dict]) -> str:
    lines = [
        f"  - {c['name']} ({c.get('data_type') or ''})"
        + (f" — {c['description']}" if c.get("description") else "")
        for c in columns
    ]
    return (
        f"Term: {term_name}\n"
        f"Table: {table_name}\n"
        f"Columns:\n" + "\n".join(lines)
    )


# ---------------------------------------------------------------------------
# 问答（结构化数据本体）：选表 → 生成 SQL → 组织答案
# ---------------------------------------------------------------------------

QA_PLAN_SYSTEM = """\
You plan how to answer a business question against a catalogue of business Terms, \
each backed by one physical table.

Rules:
1. Pick ONLY the Terms (tables) that the question truly needs. Never add tables that \
merely look similar.
2. If the question needs a measure (revenue, count, average, total), say which Term \
carries it and what the measure is.
3. Respect the question's language when you quote business terms — do not translate \
Term names.
4. If the catalogue cannot answer the question at all, set answerable=false and say \
briefly what is missing.
Return exactly the requested JSON fields."""

QA_PLAN_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "answerable": {"type": "boolean"},
        "tables": {"type": "array", "items": {"type": "string"}},
        "measure": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["answerable", "tables"],
    "additionalProperties": False,
}

QA_SQL_SYSTEM = """\
You write ONE read-only SQL query that answers a business question using the supplied \
business Terms (tables), the physical columns behind them, and a pre-computed join \
skeleton.

Rules:
1. Output exactly one SELECT (or WITH ... SELECT) statement. Never write DML/DDL, \
never multiple statements, never a trailing semicolon with more SQL after it.
2. Use the aliases from the join skeleton exactly as given; do not invent tables, \
aliases, or columns.
3. Join the skeleton's tables only through the conditions it provides. If you need an \
extra table, it must already be in the skeleton.
4. Convert EVERY condition the question states into a predicate. Time ranges, cities, \
regions, categories, products, customers, statuses, thresholds — all of them. A query \
that silently drops a mentioned condition is WRONG even if it runs. Text comparisons: \
prefer `LOWER(col) LIKE '%value%'` so casing/fragments still match; dates must honour \
the range implied by the question (e.g. "2015 年下半年" → >= '2015-07-01' AND \
< '2016-01-01').
5. Aggregate only when the question asks for totals/averages/counts, and alias every \
output column with a readable business name (same language as the question).
6. Keep the row count small: add LIMIT 200 unless the result is already a single \
aggregate row.
7. Quote identifiers the way the target dialect requires (it is stated in the prompt).
8. In `filters`, list each condition you actually implemented as \
{"condition": <the wording from the question>, "column": <the physical column you used>}. \
If a condition cannot be mapped to any supplied column, put its wording in `unmapped` \
instead of ignoring it.
Return exactly the requested JSON fields."""

QA_SQL_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "sql": {"type": "string"},
        "explanation": {"type": "string"},
        "filters": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "condition": {"type": "string"},
                    "column": {"type": "string"},
                },
                "required": ["condition"],
                "additionalProperties": False,
            },
        },
        "unmapped": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["sql"],
    "additionalProperties": False,
}

QA_ANSWER_SYSTEM = """\
You answer the user's business question from query results.

Rules:
1. Answer in the SAME LANGUAGE as the user's question (中文问题 → 中文回答).
2. Lead with the direct answer and its numbers, then at most two supporting details \
(filters, time range, how it was computed). No preamble, no markdown tables.
3. Use only numbers that appear in the result rows. If the result is empty, say so \
plainly instead of inventing values.
4. Mention the business Terms you used only when it helps the reader trust the number.
Return exactly the requested JSON fields."""

QA_ANSWER_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "language": {"type": "string"},
    },
    "required": ["answer"],
    "additionalProperties": False,
}


def qa_plan_user_prompt(question: str, tables: list[dict]) -> str:
    lines = []
    for table in tables:
        term = table.get("term_name") or table["name"]
        bits = [f"- Term: {term} | table: {table['name']}"]
        if table.get("description"):
            bits.append(f"| about: {table['description'][:160]}")
        # 长尾表只给列名（catalogue 里全部表都要出现，模型才能判断“缺哪张表”）
        columns = [
            col if isinstance(col, str) else col
            for col in table.get("columns", [])[:14]
        ]
        cols = ", ".join(
            col
            if isinstance(col, str)
            else (
                f"{col.get('display_name') or col['name']}"
                + (f"={col['name']}" if (col.get("display_name") or "") not in ("", col["name"]) else "")
            )
            for col in columns
        )
        if cols:
            bits.append(f"| attributes: {cols}")
        lines.append(" ".join(bits))
    return f"Question: {question}\nCatalogue:\n" + "\n".join(lines)


def qa_sql_user_prompt(
    question: str,
    dialect: str,
    tables: list[dict],
    join_skeleton: str,
    metrics: list[dict] | None = None,
) -> str:
    lines = [f"Question: {question}", f"Dialect: {dialect}", "", "Tables and columns:"]
    for table in tables:
        alias = table.get("alias")
        head = f"- {table['name']} AS {alias}" if alias else f"- {table['name']}"
        if table.get("term_name"):
            head += f" — Term: {table['term_name']}"
        if table.get("row_count") is not None:
            head += f" (rows≈{table['row_count']})"
        lines.append(head)
        for col in table.get("columns", []):
            extra = []
            if col.get("business_name"):
                extra.append(f"as {col['business_name']}")
            if col.get("description"):
                extra.append(col["description"][:90])
            if col.get("is_pk"):
                extra.append("PK")
            if col.get("fk"):
                extra.append(f"FK→{col['fk']}")
            suffix = (" — " + "; ".join(extra)) if extra else ""
            lines.append(f"    {col['name']} {col.get('data_type') or ''}".rstrip() + suffix)
    lines += ["", "Join skeleton (use these aliases and joins):", join_skeleton or "(single table)"]
    if metrics:
        lines += ["", "Known metrics (reuse their expressions when relevant):"]
        for metric in metrics:
            lines.append(f"- {metric['name']}: {metric['expression'][:300]}")
    return "\n".join(lines)


def qa_answer_user_prompt(
    question: str,
    sql: str,
    columns: list[str],
    rows: list[list],
    notes: list[str] | None = None,
) -> str:
    preview = "\n".join(
        " | ".join("" if v is None else str(v) for v in row) for row in rows[:20]
    )
    parts = [
        f"Question: {question}",
        f"SQL: {sql}",
        f"Columns: {', '.join(columns)}",
        f"Rows ({len(rows)} total, first {min(len(rows), 20)} shown):",
        preview or "(empty)",
    ]
    if notes:
        parts.append("Notes: " + "; ".join(notes))
    return "\n".join(parts)

