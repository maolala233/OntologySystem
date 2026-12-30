# app/services/cq_coverage.py - CQ（建模目标）与本体元素的元素级覆盖（M2，2026-11-30）
# 语义：CQ 即"业务要回答的问题"，是 TBox 的根目标。每个类/关系应至少支撑一个 CQ。
# 匹配：确定性词法（问题词项 × label/aliases），可解释、零 LLM；LLM 裁决留作可选扩展。
from __future__ import annotations

import logging
from typing import Iterable

from sqlalchemy.orm import Session

from app.adapters.schema_gate import _norm
from app.infrastructure.database import CompetencyQuestion, CqElementLink
from app.services.cq_service import _question_terms

logger = logging.getLogger(__name__)

__all__ = ["attach_cq_links", "coverage_report", "delete_links"]

_MIN_SCORE = 2.0
_MAX_PER_CQ = 20


def delete_links(db: Session, project_id: int) -> int:
    n = (db.query(CqElementLink)
         .filter(CqElementLink.project_id == project_id)
         .delete(synchronize_session=False))
    return int(n or 0)


def _elements(schema: dict) -> list[tuple[str, str, list[str]]]:
    """[(element_type, label, aliases)]：类（含别名）+ 对象关系（label 即谓词）。"""
    out: list[tuple[str, str, list[str]]] = []
    for c in (schema or {}).get("classes") or []:
        if not isinstance(c, dict):
            continue
        label = str(c.get("label") or "").strip()
        if not label:
            continue
        aliases = [str(a) for a in (c.get("aliases") or []) if a]
        out.append(("class", label, aliases))
    for op in (schema or {}).get("object_properties") or []:
        if not isinstance(op, dict):
            continue
        label = str(op.get("label") or "").strip()
        if label:
            out.append(("relation", label, []))
    return out


def _score(terms: list[str], label: str, aliases: list[str]) -> float:
    nl = _norm(label)
    if not nl:
        return 0.0
    norm_aliases = [_norm(a) for a in aliases if a]
    score = 0.0
    for t in terms:
        nt = _norm(t)
        if not nt:
            continue
        if nt == nl:
            score += 3.0
        elif len(nt) >= 2 and nt in nl:
            score += 1.5
        elif nl in nt:
            score += 1.0
        for na in norm_aliases:
            if na and (nt == na or (len(nt) >= 2 and nt in na)):
                score += 2.0
                break
    return score


def _instance_support(db, project_id, cqs, schema):
    """Resolve explicit instance names to unambiguous active classes in one projection."""
    import re
    from collections import defaultdict
    from app.infrastructure.database import Entity
    classes = {label for kind,label,_ in _elements(schema) if kind == "class"}
    if not cqs or not classes:
        return {}
    labels = defaultdict(set)
    for cq in cqs:
        for word in re.findall(r"[\w.-]{2,255}",cq.question):
            labels[word].add(cq.id)
            for part in re.split(r"包含|包括|有哪些|的|是什么", word):
                if len(part) >= 2:
                    labels[part].add(cq.id)
                    for prefix in (*classes, "节点", "实例", "系统", "项目", "对象", "记录"):
                        if prefix and part.startswith(prefix) and len(part) >= len(prefix) + 2:
                            labels[part[len(prefix):]].add(cq.id)
            if word.startswith(("与","和","及","、")) and len(word)>2:
                labels[word[1:]].add(cq.id)
    if not labels:
        return {}
    rows = db.query(Entity.label,Entity.class_label).filter(
        Entity.project_id==project_id, Entity.is_class_node.is_(False),
        Entity.status.in_(("auto","approved")),Entity.label.in_(list(labels))).distinct()
    hits = defaultdict(set)
    for name,cls in rows:
        hits[name].add(cls)
    result = defaultdict(dict)
    for name, types in hits.items():
        if len(types)==1 and types <= classes:
            for cid in labels[name]:
                result[cid][next(iter(types))] = name
    from app.services.record_inventory import inventory, projection
    cache = {}
    for cq in cqs:
        spec = projection(cq.question)
        if spec and spec[0] == "level":
            evidence = inventory(db, project_id, cq.question, classes, cache=cache)
            if evidence and evidence.get("subject_verified"):
                for name, cls, _ in evidence["rows"]:
                    if cls in classes:
                        result[cq.id].setdefault(cls, name)
    return result


def attach_cq_links(db: Session, project_id: int, cqs: Iterable[CompetencyQuestion],
                    schema: dict) -> dict:
    """重建 CQ → 元素链接（幂等：先删后插）。返回 {links, covered_cq, total_cq}。"""
    elements = _elements(schema)
    deleted = delete_links(db, project_id)
    cq_list = list(cqs or [])
    total_links = 0
    covered = 0
    missing = []
    for cq in cq_list:
        terms = _question_terms(cq.question)
        if not terms or not elements:
            missing.append(cq)
            continue
        scored = []
        for etype, label, aliases in elements:
            s = _score(terms, label, aliases)
            if s >= _MIN_SCORE:
                scored.append((s, etype, label))
        scored.sort(key=lambda x: (-x[0], x[1], x[2]))
        picked = scored[:_MAX_PER_CQ]
        if picked:
            covered += 1
        else:
            missing.append(cq)
        for s, etype, label in picked:
            db.add(CqElementLink(
                project_id=project_id,
                cq_id=cq.id,
                element_type=etype,
                element_label=label[:255],
                match_method="lexical",
                score=min(round(s / 6.0, 3), 1.0),
                evidence={"terms": terms[:20]},
            ))
            total_links += 1
    for cid, support in _instance_support(db, project_id, missing, schema).items():
        covered += 1
        for label,name in support.items():
            db.add(CqElementLink(project_id=project_id, cq_id=cid, element_type="class",
                     element_label=label, match_method="lexical", score=1.0,
                     evidence={"instance": name, "class": label}))
            total_links += 1
    logger.info("[cq_coverage] project=%s links=%s (deleted=%s) covered=%s/%s",
                project_id, total_links, deleted, covered, len(cq_list))
    return {"links": total_links, "covered_cq": covered,
            "total_cq": len(cq_list), "deleted": deleted}


def coverage_report(db: Session, project_id: int, schema: dict) -> dict:
    """目标覆盖报告：每个 CQ 的支撑元素、未覆盖 CQ、未挂目标的类/关系。"""
    cqs = (db.query(CompetencyQuestion)
           .filter(CompetencyQuestion.project_id == project_id,
                   CompetencyQuestion.enabled.is_(True))
           .order_by(CompetencyQuestion.sort_order.asc(), CompetencyQuestion.id.asc())
           .all())
    links = (db.query(CqElementLink)
             .filter(CqElementLink.project_id == project_id)
             .all())
    by_cq: dict[int, dict[str, list[str]]] = {}
    linked_classes: set[str] = set()
    linked_relations: set[str] = set()
    for lk in links:
        bucket = by_cq.setdefault(lk.cq_id, {"class": [], "relation": []})
        bucket[lk.element_type].append(lk.element_label)
        (linked_classes if lk.element_type == "class" else linked_relations).add(lk.element_label)
    # Older builds can be inspected without mutating historical links.
    support_by_id = _instance_support(db, project_id, [c for c in cqs if c.id not in by_cq], schema)
    for cid, support in support_by_id.items():
        by_cq[cid] = {"class": sorted(support), "relation": []}
        linked_classes.update(support)
    per_cq = []
    uncovered = []
    for cq in cqs:
        bucket = by_cq.get(cq.id) or {"class": [], "relation": []}
        support = len(bucket["class"]) + len(bucket["relation"])
        item = {
            "cq_id": cq.id,
            "question": cq.question,
            "classes": bucket["class"],
            "relations": bucket["relation"],
            "support_count": support,
        }
        per_cq.append(item)
        if support == 0:
            uncovered.append({"cq_id": cq.id, "question": cq.question})
    classes = [str(c.get("label")) for c in (schema or {}).get("classes") or []
               if isinstance(c, dict) and c.get("label")]
    relations = [str(p.get("label")) for p in (schema or {}).get("object_properties") or []
                 if isinstance(p, dict) and p.get("label")]
    unlinked_classes = [c for c in classes if c not in linked_classes]
    unlinked_relations = [r for r in relations if r not in linked_relations]
    total = len(cqs)
    covered = total - len(uncovered)
    return {
        "total_cq": total,
        "covered_cq": covered,
        "coverage_rate": round(covered / total, 3) if total else 0.0,
        "per_cq": per_cq,
        "uncovered_cq": uncovered,
        "class_total": len(classes),
        "class_linked": len([c for c in classes if c in linked_classes]),
        "relation_total": len(relations),
        "relation_linked": len([r for r in relations if r in linked_relations]),
        "unlinked_classes": unlinked_classes[:100],
        "unlinked_relations": unlinked_relations[:100],
    }
