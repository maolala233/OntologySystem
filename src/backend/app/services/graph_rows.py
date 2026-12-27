# app/services/graph_rows.py - graph_data blob → 行表双写（M3-3，docs/design/02 §4）
# 三阶段迁移 S1：行表建好、双写（blob 为准，行表对账）、读方仍走 blob。
# sync_project_rows 是唯一拆行入口：幂等全量重建（删旧插新），被
# before_flush 监听器（同事务，覆盖全部 graph_data 写入点）与回填任务共用。

from __future__ import annotations

from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.resolution import normalize_label
from app.core.logging import logger
from app.core.security import sha256_hex
from app.infrastructure.database import (
    Entity, ProvenanceRecord, Project, Relation, UploadedDocument,
)

# TBox/ABox 判据（与 extractor/画布/inject_service 的现有约定对齐）
CLASS_TYPES = {"owl:Class", "Class"}
INDIVIDUAL_TYPES = {"owl:NamedIndividual", "Instance"}


def _node_data(node: dict) -> dict:
    d = node.get("data")
    return d if isinstance(d, dict) else {}


def _is_class_node(node: dict) -> bool:
    t = _node_data(node).get("type")
    return t in CLASS_TYPES or (t is None and not _node_data(node).get("class_label"))


def _edge_relation(edge: dict) -> str:
    d = edge.get("data") if isinstance(edge.get("data"), dict) else {}
    rel = d.get("relation") or edge.get("label") or "related"
    return str(rel)[:128]


def entity_uri(project_id: int, node_id: str) -> str:
    """uri 规范（02 §3.5）：urn:onto:{project}:entity/{稳定节点 id}。"""
    return f"urn:onto:{project_id}:entity/{quote(str(node_id), safe='')}"


def sync_project_rows(db: Session, project_id: int, graph_data: dict | None) -> dict:
    """把 graph_data 全量重建为行表（幂等，同事务，调用方 commit 提交）。

    S1 语义：blob 为准 —— 实体行 status 全部 'auto'、confidence 取节点自报（现链路无则 NULL）。
    返回 {entities, relations, provenance, skipped_edges, skipped_prov}。
    """
    graph_data = graph_data if isinstance(graph_data, dict) else {}
    nodes = graph_data.get("nodes") or []
    edges = graph_data.get("edges") or []

    # 清旧行（对账口径：行表 == 当前 blob 投影）
    db.query(ProvenanceRecord).filter(
        ProvenanceRecord.project_id == project_id,
        ProvenanceRecord.target_type.in_(["entity", "relation"]),
    ).delete(synchronize_session=False)
    db.query(Relation).filter(Relation.project_id == project_id).delete(synchronize_session=False)
    db.query(Entity).filter(Entity.project_id == project_id).delete(synchronize_session=False)
    db.flush()

    return append_graph_rows(db, project_id, nodes, edges, {})


def append_graph_rows(db, project_id, nodes, edges, existing):
    """Append a verified delta in the caller transaction without resetting row IDs or decisions."""
    id_map = {k: v[0] for k, v in existing.items()}
    class_map = {k: v[1] for k, v in existing.items()}
    n_entities = 0
    node_rows: list[tuple[str, Entity]] = []
    for node in nodes:
        data = _node_data(node)
        node_id = str(node.get("id") or data.get("label") or "")
        label = str(data.get("label") or node.get("id") or "").strip()
        if not label or not node_id:
            continue
        is_class = _is_class_node(node)
        class_label = str(data.get("class_label") or (label if is_class else "未分类"))[:128]
        row = Entity(
            project_id=project_id,
            uri=entity_uri(project_id, node_id),
            label=label[:255],
            label_normalized=normalize_label(label)[:255],
            class_label=class_label,
            aliases=data.get("aliases"),
            props=data.get("properties") if isinstance(data.get("properties"), dict) else {},
            confidence=data.get("confidence"),
            status="rejected" if data.get("archived") else "auto",
            is_class_node=is_class,
        )
        db.add(row)
        node_rows.append((node_id, row))
        class_map[node_id] = is_class
        n_entities += 1
    if node_rows:
        db.flush()  # 一次 flush 取自增 id（量级百~万节点）
        for node_id, row in node_rows:
            id_map[node_id] = row.id

    # 2) 边 → relations（端点缺失的边跳过并计数，不产生悬空 FK）
    n_relations = 0
    skipped_edges = 0
    seen_edges: set[tuple[int, str, int]] = set()
    relation_prov: list[tuple[Relation, dict]] = []  # (关系行, 边 data) → 溯源落库用
    for edge in edges:
        # 画布可展示公理推导，但原始关系索引只接受事实。
        if isinstance(edge.get("data"), dict) and edge["data"].get("inferred"):
            continue
        s_id = id_map.get(str(edge.get("source")))
        o_id = id_map.get(str(edge.get("target")))
        if s_id is None or o_id is None:
            skipped_edges += 1
            continue
        # 去重键大小写归一（346 根治）：MySQL uk_proj_edge 大小写不敏感，
        # Python 端若区分大小写，SUBCLASS_OF/subclass_of 变体边会双双入库 →
        # 唯一键冲突 → 监听器重建失败 → 行表永久停旧状态
        key = (s_id, _edge_relation(edge).lower(), o_id)
        if key in seen_edges:
            continue
        seen_edges.add(key)
        data = edge.get("data") if isinstance(edge.get("data"), dict) else {}
        try:
            conf = float(data.get("confidence")) if data.get("confidence") is not None else None
        except (TypeError, ValueError):
            conf = None
        row = Relation(
            project_id=project_id,
            subject_id=s_id,
            predicate=_edge_relation(edge),
            object_id=o_id,
            props={k: v for k, v in data.items() if k not in ("label", "relation", "confidence")},
            confidence=conf,
            status="rejected" if data.get("archived") else "auto",
            is_class_edge=class_map.get(str(edge.get("source")), False)
            and class_map.get(str(edge.get("target")), False),
        )
        db.add(row)
        relation_prov.append((row, data))
        n_relations += 1
    if relation_prov:
        db.flush()  # 一次 flush 取关系自增 id（关系溯源 FK 需要）

    # 3) 溯源：实体级 + 关系级。文档 id 优先取节点自带 source_document_id（抽取时记录），
    #    缺失时按文件名回查；char_start/end 为切片内证据偏移（locate_quote 定位，M3-6）。
    doc_by_name, active_doc_ids = _doc_index(db, project_id)
    n_prov = 0
    skipped_prov = 0
    prov_rows: list[dict] = []

    def _prov_target(data: dict, target_type: str, target_id: int) -> None:
        nonlocal n_prov, skipped_prov
        doc_id = data.get("source_document_id") if isinstance(data.get("source_document_id"), int) \
            else doc_by_name.get(str(data.get("source_document") or ""))
        if doc_id not in active_doc_ids:
            if data.get("source_document") or doc_id is not None:
                skipped_prov += 1
            return
        evidence = str(data.get("source_quote") or "")[:1024]
        # 优先库内切片序号（source_chunk_no，多文档下与全量序号不同）；旧数据回退全量序号
        chunk_no = data.get("source_chunk_no")
        chunk_index = chunk_no if isinstance(chunk_no, int) else data.get("source_chunk_index")
        cs = data.get("source_char_start")
        ce = data.get("source_char_end")
        locator = data.get("locator") if isinstance(data.get("locator"), dict) else None
        prov_rows.append(dict(
            project_id=project_id,
            target_type=target_type,
            target_id=target_id,
            source_document_id=doc_id,
            chunk_index=int(chunk_index) if isinstance(chunk_index, int) else None,
            evidence_text=evidence or None,
            char_start=int(cs) if isinstance(cs, int) else None,
            char_end=int(ce) if isinstance(ce, int) else None,
            extraction_method="json" if (locator or {}).get("kind") == "json" else "llm_ner",
            checksum=sha256_hex(f"{data.get('source_document')}|{chunk_index}||{evidence}"),
            locator=locator,
        ))
        n_prov += 1

    for node in nodes:
        data = _node_data(node)
        eid = id_map.get(str(node.get("id")))
        if eid is None:
            continue
        for record in data.get("identity_records") or [data]:
            _prov_target(record, "entity", eid)

    for rel_row, data in relation_prov:
        if data.get("source_quote"):
            _prov_target(data, "relation", rel_row.id)
        for ref in data.get("additional_sources") or []:
            if isinstance(ref, dict) and ref.get("source_quote"):
                _prov_target(ref, "relation", rel_row.id)

    if prov_rows:
        # 溯源不依赖返回的自增 ID，批量写入，避免每条证据单独往返数据库。
        db.bulk_insert_mappings(ProvenanceRecord, prov_rows, render_nulls=True)
    return {"entities": n_entities, "relations": n_relations,
            "provenance": n_prov, "skipped_edges": skipped_edges,
            "skipped_prov": skipped_prov}


def _doc_index(db: Session, project_id: int) -> tuple[dict[str, int], set[int]]:
    rows = db.execute(
        select(UploadedDocument.id, UploadedDocument.filename)
        .where(UploadedDocument.project_id == project_id,
               UploadedDocument.deleted_at.is_(None))
    ).all()
    idx: dict[str, int] = {}
    active = set()
    ambiguous = set()
    for doc_id, filename in rows:
        active.add(doc_id)
        name = str(filename)
        if name in idx:
            ambiguous.add(name)
        idx[name] = doc_id
    return {name: did for name, did in idx.items() if name not in ambiguous}, active


def reconcile_project(db: Session, project_id: int) -> dict:
    """对账（02 §4）：行表 vs blob 的节点/边计数与 uri 集合 diff。ok=True 才可切读（S2）。"""
    project = db.query(Project).filter(Project.id == project_id).first()
    if project is None:
        return {"ok": False, "reason": "project 不存在"}
    gd = project.graph_data if isinstance(project.graph_data, dict) else {}
    nodes = gd.get("nodes") or []
    edges = gd.get("edges") or []
    blob_uris = sorted(entity_uri(project_id, str(n.get("id")))
                       for n in nodes if str(_node_data(n).get("label") or n.get("id") or "").strip())
    blob_edges = len(edges)

    rows = db.query(Entity).filter(Entity.project_id == project_id).all()
    row_uris = sorted(r.uri for r in rows)
    n_rel = db.query(Relation).filter(Relation.project_id == project_id).count()

    return {
        "project_id": project_id,
        "nodes_blob": len(blob_uris), "nodes_rows": len(rows),
        "edges_blob": blob_edges, "edges_rows": n_rel,
        "uri_missing": sorted(set(blob_uris) - set(row_uris)),   # blob 有行表无
        "uri_extra": sorted(set(row_uris) - set(blob_uris)),     # 行表有 blob 无
        "ok": len(blob_uris) == len(rows) and blob_uris == row_uris,
    }


def backfill_all_projects(db: Session) -> list[dict]:
    """存量回填 + 对账（S1 一次性任务，Celery graph 队列 / 脚本两用）。"""
    results = []
    for pid, gd in db.query(Project.id, Project.graph_data).all():
        try:
            stats = sync_project_rows(db, pid, gd)
            db.commit()
            rec = reconcile_project(db, pid)
            results.append({"project_id": pid, **stats, "reconcile_ok": rec["ok"]})
            logger.info(f"[graph-rows] 回填项目 {pid}: {stats} 对账ok={rec['ok']}")
        except Exception as e:  # noqa: BLE001 —— 单项目失败不阻断整体
            db.rollback()
            logger.error(f"[graph-rows] 项目 {pid} 回填失败: {e}")
            results.append({"project_id": pid, "error": str(e)[:300]})
    return results
