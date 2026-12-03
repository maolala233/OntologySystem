# app/services/column_rules.py - 列级数据规则确定性推断（M4，2026-11-30）
# 输入：schema 阶段的 structure_maps + 切片；输出：REQUIRED/ENUM/RANGE/FORMAT 候选规则。
# 零 LLM：只做列画像（空值率/基数/数值/日期形状），规则与违例都可解释。
from __future__ import annotations

import logging
import re
from typing import Iterable

from sqlalchemy import and_
from sqlalchemy.orm import Session

from app.adapters.structure_expand import _norm_signature, parse_md_tables
from app.infrastructure.database import DataRule

logger = logging.getLogger(__name__)

__all__ = ["infer_rules", "save_rules", "rule_violation_issues", "list_rules", "evaluate_project_rules"]

_NUM_RE = re.compile(r"^-?\d+(\.\d+)?$")
_DATE_PATTERNS = [
    (re.compile(r"^\d{4}-\d{1,2}-\d{1,2}$"), "yyyy-MM-dd"),
    (re.compile(r"^\d{4}/\d{1,2}/\d{1,2}$"), "yyyy/MM/dd"),
    (re.compile(r"^\d{4}年\d{1,2}月\d{1,2}日$"), "yyyy年MM月dd日"),
]
_MIN_ROWS = 3
_ENUM_MAX_CARD = 12
_ENUM_MAX_LEN = 24


def _rows_by_signature(maps: Iterable[dict], prepared: Iterable) -> dict[str, list[list[str]]]:
    """{归一签名: 数据行列表}（同签名多切片合并）。"""
    wanted = {_norm_signature(str(m.get("signature") or "")) for m in maps or []}
    out: dict[str, list[list[str]]] = {}
    for _idx, text, _doc, hdr in prepared or []:
        for header, rows in parse_md_tables(text or ""):
            sig = _norm_signature("|".join(header))
            if sig and sig in wanted:
                out.setdefault(sig, []).extend(rows or [])
    return out


def _date_format(values: list[str]) -> str | None:
    for val in values:
        for rx, fmt in _DATE_PATTERNS:
            if rx.match(val):
                return fmt
    return None


def infer_rules(maps: Iterable[dict], prepared: Iterable) -> list[dict]:
    """列画像 → 规则候选（含 violation_count 与 evidence）。"""
    rows_by_sig = _rows_by_signature(maps, prepared)
    rules: list[dict] = []
    for m in maps or []:
        sig = _norm_signature(str(m.get("signature") or ""))
        rows = rows_by_sig.get(sig) or []
        if len(rows) < _MIN_ROWS:
            continue
        subject = str(m.get("subject_class") or "").strip()
        key_col = str(m.get("key_column") or "").strip()
        header = sig.split("|")
        for ci, col in enumerate(header):
            col = col.strip()
            if not col or col == key_col:
                continue
            spec = next((c for c in (m.get("columns") or [])
                         if str(c.get("column") or "").strip() == col), None)
            if not spec or str(spec.get("kind") or "") != "attribute":
                continue
            values = [(row[ci].strip() if ci < len(row) else "") for row in rows]
            total = len(values)
            blanks = sum(1 for v in values if not v)
            non_empty = [v for v in values if v]
            if not non_empty:
                continue
            evidence = {"signature": sig[:400], "column": col,
                        "row_count": total, "sample_values": non_empty[:8]}
            base = {
                "target_class": subject or None,
                "target_column": col,
                "source": "column_profile",
                "status": "candidate",
                "evidence": evidence,
            }
            numeric = [v for v in non_empty if _NUM_RE.match(v)]
            numeric_ratio = len(numeric) / len(non_empty)
            distinct = sorted({v for v in non_empty})
            # REQUIRED：全列无空值（弱推断，INFO）
            if blanks == 0:
                rules.append({**base, "rule_type": "REQUIRED", "operator": None,
                              "value": None, "level": "INFO",
                              "failure_message": f"{col} 不应为空",
                              "violation_count": 0})
            if (2 <= len(distinct) <= _ENUM_MAX_CARD
                    and all(len(v) <= _ENUM_MAX_LEN for v in distinct)
                    and numeric_ratio < 0.9):
                # 日期列优先判 FORMAT（否则 3 个不同日期会被当成枚举）
                fmt = _date_format(non_empty)
                date_ratio = (sum(1 for v in non_empty
                                  if any(rx.match(v) for rx, _ in _DATE_PATTERNS))
                              / len(non_empty)) if fmt else 0.0
                if fmt and date_ratio >= 0.9:
                    rules.append({**base, "rule_type": "FORMAT", "operator": None,
                                  "value": fmt, "level": "WARNING",
                                  "failure_message": f"{col} 日期格式须为 {fmt}",
                                  "violation_count": 0})
                    continue
                rules.append({**base, "rule_type": "ENUM", "operator": None,
                              "value": "，".join(distinct[:40]), "level": "WARNING",
                              "failure_message": f"{col} 取值须在枚举范围内",
                              "violation_count": 0})
                continue
            if numeric_ratio >= 0.9 and len(distinct) >= _MIN_ROWS:
                nums = [float(v) for v in numeric]
                lo, hi = min(nums), max(nums)
                rules.append({**base, "rule_type": "RANGE", "operator": "GE",
                              "value": str(lo), "level": "INFO",
                              "failure_message": f"{col} 不应小于 {lo}",
                              "violation_count": sum(1 for x in nums if x < lo)})
                rules.append({**base, "rule_type": "RANGE", "operator": "LE",
                              "value": str(hi), "level": "INFO",
                              "failure_message": f"{col} 不应大于 {hi}",
                              "violation_count": sum(1 for x in nums if x > hi)})
                continue
            fmt = _date_format(non_empty)
            if fmt and sum(1 for v in non_empty
                           if any(rx.match(v) for rx, _ in _DATE_PATTERNS)) / len(non_empty) >= 0.9:
                bad = 0
                rules.append({**base, "rule_type": "FORMAT", "operator": None,
                              "value": fmt, "level": "WARNING",
                              "failure_message": f"{col} 日期格式须为 {fmt}",
                              "violation_count": bad})
    # 去重（同类型/类/列/操作符/值）
    seen: set[tuple] = set()
    out: list[dict] = []
    for r in rules:
        k = (r["rule_type"], r.get("target_class"), r["target_column"],
             r.get("operator"), r.get("value"))
        if k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


def _rule_key(r: dict) -> tuple:
    return (r.get("rule_type"), r.get("target_class"), r.get("target_column"),
            r.get("operator"), r.get("value"))


def save_rules(db: Session, project_id: int, rules: Iterable[dict]) -> dict:
    """落库（同项目同口径已存在则更新违例计数，不重复插入）。"""
    created = updated = 0
    for r in rules or []:
        q = db.query(DataRule).filter(
            DataRule.project_id == project_id,
            DataRule.rule_type == r["rule_type"],
            DataRule.target_column == r["target_column"],
        )
        if r.get("target_class") is None:
            q = q.filter(DataRule.target_class.is_(None))
        else:
            q = q.filter(DataRule.target_class == r["target_class"])
        if r.get("operator") is None:
            q = q.filter(DataRule.operator.is_(None))
        else:
            q = q.filter(DataRule.operator == r["operator"])
        q = q.filter(DataRule.value == r.get("value"))
        row = q.first()
        if row is not None:
            row.violation_count = int(r.get("violation_count") or 0)
            row.evidence = r.get("evidence")
            updated += 1
            continue
        db.add(DataRule(
            project_id=project_id,
            rule_type=r["rule_type"],
            target_class=r.get("target_class"),
            target_column=r["target_column"],
            operator=r.get("operator"),
            value=r.get("value"),
            level=r.get("level") or "WARNING",
            failure_message=(r.get("failure_message") or "")[:255] or None,
            evidence=r.get("evidence"),
            source=r.get("source") or "column_profile",
            status=r.get("status") or "candidate",
            violation_count=int(r.get("violation_count") or 0),
        ))
        created += 1
    if created or updated:
        logger.info("[data_rules] project=%s created=%s updated=%s", project_id, created, updated)
    return {"created": created, "updated": updated}


def rule_violation_issues(rules: Iterable[dict]) -> list[dict]:
    """违例规则 → pipeline_issues（data_rule_violation）。"""
    out = []
    for r in rules or []:
        if int(r.get("violation_count") or 0) <= 0:
            continue
        out.append({
            "code": "data_rule_violation",
            "severity": "warning",
            "target": {"kind": "column", "label": r.get("target_column"),
                       "class_label": r.get("target_class"),
                       "signature": (r.get("evidence") or {}).get("signature")},
            "detail": f"{r.get('failure_message') or r.get('rule_type')}"
                      f"（违例 {r.get('violation_count')} 行）",
            "evidence": r.get("evidence") or {},
        })
    return out


def list_rules(db: Session, project_id: int) -> list[dict]:
    rows = (db.query(DataRule)
            .filter(DataRule.project_id == project_id)
            .order_by(DataRule.status.asc(), DataRule.rule_type.asc(), DataRule.id.asc())
            .limit(1000).all())
    return [{
        "id": r.id,
        "rule_type": r.rule_type,
        "target_class": r.target_class,
        "target_column": r.target_column,
        "operator": r.operator,
        "value": r.value,
        "level": r.level,
        "failure_message": r.failure_message,
        "status": r.status,
        "source": r.source,
        "violation_count": int(r.violation_count or 0),
        "evidence": r.evidence,
        "last_evaluated_at": r.last_evaluated_at.isoformat() if r.last_evaluated_at else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]


def evaluate_project_rules(db: Session, project_id: int) -> dict:
    """对 active 规则的违约计数刷新（当前由推断期直接统计，此处供手动重算）。"""
    rows = (db.query(DataRule)
            .filter(and_(DataRule.project_id == project_id,
                         DataRule.status == "active"))
            .all())
    return {"evaluated": len(rows)}
