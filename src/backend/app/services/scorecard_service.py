# app/services/scorecard_service.py - 本体健康记分卡聚合（O2-F7）
# 指标口径见 docs/design/09 §3：内在质量（一致性违例/环/悬空引用/命名一致率/
# 证据闭合率）+ 覆盖效果（实例覆盖率/孤立类）+ 人工信号（审核通过率趋势）。
# 数据来源：B2 schema_checks、B9 evidence_closure、审核工作流、实体行表。
from __future__ import annotations

import copy
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

# 审核通过率趋势窗口
TREND_MONTHS = 6


def _norm_label(s) -> str:
    return str(s or "").strip().lower()


def _naming_consistency(schema: dict) -> tuple[float, list[str]]:
    """命名一致率：TBox 对象标签非空、无首尾空白、归一后不重复的比例。

    归一（小写去空白）后重复的标签 = 引用歧义风险，计为不一致。
    """
    classes = [c for c in (schema.get("classes") or []) if isinstance(c, dict)]
    ops = [o for o in (schema.get("object_properties") or [])
           if isinstance(o, dict)]
    labels: list[str] = []
    bad: list[str] = []
    for obj in classes + ops:
        raw = obj.get("label")
        label = str(raw or "").strip()
        if not label or label != str(raw):
            bad.append(label or "(空标签)")
        labels.append(_norm_label(label))
    seen: set[str] = set()
    for lab in labels:
        if not lab:
            continue
        if lab in seen:
            bad.append(lab)
        seen.add(lab)
    total = len(classes) + len(ops)
    rate = round(1 - len(bad) / total, 3) if total else 1.0
    return rate, bad[:10]


def _dangling_domain_range(schema: dict) -> list[str]:
    """对象属性 domain/range 引用了不存在的类。"""
    class_labels = {_norm_label(c.get("label")) for c in
                    (schema.get("classes") or []) if isinstance(c, dict)}
    out: list[str] = []
    for o in (schema.get("object_properties") or []):
        if not isinstance(o, dict):
            continue
        label = str(o.get("label") or "")
        for side in ("domain", "range"):
            ref = _norm_label(o.get(side))
            if ref and ref not in class_labels:
                out.append(f"{label}.{side}→{o.get(side)}")
    return out


def compute_scorecard(db: Session, project_id: int, gd: dict) -> dict:
    """聚合记分卡指标（实时计算，不落库）。"""
    from app.adapters.schema_checks import run_schema_checks
    from app.infrastructure.database import (
        CompetencyQuestion, CqElementLink, DataRule, Entity, PipelineIssue,
        Relation, ReviewItem,
    )
    from app.services.evidence_closure import tbox_evidence_closure

    gd = gd if isinstance(gd, dict) else {}
    # 旧构建兜底（2026-12-05）：治理合并把类名降级为别名后，其它类的父类引用可能
    # 仍是旧名（如「业务系统→接入系统」），会让结构检查误判悬空父类。评分前在副本
    # 上做一次确定性引用归一，保证展示口径与当前 TBox 语义一致；不写回数据库。
    from app.services.schema_reference_repair import repair_schema_references

    schema = copy.deepcopy(gd.get("schema") or {})
    if isinstance(schema, dict):
        repair_schema_references(schema, lift_archived=True)
    classes = [c for c in (schema.get("classes") or [])
               if isinstance(c, dict) and c.get("label")]
    ops = [o for o in (schema.get("object_properties") or [])
           if isinstance(o, dict) and o.get("label")]
    class_labels = {str(c["label"]) for c in classes}
    # 治理归档类不参与覆盖率/孤立类分母（它们已被判为过度抽取，保留定义供审计）
    archived_labels = {str(c.get("label")) for c in (schema.get("archived_classes") or [])
                       if isinstance(c, dict) and c.get("label")}
    active_labels = class_labels - archived_labels
    class_labels = active_labels

    # ── 内在质量（结构检查只看活跃类：归档/已收敛类不参与打分）──
    active_schema = dict(schema)
    active_schema["classes"] = [c for c in classes
                                if str(c.get("label")) not in archived_labels]
    checks = run_schema_checks(active_schema).summary()
    cycle_count = sum(1 for i in checks.get("issues", [])
                      if i.get("rule") == "class_hierarchy_cycle")
    dangling_parent = sum(1 for i in checks.get("issues", [])
                          if i.get("rule") in ("dangling_parent_ref",
                                               "self_parent_ref"))
    dangling_dr = _dangling_domain_range(schema)
    naming_rate, naming_bad = _naming_consistency(schema)
    # 一致性违例数：待处理冲突审核项（B6 LOGICAL / value / type / relationship / axiom）
    conflict_types = ("conflict_value", "conflict_type", "conflict_relationship",
                      "conflict_axiom")
    open_conflicts = (db.query(func.count(ReviewItem.id))
                      .filter(ReviewItem.project_id == project_id,
                              ReviewItem.item_type.in_(conflict_types),
                              ReviewItem.status.in_(("pending", "claimed")))
                      .scalar() or 0)

    # 证据闭合率（B9）
    closure = tbox_evidence_closure(db, project_id, gd)
    checked = closure.get("checked") or 0
    if checked:
        evidence_rate = round(
            (checked - len(closure.get("dangling") or [])
             - len(closure.get("missing") or [])) / checked, 3)
    else:
        evidence_rate = 1.0

    # ── 覆盖效果（实例行表） ──
    inst_counts: dict[str, int] = dict(
        db.query(Entity.class_label, func.count(Entity.id))
        .filter(Entity.project_id == project_id,
                Entity.is_class_node.is_(False),
                Entity.status != "merged")
        .group_by(Entity.class_label).all())
    # 关系触达的类（TBox 引用 + 实例关系两端）
    rel_touched: set[str] = set()
    for o in ops:
        for side in ("domain", "range"):
            if o.get(side):
                rel_touched.add(str(o[side]))
    rel_pairs = (db.query(Entity.class_label)
                 .join(Relation, Relation.subject_id == Entity.id)
                 .filter(Relation.project_id == project_id).all())
    for (s_cls,) in rel_pairs:
        if s_cls:
            rel_touched.add(str(s_cls))
    obj_ids = [r.object_id for r in db.query(Relation)
               .filter(Relation.project_id == project_id).all()]
    if obj_ids:
        for (o_cls,) in (db.query(Entity.class_label)
                         .filter(Entity.id.in_(obj_ids)).all()):
            if o_cls:
                rel_touched.add(str(o_cls))

    # 实例覆盖率按继承折算（2026-11-30）：子类有实例 → 父类也算被覆盖；
    # 向下不收窄（父类实例不等于子类实例）。
    parent_map: dict[str, list[str]] = {}
    for c in classes:
        label = str(c.get("label") or "")
        ps = c.get("parent_classes") or ([c.get("parent")] if c.get("parent") else [])
        parent_map[label] = [str(p) for p in ps if p]
    covered_set = {c for c, n in inst_counts.items() if (n or 0) > 0}
    changed = True
    while changed:
        changed = False
        for child, ps in parent_map.items():
            if child not in covered_set:
                continue
            for p in ps:
                if p in class_labels and p not in covered_set:
                    covered_set.add(p)
                    changed = True
    covered = [c for c in class_labels if c in covered_set]
    instance_coverage = round(len(covered) / len(class_labels), 3) \
        if class_labels else 1.0
    orphan = sorted(
        c for c in class_labels
        if (inst_counts.get(c) or 0) == 0
        and str(c) not in rel_touched
        and not _has_hierarchy_link(schema, c))

    # ── 人工信号：审核通过率（按月，近 6 个月） ──
    since = datetime.utcnow() - timedelta(days=30 * TREND_MONTHS)
    rows = (db.query(ReviewItem.status, ReviewItem.decided_at)
            .filter(ReviewItem.project_id == project_id,
                    ReviewItem.status.in_(("approved", "rejected")),
                    ReviewItem.decided_at.isnot(None),
                    ReviewItem.decided_at >= since).all())
    by_month: dict[str, dict[str, int]] = defaultdict(
        lambda: {"approved": 0, "rejected": 0})
    for status, decided_at in rows:
        key = decided_at.strftime("%Y-%m")
        by_month[key][status] += 1
    trend = []
    for i in range(TREND_MONTHS):
        m = datetime.utcnow().replace(day=1) - timedelta(days=30 * i)
        key = m.strftime("%Y-%m")
        a, r = by_month[key]["approved"], by_month[key]["rejected"]
        trend.append({"month": key, "approved": a, "rejected": r,
                      "pass_rate": round(a / (a + r), 3) if (a + r) else None})
    trend.reverse()
    pending_count = (db.query(func.count(ReviewItem.id))
                     .filter(ReviewItem.project_id == project_id,
                             ReviewItem.status.in_(("pending", "claimed")))
                     .scalar() or 0)

    # ── R27：抽取期 issues / 列规则 / 目标覆盖（qOntology 对齐口径）──
    issue_rows = (db.query(PipelineIssue.severity, PipelineIssue.code,
                           func.count(PipelineIssue.id))
                  .filter(PipelineIssue.project_id == project_id)
                  .group_by(PipelineIssue.severity, PipelineIssue.code).all())
    issues_by_sev: dict[str, int] = {}
    issues_by_code: dict[str, int] = {}
    code_severity: dict[str, str] = {}
    _sev_rank = {"info": 0, "warning": 1, "error": 2}
    for sev, code, cnt in issue_rows:
        sev_s = str(sev)
        code_s = str(code)
        issues_by_sev[sev_s] = issues_by_sev.get(sev_s, 0) + int(cnt)
        issues_by_code[code_s] = issues_by_code.get(code_s, 0) + int(cnt)
        if _sev_rank.get(sev_s, 0) > _sev_rank.get(code_severity.get(code_s, ""), -1):
            code_severity[code_s] = sev_s
    issues_total = sum(issues_by_sev.values())
    evidence_gap = (issues_by_code.get("missing_evidence", 0)
                    + issues_by_code.get("evidence_unlocatable", 0))
    rule_rows = (db.query(DataRule.status, func.count(DataRule.id))
                 .filter(DataRule.project_id == project_id)
                 .group_by(DataRule.status).all())
    data_rules_total = sum(int(c) for _s, c in rule_rows)
    data_rule_violations = int(
        db.query(func.coalesce(func.sum(DataRule.violation_count), 0))
        .filter(DataRule.project_id == project_id,
                DataRule.status != "disabled").scalar() or 0)
    cq_total = int(db.query(func.count(CompetencyQuestion.id))
                   .filter(CompetencyQuestion.project_id == project_id,
                           CompetencyQuestion.enabled.is_(True)).scalar() or 0)
    cq_covered = int(db.query(func.count(func.distinct(CqElementLink.cq_id)))
                     .filter(CqElementLink.project_id == project_id).scalar() or 0)

    # 数据落地覆盖率（2026-11-30）：分母 = 表格主体类 ∪ 有实例的类（active 内），
    # 分子 = 有实例的类。用于回答"可被数据实例化的类是否都落地了"；
    # 严格全类覆盖率（instance_coverage）仍保留，避免概念类/纯关系端点拖低可执行指标。
    table_subjects = {str(m.get("subject_class")) for m in
                      (schema.get("structure_maps") or [])
                      if isinstance(m, dict) and m.get("subject_class")}
    # 用继承折算后的覆盖集合（子类有实例→父类算覆盖），避免"父类零直接实例"误伤
    inst_classes = covered_set & class_labels
    data_denom = (table_subjects & class_labels) | inst_classes
    data_coverage = round(len(inst_classes) / len(data_denom), 3) if data_denom else 1.0

    # ── qOntology 风格「质量验证」（2026-11-30）──
    # 结构检查 12 项：按命中的不同规则类别扣分；目标检查：CQ 覆盖率；
    # 约束检查 4 项：公理/数据冲突、列规则违例、证据闭合、实例覆盖。
    struct_rules = {str(i.get("rule")) for i in (checks.get("issues") or [])
                    if i.get("rule")}
    struct_total = 12
    struct_failed = min(struct_total, len(struct_rules))
    structure_score = round((struct_total - struct_failed) / struct_total * 100)
    target_total = 1
    target_failed = 0 if (not cq_total or cq_covered >= cq_total) else 1
    target_score = round(cq_covered / cq_total * 100) if cq_total else 100
    constraint_items = [
        ("公理/数据冲突", int(open_conflicts) == 0),
        ("列级规则违例", data_rule_violations == 0),
        ("证据闭合率≥90%", evidence_rate >= 0.9),
        ("数据落地覆盖≥90%", data_coverage >= 0.9),
    ]
    constraint_total = len(constraint_items)
    constraint_failed = sum(1 for _n, ok in constraint_items if not ok)
    constraint_score = round((constraint_total - constraint_failed)
                             / constraint_total * 100)
    items_total = struct_total + constraint_total  # 16：与 qOntology 口径一致
    items_passed = (struct_total - struct_failed) + (constraint_total - constraint_failed)
    pass_rate = round(items_passed / items_total, 3) if items_total else 1.0
    overall_score = round(0.35 * structure_score + 0.35 * target_score
                          + 0.30 * constraint_score)
    rating = ("优秀" if overall_score >= 90 else "良好" if overall_score >= 75
              else "一般" if overall_score >= 60 else "较差")
    severe_codes = {c for c, s in code_severity.items() if s == "error"}
    moderate_codes = {c for c, s in code_severity.items() if s == "warning"}
    minor_codes = {c for c, s in code_severity.items() if s == "info"}
    if int(open_conflicts) > 0:
        severe_codes.add("模型冲突")
    validation = {
        "overall_score": overall_score,
        "rating": rating,
        "items_total": items_total,
        "items_passed": items_passed,
        "pass_rate": pass_rate,
        "target_coverage_rate": round(cq_covered / cq_total, 3) if cq_total else 1.0,
        "issues_severe": len(severe_codes),
        "issues_moderate": len(moderate_codes),
        "issues_minor": len(minor_codes),
        "panels": [
            {"key": "structure", "label": "本体结构检查", "score": structure_score,
             "checked": struct_total, "problems": struct_failed,
             "failed_rules": sorted(struct_rules)[:12]},
            {"key": "target", "label": "建模目标检查", "score": target_score,
             "checked": target_total, "problems": target_failed},
            {"key": "constraint", "label": "约束数据检查", "score": constraint_score,
             "checked": constraint_total, "problems": constraint_failed,
             "items": [{"name": n, "passed": ok} for n, ok in constraint_items]},
        ],
    }

    return {
        "consistency_violations": int(open_conflicts),
        "cycles": cycle_count,
        "dangling_refs": dangling_parent + len(dangling_dr),
        "dangling_domain_range": dangling_dr[:10],
        "naming_consistency": naming_rate,
        "naming_bad": naming_bad,
        "evidence_closure_rate": evidence_rate,
        "evidence_dangling": closure.get("dangling") or [],
        "evidence_missing_count": len(closure.get("missing") or []),
        "instance_coverage": instance_coverage,
        "data_coverage": data_coverage,
        "table_subject_count": len(table_subjects & class_labels),
        "orphan_classes": orphan[:20],
        "orphan_count": len(orphan),
        "schema_checks": {"passed": checks.get("passed"),
                          "error_count": checks.get("error_count"),
                          "warning_count": checks.get("warning_count")},
        "review_trend": trend,
        "pending_reviews": int(pending_count),
        "class_count": len(class_labels),
        "archived_count": len(archived_labels),
        "instance_count": sum(inst_counts.values()),
        "validation": validation,
        # R27 新增
        "issues_total": issues_total,
        "issues_by_severity": issues_by_sev,
        "issues_by_code": issues_by_code,
        "evidence_gap": evidence_gap,
        "unmapped_columns": (issues_by_code.get("unmapped_column", 0)
                             + issues_by_code.get("unmapped_signature", 0)),
        "orphan_relations": issues_by_code.get("orphan_relation", 0),
        "data_rules_total": data_rules_total,
        "data_rule_violations": data_rule_violations,
        "cq_total": cq_total,
        "cq_covered": cq_covered,
        "cq_coverage_rate": round(cq_covered / cq_total, 3) if cq_total else 0.0,
        # 2026-12-05：构建期 AI 对建议级警告的处理记录（含高风险动作），供质量卡展示
        "warning_repairs": list(schema.get("warning_repairs") or [])[-20:],
    }


def _has_hierarchy_link(schema: dict, class_label: str) -> bool:
    """该类是否出现在任何 subClassOf 关系里（父或子）。"""
    for c in (schema.get("classes") or []):
        if not isinstance(c, dict):
            continue
        if _norm_label(c.get("label")) == _norm_label(class_label):
            if c.get("parent_classes") or c.get("sub_class_of"):
                return True
        parents = [_norm_label(p) for p in
                   (c.get("parent_classes") or
                    ([c.get("sub_class_of")] if c.get("sub_class_of") else []))]
        if _norm_label(class_label) in parents:
            return True
    return False


__all__ = ["compute_scorecard"]
