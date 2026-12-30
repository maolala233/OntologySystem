# app/services/review_service.py - 审核队列状态机与裁决落地（docs/design/04 §7.2 / 03 §10，M3-6）
# pending ──claim──▶ claimed ──decide──▶ approved | rejected | edited
# 裁决落地即业务：entity_merge.approve→合并执行；new_class.approve→TBox 回写；
# conflict_*/low_confidence_*/missing_evidence.approve→留痕关闭。
# 每次裁决写 audit_logs(review.decide) + outbox 事件（消费链 M4 接线）。
from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.services.audit_service import log_action, put_outbox

# 裁决动作
ACTIONS = ("approve", "reject", "edit")
# 发布门禁口径（04 §10）：pending/claimed 的 critical/high 阻断发布
PUBLISH_BLOCKING_STATUSES = ("pending", "claimed")
PUBLISH_BLOCKING_PRIORITIES = ("critical", "high")


class ReviewStateError(Exception):
    """状态机违例（错误码层转 409）。"""

    def __init__(self, msg: str, code: str = "INVALID_REVIEW_STATE"):
        super().__init__(msg)
        self.code = code


def claim_item(item, user, db: Session):
    """认领 pending→claimed（防重复裁决：他人已认领→409 ALREADY_CLAIMED）。"""
    if item.status != "pending":
        raise ReviewStateError(
            f"仅 pending 可认领（当前 {item.status}）",
            code="ALREADY_CLAIMED" if item.status == "claimed" else "INVALID_REVIEW_STATE")
    item.status = "claimed"
    item.assigned_to = user.id
    db.commit()
    return item


def decide_item(item, user, action: str, edited_payload: dict | None = None,
                note: str | None = None, db: Session = None, ip: str | None = None) -> dict:
    """裁决（04 §7.2）：pending/claimed → approved|rejected|edited，并落地对应业务。"""
    if action not in ACTIONS:
        raise ReviewStateError(f"action 取值限 {ACTIONS}", code="INVALID_ACTION")
    if (item.payload or {}).get("cq_repair"):
        db.refresh(item, with_for_update=True)
        if action == "edit" or edited_payload:
            raise ReviewStateError("补抽候选须按原文批准或拒绝，不能修改证据")
    if item.status not in ("pending", "claimed"):
        raise ReviewStateError(f"终态不可再裁决（当前 {item.status}）")
    if item.status == "claimed" and item.assigned_to not in (None, user.id):
        raise ReviewStateError("已被他人认领", code="ALREADY_CLAIMED")

    effect: dict[str, Any] = {}
    payload = item.payload or {}
    if action == "edit" and edited_payload:
        payload = edited_payload
        item.payload = edited_payload
    elif action == "approve" and edited_payload:
        # approve 可携带人工选择项（如 conflict_type 的 chosen_class），与原 payload 合并后落地
        payload = {**(item.payload or {}), **edited_payload}
    if action == "approve":
        effect = _apply_approval(item, user, payload, db)

    item.status = {"approve": "approved", "reject": "rejected", "edit": "edited"}[action]
    item.decided_by = user.id
    item.decided_at = item.decided_at or datetime.datetime.utcnow()
    if note:
        item.result_ref = {**(item.result_ref or {}), "note": note}
    put_outbox(db, "project", item.project_id,
               f"review.{action}",
               {"review_id": item.id, "item_type": item.item_type,
                "decided_by": user.id, "effect": effect})
    log_action(db, user.id, f"review.{action}", "review_item", item.id,
               {"item_type": item.item_type, "project_id": item.project_id,
                "effect": effect, "note": note}, ip=ip)
    if not (item.item_type == "axiom_suggestion" and db.info.get("axiom_batch")):
        db.commit()
    return {"id": item.id, "status": item.status, "effect": effect}


def _apply_approval(item, user, payload: dict, db: Session) -> dict:
    """approve 的业务落地（按 item_type 分派）。"""
    kind = item.item_type
    if (item.payload or {}).get("cq_repair"):
        from app.services.cq_repair import approve_repair
        return approve_repair(db, item)
    if kind == "entity_merge":
        return _approve_entity_merge(item, user, payload, db)
    if kind == "new_class":
        return _approve_new_class(item, user, payload, db)
    if kind == "new_predicate":
        return _approve_new_predicate(item, user, payload, db)
    if kind == "conflict_type":
        return _approve_conflict_type(item, user, payload, db)
    if kind == "axiom_suggestion":
        return _approve_axiom_suggestion(item, user, payload, db)
    if kind == "cq_suggestion":
        return _approve_cq_suggestion(item, user, payload, db)
    if kind == "schema_match_suggestion":
        return _approve_schema_match(item, user, payload, db)
    if kind == "schema_change":
        return _approve_schema_change(item, user, payload, db)
    # conflict_value/conflict_relationship / low_confidence_* / missing_evidence：
    # approve 即"确认收录/以现状为准"，留痕关闭（effect 用人话，前端 toast 直接展示）
    confirmed = (payload.get("label") or payload.get("entity_label")
                 or (f"{payload.get('subject_label')}-{payload.get('predicate')}"
                     f"->{payload.get('object_label')}" if payload.get('subject_label') else None)
                 or kind)
    return {"confirmed": confirmed}


def _approve_conflict_type(item, user, payload: dict, db: Session) -> dict:
    """类型冲突裁决：人工选定正确类别 → 回写画布节点 class_label + rdf:type 边。

    行表（entities/relations/provenance）由 graph_data 双写监听器自动重建。
    未选择类别（chosen_class 缺失，如批量通过）时退化为留痕关闭。
    """
    from sqlalchemy.orm.attributes import flag_modified

    from app.infrastructure.database import Project

    chosen = str(payload.get("chosen_class") or "").strip()
    sources = payload.get("sources") or []
    if not chosen or not sources:
        return {"closed": "conflict_type"}
    proj = db.query(Project).filter(Project.id == item.project_id).first()
    if proj is None:
        return {"skipped": "项目不存在"}
    gd = proj.graph_data or {}
    nodes = gd.get("nodes") or []

    # sources 的 uri 尾段即画布节点 id：urn:onto:{pid}:entity/{canvas_id}
    by_canvas: dict[str, dict] = {}
    for s in sources:
        uri = str(s.get("uri") or "")
        cid = uri.rsplit(":entity/", 1)[-1] if ":entity/" in uri else ""
        if cid:
            by_canvas[cid] = s

    reclassified = 0
    for n in nodes:
        s = by_canvas.get(str(n.get("id")))
        if s and str(s.get("class") or "") != chosen:
            data = n.get("data") or {}
            data["class_label"] = chosen
            n["data"] = data
            reclassified += 1

    # rdf:type 边跟随新类别（目标类节点按 label 匹配，兼容 owl:Class/Class 两种历史取值）
    class_node = next((n for n in nodes
                       if str((n.get("data") or {}).get("label") or "") == chosen
                       and (n.get("data") or {}).get("type") in ("owl:Class", "Class")), None)
    retyped = 0
    if class_node is not None:
        for e in gd.get("edges") or []:
            d = e.get("data") or {}
            s = by_canvas.get(str(e.get("source")))
            if s and str(s.get("class") or "") != chosen and d.get("relation") == "instance_of":
                e["target"] = class_node.get("id")
                d["label"] = "rdf:type"
                retyped += 1

    proj.graph_data = gd
    flag_modified(proj, "graph_data")
    db.flush()  # 监听器双写在 commit 时触发（decide_item 统一 commit）
    return {"reclassified": reclassified, "retyped_edges": retyped, "chosen_class": chosen}


def _resolve_cluster_by_labels(db: Session, project_id: int, cluster: dict) -> tuple | None:
    """按聚类成员标签解析现存实体 id（id 悬空时的回退；同类分组取覆盖最多者）。"""
    from app.infrastructure.database import Entity

    labels = [str(x) for x in (cluster.get("member_labels") or []) if str(x)]
    canonical_label = str(cluster.get("canonical_label") or "").strip()
    if not labels:
        return None
    rows = (db.query(Entity)
            .filter(Entity.project_id == project_id,
                    Entity.label.in_(labels),
                    Entity.is_class_node.is_(False),
                    Entity.status != "merged").all())
    if not rows:
        return None
    # 同名标签可能落在多个类下：取覆盖标签数最多的类分组
    by_class: dict[str, list] = {}
    for r in rows:
        by_class.setdefault(r.class_label or "", []).append(r)
    best_class, members = max(by_class.items(), key=lambda kv: len({x.label for x in kv[1]}))
    got_labels = {r.label for r in members}
    canonical = (next((r for r in members if r.label == canonical_label), None)
                 or members[0])
    dups = [r.id for r in members
            if r.id != canonical.id and r.label in got_labels]
    if not dups:
        return None
    return canonical.id, dups


def rebind_merge_cluster(db: Session, project_id: int, payload: dict) -> dict | None:
    """把待审聚类的实体 id 重新绑定到当前行表（id 随 graph_data 重建会全部变化）。

    消解在**同一事务**里先建审核项、再回写 blob：blob 监听器删重建 entities，
    审核项里的 member_ids/canonical_id 立即悬空。若直接判「过期合并」跳过，
    AI 永远没机会裁决（项目 386 实测：22 组候选全部 stale）。
    这里按 (label, class) 重新解析成员；同名不同记录（如两个「李继勇」）靠
    member_classes 区分，找不到完整成员则返回 None 保持原样（交由调用方判过期）。
    """
    from app.infrastructure.database import Entity

    cluster = (payload or {}).get("cluster")
    if not isinstance(cluster, dict):
        return None
    labels = [str(x) for x in (cluster.get("member_labels") or []) if str(x)]
    if len(labels) < 2:
        return None
    rows = (db.query(Entity)
            .filter(Entity.project_id == project_id,
                    Entity.label.in_(labels),
                    Entity.is_class_node.is_(False),
                    Entity.status != "merged").all())
    if not rows:
        return None

    by_pair: dict[tuple[str, str], list] = {}
    by_label: dict[str, list] = {}
    for r in rows:
        by_pair.setdefault((r.label, r.class_label or ""), []).append(r)
        by_label.setdefault(r.label, []).append(r)

    pairs = [(str(m.get("label")), str(m.get("class") or ""))
             for m in (payload.get("member_classes") or []) if isinstance(m, dict)]
    if len(pairs) < len(labels):
        pairs = [(lbl, str(cluster.get("class_label") or "")) for lbl in labels]

    used: set[int] = set()
    members: list = []
    for lbl, cl in pairs:
        cand = [r for r in by_pair.get((lbl, cl), []) if r.id not in used]
        if not cand:  # 类名漂移时退回同名（仍要求未被占用）
            cand = [r for r in by_label.get(lbl, []) if r.id not in used]
        if not cand:
            continue
        members.append(cand[0])
        used.add(cand[0].id)
    if len(members) < 2:
        return None

    canonical_label = str(cluster.get("canonical_label") or "")
    canonical = (next((r for r in members if r.label == canonical_label), None)
                 or members[0])
    ordered = [canonical] + [r for r in members if r.id != canonical.id]

    new_cluster = dict(cluster)
    new_cluster["member_ids"] = [r.id for r in ordered]
    new_cluster["member_labels"] = [r.label for r in ordered]
    new_cluster["canonical_id"] = canonical.id
    new_cluster["canonical_label"] = canonical.label
    return {
        **payload,
        "cluster": new_cluster,
        "member_classes": [{"label": r.label, "class": r.class_label}
                           for r in ordered],
        "suggested_action": {"action": "merge", "canonical_id": canonical.id,
                             "duplicate_ids": [r.id for r in ordered
                                               if r.id != canonical.id]},
    }


def _approve_entity_merge(item, user, payload: dict, db: Session) -> dict:
    """合并执行（可逆，merge_entities 自带留痕）+ **画布同步**：
    行表合并（merge_entities）与 blob 更新（删重复节点/边重挂/别名与属性并入规范节点）
    同时落地——画布与行表同源一致，重抽也不回拆（human_edited/merged 保留逻辑双保险）。"""
    from sqlalchemy.orm.attributes import flag_modified

    from app.adapters.resolution import merge_entities
    from app.infrastructure.database import Entity, Project

    ref = item.result_ref or payload or {}
    # payload 三种来源形态：merge_entities 留痕（顶层 canonical_id）、
    # 消解聚类待审（{"cluster": {...}}，含 similarity）、前端裁决补传 edited_payload。
    # 不取 cluster 兜底会让聚类项 approve 只留痕不落地（人工批量通过同型项同病）。
    cluster = payload.get("cluster") or {}
    # 行表 id 随 blob 重建全部换新（消解自身的 blob 回写就会触发）：先按
    # (label, class) 重新绑定，避免整批候选被误判为「过期合并」而放弃裁决。
    if cluster.get("member_labels"):
        _rebound = rebind_merge_cluster(db, item.project_id, payload)
        if _rebound is not None:
            payload = _rebound
            cluster = payload["cluster"]
    canonical_id = (ref.get("canonical_id") or payload.get("canonical_id")
                    or cluster.get("canonical_id"))
    duplicate_ids = (ref.get("merged_ids") or payload.get("duplicate_ids")
                     or [i for i in (cluster.get("member_ids") or [])
                         if canonical_id is not None and int(i) != int(canonical_id)])

    # id 失效回退：graph_data 每次写入触发行表监听器删重建（实体 id 全换），
    # 待审聚类项里的 id 可能已悬空——按成员标签重新解析（项目 245 实测）
    if canonical_id is not None:
        live = db.query(Entity).filter(Entity.id == int(canonical_id)).first()
        if live is None:
            resolved = _resolve_cluster_by_labels(db, item.project_id, cluster)
            if resolved is None:
                return {"skipped": "聚类成员实体已不存在（重抽后丢失），无法执行合并"}
            canonical_id, duplicate_ids = resolved
    if not canonical_id or not duplicate_ids:
        return {"skipped": "payload 缺 canonical_id/duplicate_ids"}
    # 重复 id 也可能已被行表重建淘汰（canonical 还在、dups 悬空）——直接
    # merge_entities 会抛 "Instance has been deleted" 打挂整个核检阶段（2026-12-03 实测）
    _dup_ids = [int(i) for i in duplicate_ids if int(i) != int(canonical_id)]
    _live_dup = {int(r[0]) for r in
                 db.query(Entity.id).filter(Entity.id.in_(_dup_ids or [-1])).all()}
    _dup_ids = [i for i in _dup_ids if i in _live_dup]
    # 只差数字/IP 的是不同节点（redis1/redis2、不同管理 IP），即便上游误判也不合并
    try:
        from app.adapters.resolution import _differs_only_by_numbers

        _canon_label = str((canonical_row.label if (canonical_row := db.query(Entity)
                           .filter(Entity.id == int(canonical_id)).first()) else "") or "")
        if _canon_label and _dup_ids:
            _dup_rows = (db.query(Entity)
                         .filter(Entity.id.in_(_dup_ids)).all())
            _dup_ids = [d.id for d in _dup_rows
                        if not _differs_only_by_numbers(_canon_label, d.label)]
    except Exception:  # noqa: BLE001 —— 守卫失败不阻断
        pass
    if not _dup_ids:
        return {"skipped": "重复实体仅编号/IP 不同，属于不同对象，跳过合并"}
    if not _dup_ids:
        return {"skipped": "重复实体已不存在（重抽后丢失），跳过合并"}
    res = merge_entities(int(canonical_id), _dup_ids, db=db)

    # ── 画布同步（blob 为准）：行表合并的镜像操作 ──
    try:
        proj = db.query(Project).filter(Project.id == item.project_id).first()
        if proj is not None:
            canon_row = db.query(Entity).filter(Entity.id == int(canonical_id)).first()
            dup_rows = (db.query(Entity)
                        .filter(Entity.id.in_([int(i) for i in duplicate_ids
                                               if int(i) != int(canonical_id)]))
                        .all())
            if canon_row is not None and dup_rows:
                gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
                nodes = gd.get("nodes") or []
                dup_canvas_ids = {str((r.uri or "").rsplit(":entity/", 1)[-1])
                                  for r in dup_rows if (r.uri or "").rsplit(":entity/", 1)[-1]}
                dup_labels = {r.label for r in dup_rows}
                # 规范节点：uri 尾段匹配（label 可能已被人工改过，不能按 label 找）
                canon_canvas = next((n for n in nodes
                                     if str(n.get("id")) == str(
                                         (canon_row.uri or "").rsplit(":entity/", 1)[-1])), None)
                if canon_canvas is not None:
                    cd = canon_canvas.get("data") or {}
                    # 别名 + 属性并入（行表 merge_entities 的镜像）
                    aliases = list(cd.get("aliases") or [])
                    for lbl in dup_labels:
                        if lbl and lbl != cd.get("label") and lbl not in aliases:
                            aliases.append(lbl)
                    cd["aliases"] = aliases
                    props = dict(cd.get("properties") or {})
                    for r in dup_rows:
                        for k, v in (r.props or {}).items():
                            if k not in props or props[k] in (None, ""):
                                props[k] = v
                    cd["properties"] = props
                    canon_canvas["data"] = cd
                    # 删重复节点；其边重挂到规范节点
                    kept_nodes = [n for n in nodes if str(n.get("id")) not in dup_canvas_ids]
                    remap = {cid: str(canon_canvas.get("id")) for cid in dup_canvas_ids}
                    seen_edges: set[tuple[str, str, str]] = set()
                    new_edges: list[dict] = []
                    for e in gd.get("edges") or []:
                        s = remap.get(str(e.get("source")), str(e.get("source")))
                        t = remap.get(str(e.get("target")), str(e.get("target")))
                        d = e.get("data") if isinstance(e.get("data"), dict) else {}
                        key = (s, str(d.get("relation") or d.get("label") or ""), t)
                        if key in seen_edges or s == t:
                            continue
                        seen_edges.add(key)
                        e["source"], e["target"] = s, t
                        new_edges.append(e)
                    gd["nodes"] = kept_nodes
                    gd["edges"] = new_edges
                    proj.graph_data = gd
                    flag_modified(proj, "graph_data")
    except Exception:  # noqa: BLE001 —— 画布同步失败不影响行表合并结果
        pass
    return {"merged": len(res.merged_ids), "relations_migrated": res.relations_migrated}


def _approve_new_class(item, user, payload: dict, db: Session) -> dict:
    """类回写 TBox（03 §10：新类批准 → 落 graph_data.schema + 画布节点）。

    B9：批准时把抽取时的 chunk 证据固化为 TBox 锚点（schema 类 evidence 字段），
    供证据闭合发布检查（悬空阻断）与画布/审核界面证据视图。
    merge_into_class（coa grounding 裁决）：人判定新类型实为已有类的同一概念 →
    不建新类，把该 label 作为别名并入目标类，并重分类已标注为该 label 的实例。
    """
    from sqlalchemy.orm.attributes import flag_modified

    from app.infrastructure.database import Project

    label = payload.get("label") or ""
    if not label:
        return {"skipped": "payload 缺 label"}
    proj = db.query(Project).filter(Project.id == item.project_id).first()
    if proj is None:
        return {"skipped": "项目不存在"}
    gd = proj.graph_data or {}
    gd.setdefault("schema", {}).setdefault("classes", [])
    gd["schema"].setdefault("object_properties", [])
    existing = {c.get("label") for c in gd["schema"]["classes"]}

    merge_into = str(payload.get("merge_into_class") or "").strip()
    if merge_into and merge_into != label and merge_into in existing:
        # 1) schema：label 并入目标类别名
        for c in gd["schema"]["classes"]:
            if c.get("label") == merge_into:
                aliases = list(c.get("aliases") or [])
                if label not in aliases:
                    aliases.append(label)
                c["aliases"] = aliases
                break
        # 2) 画布：该 label 的实例重分类 + type 边重挂 + human_edited 标记
        nodes = gd.setdefault("nodes", [])
        target_node = next((n for n in nodes
                            if str((n.get("data") or {}).get("label") or "") == merge_into
                            and (n.get("data") or {}).get("type") in ("owl:Class", "Class")), None)
        reclassified = 0
        for n in nodes:
            d = n.get("data") or {}
            if d.get("type") in ("owl:Class", "Class") or d.get("class_label") != label:
                continue
            d["class_label"] = merge_into
            d["human_edited"] = True
            n["data"] = d
            reclassified += 1
        retyped = 0
        if target_node is not None:
            for e in gd.get("edges") or []:
                src_node = next((x for x in nodes if str(x.get("id")) == str(e.get("source"))), None)
                if src_node is None:
                    continue
                sd = src_node.get("data") or {}
                if (sd.get("class_label") == merge_into
                        and str((e.get("data") or {}).get("relation") or "") == "instance_of"
                        and str(e.get("target")) != str(target_node.get("id"))):
                    e["target"] = target_node.get("id")
                    retyped += 1
        proj.graph_data = gd
        flag_modified(proj, "graph_data")
        db.flush()
        return {"merged_into": merge_into, "reclassified": reclassified, "retyped_edges": retyped}

    if label not in existing:
        anchor = _evidence_anchor(db, item.project_id,
                                  payload.get("chunk_indices") or [], label)
        entry = {
            "label": label,
            "definition": payload.get("definition") or f"审核通过的实例新类型（{label}）",
            "properties": [], "parent": None, "aliases": []}
        if anchor:
            entry["evidence"] = anchor
        gd["schema"]["classes"].append(entry)
        nodes = gd.setdefault("nodes", [])
        ids = {n.get("id") for n in nodes}
        node_id = f"class_{abs(hash(label)) % (10 ** 12):012d}"
        while node_id in ids:  # 碰撞兜底
            node_id += "x"
        node_data: dict = {"label": label, "type": "Class", "approved_from": "new_class"}
        if anchor:
            node_data["source_document_id"] = anchor["source_document_id"]
            node_data["source_chunk_no"] = anchor["source_chunk_no"]
            node_data["source_quote"] = anchor.get("quote") or ""
            if "char_start" in anchor:
                node_data["source_char_start"] = anchor["char_start"]
                node_data["source_char_end"] = anchor["char_end"]
        nodes.append({"id": node_id, "type": "default", "position": {"x": 0, "y": 0},
                      "data": node_data,
                      "style": {"background": "#eff6ff", "border": "2px solid #3b82f6"}})
    proj.graph_data = gd
    flag_modified(proj, "graph_data")
    db.flush()  # 监听器双写在 commit 时触发（decide_item 统一 commit）
    return {"class_upserted": label}


def _approve_new_predicate(item, user, payload: dict, db: Session) -> dict:
    """谓词回写 TBox（O1-B3：新关系批准 → 落 graph_data.schema.object_properties）。

    payload 可带裁决时编辑的 domain/range（缺省 None，由用户后续在画布补全）；
    仅写 schema 权威键，画布边需两端类节点，由用户在画布上拖接。
    merge_into_predicate（coa grounding 裁决）：人判定新关系实为已有关系的同一概念 →
    不建新关系，画布上用该新关系连的实例边全部改判为已有关系。
    """
    from sqlalchemy.orm.attributes import flag_modified

    from app.infrastructure.database import Project

    label = str(payload.get("label") or "").strip()
    if not label:
        return {"skipped": "payload 缺 label"}
    proj = db.query(Project).filter(Project.id == item.project_id).first()
    if proj is None:
        return {"skipped": "项目不存在"}
    gd = proj.graph_data or {}
    gd.setdefault("schema", {}).setdefault("object_properties", [])
    existing = {str(op_.get("label") or "") for op_ in gd["schema"]["object_properties"]}

    merge_into = str(payload.get("merge_into_predicate") or "").strip()
    if merge_into and merge_into != label and merge_into in existing:
        retyped = 0
        for e in gd.get("edges") or []:
            d = e.get("data") if isinstance(e.get("data"), dict) else {}
            if str(d.get("relation") or d.get("label") or "") == label:
                d["relation"] = merge_into
                d["label"] = merge_into
                d["human_edited"] = True  # steward 优先：人工改判的关系重抽时保留
                e["data"] = d
                retyped += 1
        proj.graph_data = gd
        flag_modified(proj, "graph_data")
        db.flush()
        return {"merged_into": merge_into, "retyped_edges": retyped}

    if label not in existing:
        # B9：新谓词批准时固化 chunk 证据锚点（schema 级 evidence 字段）
        anchor = _evidence_anchor(db, item.project_id,
                                  payload.get("chunk_indices") or [], label)
        entry = {
            "label": label,
            "domain": payload.get("domain") or None,
            "range": payload.get("range") or None,
            "definition": payload.get("definition") or f"审核通过的实例新关系（{label}）",
        }
        if anchor:
            entry["evidence"] = anchor
        gd["schema"]["object_properties"].append(entry)
        proj.graph_data = gd
        flag_modified(proj, "graph_data")
        db.flush()  # 监听器双写在 commit 时触发（decide_item 统一 commit）
    return {"predicate_upserted": label}


def _evidence_anchor(db: Session, project_id: int, chunk_indices: list,
                     locate_text: str) -> dict | None:
    """B9：chunk 全量序号 → 证据锚点 {source_document_id, source_chunk_no, quote, char_*}。

    chunk_indices 是抽取时 enumerate 的全量序号（跨文档拼接序）；
    locate_text 在 chunk 原文中逐字定位（locate_quote），失败只落 chunk 定位不落字符区间。
    """
    from app.adapters.provenance import locate_quote
    from app.infrastructure.database import DocumentChunk, UploadedDocument

    idx = next((int(i) for i in (chunk_indices or []) if str(i).isdigit()), None)
    if idx is None or idx < 0:
        return None
    rows = (db.query(DocumentChunk, UploadedDocument.id)
            .join(UploadedDocument, DocumentChunk.document_id == UploadedDocument.id)
            .filter(UploadedDocument.project_id == project_id,
                    UploadedDocument.deleted_at.is_(None))
            .order_by(UploadedDocument.id, DocumentChunk.chunk_index).all())
    if idx >= len(rows):
        return None  # 悬空：抽取后文档被删，锚点不落（发布闭合检查会另行告警）
    chunk_row, doc_id = rows[idx]
    anchor = {"source_document_id": int(doc_id), "source_chunk_no": int(chunk_row.chunk_index)}
    text = str(chunk_row.text or "")
    pos = locate_quote(text, str(locate_text or "")) if locate_text else None
    if pos is not None:
        anchor["quote"] = text[pos[0]:pos[1]]
        anchor["char_start"], anchor["char_end"] = pos
    return anchor


def _approve_axiom_suggestion(item, user, payload: dict, db: Session) -> dict:
    """公理建议批准 → 写入画布公理（O2-B8 + O4-B18）。

    实际写入统一在 app/services/axiom_store.declare_axiom（审核批准、推理弹窗
    手工新增/编辑三条路径共用同一写入逻辑，单一事实源 = graph_data）。
    """
    from app.infrastructure.database import Project
    from app.services.axiom_store import declare_axiom

    proj = db.get(Project, item.project_id) if db.info.get("axiom_batch") else (
        db.query(Project).filter(Project.id == item.project_id).first())
    if proj is None:
        return {"skipped": "项目不存在"}
    # 人工批准（非 system:auto）留下 human_approved 标记，供统一规则引擎授权使用。
    if getattr(user, "username", "") != "system:auto" and getattr(user, "id", None) is not None:
        payload = {**payload, "human_approved": True}
        item.payload = payload
    return declare_axiom(db, proj, payload)


def _approve_cq_suggestion(item, user, payload: dict, db: Session) -> dict:
    """进化建议批准（O3-B16）→ suggested_cq 转正为 CompetencyQuestion 资产。

    B12 抽取前 guidance 注入 / 抽取后自动评测 / B14 门控 GT 均以该资产为输入。
    """
    from app.infrastructure.database import CompetencyQuestion

    question = str(payload.get("suggested_cq") or "").strip()
    if not question:
        return {"skipped": "建议 CQ 为空"}
    exists = (db.query(CompetencyQuestion)
              .filter(CompetencyQuestion.project_id == item.project_id,
                      CompetencyQuestion.enabled.is_(True))
              .all())
    if any(c.question.strip().lower() == question.lower() for c in exists):
        return {"skipped": "同名 CQ 已存在"}
    cq = CompetencyQuestion(project_id=item.project_id, question=question,
                            source="evolution", created_by=user.id,
                            sort_order=len(exists))
    db.add(cq)
    db.flush()
    return {"cq_created": cq.id}


def _approve_schema_change(item, user, payload: dict, db: Session) -> dict:
    """增量骨架演化裁决：modify 应用变更；remove 归档/移除（软删，可恢复）。

    payload 形状见 schema_evolution.evolution_review_items：
    {change: definition|parent|endpoints|remove, kind: class|relation,
     label, before, after, documents}
    """
    from sqlalchemy.orm.attributes import flag_modified

    from app.adapters.resolution import normalize_label
    from app.infrastructure.database import Project

    proj = db.query(Project).filter(Project.id == item.project_id).first()
    if proj is None:
        return {"skipped": "project_not_found"}
    gd = dict(proj.graph_data) if isinstance(proj.graph_data, dict) else {}
    schema = dict(gd.get("schema") or {})
    classes = list(schema.get("classes") or [])
    ops = list(schema.get("object_properties") or [])
    change = str(payload.get("change") or "")
    kind = str(payload.get("kind") or "")
    label = str(payload.get("label") or "")
    nlabel = normalize_label(label)
    now = datetime.datetime.utcnow().isoformat(timespec="seconds")
    effect: dict = {"schema_change": change, "kind": kind, "label": label}

    if change == "remove" and kind == "class":
        target = next((c for c in classes if normalize_label(c.get("label")) == nlabel), None)
        if target is None:
            return {"skipped": "class_not_found", **effect}
        archived = list(schema.get("archived_classes") or [])
        archived.append({**target, "archive_reason": "schema_evolution_removed",
                         "archived_at": now})
        schema["archived_classes"] = archived
        schema["classes"] = [c for c in classes
                             if normalize_label(c.get("label")) != nlabel]
        schema["object_properties"] = [
            o for o in ops
            if normalize_label(o.get("domain")) != nlabel
            and normalize_label(o.get("range")) != nlabel]
        node_ids = {str(n.get("id")) for n in gd.get("nodes") or []
                    if normalize_label((n.get("data") or {}).get("label")) == nlabel}
        gd["nodes"] = [n for n in gd.get("nodes") or []
                       if str(n.get("id")) not in node_ids]
        gd["edges"] = [e for e in gd.get("edges") or []
                       if str(e.get("source")) not in node_ids
                       and str(e.get("target")) not in node_ids]
        effect.update({"removed_class": label, "docs": payload.get("documents")})
    elif change == "remove" and kind == "relation":
        before = len(ops)
        schema["object_properties"] = [
            o for o in ops if normalize_label(o.get("label")) != nlabel]
        gd["edges"] = [e for e in gd.get("edges") or []
                       if normalize_label((e.get("data") or {}).get("relation")) != nlabel]
        effect.update({"removed_relations": before - len(schema["object_properties"])})
    elif kind == "class" and change in ("parent", "definition"):
        target = next((c for c in classes if normalize_label(c.get("label")) == nlabel), None)
        if target is None:
            return {"skipped": "class_not_found", **effect}
        if change == "definition":
            target["definition"] = str(payload.get("after") or "")
        else:
            after = payload.get("after") or []
            target["parent_classes"] = [str(x) for x in (after if isinstance(after, list) else [after]) if x]
            target.pop("parent", None)
        for n in gd.get("nodes") or []:
            d = n.get("data") or {}
            if normalize_label(d.get("label")) == nlabel:
                if change == "definition":
                    d["definition"] = target.get("definition")
                else:
                    d["parent_classes"] = target.get("parent_classes")
        effect.update({"applied": change, "after": payload.get("after")})
    elif kind == "relation" and change == "endpoints":
        target = next((o for o in ops if normalize_label(o.get("label")) == nlabel), None)
        if target is None:
            return {"skipped": "relation_not_found", **effect}
        after = payload.get("after") or {}
        target["domain"] = str(after.get("domain") or target.get("domain"))
        target["range"] = str(after.get("range") or target.get("range"))
        for e in gd.get("edges") or []:
            d = e.get("data") or {}
            if normalize_label(d.get("relation")) == nlabel:
                d["domain"] = target["domain"]
                d["range"] = target["range"]
        effect.update({"applied": "endpoints", "after": after})
    else:
        raise ReviewStateError(f"未知骨架演化类型: {change}/{kind}", code="INVALID_SCHEMA_CHANGE")

    schema["evolution_applied"] = list(schema.get("evolution_applied") or []) + [
        {"at": now, **effect, "review_id": item.id, "by": user.id}]
    gd["schema"] = schema
    proj.graph_data = gd
    flag_modified(proj, "graph_data")
    db.commit()
    return effect


def _approve_schema_match(item, user, payload: dict, db: Session) -> dict:
    """对齐建议批准（O3-B17）→ 导入类 label 注入目标类别名（match_class 即刻生效）。"""
    from app.services.ontology_match import apply_mapping

    return apply_mapping(db, _project_by_id(item.project_id, db), payload)


def _project_by_id(project_id: int, db: Session):
    from app.infrastructure.database import Project

    return db.query(Project).filter(Project.id == project_id).first()


def batch_decide(project_id: int, item_ids: list[int], action: str, user, db: Session,
                 note: str | None = None) -> dict:
    """批量裁决（04 §7.2）：同类型同动作 ≤50；entity_merge 批量仅 approve 且 similarity≥0.75。"""
    from app.infrastructure.database import ReviewItem

    if action not in ACTIONS:
        raise ReviewStateError(f"action 取值限 {ACTIONS}", code="INVALID_ACTION")
    if not item_ids or len(item_ids) > 50:
        raise ReviewStateError("批量裁决 1-50 条", code="BATCH_SIZE_INVALID")
    rows = (db.query(ReviewItem)
            .filter(ReviewItem.id.in_(item_ids),
                    ReviewItem.project_id == project_id).all())
    if len(rows) != len(set(item_ids)):
        raise ReviewStateError("存在不属于本项目的审核项", code="REVIEW_NOT_FOUND")
    types = {r.item_type for r in rows}
    if len(types) > 1:
        raise ReviewStateError("批量裁决要求同类型", code="BATCH_TYPE_MISMATCH")
    if rows[0].item_type == "entity_merge":
        if action != "approve":
            raise ReviewStateError("entity_merge 批量仅允许 approve", code="BATCH_ACTION_INVALID")
        for r in rows:
            sim = float((r.payload or {}).get("similarity") or 0)
            if sim < 0.75:
                raise ReviewStateError(
                    f"item#{r.id} similarity={sim} < 0.75 不允许批量合并",
                    code="BATCH_SIMILARITY_TOO_LOW")
    results = []
    for r in rows:
        results.append(decide_item(r, user, action, note=note, db=db))
    return {"batch": len(results),
            "approved": sum(1 for x in results if x["status"] == "approved"),
            "rejected": sum(1 for x in results if x["status"] == "rejected"),
            "edited": sum(1 for x in results if x["status"] == "edited")}


def publish_blockers(db: Session, project_id: int) -> list[dict]:
    """发布门禁（04 §10）：pending/claimed 的 critical/high 审核项。"""
    from app.infrastructure.database import ReviewItem

    rows = (db.query(ReviewItem)
            .filter(ReviewItem.project_id == project_id,
                    ReviewItem.status.in_(PUBLISH_BLOCKING_STATUSES),
                    ReviewItem.priority.in_(PUBLISH_BLOCKING_PRIORITIES)).all())
    return [{"id": r.id, "item_type": r.item_type, "priority": r.priority,
             "status": r.status, "reason": r.reason} for r in rows]


__all__ = [
    "ACTIONS", "ReviewStateError", "claim_item", "decide_item", "batch_decide",
    "publish_blockers",
]
