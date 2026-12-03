# app/services/schema_governance.py - 过度抽取治理（2026-11-19）
# 271 类里 128 个类零实例且未被任何关系 domain/range 引用，属于纯推测类。
# 治理策略：不删除定义——移入 schema.archived_classes；类节点/类间边置 rejected，
# 图谱默认过滤 rejected，因此有效图谱变干净，原始定义仍可审计/恢复。
from __future__ import annotations

import copy
from datetime import datetime

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.infrastructure.database import Entity, Project, Relation


def _ancestor_closure(keep: set[str], parents: dict[str, set[str]],
                      labels: set[str]) -> set[str]:
    changed = True
    while changed:
        changed = False
        for lbl in list(keep):
            for p in parents.get(lbl, set()):
                if p in labels and p not in keep:
                    keep.add(p)
                    changed = True
    return keep


def _collapse_active_chains(schema: dict, keep: set, used: dict,
                            table_subjects: set, archived_labels: set):
    """治理阶段链收敛：活跃类里"父类零实例 + 非表格主体 + 唯一子类"→ 并入子类。

    返回 (collapsed_rows, keep_after, archived_after)。仅改 schema 清单与
    object_properties 的 domain/range；节点由 govern_schema 统一置 rejected。
    """
    classes = [c for c in (schema.get("classes") or [])
               if isinstance(c, dict) and c.get("label")]
    ops = [o for o in (schema.get("object_properties") or []) if isinstance(o, dict)]
    by_label = {str(c["label"]): c for c in classes}
    keep_after = set(keep)
    archived_after = set(archived_labels)
    collapsed: list[dict] = []
    for _round in range(12):
        children: dict[str, list[str]] = {}
        for c in classes:
            label = str(c["label"])
            if label not in keep_after:
                continue
            ps = c.get("parent_classes") or ([c["parent"]] if c.get("parent") else [])
            for p in ps:
                p = str(p or "")
                if p and p != label and p in keep_after and p in by_label:
                    children.setdefault(p, []).append(label)
        candidates = [p for p, ch in children.items() if len(set(ch)) == 1]
        changed = False
        for p in candidates:
            child = sorted(set(children[p]))[0]
            if int(used.get(p, 0) or 0) > 0:
                continue
            if p in table_subjects:
                continue
            P, C = by_label.get(p), by_label.get(child)
            if not P or not C:
                continue
            ps = P.get("parent_classes") or ([P["parent"]] if P.get("parent") else [])
            cps = C.get("parent_classes") or ([C["parent"]] if C.get("parent") else [])
            C["parent_classes"] = sorted({str(x) for x in cps if str(x) != p}
                                         | {str(x) for x in ps if str(x) != child})
            C.pop("parent", None)
            aliases = list(C.get("aliases") or [])
            for a in [p] + list(P.get("aliases") or []):
                if a and a not in aliases:
                    aliases.append(a)
            if aliases:
                C["aliases"] = aliases
            if not str(C.get("definition") or "").strip() and P.get("definition"):
                C["definition"] = P["definition"]
            cprops = list(C.get("properties") or [])
            names = {str(x.get("name")) for x in cprops if isinstance(x, dict)}
            for prop in P.get("properties") or []:
                if isinstance(prop, dict) and str(prop.get("name")) not in names:
                    cprops.append(prop)
            C["properties"] = cprops
            classes.remove(P)
            by_label.pop(p, None)
            for op in ops:
                for side in ("domain", "range"):
                    if str(op.get(side) or "") == p:
                        op[side] = child
            keep_after.discard(p)
            archived_after.discard(p)
            collapsed.append({"collapsed_parent": p, "into": child})
            changed = True
        if not changed:
            break
    if collapsed:
        schema["collapsed_classes"] = list(schema.get("collapsed_classes") or []) + collapsed
        schema["classes"] = [c for c in classes
                             if str(c.get("label")) not in {x["collapsed_parent"] for x in collapsed}]
    return collapsed, keep_after, archived_after


def govern_schema(project_id: int, db: Session, apply: bool = True) -> dict:
    # 索引对账会用 raw UPDATE 改 graph_data；同一 session 的 identity map 可能还是旧值，
    # 不刷新会把刚补的多类边/节点覆盖掉。
    db.expire_all()
    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        return {"error": "project_not_found"}
    gd = copy.deepcopy(proj.graph_data) if isinstance(proj.graph_data, dict) else {}
    schema = gd.get("schema") if isinstance(gd.get("schema"), dict) else {}
    classes = [c for c in schema.get("classes") or [] if isinstance(c, dict)]
    labels = {str(c.get("label")) for c in classes if c.get("label")}
    parents = {str(c.get("label")): {str(p) for p in (c.get("parent_classes") or []) if p}
               for c in classes if c.get("label")}

    from app.services.class_membership import class_distribution

    dist = class_distribution(db, project_id)
    used = set(dist.keys())
    ops = [o for o in schema.get("object_properties") or [] if isinstance(o, dict)]
    dom = {str(o.get("domain")) for o in ops if o.get("domain") in labels}
    rng = {str(o.get("range")) for o in ops if o.get("range") in labels}
    keep = _ancestor_closure(used | dom | rng, parents, labels)
    archived = [c for c in classes if str(c.get("label")) not in keep]
    # 幂等恢复：如果 classes 已被裁剪过，archived_classes 可能为空；从类节点
    # 重建归档定义（属性/父子边仍在行表），避免治理第二次运行把归档清单覆盖没。
    all_class_labels = {str(e.label) for e in
                        db.query(Entity).filter(Entity.project_id == project_id,
                                                Entity.is_class_node.is_(True)).all()}
    existing_archived = [c for c in (schema.get("archived_classes") or [])
                         if isinstance(c, dict)]
    archived_labels = {str(c.get("label")) for c in archived}
    archived_labels |= {str(c.get("label")) for c in existing_archived}
    archived_labels |= (all_class_labels - labels)
    class_nodes = (db.query(Entity)
                   .filter(Entity.project_id == project_id,
                           Entity.is_class_node.is_(True),
                           Entity.label.in_(archived_labels or {""}))
                   .all())
    node_by_label = {e.label: e for e in class_nodes}
    for label in archived_labels:
        if any(str(c.get("label")) == label for c in existing_archived):
            continue
        node = node_by_label.get(label)
        if node is None:
            continue
        parents = {str(r[0]) for r in (db.query(Entity.label)
                                        .join(Relation, Relation.object_id == Entity.id)
                                        .filter(Relation.project_id == project_id,
                                                Relation.subject_id == node.id,
                                                Relation.predicate == "subclass_of").all())}
        existing_archived.append({
            "label": label,
            "definition": "",
            "parent_classes": sorted(parents),
            "aliases": [],
            "properties": [{"name": k, "data_type": str(v or "string")}
                           for k, v in (node.props or {}).items()],
            "archive_reason": "zero_instances_and_no_relation_reference",
            "archived_at": datetime.utcnow().isoformat(timespec="seconds"),
        })
    archived = existing_archived

    # 2026-11-30：治理阶段链收敛（归档后仍"单子类"的活跃父类 → 并入唯一子类）
    table_subjects = {str(m.get("subject_class")) for m in
                      (schema.get("structure_maps") or [])
                      if isinstance(m, dict) and m.get("subject_class")}
    collapsed_rows, keep, archived_labels_after = _collapse_active_chains(
        schema, keep, dist, table_subjects,
        {str(c.get("label")) for c in archived})
    if collapsed_rows:
        _collapsed_parents = {x["collapsed_parent"] for x in collapsed_rows}
        archived = [c for c in archived if str(c.get("label")) not in _collapsed_parents]
        archived_labels = archived_labels_after

    stats = {
        "classes_before": len(classes),
        "classes_after": len(keep),
        "archived": len(archived),
        "collapsed_chains": len(collapsed_rows),
        "instance_classes": len(used),
        "relation_referenced": len(dom | rng),
    }
    if not apply:
        return {**stats, "archived_labels": [c.get("label") for c in archived]}

    # 定义归档（不丢） + 图谱节点/类间边隐藏（rejected，可恢复）
    collapsed_parents = {x["collapsed_parent"] for x in collapsed_rows}
    collapsed_into = {x["collapsed_parent"]: x["into"] for x in collapsed_rows}
    archived_rows = []
    for c in archived:
        row = dict(c)
        row["archive_reason"] = "zero_instances_and_no_relation_reference"
        row["archived_at"] = datetime.utcnow().isoformat(timespec="seconds")
        archived_rows.append(row)
    schema["archived_classes"] = archived_rows
    # 关键：schema.classes 保留全量（含归档类），否则下次构建 skip schema 后
    # 实例抽取只看到 143 类，会把接口索引行误归到泛化「接口」类（实测 1759/151
    # 回退）。归档只影响图谱/结果页的“有效类”展示；抽取仍用完整骨架。
    # 链收敛的父类已被并入子类（定义迁移），不再保留。
    full_classes = [c for c in classes
                    if str(c.get("label")) in labels
                    and str(c.get("label")) not in collapsed_parents]
    for c in archived:
        if str(c.get("label")) not in {str(x.get("label")) for x in full_classes}:
            full_classes.append(c)
    schema["classes"] = full_classes
    schema["quality"] = {
        **stats,
        "active_classes": len(keep),
        "policy": "keep_instance_or_relation_supported_classes",
        "archived_kept_in_schema": True,
    }
    # 链收敛同步到画布：移除被并父类节点，重映射 TBox 边端点，补 子类→祖父 层级边
    if collapsed_rows:
        _class_ids = {str((n.get("data") or {}).get("label")): str(n.get("id"))
                      for n in gd.get("nodes") or []
                      if str((n.get("data") or {}).get("type")) in ("owl:Class", "Class")}
        gd["nodes"] = [n for n in gd.get("nodes") or []
                       if str((n.get("data") or {}).get("label")) not in collapsed_parents]
        _kept_edges = []
        for e in gd.get("edges") or []:
            d = e.get("data") or {}
            dom, rng = str(d.get("domain") or ""), str(d.get("range") or "")
            if str(d.get("relation")) == "subclass_of" and dom in collapsed_parents:
                continue  # 父类自身的层级边随节点移除
            if dom in collapsed_parents:
                d["domain"] = collapsed_into[dom]
            if rng in collapsed_parents:
                d["range"] = collapsed_into[rng]
            _kept_edges.append(e)
        _by_label = {str(c.get("label")): c for c in schema.get("classes") or []
                     if isinstance(c, dict) and c.get("label")}
        _existing = {(str((e.get("data") or {}).get("domain")),
                      str((e.get("data") or {}).get("range")))
                     for e in _kept_edges
                     if str((e.get("data") or {}).get("relation")) == "subclass_of"}
        for _parent, _child in collapsed_into.items():
            _cid = _class_ids.get(_child)
            _c = _by_label.get(_child) or {}
            for _gp in _c.get("parent_classes") or []:
                _gid = _class_ids.get(str(_gp))
                if not _cid or not _gid or _cid == _gid or (_child, str(_gp)) in _existing:
                    continue
                _kept_edges.append({
                    "id": f"esub_g{len(_kept_edges)}", "source": _cid, "target": _gid,
                    "type": "smoothstep", "label": "subClassOf",
                    "data": {"label": "subClassOf", "relation": "subclass_of",
                             "type": "Hierarchy", "domain": _child, "range": str(_gp)}})
                _existing.add((_child, str(_gp)))
        gd["edges"] = _kept_edges
    gd["schema"] = schema
    # 直接 UPDATE blob，不走 ORM 脏检查：graph_data 的 after_flush 监听器会全量
    # 重建行表（删除关系再按 blob 重建），会把刚补的多类 instance_of 边冲掉。
    # 治理只改 schema 清单，行表/关系状态由下面显式更新，不需要整图重投影。
    db.execute(update(Project).where(Project.id == project_id).values(graph_data=gd))

    cls_ids = []
    for label in [c.get("label") for c in archived]:
        rows = (db.query(Entity)
                .filter(Entity.project_id == project_id,
                        Entity.is_class_node.is_(True),
                        Entity.label == label).all())
        for e in rows:
            e.status = "rejected"
            props = dict(e.props or {})
            props["archived"] = True
            props["archive_reason"] = "zero_instances_and_no_relation_reference"
            e.props = props
            cls_ids.append(e.id)
    # 链收敛的父类节点：隐藏（定义已迁移到子类），关系一并 rejected
    for label, into in collapsed_into.items():
        rows = (db.query(Entity)
                .filter(Entity.project_id == project_id,
                        Entity.is_class_node.is_(True),
                        Entity.label == label).all())
        for e in rows:
            e.status = "rejected"
            props = dict(e.props or {})
            props["collapsed"] = True
            props["collapsed_into"] = into
            e.props = props
            cls_ids.append(e.id)
    if cls_ids:
        (db.query(Relation)
         .filter(Relation.project_id == project_id,
                 (Relation.subject_id.in_(cls_ids)) | (Relation.object_id.in_(cls_ids)))
         .update({"status": "rejected"}, synchronize_session=False))
    db.commit()
    return {**stats, "archived_labels": [c.get("label") for c in archived]}


__all__ = ["govern_schema"]
