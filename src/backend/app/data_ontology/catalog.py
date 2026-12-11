# SPDX-License-Identifier: Apache-2.0
"""目录抽取与列画像（确定性，零 LLM）。

对应 auto-ontology 的 `catalog/` + `semantic/visit_enter.calculate_columns_profiling`：
- 抽取：表/列/类型/主键/声明外键/行数；
- 画像：最多 1000 行采样、唯一性（>=95% 非空互异）、distinct 比例、Top-5 值、日期格式。
"""

from __future__ import annotations

import dataclasses
import datetime
import math
import re
from typing import Any

from app.data_ontology.config import (
    KEY_DISTINCT_VALUES_LIMIT,
    PROFILING_SAMPLE_LIMIT,
    UNIQUE_RATIO_THRESHOLD,
)
from app.data_ontology.connectors import SQLiteConnector, TableMeta

_DATE_FORMATS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^\d{4}-\d{2}-\d{2}$"), "yyyy-MM-dd"),
    (re.compile(r"^\d{4}/\d{2}/\d{2}$"), "yyyy/MM/dd"),
    (re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?$"), "yyyy-MM-dd HH:mm:ss"),
    (re.compile(r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}(:\d{2})?$"), "yyyy/MM/dd HH:mm:ss"),
    (re.compile(r"^\d{4}年\d{1,2}月\d{1,2}日$"), "yyyy年MM月dd日"),
    (re.compile(r"^\d{2}/\d{2}/\d{4}$"), "dd/MM/yyyy"),
    (re.compile(r"^\d{2}-\d{2}-\d{4}$"), "dd-MM-yyyy"),
]


@dataclasses.dataclass
class ColumnProfile:
    sample_values: list[Any] = dataclasses.field(default_factory=list)
    distinct_values: list[Any] = dataclasses.field(default_factory=list)
    is_unique: bool | None = None
    distinct_ratio: float | None = None
    format: str | None = None


_PII_PATTERNS = [
    re.compile(r"(^|_)(e_?mail|email_address)(_|$)"),
    re.compile(r"(^|_)(phone|mobile|tel|telephone|contact_no)(_|$)"),
    re.compile(r"(^|_)(id_?card|identity_?no|id_number|ssn|passport)(_|$)"),
    re.compile(r"(^|_)(bank_?card|card_?no|bank_account|account_?no)(_|$)"),
]


def detect_pii_columns(columns: list) -> set[str]:
    """列名规则判定 PII（保守：邮箱/电话/证件/银行卡/账号）。"""
    hits: set[str] = set()
    for column in columns:
        name = str(getattr(column, "name", "") or "").lower()
        if any(pattern.search(name) for pattern in _PII_PATTERNS):
            hits.add(getattr(column, "name"))
    return hits


def extract_catalog(connector: SQLiteConnector) -> list[TableMeta]:
    """抽取全部表/列/主键/声明外键。"""
    return connector.list_tables()


def _jsonable(value: Any) -> Any:
    """把 numpy/pandas/日期类型转成可落 JSON 的原生类型。"""
    if value is None:
        return None
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return None if math.isnan(value) else value
    try:
        import numpy as np  # noqa: PLC0415

        if isinstance(value, np.integer):
            return int(value)
        if isinstance(value, np.floating):
            return None if math.isnan(float(value)) else float(value)
        if isinstance(value, np.bool_):
            return bool(value)
    except Exception:  # noqa: BLE001
        pass
    return str(value)


def infer_date_format(values: list[Any]) -> str | None:
    """样本里 >=90% 命中同一模式时返回该格式，否则 None。"""
    if not values:
        return None
    texts = [str(v).strip() for v in values if str(v).strip()]
    if len(texts) < 3:
        return None
    for pattern, fmt in _DATE_FORMATS:
        hits = sum(1 for t in texts if pattern.match(t))
        if hits / len(texts) >= 0.90:
            # dd/MM 与 MM/dd 的真实歧义：有 >12 的“日”才能判定
            if fmt in ("dd/MM/yyyy",) and not any(
                int(t.split("/")[0]) > 12 for t in texts if pattern.match(t)
            ):
                return None
            return fmt
    return None


def profile_table(
    connector: SQLiteConnector,
    table: TableMeta,
    *,
    sample_limit: int = PROFILING_SAMPLE_LIMIT,
    probe_distinct_values: bool = True,
    key_columns: set[str] | None = None,
    skip_columns: set[str] | None = None,
) -> dict[str, ColumnProfile]:
    """对齐 auto-ontology：采样 1000 行，算唯一性/比例/Top-5/日期格式。

    *skip_columns*（PII）会从 SELECT 列表里剔除，值不离库、不落画像。
    """
    skip = set(skip_columns or ())
    columns_for_select = [c.name for c in table.columns if c.name not in skip]
    if not columns_for_select:
        return {}
    select_list = (
        "*"
        if not skip
        else ", ".join(connector.quote_column(name) for name in columns_for_select)
    )
    try:
        df = connector.query_df(
            f"SELECT {select_list} FROM {connector.qualify(table.schema, table.name)} "
            f"LIMIT {int(sample_limit)}"
        )
    except Exception:  # noqa: BLE001 — 画像失败不阻断目录
        return {}
    if df is None or df.empty:
        return {}

    profiles: dict[str, ColumnProfile] = {}
    for col in table.columns:
        if col.name in skip or col.name not in df.columns:
            continue
        series = df[col.name]
        non_null = series.dropna()
        prof = ColumnProfile()
        if len(non_null) > 0:
            try:
                distinct = int(non_null.nunique())
                prof.distinct_ratio = distinct / len(non_null)
                prof.is_unique = prof.distinct_ratio >= UNIQUE_RATIO_THRESHOLD
            except Exception:  # noqa: BLE001 — 不可哈希列跳过唯一性
                prof.is_unique = None
            top = non_null.astype(str).value_counts().head(5)
            prof.sample_values = [_jsonable(v) for v in top.index.tolist()]
            prof.format = infer_date_format(
                [_jsonable(v) for v in non_null.head(200).tolist()]
            )
        if probe_distinct_values and (key_columns is None or col.name in key_columns):
            try:
                prof.distinct_values = [
                    _jsonable(v)
                    for v in connector.distinct_values(
                        table.name, col.name, limit=KEY_DISTINCT_VALUES_LIMIT
                    )
                ]
            except Exception:  # noqa: BLE001
                prof.distinct_values = []
        profiles[col.name] = prof
    return profiles


def normalize_value(value: Any) -> str:
    """值比较口径：字符串、去首尾空白、大小写折叠。"""
    if value is None:
        return ""
    return " ".join(str(value).casefold().split())


def containment(source_values: list[Any], target_values: list[Any]) -> float | None:
    """source 的值有多少比例出现在 target（对齐 auto-ontology 的包含率）。"""
    src = {normalize_value(v) for v in source_values or []}
    src.discard("")
    tgt = {normalize_value(v) for v in target_values or []}
    tgt.discard("")
    if not src:
        return None
    return len(src & tgt) / len(src)


def looks_like_fk_name(column_name: str) -> bool:
    """列名是否像外键（`customer_id` / `customerId` / `customerID`）。"""
    name = str(column_name or "")
    if not name:
        return False
    base = name.lower()
    if base in {"id", "_id", "uuid"}:
        return False
    return base.endswith("_id") or base.endswith("id") and name[-2:].lower() == "id"


def fk_base_name(column_name: str) -> str:
    """`customer_id` → `customer`，用于目标表/列候选。"""
    name = str(column_name or "")
    lower = name.lower()
    if lower.endswith("_id"):
        return name[: -len("_id")]
    if lower.endswith("id") and len(name) > 2:
        return name[:-2]
    return name
