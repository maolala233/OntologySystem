# app/services/resolution_service.py - 消解/冲突业务编排（docs/design/04 §5/§6，M3-5）
# adapters 层保持纯函数；本服务层负责：行表装载、embedding 调用、review_items 物化去重。
# 被Celery 任务（extract 队列）与 API（merge/split/conflicts detect）共用。

from __future__ import annotations

from typing import Any, Optional

from sqlalchemy.orm import Session

from app.adapters.conflicts import ConflictType, detect_conflicts
from app.adapters.resolution import (
    AUTO_MERGE_THRESHOLD,
    MANUAL_REVIEW_THRESHOLD,
    normalize_label,
    detect_duplicates,
    merge_entities,
)
from app.core.logging import logger
from app.infrastructure.database import Entity, Project, Relation, ReviewItem

# 单次消解/冲突检测物化的审核项上限（防审核队列被一次大批次刷爆）
MAX_REVIEW_ITEMS_PER_TYPE = 50

_CONFLICT_ITEM_TYPE = {
    ConflictType.VALUE: "conflict_value",
    ConflictType.TYPE: "conflict_type",
    ConflictType.RELATIONSHIP: "conflict_relationship",
    ConflictType.TEMPORAL: "conflict_value",  # 04 §6：temporal 归入 conflict_value(kind=temporal)
    ConflictType.AXIOM: "conflict_axiom",     # 公理 2 期：TBox 公理违例转审核
    ConflictType.LOGICAL: "conflict_axiom",   # O2-B6：SHACL 违例与公理违例同一审核通道（kind=logical）
}


def load_active_entities(db: Session, project_id: int, scope: str = "all") -> list[Entity]:
    """参与消解的实体：非类节点、未合并；scope='class:X' 过滤单类。"""
    q = db.query(Entity).filter(
        Entity.project_id == project_id,
        Entity.is_class_node.is_(False),
        Entity.status != "merged",
    )
    if scope and scope.startswith("class:"):
        q = q.filter(Entity.class_label == scope.split(":", 1)[1])
    # Keep source records for explicitly keyed classes. A mapping joins them
    # without deleting source-specific properties, relations or citations.
    from app.adapters.object_identity import policies
    classes = db.query(Project.graph_data["schema"]["classes"]).filter(Project.id == project_id).scalar()
    keyed = policies({"classes": classes})
    if keyed:
        q = q.filter(~Entity.class_label.in_(list(keyed)))
    from app.adapters.object_identity import global_key
    # Globally identified records are joined by the project mapping, never destroyed.
    from app.services.graph_rows import entity_uri

    ids = db.query(Project.graph_data["identity_discovery"]["protected"]).filter(Project.id == project_id).scalar()
    protected = {entity_uri(project_id, i) for i in ids or []}
    return [row for row in q.all() if not global_key(row.props) and row.uri not in protected]


def _embeddings_fn(project_id: Optional[int] = None):
    """bge-m3 同步嵌入函数；provider 未配置/调用失败返回 None（消解退回拼音层）。"""
    try:
        from openai import OpenAI

        from app.adapters.provider import resolve_embedding
        from app.infrastructure.database import SessionLocal

        s = SessionLocal()
        try:
            resolved = resolve_embedding(project_id, db=s)
        finally:
            s.close()
        client = OpenAI(base_url=resolved.base_url, api_key=resolved.api_key or "EMPTY",
                        timeout=60)

        def _embed(texts: list[str]) -> list[list[float]]:
            # 耗时剖析：嵌入模型调用也计入 resolution 阶段（token 用量由端点返回）
            from app.services.pipeline_profiler import (
                begin_llm_call,
                finish_llm_call,
                note_llm_attempt,
                note_llm_response,
            )

            _scope = begin_llm_call(
                model=resolved.model_name, stream=False,
                system_prompt="", user_prompt="\n".join(texts),
                caller="resolution_service.embed")
            try:
                note_llm_attempt()
                resp = client.embeddings.create(input=texts, model=resolved.model_name)
                note_llm_response(resp)
                return [d.embedding for d in resp.data]
            finally:
                finish_llm_call(_scope)

        return _embed
    except Exception as e:  # noqa: BLE001 —— 向量层不可用不阻断消解
        logger.warning(f"[resolution] 向量层不可用，退回拼音层: {e}")
        return None


def _prop_key_merge(db: Session, project_id: int, ents: list) -> tuple[int, int]:
    """自然键合并层（外部 get_* 登记表思想的晚绑定版，2026-11-09 测试6）。

    同类实体共享同一唯一编码属性值（产品编码/接口编码/编号…）→ 确定性合并。
    跨文档场景：文档A按名称、文档B按编码提及同一对象（实测 P001 与 稳盈固收
    理财 props 全同却成两例）——相似度层（名称文本）对"名称↔编码"天然无能为力，
    编码属性是两文档共同背书的强证据。返回 (合并组数, 迁移关系数)。
    """
    import re as _re

    from app.adapters.shared_paths import conflicting_keys

    key_re = _re.compile(r"(编码|代码|编号)$")
    groups: dict[tuple[str, str], list] = {}
    for e in ents:
        props = e.props if isinstance(e.props, dict) else {}
        for k, v in props.items():
            if k and key_re.search(str(k)) and isinstance(v, (str, int, float)) \
                    and str(v).strip() and len(str(v).strip()) >= 2:
                groups.setdefault((e.class_label or "", f"{k}={str(v).strip()}"), []).append(e)
                break
    merged = migrated = 0
    specs: list[tuple[int, list[int]]] = []
    for _key, members in groups.items():
        if len(members) < 2 or conflicting_keys(m.props for m in members):
            continue
        if any(sum(bool(key_re.search(str(k))) for k in m.props) > 1 for m in members):
            continue
        # 规范实体：属性最丰富者优先（结构化文档产出的实体通常属性最全）
        members.sort(key=lambda e: (-len(e.props or {}), e.id))
        canon = members[0]
        rest = [m for m in members if m.id != canon.id]
        if not rest:
            continue
        res = merge_entities(canon.id, [m.id for m in rest], db=db)
        specs.append((canon.label, canon.class_label,
                      [(m.label, m.class_label) for m in rest]))
        merged += 1
        migrated += res.relations_migrated
    return merged, migrated, specs


def _class_family_subclass_edges(db: Session, project_id: int) -> tuple[int, list[tuple[str, str]]]:
    """类归一（346 修复，2026-11-18）：类名碎片化的确定性收编——类 B 的类名以
    类 A 的类名结尾（前端接口/BP接口/交互接口 之于 接口）且 A 更短 → B ⊑ A
    子类边落行表（SUBCLASS_OF，is_class_edge）。命名约定下"XX接口"必是接口的
    下位类；接口输入字段/接口输出项不以"接口"结尾，天然排除。只加边不删类
    不改名（零破坏、可逆；计数口径的运行时补偿在 QA 类族合并，此处补图结构）。
    返回新增边数和需要核对的全部类族关系。"""
    classes = db.query(Entity).filter(
        Entity.project_id == project_id,
        Entity.is_class_node.is_(True),
        Entity.status != "rejected",
    ).all()
    # 同名类节点取 id 最小者作代表（类节点自身也可能重复）
    repr_by_label: dict[str, Entity] = {}
    for c in classes:
        cur = repr_by_label.get(c.label)
        if cur is None or c.id < cur.id:
            repr_by_label[c.label] = c
    existing = {
        (r.subject_id, r.object_id)
        for r in db.query(Relation).filter(
            Relation.project_id == project_id,
            Relation.predicate == "SUBCLASS_OF",
        ).all()
    }
    added = 0
    pairs: list[tuple[str, str]] = []
    for label_a, a in repr_by_label.items():
        if len(label_a) < 2:
            continue
        for label_b, b in repr_by_label.items():
            if label_a == label_b or len(label_b) <= len(label_a):
                continue
            if not label_b.endswith(label_a):
                continue
            # A failed legacy write may have committed the row but not the canvas.
            pairs.append((label_b, label_a))
            if (b.id, a.id) in existing:
                continue
            db.add(Relation(project_id=project_id, subject_id=b.id,
                            predicate="SUBCLASS_OF", object_id=a.id,
                            is_class_edge=True, status="auto", confidence=0.9))
            existing.add((b.id, a.id))
            added += 1
    return added, pairs


def _sync_resolution_to_blob(db: Session, project_id: int,
                             subclass_pairs: list[tuple[str, str]],
                             merge_specs: list[tuple[str, str, list[tuple[str, str]]]] | None = None) -> int:
    """merge_specs：(canonical_label, canonical_class, [(dup_label, dup_class)])。
    用 (label, class) 稳定键而非行 id——行表每次 graph_data 写入都重建、id 漂移，
    id 引用会落到回收后的任意实体（346 实测误删 126 个接口实例节点）。"""
    """M4 blob 收敛（346 修复，2026-11-18）：行表是 graph_data blob 的投影
    （before_flush/after_flush 监听器：blob 一写就全量重建行表）——消解只改行表
    不回写 blob，任何后续 graph_data 写入（公理申报写 schema 等）都会把合并
    冲掉（346 实测：108 处合并被 AI 复核的公理申报吞掉）。

    终局一次性回写：
    1. merged 行沿 canonical_id 链归约到活跃代表 → blob 删除重复节点、
       边重指 canonical（同 (src,rel,dst) 去重）、属性/别名并集；
    2. 类族子类边（subclass_pairs: (子类label, 父类label)）追加 SUBCLASS_OF 边。
    返回处理的合并节点数；写后调用方需 flag_modified(graph_data)。
    """
    if not merge_specs and not subclass_pairs:
        return 0
    from app.services.graph_rows import _edge_relation, _is_class_node

    proj = (db.query(Project).filter(Project.id == project_id)
            .populate_existing().with_for_update().first())
    gd = proj.graph_data if proj is not None and isinstance(proj.graph_data, dict) else None
    if gd is None:
        return 0
    nodes = gd.get("nodes") or []
    edges = gd.get("edges") or []

    # 显式合并清单（346 修复）：本轮合并的 (canonical_id, [dup_ids]) 由调用方
    # 逐环节收集传入——旧实现扫描 status='merged' 全部行，行表 id 在多次图写入
    # 重建间漂移，链路落到回收后的任意实体 → blob 手术误删活跃节点（126 个）。
    merge_specs = merge_specs or []
    repr_uri: dict[tuple[str, str], tuple[str, str]] = {}  # (dup_label, dup_class) → (canon_label, canon_class)
    for canon_lbl, canon_cls, dups in merge_specs:
        for d_lbl, d_cls in dups or []:
            repr_uri[(d_lbl, d_cls)] = (canon_lbl, canon_cls)

    node_by_bid = {str(n.get("id")): n for n in nodes if n.get("id")} if merge_specs else {}
    inst = [n for n in nodes if (n.get("data") or {}).get("type") == "owl:NamedIndividual"] if merge_specs else []

    def _props_merge(dst: dict, src: dict) -> None:
        d = dst.setdefault("data", {})
        props = d.get("properties") if isinstance(d.get("properties"), dict) else {}
        for k, v in (src.get("properties") or {}).items() if isinstance(src.get("properties"), dict) else []:
            if k not in props or props[k] in (None, ""):
                props[k] = v
        d["properties"] = props
        al = d.get("aliases") or []
        for a in (src.get("aliases") or []):
            if a and a not in al:
                al.append(a)
        if al:
            d["aliases"] = al[:64]

    # blob 节点 (label, class_label) → node id（稳定键）
    lc_bid: dict[tuple[str, str], str] = {}
    for n in inst:
        d = n.get("data") or {}
        lc_bid[(str(d.get("label") or ""), str(d.get("class_label") or ""))] = str(n.get("id"))
    removed: set[str] = set()
    for (m_lbl, m_cls), (c_lbl, c_cls) in repr_uri.items():
        m_bid = lc_bid.get((m_lbl, m_cls))
        c_bid = lc_bid.get((c_lbl, c_cls))
        if not m_bid or not c_bid or m_bid == c_bid or m_bid not in node_by_bid:
            print(f"[blob手术-debug] 跳过: {m_lbl[:20]}({m_cls[:12]}) → {c_lbl[:20]} "
                  f"(m_bid={'无' if not m_bid else '有'}, c_bid={'无' if not c_bid else '有'})")
            continue
        _props_merge(node_by_bid[c_bid], node_by_bid[m_bid].get("data") or {})
        removed.add(m_bid)
        print(f"[blob手术-debug] 合并: {m_lbl[:20]}({m_cls[:12]}) → {c_lbl[:20]}({c_cls[:12]})")
    def _redirect(bid: str) -> str:
        """merged 节点的 bid → 活跃代表 bid；非 merged 原样返回（稳定键）。"""
        data = (node_by_bid.get(bid) or {}).get("data") or {}
        lbl_cls = (str(data.get("label") or ""), str(data.get("class_label") or ""))
        if bid in removed and lbl_cls in repr_uri:
            c_bid = lc_bid.get(repr_uri[lbl_cls])
            if c_bid:
                return c_bid
        return bid

    if removed:
        gd["nodes"] = [n for n in nodes if str(n.get("id")) not in removed]
        # 边重指 + 去重
        seen_e: set[tuple[str, str, str]] = set()
        new_edges: list = []
        for e in edges:
            s, t = str(e.get("source")), str(e.get("target"))
            s2, t2 = _redirect(s), _redirect(t)
            rel = (e.get("data") or {}).get("relation") if isinstance(e.get("data"), dict) else None
            rel = rel or e.get("label") or "related"
            key = (s2, str(rel), t2)
            if key in seen_e:
                continue
            seen_e.add(key)
            if s2 != s:
                e["source"] = s2
            if t2 != t:
                e["target"] = t2
            new_edges.append(e)
        gd["edges"] = new_edges

    # Class IDs must come from class nodes, never from the instance label map.
    class_ids = {}
    if subclass_pairs:
        for node in nodes:
            if _is_class_node(node) and node.get("id"):
                class_ids.setdefault((node.get("data") or {}).get("label"), str(node["id"]))
    existing = {(str(e.get("source")), str(e.get("target"))) for e in edges
                if _edge_relation(e) == "SUBCLASS_OF"} if subclass_pairs else set()
    pending = []
    for child, parent in subclass_pairs:
        cb, pb = class_ids.get(child), class_ids.get(parent)
        if not cb or not pb or cb == pb or (cb, pb) in existing:
            continue
        pending.append({"source": cb, "target": pb, "label": "SUBCLASS_OF",
                        "data": {"relation": "SUBCLASS_OF", "confidence": 0.9,
                                 "source": "类族归一（消解阶段确定性收编）"}})
        existing.add((cb, pb))
    if not removed and not pending:
        return 0
    if not removed and db.get_bind().dialect.name == "mysql" and isinstance(gd.get("edges"), list):
        # Row edges already exist in this transaction. Append only the delta,
        # avoiding another full upload and a destructive graph-rows rebuild.
        import json
        from sqlalchemy import func, update
        from app.infrastructure.database import OutboxEvent

        args = []
        for edge in pending:
            args.extend(("$.edges", func.json_extract(json.dumps(edge, ensure_ascii=False), "$")))
        db.flush()
        db.execute(update(Project).where(Project.id == project_id).values(
            graph_data=func.json_array_append(Project.graph_data, *args)
        ).execution_options(synchronize_session=False))
        from app.services.graph_revision import bump_graph_version
        bump_graph_version(db, project_id)
        db.expire(proj, ["graph_data"])
        db.add(OutboxEvent(aggregate_type="project", aggregate_id=project_id,
                           event_type="project.graph_rebuilt", payload={"project_id": project_id}))
    else:
        from sqlalchemy.orm.attributes import flag_modified
        gd.setdefault("edges", []).extend(pending)
        flag_modified(proj, "graph_data")
    return len(removed) + len(pending)




def _label_prop_bridge_merge(db: Session, project_id: int, ents: list) -> tuple[int, int]:
    """【已退役 2026-11-19】跨形态桥接合并：其目标问题（展开=服务标识/LLM=服务名称
    的双形态实例）已由"映射命中切片跳过 LLM 实例抽取"在源头根除——表格切片的
    实体唯一来源是确定性展开，双形态不再产生。且本层在混合文档上有误配风险
    （346 实测：接口的描述属性值撞输入项字段名，C250405Y 被误并进信用保障措施）。
    保留空实现以维持调用点兼容；若未来叙事/表格混合需要精确挂接，须走
    LLM 辅助配对审计而非属性值精确匹配。"""
    return 0, 0


def run_resolution(project_id: int, scope: str = "all",
                   thresholds: Optional[dict] = None,
                   blocking: str = "pinyin",
                   db: Optional[Session] = None,
                   progress_cb: Optional[Any] = None) -> dict:
    """三层消解执行：自动合并 + 待审聚类（review_items entity_merge）。

    可同步调用（API merge 的小规模场景）或由 Celery 任务调用。
    """
    own = db is None
    if own:
        from app.infrastructure.database import SessionLocal

        db = SessionLocal()
    try:
        auto_th = float((thresholds or {}).get("auto", AUTO_MERGE_THRESHOLD))
        review_th = float((thresholds or {}).get("manual", MANUAL_REVIEW_THRESHOLD))
        # 阶段内三段进度（收集/判断/合并）：任务侧据此让每个小步完成即出结论
        _prog = progress_cb or (lambda phase, payload: None)
        fusion = {}
        if scope == "all":
            summary = db.query(Project.graph_data["narrative_stats"]["fusion"]).filter(Project.id == project_id).scalar()
            if isinstance(summary, dict):
                fusion = {"fusion_" + k: int(summary.get(k) or 0) for k in ("groups", "merged", "pending")}
        ents = load_active_entities(db, project_id, scope)
        prop_key_merged, prop_key_migrated = (0, 0)
        bridge_merged, bridge_migrated = (0, 0)
        merge_specs: list[tuple[int, list[int]]] = []  # (canonical_id, [dup_ids])——blob 收敛显式清单
        if len(ents) >= 2:
            prop_key_merged, prop_key_migrated, pk_specs = _prop_key_merge(db, project_id, ents)
            merge_specs.extend(pk_specs)
            if prop_key_merged:
                db.commit()
                ents = load_active_entities(db, project_id, scope)
            # 跨形态桥接层已退役（双形态源头已根除：确定性展开唯一来源 + 谓词分离
            # 护栏后无合法桥接场景；混合文档误配 C250405Y→信用保障措施 事故层），
            # 不再调用 _label_prop_bridge_merge
        _prog("load", {"entities_scanned": len(ents), **fusion})
        if len(ents) < 2 and not merge_specs:
            _prog("detect", {"clusters_total": 0})
            _prog("merge", {"auto_merged": 0, "review_created": 0})
            return {**fusion, "reconfirmed_merge_ids": [], "clusters_total": 0, "auto_merged": 0, "review_created": 0,
                    "prop_key_merged": prop_key_merged,
                    "relations_migrated": prop_key_migrated,
                    "entities_scanned": len(ents)}
        clusters = detect_duplicates(
            ents, blocking=blocking, embeddings_fn=_embeddings_fn(project_id),
            auto_threshold=auto_th, review_threshold=review_th)

        _prog("detect", {"clusters_total": len(clusters)})
        relations_migrated = 0
        auto_merged = 0
        review_created = 0
        for c in clusters:
            if c.needs_review or c.canonical_id is None or len(c.member_ids) < 2:
                continue
            rest = [i for i in c.member_ids if i != c.canonical_id]
            res = merge_entities(c.canonical_id, rest, db=db)
            dups_lc = [(lbl, c.class_label) for lbl in c.member_labels
                       if lbl != c.canonical_label]
            merge_specs.append((c.canonical_label, c.class_label, dups_lc))
            relations_migrated += res.relations_migrated
            auto_merged += 1
        review_clusters = [c for c in clusters if c.needs_review]
        pending = _pending_merge_keys(db, project_id) if review_clusters else {}
        reconfirmed_merge_ids = []
        seen_sources = set()
        members = {e.id: e for e in ents} if review_clusters else {}
        from app.adapters.shared_paths import conflicting_keys
        for c in review_clusters:
            key = _merge_key(c.class_label, c.member_labels)
            rows = [members[i] for i in c.member_ids if i in members]
            member_classes = [{"label": e.label, "class": e.class_label} for e in rows]
            conflicts = conflicting_keys(e.props for e in rows)
            from app.services.identity_discovery import digest
            source_hash = digest([[e.uri, e.class_label, e.label, e.props, e.aliases] for e in rows])
            signature = (key, source_hash)
            if signature in seen_sources:
                continue
            seen_sources.add(signature)
            if signature in pending:
                reconfirmed_merge_ids.append(pending[signature])
                continue
            db.add(ReviewItem(
                project_id=project_id,
                item_type="entity_merge",
                payload={"cluster": c.model_dump(), "source_hash": source_hash,
                         "layer": c.layer, "member_classes": member_classes, "identity_conflicts": conflicts},
                reason=f"相似度 {c.similarity} 落在人工复核区间（{c.layer} 层）",
                priority="high" if conflicts else "medium",
                status="pending",
                suggested_action={"action": "merge", "canonical_id": c.canonical_id,
                                  "duplicate_ids": [i for i in c.member_ids
                                                    if i != c.canonical_id]},
            ))
            review_created += 1
        _prog("merge", {"auto_merged": auto_merged,
                        "review_created": review_created,
                        "relations_migrated": relations_migrated})
        subclass_added, subclass_pairs = _class_family_subclass_edges(db, project_id)
        # Full ORM graph changes rebuild rows in another session. Release row
        # locks first only for this path. Class-only writes stay atomic.
        if merge_specs or db.get_bind().dialect.name != "mysql":
            db.commit()
        try:
            blob_n = _sync_resolution_to_blob(db, project_id, subclass_pairs,
                                              merge_specs=merge_specs)
            db.commit()
        except Exception:
            db.rollback()
            raise
        if blob_n:
            logger.info(f"[resolution] blob 收敛完成：{blob_n} 个节点合并/类边回写 graph_data")
        return {**fusion, "reconfirmed_merge_ids": reconfirmed_merge_ids, "clusters_total": len(clusters), "auto_merged": auto_merged,
                "review_created": review_created,
                "prop_key_merged": prop_key_merged,
                "bridge_merged": bridge_merged,
                "subclass_edges_added": subclass_added,
                "blob_nodes_merged": blob_n,
                "relations_migrated": relations_migrated + prop_key_migrated + bridge_migrated,
                "entities_scanned": len(ents),
                "merged_groups": [{"canonical": str(c), "class": str(cl),
                                   "duplicates": [str(x[0]) if isinstance(x, tuple) else str(x)
                                                  for x in (dups or [])]}
                                  for c, cl, dups in merge_specs[:100]]}
    except Exception:
        if own:
            db.rollback()
        raise
    finally:
        if own:
            db.close()


def _merge_key(cls, labels):
    return normalize_label(cls), tuple(sorted(normalize_label(str(label)) for label in labels))


def _pending_merge_keys(db, project_id):
    """One project scan per run. Row IDs can change after a rebuild."""
    pending = {}
    for rid, payload in db.query(ReviewItem.id, ReviewItem.payload).filter_by(
            project_id=project_id, item_type="entity_merge", status="pending", assigned_to=None):
        c = (payload or {}).get("cluster") or {}
        if c.get("member_labels") and payload.get("source_hash"):
            key = _merge_key(c.get("class_label"), c["member_labels"])
            pending[key, payload["source_hash"]] = rid
    return pending


def run_conflict_detection(project_id: int, db: Optional[Session] = None,
                           types: Optional[list[str]] = None,
                           progress_cb: Optional[Any] = None) -> dict:
    """冲突检测 + review_items 物化（04 §6：消解之后运行，减少假冲突）。"""
    own = db is None
    if own:
        from app.infrastructure.database import SessionLocal

        db = SessionLocal()
    try:
        ents = db.query(Entity).filter(
            Entity.project_id == project_id,
            Entity.is_class_node.is_(False),
            Entity.status != "merged",
        ).all()
        rels = db.query(Relation.subject_id, Relation.predicate, Relation.object_id).filter(Relation.project_id == project_id)
        # 行表 relation 无 label 列：用全量实体索引（含类节点/已合并）富化主客体标签，
        # 否则按客体聚合的检测（RELATIONSHIP/AXIOM 函数性、基数）全部空转
        entity_index = {e.id: {"uri": str(e.uri or ""), "label": e.label or "",
                               "class_label": e.class_label or ""}
                        for e in db.query(Entity.id, Entity.uri, Entity.label, Entity.class_label).filter(Entity.project_id == project_id)}
        rel_dicts = [{"subject_id": r.subject_id, "predicate": r.predicate,
                      "object_id": r.object_id,
                      "subject_label": (entity_index.get(r.subject_id) or {}).get("label", ""),
                      "object_label": (entity_index.get(r.object_id) or {}).get("label", "")}
                     for r in rels]
        object_properties = {}
        schema = db.query(Project.graph_data["schema"]).filter(Project.id == project_id).scalar()
        if isinstance(schema, dict):
            object_properties = {op.get("label"): op for op in
                                 (schema.get("object_properties") or [])
                                 if isinstance(op, dict) and op.get("label")}
        else:
            schema = None
        want_types = tuple(
            t for t in (ConflictType(x) for x in
                        (types or ["value", "type", "relationship", "axiom", "logical"])))
        _prog = progress_cb or (lambda phase, payload: None)
        records = detect_conflicts(ents, rel_dicts, types=want_types,
                                   object_properties=object_properties, schema=schema,
                                   entity_index=entity_index)

        _prog("scan", {"detected": len(records)})
        # 物化去重：同 entity_uri+property+values 的待审冲突项不重复生成
        existing = db.query(ReviewItem).filter(
            ReviewItem.project_id == project_id,
            ReviewItem.item_type.in_(["conflict_value", "conflict_type",
                                      "conflict_relationship", "conflict_axiom"]),
            ReviewItem.status == "pending",
        ).all()
        seen_keys = {
            ((r.payload or {}).get("entity_uri"), (r.payload or {}).get("property_name"),
             tuple(sorted((r.payload or {}).get("conflicting_values") or [])))
            for r in existing}
        created = 0
        skipped = 0
        per_type_count: dict[str, int] = {}
        for rec in records:
            item_type = _CONFLICT_ITEM_TYPE[rec.conflict_type]
            key = (rec.entity_uri, rec.property_name, tuple(sorted(rec.conflicting_values)))
            if key in seen_keys:
                skipped += 1
                continue
            if per_type_count.get(item_type, 0) >= MAX_REVIEW_ITEMS_PER_TYPE:
                skipped += 1
                continue
            per_type_count[item_type] = per_type_count.get(item_type, 0) + 1
            payload = rec.model_dump()
            if rec.conflict_type == ConflictType.TEMPORAL:
                payload["kind"] = "temporal"
            db.add(ReviewItem(
                project_id=project_id,
                item_type=item_type,
                payload=payload,
                reason=f"{rec.conflict_type.value} 冲突：{rec.property_name or ''}",
                priority="critical" if rec.severity == "critical" else
                         ("high" if rec.severity == "high" else "medium"),
                status="pending",
                suggested_action={"action": rec.recommended_action.value},
            ))
            seen_keys.add(key)
            created += 1
        db.commit()
        _prog("materialize", {"detected": len(records), "review_created": created})
        return {"detected": len(records), "review_created": created, "deduped": skipped,
                "entities_scanned": len(ents), "relations_scanned": len(rel_dicts)}
    except Exception:
        if own:
            db.rollback()
        raise
    finally:
        if own:
            db.close()
