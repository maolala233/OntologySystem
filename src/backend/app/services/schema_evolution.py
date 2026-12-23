# app/services/schema_evolution.py - 增量骨架演化（2026-12-01）
# 原则：旧骨架永远保留（定义/父类/属性/证据不被覆盖）；新文档带来的新元素自动并入；
# 对已有元素的定义/父类/端点变更记冲突（进审核，不覆盖）；文档删除后仅由该文档支撑
# 的元素记"待移除"（进审核，不自动删）。全部确定性、零 LLM。
from __future__ import annotations

import copy
import datetime
from typing import Any, Iterable

from app.adapters.resolution import normalize_label

__all__ = [
    "merge_schema",
    "evolution_review_items",
    "persist_evolution_reviews",
    "element_document_ids",
]


def _norm(value: Any) -> str:
    return normalize_label(str(value or ""))


def _parents(item: dict) -> list[str]:
    ps = item.get("parent_classes")
    if not ps:
        p = item.get("parent")
        ps = [p] if p else []
    return [str(x) for x in ps if x]


def _clean_label(item: dict, key: str = "label") -> str:
    return str(item.get(key) or item.get("name") or "").strip()


def element_document_ids(item: dict) -> set[int]:
    """元素证据锚点指向的文档 id 集合（兼容 evidence 字典 / 顶层 source_document_id）。"""
    out: set[int] = set()
    ev = item.get("evidence")
    candidates: list[Any] = []
    if isinstance(ev, dict):
        candidates.append(ev)
    elif isinstance(ev, list):
        candidates.extend(x for x in ev if isinstance(x, dict))
    candidates.append(item)
    for src in candidates:
        try:
            doc_id = int(src.get("source_document_id"))
        except (TypeError, ValueError):
            continue
        out.add(doc_id)
    return out


def _merge_aliases(target: dict, label: str, aliases: Iterable[Any] | None) -> None:
    merged = {str(a).strip() for a in (target.get("aliases") or []) if str(a).strip()}
    merged.add(label)
    for a in aliases or []:
        val = str(a).strip()
        if val:
            merged.add(val)
    if merged:
        target["aliases"] = sorted(merged)


def _merge_props(target: dict, incoming: dict, added: list[str]) -> None:
    props = list(target.get("properties") or [])
    names = {_norm(p.get("name")) for p in props if isinstance(p, dict)}
    for prop in incoming.get("properties") or []:
        if not isinstance(prop, dict):
            continue
        name = str(prop.get("name") or "").strip()
        if not name or _norm(name) in names:
            continue
        props.append(prop)
        names.add(_norm(name))
        added.append(name)
    if props:
        target["properties"] = props


def _refresh_anchor(target: dict, incoming: dict, active: set[int] | None) -> None:
    """同名文件替换后旧文档已删除：把旧元素锚点迁移到新文档的抽取结果，避免被误判待移除。"""
    if not active or not isinstance(incoming, dict):
        return
    new_ids = element_document_ids(incoming)
    if not (new_ids & active):
        return
    old_ids = element_document_ids(target)
    if old_ids and old_ids & active:
        return
    for key in ("source_document_id", "source_chunk_no", "_source_doc", "_source_chunk_index",
                "locator", "evidence"):
        if incoming.get(key) is not None:
            target[key] = incoming.get(key)


def _fill_anchor(target: dict, incoming: dict) -> None:
    """旧元素缺文档锚点时用新抽到的补上（只补元数据，不改语义）；
    历史骨架（尤其导入/修复前抽取）没有锚点，不补就永远无法参与删档检测。"""
    if target.get("source_document_id") is None and incoming.get("source_document_id") is not None:
        target["source_document_id"] = incoming.get("source_document_id")
        if incoming.get("source_chunk_no") is not None:
            target["source_chunk_no"] = incoming.get("source_chunk_no")
    if not target.get("_source_doc") and incoming.get("_source_doc"):
        target["_source_doc"] = incoming.get("_source_doc")
        if isinstance(incoming.get("_source_chunk_index"), int):
            target["_source_chunk_index"] = incoming.get("_source_chunk_index")


def merge_schema(existing: dict | None, incoming: dict | None, *,
                 changed_doc_ids: Iterable[int] | None = None,
                 active_doc_ids: Iterable[int] | None = None) -> tuple[dict, dict]:
    """旧骨架 + 新抽取结果 → (合并后的骨架, 演化报告)。

    existing/incoming 形状与 graph_data.schema 一致：
    classes / object_properties / datatype_properties / business_rules / structure_maps。
    """
    base = copy.deepcopy(existing or {})
    inc = incoming or {}
    active = {int(x) for x in (active_doc_ids or [])} if active_doc_ids is not None else None

    added_classes: list[str] = []
    added_props: list[str] = []
    added_relations: list[str] = []
    added_datatypes: list[str] = []
    added_maps: list[str] = []
    conflicts: list[dict] = []
    kept_classes = kept_relations = 0

    # ── 类：按归一化名匹配，旧元素保留 ──
    classes = list(base.get("classes") or [])
    by_norm = {_norm(c.get("label")): c for c in classes if isinstance(c, dict) and c.get("label")}
    for cls in inc.get("classes") or []:
        if not isinstance(cls, dict):
            continue
        label = _clean_label(cls)
        if not label:
            continue
        key = _norm(label)
        old = by_norm.get(key)
        if old is None:
            classes.append(cls)
            by_norm[key] = cls
            added_classes.append(label)
            continue
        kept_classes += 1
        _merge_aliases(old, label, cls.get("aliases"))
        _merge_props(old, cls, added_props)
        _fill_anchor(old, cls)
        _refresh_anchor(old, cls, active)
        # 定义：旧的有定义且新定义不同 → 冲突，不覆盖
        new_def = str(cls.get("definition") or "").strip()
        old_def = str(old.get("definition") or "").strip()
        if new_def and old_def and _norm(new_def) != _norm(old_def):
            conflicts.append({"change": "definition", "kind": "class", "label": label,
                              "before": old_def[:500], "after": new_def[:500]})
        # 父级：旧的无父级 → 补齐；旧的有且不同 → 冲突
        old_ps, new_ps = _parents(old), _parents(cls)
        if new_ps and not old_ps:
            old["parent_classes"] = new_ps
        elif new_ps and {_norm(x) for x in new_ps} != {_norm(x) for x in old_ps}:
            conflicts.append({"change": "parent", "kind": "class", "label": label,
                              "before": old_ps, "after": new_ps})
    base["classes"] = classes

    # ── 对象关系：按 (label, domain, range) 匹配；同名不同端点 → 冲突 ──
    ops = list(base.get("object_properties") or [])
    op_keys = {(_norm(o.get("label")), _norm(o.get("domain")), _norm(o.get("range")))
               for o in ops if isinstance(o, dict)}
    op_by_key = {(_norm(o.get("label")), _norm(o.get("domain")), _norm(o.get("range"))): o
                 for o in ops if isinstance(o, dict)}
    by_label: dict[str, list[dict]] = {}
    for o in ops:
        if isinstance(o, dict) and o.get("label"):
            by_label.setdefault(_norm(o.get("label")), []).append(o)
    for op in inc.get("object_properties") or []:
        if not isinstance(op, dict):
            continue
        label = str(op.get("label") or "").strip()
        domain = str(op.get("domain") or "").strip()
        range_ = str(op.get("range") or "").strip()
        if not label:
            continue
        key = (_norm(label), _norm(domain), _norm(range_))
        if key in op_keys:
            kept_relations += 1
            old_op = op_by_key.get(key)
            if isinstance(old_op, dict):
                _fill_anchor(old_op, op)
                _refresh_anchor(old_op, op, active)
            continue
        same = by_label.get(_norm(label))
        if same:
            old = same[0]
            conflicts.append({
                "change": "endpoints", "kind": "relation", "label": label,
                "before": {"domain": old.get("domain"), "range": old.get("range")},
                "after": {"domain": domain, "range": range_},
            })
            continue
        ops.append(op)
        op_keys.add(key)
        op_by_key[key] = op
        by_label.setdefault(_norm(label), []).append(op)
        added_relations.append(label)
    base["object_properties"] = ops

    # ── 数据类型属性：按名称追加 ──
    dt = list(base.get("datatype_properties") or [])
    dt_names = {_norm(d.get("name")) for d in dt if isinstance(d, dict)}
    for item in inc.get("datatype_properties") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if name and _norm(name) not in dt_names:
            dt.append(item)
            dt_names.add(_norm(name))
        elif name:
            existing = next((d for d in dt if isinstance(d, dict) and _norm(d.get("name")) == _norm(name)), None)
            if existing is not None:
                _refresh_anchor(existing, item, active)
            added_datatypes.append(name)
    base["datatype_properties"] = dt

    # ── 业务规则：按语句追加 ──
    rules = list(base.get("business_rules") or [])
    rule_keys = {_norm(r.get("statement")) for r in rules if isinstance(r, dict)}
    for rule in inc.get("business_rules") or []:
        if not isinstance(rule, dict):
            continue
        stmt = str(rule.get("statement") or "").strip()
        if stmt and _norm(stmt) not in rule_keys:
            rules.append(rule)
            rule_keys.add(_norm(stmt))
        elif stmt:
            existing = next((r for r in rules if isinstance(r, dict) and _norm(r.get("statement")) == _norm(stmt)), None)
            if existing is not None:
                _refresh_anchor(existing, rule, active)
    base["business_rules"] = rules

    # ── 结构映射：按签名保留旧、追加新 ──
    maps = list(base.get("structure_maps") or [])
    map_sigs = {str(m.get("signature") or "") for m in maps if isinstance(m, dict)}
    for m in inc.get("structure_maps") or []:
        if not isinstance(m, dict):
            continue
        sig = str(m.get("signature") or "")
        if sig and sig not in map_sigs:
            maps.append(m)
            map_sigs.add(sig)
        elif sig:
            existing = next((x for x in maps if isinstance(x, dict) and str(x.get("signature") or "") == sig), None)
            if existing is not None:
                _refresh_anchor(existing, m, active)
            added_maps.append(sig)
    base["structure_maps"] = maps

    # ── 删除文档 → 仅由该文档支撑的元素进入"待移除"（不自动删） ──
    removal: list[dict] = []
    deleted_ids: set[int] = set()
    prev_sources = {int(x) for x in (base.get("source_document_ids") or [])}
    if active is not None:
        if prev_sources:
            deleted_ids = prev_sources - active
        for kind, items in (("class", classes), ("relation", ops)):
            for item in items:
                if not isinstance(item, dict):
                    continue
                docs = element_document_ids(item)
                if docs and not (docs & active):
                    removal.append({"kind": kind, "change": "remove",
                                    "label": str(item.get("label") or ""),
                                    "documents": sorted(docs)})
        base["source_document_ids"] = sorted(active)

    diff = {
        "at": datetime.datetime.utcnow().isoformat(timespec="seconds"),
        "mode": "incremental",
        "changed_doc_ids": sorted({int(x) for x in (changed_doc_ids or [])}),
        "deleted_doc_ids": sorted(deleted_ids),
        "added": {
            "classes": added_classes,
            "properties": added_props,
            "relations": added_relations,
            "datatype_properties": added_datatypes,
            "structure_maps": added_maps,
        },
        "kept": {"classes": kept_classes, "relations": kept_relations},
        "conflicts": conflicts,
        "removal_candidates": removal,
    }
    base["evolution"] = diff
    return base, diff


def persist_evolution_reviews(db, project_id: int, diff: dict) -> int:
    """把冲突/待移除物化为 review_items(schema_change)，同 key 不重复建。"""
    from app.infrastructure.database import ReviewItem

    items = evolution_review_items(diff)
    if not items:
        return 0
    pending = (db.query(ReviewItem)
               .filter(ReviewItem.project_id == project_id,
                       ReviewItem.item_type == "schema_change",
                       ReviewItem.status.in_(("pending", "claimed")))
               .all())
    seen = {(str((p.payload or {}).get("change")),
             str((p.payload or {}).get("kind")),
             str((p.payload or {}).get("label"))) for p in pending}
    created = 0
    for it in items:
        key = (str(it.get("change")), str(it.get("kind")), str(it.get("label")))
        if key in seen:
            continue
        db.add(ReviewItem(
            project_id=project_id,
            item_type="schema_change",
            payload=it,
            reason=str(it.get("reason") or "")[:255] or None,
            priority=it.get("priority") or "medium",
            status="pending",
        ))
        seen.add(key)
        created += 1
    return created


def evolution_review_items(diff: dict) -> list[dict]:
    """演化报告 → 待审核项（供 review_items 物化；不自动应用）。"""
    out: list[dict] = []
    for c in diff.get("conflicts") or []:
        out.append({
            "change": c.get("change"), "kind": c.get("kind"), "label": c.get("label"),
            "before": c.get("before"), "after": c.get("after"),
            "priority": "medium",
            "reason": f"增量演化冲突：{c.get('kind')}「{c.get('label')}」的 "
                      f"{c.get('change')} 与已确认骨架不一致",
        })
    for r in diff.get("removal_candidates") or []:
        out.append({
            "change": "remove", "kind": r.get("kind"), "label": r.get("label"),
            "documents": r.get("documents"),
            "priority": "high",
            "reason": f"支撑证据所在文档已删除：{r.get('kind')}「{r.get('label')}」待确认移除",
        })
    return out
