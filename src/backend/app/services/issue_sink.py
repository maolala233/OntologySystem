# app/services/issue_sink.py - 抽取期 issue 落库与审核物化（M1，2026-11-30）
# 分工：pipeline_issues = 机器可查的诊断流水（可计数/可对比/不阻断）；
#       review_items   = 需要裁决或留痕的严重项（复用既有状态机与审计）。
from __future__ import annotations

import logging
from typing import Iterable

from sqlalchemy.orm import Session

from app.infrastructure.database import PipelineIssue, ReviewItem

logger = logging.getLogger(__name__)

# code → 审核物化策略（item_type, priority）
_MATERIALIZE = {
    "missing_evidence": ("missing_evidence", "low"),
    "evidence_unlocatable": ("missing_evidence", "low"),
    "orphan_relation": ("missing_evidence", "low"),
    "unmapped_column": ("mapping_issue", "low"),
    "unmapped_signature": ("mapping_issue", "low"),
    "template_conflict": ("mapping_issue", "medium"),
    "data_rule_violation": (None, None),  # 只进诊断流水，不进审核
}

_MAX_REVIEWS_PER_BATCH = 40


def _dedupe(issues: Iterable[dict]) -> list[dict]:
    seen: set[tuple] = set()
    out: list[dict] = []
    for it in issues or []:
        if not isinstance(it, dict) or not it.get("code"):
            continue
        tgt = it.get("target") or {}
        key = (it.get("code"), str(tgt.get("label") or ""),
               tgt.get("chunk_index"), it.get("detail"))
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


def clear_issues(db: Session, project_id: int, stages: Iterable[str] | None = None) -> int:
    """重跑阶段前清理该阶段的旧诊断（保留其他阶段的）。"""
    q = db.query(PipelineIssue).filter(PipelineIssue.project_id == project_id)
    stage_list = [s for s in (stages or []) if s]
    if stage_list:
        q = q.filter(PipelineIssue.stage.in_(stage_list))
    n = q.delete(synchronize_session=False)
    return int(n or 0)


def persist_issues(db: Session, project_id: int, task_id: str | None, stage: str,
                   issues: Iterable[dict], materialize_reviews: bool = True) -> dict:
    """写 pipeline_issues；按映射物化严重项到 review_items（同批去重 + 限额）。

    返回 {issues, reviews} 计数。
    """
    issues = _dedupe(issues)
    for it in issues:
        db.add(PipelineIssue(
            project_id=project_id,
            task_id=task_id,
            stage=stage,
            code=str(it.get("code"))[:64],
            severity=str(it.get("severity") or "warning"),
            target=it.get("target") or None,
            detail=(str(it.get("detail") or "") or None),
            evidence=it.get("evidence") or None,
        ))
    n_reviews = 0
    if materialize_reviews:
        for it in issues:
            if it.get("source") == "gate":
                continue  # 闸门违例由 _materialize_gate_reviews 物化，避免重复审核项
            rule = _MATERIALIZE.get(str(it.get("code")))
            if not rule or not rule[0]:
                continue
            if n_reviews >= _MAX_REVIEWS_PER_BATCH:
                break
            item_type, priority = rule
            tgt = it.get("target") or {}
            payload = {
                "label": tgt.get("label"),
                "kind": tgt.get("kind"),
                "class_label": tgt.get("class_label"),
                "chunk_index": tgt.get("chunk_index"),
                "signature": tgt.get("signature"),
                "detail": it.get("detail"),
                "evidence": it.get("evidence") or {},
            }
            db.add(ReviewItem(
                project_id=project_id,
                item_type=item_type,
                payload=payload,
                reason=(str(it.get("detail") or "")[:255] or None),
                priority=priority or "low",
                status="pending",
            ))
            n_reviews += 1
    n_issues = len(issues)
    if n_issues or n_reviews:
        logger.info("[issues] project=%s stage=%s issues=%s reviews=%s",
                    project_id, stage, n_issues, n_reviews)
    return {"issues": n_issues, "reviews": n_reviews}


def summarize(issues: Iterable[dict]) -> dict:
    """按 severity/code 聚合，供 stats 与前端摘要。"""
    by_sev: dict[str, int] = {}
    by_code: dict[str, int] = {}
    for it in issues or []:
        sev = str(it.get("severity") or "warning")
        by_sev[sev] = by_sev.get(sev, 0) + 1
        code = str(it.get("code") or "")
        by_code[code] = by_code.get(code, 0) + 1
    return {"total": sum(by_sev.values()), "by_severity": by_sev, "by_code": by_code}
