"""按当前项目有效来源定向补抽。apply 仅暂存候选，事务由 API 提交。"""

from __future__ import annotations

import hashlib
import json
import os

from sqlalchemy import tuple_

from sqlalchemy.orm import Session

from app.core.logging import logger
from app.infrastructure.database import (
    DocumentChunk,
    PipelineIssue,
    Project,
    UploadedDocument,
    ReviewItem,
)

ALLOW_ENV = "CQ_REPAIR_ALLOW_REEXTRACT"
PERSIST_ENV = "CQ_REPAIR_PERSIST"
MAX_CHUNKS = int(os.getenv("CQ_REPAIR_MAX_CHUNKS", "6"))


def _allowed() -> bool:
    return str(os.getenv(ALLOW_ENV, "0")).strip().lower() in ("1", "true", "on", "yes")


def _persist_allowed() -> bool:
    return str(os.getenv(PERSIST_ENV, "0")).strip().lower() in ("1", "true", "on", "yes")


def _target_rows(db: Session, project_id: int, plan: dict):
    keys = list(
        dict.fromkeys(
            (e["doc"], e["chunk"])
            for e in plan.get("entities", [])
            if isinstance(e, dict) and type(e.get("doc")) is int and type(e.get("chunk")) is int
        )
    )[: max(0, MAX_CHUNKS)]
    if not keys:
        return []
    rows = (
        db.query(DocumentChunk, UploadedDocument.filename)
        .join(UploadedDocument, UploadedDocument.id == DocumentChunk.document_id)
        .filter(
            UploadedDocument.project_id == project_id,
            UploadedDocument.deleted_at.is_(None),
            tuple_(DocumentChunk.document_id, DocumentChunk.chunk_index).in_(keys),
        )
        .order_by(DocumentChunk.document_id, DocumentChunk.chunk_index)
        .all()
    )
    return rows if len(rows) == len(keys) else []


def _stage_candidates(
    db: Session, project_id: int, recovered: list[dict], gap: str | None, cq_id=None
) -> tuple[int, int]:
    """把重抽产物写入 pipeline_issues 补抽候选队列（按事实签名去重）。

    同步生成高优先级人工复核项，审批前不修改图谱。
    """
    created = existing = 0
    # Serialize competing staging runs only after extraction has finished.
    db.query(Project.id).filter_by(id=project_id).with_for_update().one()
    seen: set[str] = set()
    for row in (
        db.query(PipelineIssue.task_id, PipelineIssue.detail)
        .filter(
            PipelineIssue.project_id == project_id,
            PipelineIssue.code == "cq_repair_candidate",
            PipelineIssue.task_id.is_(None),
        )
        .all()
    ):
        try:
            signature = json.loads(row.detail or "{}").get("signature")
        except (TypeError, ValueError):
            signature = None
        if isinstance(signature, str):
            seen.add(signature)
    pending = {}
    for item in recovered:
        if not isinstance(item, dict):
            continue
        is_rel = bool(item.get("predicate"))
        target = {
            "kind": "relation" if is_rel else "entity",
            "label": item.get("label") or item.get("subject_label") or "",
            "class_label": item.get("class_label") or "",
            "predicate": item.get("predicate") or "",
            "object_label": item.get("object_label") or "",
        }
        signature = json.dumps(
            [
                target,
                item.get("source_document_id"),
                item.get("chunk_index"),
                item.get("source_digest"),
                item.get("props"),
            ],
            ensure_ascii=False,
            sort_keys=True,
        )
        digest = hashlib.sha256(signature.encode()).hexdigest()
        if signature in seen:
            existing += 1
            continue
        seen.add(signature)
        pending[digest] = item, is_rel, target, signature
    if not pending:
        return 0, existing
    old = {
        k
        for (k,) in db.query(PipelineIssue.task_id)
        .filter(
            PipelineIssue.project_id == project_id,
            PipelineIssue.code == "cq_repair_candidate",
            PipelineIssue.task_id.in_(list(pending)),
        )
        .with_for_update()
    }
    for digest, (item, is_rel, target, signature) in pending.items():
        if digest in old:
            existing += 1
            continue
        db.add(
            ReviewItem(
                project_id=project_id,
                priority="high",
                status="pending",
                item_type="low_confidence_relation" if is_rel else "low_confidence_entity",
                payload={**item, "cq_repair": True, "cq_id": cq_id},
                reason="CQ 补抽候选，核对原文后批准加入图谱",
            )
        )
        db.add(
            PipelineIssue(
                project_id=project_id,
                task_id=digest,
                stage="repair",
                code="cq_repair_candidate",
                severity="info",
                target=target,
                detail=json.dumps({"signature": signature, "gap": gap, "fact": item}, ensure_ascii=False),
                evidence={
                    "source_document_id": item.get("source_document_id"),
                    "chunk_no": item.get("chunk_index"),
                    "quote": str(item.get("evidence") or "")[:500],
                },
            )
        )
        created += 1
    if created:
        db.flush()
    return created, existing


def execute_repair_plan(db: Session, project_id: int, plan: dict, *, mode: str = "dry_run",
                        model_config_id=None, focus=None) -> dict:
    """dry_run=只预览；reextract=重抽（不写库）；apply=重抽并写入补抽候选队列。"""
    if mode not in ("dry_run", "reextract", "apply"):
        raise ValueError("mode 取值限 dry_run|reextract|apply")
    result = {
        "mode": mode,
        "status": "blocked",
        "failed_chunks": [],
        "allowed": _allowed(),
        "persist_allowed": _persist_allowed(),
        "chunks": [],
        "estimated_calls": 0,
        "recovered": [],
        "recovered_count": 0,
        "persisted": False,
        "staged_created": 0,
        "staged_existing": 0,
        "stopped": False,
        "refused": None,
        "error": None,
        "note": "",
    }
    if mode in ("reextract", "apply") and not _allowed():
        result.update(
            refused=f"未开启 {ALLOW_ENV}=1，拒绝执行重抽", note="dry-run 可先预览受影响切片；开启开关后再执行。"
        )
        return result
    if mode == "apply" and not _persist_allowed():
        result.update(
            refused=f"未开启 {PERSIST_ENV}=1，拒绝写入补抽候选",
            note="可先用 reextract 预览重抽产物，再开启持久化开关。",
        )
        return result
    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        result["error"] = f"项目不存在: {project_id}"
        return result
    rows = _target_rows(db, project_id, plan)
    if not rows:
        result["refused"] = "缺少有效来源，请重新评测"
        return result
    result["chunks"] = [
        dict(document_id=r.document_id, filename=name, chunk_index=r.chunk_index, chars=len(r.text or ""))
        for r, name in rows
    ]
    result["estimated_calls"] = len(rows)
    if mode == "dry_run":
        result.update(status="preview", note="只预览，不调用模型。")
        return result

    from app.adapters.extraction import extract_instances
    from app.tasks.extract_tasks import _tbox_from_graph

    tbox = _tbox_from_graph(proj.graph_data or {})
    if not tbox:
        result["error"] = "项目骨架为空，无法定向重抽"
        return result
    recovered = []
    from app.adapters.provenance import locate_quote

    for row, name in rows:
        text = row.text or ""
        chunk = dict(
            index=0, chunk_no=row.chunk_index, document_id=row.document_id, text=text, doc=name or str(row.document_id)
        )
        try:
            extracted = extract_instances(
                [chunk],
                tbox,
                base_uri=f"urn:onto:{project_id}",
                strict_gate=True,
                promote_policy="review",
                use_cache=False,
                **({"questions": focus, "model_config_id": model_config_id} if focus else {}),
            )
            if extracted.failed_chunks:
                raise RuntimeError("抽取未完成")
            digest = hashlib.sha256(text.encode()).hexdigest()
            for fact in [*extracted.entities, *extracted.relations]:
                pos = locate_quote(text, fact.evidence) if fact.evidence else None
                if pos is None:
                    continue
                recovered.append(
                    dict(
                        fact.model_dump(),
                        source_document_id=row.document_id,
                        source_char_start=pos[0],
                        source_char_end=pos[1],
                        chunk_index=row.chunk_index,
                        source_digest=digest,
                    )
                )
        except Exception:
            logger.exception(f"[cq-repair] project={project_id} chunk={row.id} 重抽失败")
            result["failed_chunks"].append(dict(document_id=row.document_id, chunk_index=row.chunk_index))
    # Do not enqueue unchanged graph assertions a second time.
    nodes = {n["id"]: n.get("data") or {} for n in (proj.graph_data or {}).get("nodes", [])}
    entities = {
        (d.get("label"), d.get("class_label")) for d in nodes.values() if d.get("type") == "owl:NamedIndividual"
    }
    edges = {
        (
            nodes.get(e.get("source"), {}).get("label"),
            (e.get("data") or {}).get("relation") or e.get("label"),
            nodes.get(e.get("target"), {}).get("label"),
        )
        for e in (proj.graph_data or {}).get("edges", [])
    }
    recovered = [
        r
        for r in recovered
        if (
            (r["subject_label"], r["predicate"], r["object_label"]) not in edges
            if r.get("predicate")
            else (r["label"], r["class_label"]) not in entities
        )
    ]
    failed = len(result["failed_chunks"])
    result.update(recovered=recovered[:50], recovered_count=len(recovered))
    if failed:
        result.update(
            status="failed" if failed == len(rows) else "partial",
            error=f"{failed}/{len(rows)} 个切片失败，本轮未写入候选，请重试",
        )
        return result
    if recovered and mode == "apply":
        created, existing = _stage_candidates(db, project_id, recovered, plan.get("gap"), plan.get("cq_id"))
        result.update(persisted=bool(created), staged_created=created, staged_existing=existing)
    result["stopped"] = not recovered or (mode == "apply" and not result["staged_created"])
    result["status"] = "no_change" if result["stopped"] else "success"
    result["note"] = "无新增候选" if result["stopped"] else "抽取完成，正式图谱未更改"
    return result


def approve_repair(db, item):
    """Append one approved assertion, its provenance and CQ verdict atomically."""
    return _append_repair(db, item, during_build=False)


def _append_repair(db, item, *, during_build):
    from app.adapters.extraction import ExtractedEntity, ExtractedRelation
    from app.adapters.graph_paths import project_path_index
    from app.adapters.object_identity import identity_map, policies
    from app.adapters.provenance import locate_quote
    from app.adapters.retrieval import RetrievalQuery
    from app.infrastructure.database import CompetencyQuestion, Entity
    from app.services.audit_service import put_outbox
    from app.services.cq_acceptance import assess, criterion
    from app.services.fact_audit import project_audit
    from app.services.graph_rows import CLASS_TYPES, append_graph_rows, entity_uri
    from app.services.review_service import ReviewStateError
    from app.tasks.extract_tasks import _build_instance_edges, _build_instance_nodes, _build_type_edges

    pid = item.project_id
    data = item.payload
    p = db.query(Project).filter_by(id=pid).populate_existing().with_for_update().one()
    if p.status == "published" or p.is_published or (p.status == "building" and not during_build):
        raise ReviewStateError("请在未发布且构建已结束的项目中审批补抽")
    source = (
        db.query(DocumentChunk, UploadedDocument.filename)
        .join(UploadedDocument, UploadedDocument.id == DocumentChunk.document_id)
        .filter(
            UploadedDocument.project_id == pid,
            UploadedDocument.deleted_at.is_(None),
            DocumentChunk.document_id == data["source_document_id"],
            DocumentChunk.chunk_index == data["chunk_index"],
        )
        .populate_existing()
        .with_for_update()
        .first()
    )
    if not source or hashlib.sha256(source[0].text.encode()).hexdigest() != data["source_digest"]:
        raise ReviewStateError("来源已变更，请重新评测")
    row, filename = source
    if not data.get("evidence") or locate_quote(row.text, data["evidence"]) is None:
        raise ReviewStateError("无法定位原文证据")
    gd = dict(p.graph_data or {})
    nodes, edges = gd.get("nodes") or [], gd.get("edges") or []
    classes = [n for n in nodes if n.get("data", {}).get("type") in CLASS_TYPES]
    instances = [n for n in nodes if n.get("data", {}).get("type") == "owl:NamedIndividual"]
    chunks = [dict(index=0, doc=filename, text=row.text)]
    fact = {**data, "chunk_index": 0}
    added_nodes = []
    if data.get("predicate"):
        labels = {}
        for key in (data["subject_label"], data["object_label"]):
            ids = [n["id"] for n in instances if n["data"].get("label") == key and not n["data"].get("archived")]
            if len(ids) != 1:
                raise ReviewStateError("端点缺失或同名，请先审核实体并核对身份")
            labels[key] = ids[0]
        added_edges = _build_instance_edges([ExtractedRelation.model_validate(fact)], labels, chunks, [row])
        edge = added_edges[0]
        if any(
            e.get("source") == edge["source"]
            and e.get("target") == edge["target"]
            and ((e.get("data") or {}).get("relation") or e.get("label")) == data["predicate"]
            for e in edges
        ):
            raise ReviewStateError("关系已存在，请拒绝重复候选")
    else:
        if any(n["data"].get("label") == data["label"] for n in instances):
            raise ReviewStateError("存在同名记录，请先核对身份")
        added_nodes, labels, _ = _build_instance_nodes([ExtractedEntity.model_validate(fact)], chunks, [row])
        added_edges = _build_type_edges(labels, classes)
        if len(added_edges) != 1:
            raise ReviewStateError("当前骨架中未找到匹配的类")
    added_edges[0]["id"] = f"cq_approved_{item.id}"
    before = project_audit(db, pid, gd)
    gd.update(nodes=nodes + added_nodes, edges=edges + added_edges)
    after = project_audit(db, pid, gd)
    if any(after[k] > before[k] for k in ("missing_endpoints", "undeclared", "incompatible", "cardinality")):
        raise ReviewStateError("补抽关系未通过本体类型或基数约束")
    if policies(gd.get("schema")):
        identities = identity_map(gd["nodes"], gd["schema"], pid)
        if added_nodes and (
            added_nodes[0]["id"] in identities["missing"]
            or any(added_nodes[0]["id"] in group["members"] for group in identities["conflicts"])
        ):
            raise ReviewStateError("补抽对象缺少身份字段或存在身份冲突")
        gd["identity_map"] = identities
    gd["fact_audit"] = after
    gd.pop("cq_eval_cache", None)
    existing = {}
    new_ids = {n["id"] for n in added_nodes}
    for key in {added_edges[0]["source"], added_edges[0]["target"]} - new_ids:
        r = (
            db.query(Entity.id, Entity.is_class_node)
            .filter(
                Entity.project_id == pid,
                Entity.uri == entity_uri(pid, key),
                Entity.status.notin_(("merged", "rejected")),
            )
            .one_or_none()
        )
        if not r:
            raise ReviewStateError("端点不可用，请先核对图谱")
        existing[str(key)] = r
    # Bypass the full projection listener only for this verified append.
    changes = append_graph_rows(db, pid, added_nodes, added_edges, existing)
    if changes["provenance"] != 1 or changes["relations"] != 1:
        raise ReviewStateError("关系或溯源写入不完整")
    db.query(Project).filter_by(id=pid).update({"graph_data": gd}, synchronize_session=False)
    db.expire(p)
    db.info.pop("explicit_paths", None)
    put_outbox(db, "project", pid, "project.graph_rebuilt", {"project_id": pid})
    effect = {"added": changes, "cq_id": data.get("cq_id")}
    if data.get("cq_id") and not during_build:
        cq = db.query(CompetencyQuestion).filter_by(id=data["cq_id"], project_id=pid, enabled=True).first()
        spec = criterion(cq.answer_criteria) if cq else None
        if spec is not None:
            # A complete deterministic report can be refreshed without starting
            # any unrelated model calls from inside the approval transaction.
            from app.services.cq_service import evaluate_cqs, list_cqs

            active = list_cqs(db, pid, enabled_only=True)
            if active and all(criterion(c.answer_criteria) is not None for c in active):
                report = evaluate_cqs(db, pid, trigger="auto_post_extract", llm_judge=False)
                verdict = next(r for r in report.results if r["cq_id"] == cq.id)
                effect["cq_recheck"] = {k: verdict[k] for k in ("answerable", "coverage", "missing")}
                effect["evaluation_id"] = report.id
            else:
                index = project_path_index(db, RetrievalQuery(project_id=pid, question=cq.question), force=True)
                effect["cq_recheck"] = assess(index, spec, question=cq.question)
    item.result_ref = effect
    return effect

def repair_build_gaps(db, project_id, evaluation, model_config_id):
    """One bounded pass over distinct live source anchors after a fresh evaluation."""
    if not _allowed() or not _persist_allowed():
        return {}
    anchors = {}
    focus = []
    for row in evaluation.results or []:
        plan = row.get("repair_plan") or {}
        if row.get("answerable") or not plan.get("entities"):
            continue
        for anchor in plan["entities"]:
            anchors.setdefault((anchor.get("doc"), anchor.get("chunk")), anchor)
        focus.append(dict(question=row["question"][:320], failed=True, missing=str(row.get("missing") or "")[:240]))
        if len(focus) >= 6:
            break
    if not anchors:
        return {}
    plan = dict(entities=list(anchors.values())[:MAX_CHUNKS], gap="构建后能力问题缺口")
    result = execute_repair_plan(db, project_id, plan, mode="reextract", model_config_id=model_config_id, focus=focus)
    summary = {k: result[k] for k in ("status", "estimated_calls", "recovered_count")}
    summary["added"] = 0
    if result["status"] != "success":
        return summary

    from types import SimpleNamespace

    from app.services.cq_acceptance import criterion
    from app.services.cq_service import evaluate_cqs, list_cqs
    from app.services.review_service import ReviewStateError

    # Re-evaluate locally inside the savepoint only for fully structured suites.
    active = list_cqs(db, project_id, enabled_only=True)
    if not active or not all(criterion(q.answer_criteria) is not None for q in active):
        summary["status"] = "no_structured_verdict"
        return summary
    baseline = {r["cq_id"] for r in evaluation.results if r.get("answerable")}
    failed = {r["cq_id"] for r in evaluation.results if r.get("repair_plan") and not r.get("answerable")}
    attempts = 0
    for record in result["recovered"]:
        predicate = record.get("predicate")
        quote = record.get("evidence") or ""
        if not predicate or not all(word and word in quote for word in
                                    (record.get("subject_label"), predicate, record.get("object_label"))):
            continue
        if attempts >= 3:
            break
        attempts += 1
        key = hashlib.sha256(json.dumps(record, sort_keys=True, default=str).encode()).hexdigest()[:20]
        item = SimpleNamespace(project_id=project_id, payload=record, id="auto_" + key)
        try:
            with db.begin_nested():
                _append_repair(db, item, during_build=True)
                updated = evaluate_cqs(db, project_id, trigger="auto_post_extract", llm_judge=False)
                passed = {r["cq_id"] for r in updated.results if r.get("answerable")}
                if not baseline.issubset(passed) or not (passed & failed):
                    raise ReviewStateError("本轮未改善目标问题")
            summary.update(added=1, evaluation_id=updated.id, status="improved")
            break
        except ReviewStateError:
            db.info.pop("explicit_paths", None)
    if not summary["added"]:
        summary["status"] = "no_change"
    return summary
