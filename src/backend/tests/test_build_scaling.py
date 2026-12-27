"""大图消解、批量复验及能力问题取样的回归测试。"""

from types import SimpleNamespace
from unittest.mock import Mock

from app.adapters.axiom_gates import find_data_contradictions
from app.adapters.resolution import detect_duplicates
from app.services.cq_service import sample_cq_documents


def test_pair_budget_preserves_global_order_across_classes():
    rows = [
        dict(id=i, label=name, class_label=cls)
        for i, (name, cls) in enumerate(
            [
                ("服务1", "服务"),
                ("北馆", "地点"),
                ("服务2", "服务"),
                ("南馆", "地点"),
                ("查询服务", "服务"),
                ("中心", "地点"),
            ]
        )
    ]
    batches = []

    def embed(texts):
        batches.append(texts)
        return [[1.0, float(i)] for i, _ in enumerate(texts)]

    detect_duplicates(rows, embeddings_fn=embed, max_vector_pairs=2)
    # 服务1和服务2只差编号，前两个合法候选是 (0,4) 和 (1,3)。
    assert batches[-1] == ["服务1", "北馆", "南馆", "查询服务"]


def test_changed_axiom_rechecked_on_same_facts():
    entities = [dict(id=i, label=str(i), class_label="地点") for i in range(3)]
    edges = [dict(subject_id=0, object_id=i, predicate="包含") for i in (1, 2)]
    schema = {"object_properties": [{"label": "包含"}]}
    cache = {}
    assert not find_data_contradictions(schema, entities, edges, fact_cache=cache)
    schema["object_properties"][0]["functional"] = True
    assert find_data_contradictions(schema, entities, edges, fact_cache=cache) == (
        find_data_contradictions(schema, entities, edges)
    )
    assert find_data_contradictions(schema, entities, edges, fact_cache=cache)


def test_sample_spreads_across_documents_and_skips_partial_record():
    db = Mock()
    index = db.query.return_value.join.return_value.filter.return_value.order_by.return_value
    index.yield_per.return_value = [
        (1, 1, {"record_format": "incomplete", "record_start": 0}),
        (2, 1, {"record_start": 100}),
        (3, 1, {"record_start": 100}),
        (4, 1, {}),
        (5, 1, {}),
        (6, 1, {}),
        (7, 2, {}),
    ]
    db.query.return_value.filter.return_value = [SimpleNamespace(id=i, meta={}, text=f"段{i}") for i in range(1, 8)]
    assert sample_cq_documents(db, 1, limit=3) == ["段2", "段6", "段7"]


def test_many_independent_duplicate_clusters_keep_canonical_and_members():
    rows = [dict(id=i, label=f"NODE-{i // 2:05d}", class_label="主机") for i in range(4000)]
    clusters = detect_duplicates(rows, blocking="exact")
    assert len(clusters) == 2000
    assert all(
        c.member_ids == [2 * k, 2 * k + 1] and c.canonical_id == 2 * k and not c.needs_review
        for k, c in enumerate(clusters)
    )


def test_identical_labels_with_conflicting_scope_never_auto_merge():
    rows = [
        dict(id=i, label="订单库", class_label="服务", props={"env": env}) for i, env in enumerate(("生产", "测试"))
    ]
    (cluster,) = detect_duplicates(rows, blocking="exact")
    assert cluster.needs_review


def test_graph_property_count_includes_class_properties_without_double_counting():
    from app.services.skeleton_service import schema_counts

    schema = {
        "classes": [
            {"label": "订单", "properties": [{"name": "编号"}, {"name": "金额"}]},
            {"label": "客户", "properties": [{"name": "编号"}, {"name": " "}]},
        ],
        "object_properties": [{"label": "提交"}],
        "datatype_properties": [],
    }
    assert schema_counts(schema) == (2, 1, 2)
    schema["datatype_properties"] = [{"name": " 金额 "}, {"name": "备注"}]
    assert schema_counts(schema) == (2, 1, 3)
    assert schema_counts({}) == (0, 0, 0)


def test_scoped_identity_is_stable_and_conflicts_are_not_unified():
    from app.adapters.object_identity import identity_map

    schema = {"classes": [{"label": "合同", "identity_keys": ["年", "编号"],
                           "identity_scope": ["机构"], "identity_conflicts": ["币种"]}]}
    def record(i, org, currency):
        return {"id": str(i), "data": {"class_label": "合同", "properties": {
            "年": 2026, "机构": org, "编号": "01", "币种": currency}}}
    records = [record(1, "甲", "人民币"), record(2, "乙", "人民币"), record(3, "甲", "人民币"), record(4, "", "人民币")]
    result = identity_map(records, schema, 1)
    assert result == identity_map(records[::-1], schema, 1)
    assert result["missing"] == ["4"] and len(result["objects"]) == 2
    assert result["objects"] != identity_map(records, schema, 2)["objects"]
    conflict = identity_map(records + [record(5, "甲", "美元")], schema, 1)
    assert conflict["conflicts"] == [{"members": ["1", "3", "5"], "fields": ["币种"]}]
    assert len(conflict["objects"]) == 1


def test_document_fact_audit_direction_cardinality_and_deleted_sources():
    from app.services.fact_audit import audit_facts
    from app.tasks.extract_tasks import _build_instance_edges

    nodes = [{"id": k, "data": dict(type="owl:NamedIndividual", class_label=cls,
             source_document_id=1, source_chunk_no=0, source_quote=k)}
             for k, cls in (("A", "公司"), ("B", "合同"), ("C", "合同"))]
    rows = [SimpleNamespace(document_id=i, chunk_index=0) for i in [2, 1]]
    chunks = [{"index": i, "text": "A签署B"} for i in range(2)]
    relations = [SimpleNamespace(chunk_index=i, subject_label=a, predicate="签署", object_label=b,
                                 evidence=a+"签署"+b) for i, a, b in
                 [(0,"A","B"), (1,"A","B"), (1,"A","B"), (0,"A","C"), (1,"C","A")]]
    stats = {}
    relations.append(SimpleNamespace(subject_label="A", object_label="unknown"))
    edges = _build_instance_edges(relations, {k:k for k in "ABC"}, chunks, rows, stats=stats)
    assert stats == {"missing_endpoints": 1}
    assert len(edges) == 3 and len(edges[0]["data"]["additional_sources"]) == 1
    gd = dict(nodes=nodes, edges=edges, schema={"object_properties": [
        {"label": "签署", "domain": "公司", "range": "合同", "functional": True}]})
    audit = audit_facts(gd, {(1, 0)})
    assert audit == dict(total=3, anchored=2, incompatible=1, missing_endpoints=0, cardinality=1, undeclared=0)
    assert audit_facts(gd, set())["anchored"] == 0


def test_path_acceptance_requires_exact_target_set_and_direction():
    from app.adapters.graph_paths import Edge, Vertex, PathIndex
    from app.services.cq_acceptance import assess

    g = PathIndex([Vertex(i, name, "节点", {}, 1, 0) for i, name in enumerate(
        ["甲公司", "甲合同", "一号项目", "二号项目"])],
        [Edge(0, "签署", 1, 0), Edge(1, "涉及", 2, 0), Edge(1, "涉及", 3, 0)], {1: "合同"})
    spec = dict(subject="甲公司", predicates=["签署", "涉及"], targets=["二号项目", "一号项目"])
    assert assess(g, spec)["answerable"]
    assert not assess(g, dict(spec, count=1))["answerable"]
    assert not assess(g, dict(spec, targets=["一号项目"]))["answerable"]
    assert not assess(g, dict(spec, subject="甲合同", predicates=["签署"]))["answerable"]
    assert not assess(g, dict(spec, predicates=["涉及"]))["answerable"]


def test_reorder_and_delete_do_not_reextract_other_documents(monkeypatch):
    from app.adapters import extraction
    cache = {}
    monkeypatch.setattr(extraction, "_cache_get", cache.get)
    monkeypatch.setattr(extraction, "_cache_put", cache.__setitem__)
    def run(rows, base="urn:test", classes=None):
        return extraction.extract_instances(
            [dict(index=i, document_id=doc, chunk_no=0, text=body) for i, (doc, body) in enumerate(rows)],
            {"classes": classes or {"合同": []}}, base,
            llm_call=lambda *_: {"entities": [], "relations": []})
    rows = [(1, "甲方签署合同。"), (2, "乙方审核合同。")]
    assert run(rows).cache_hits == 0
    assert run(rows[::-1]).cache_hits == 2
    assert run(rows[1:]).cache_hits == 1
    assert run(rows, "urn:other").cache_hits == 0
    assert run(rows, classes={"订单": []}).cache_hits == 0
    assert run([rows[0], (2, "乙方撤销合同。")]).cache_hits == 1


def test_merge_review_index_is_project_and_class_scoped(db, project, monkeypatch):
    from app.infrastructure.database import Entity, ReviewItem
    from app.services import resolution_service as rs
    from app.services.auto_adjudication import run_auto_adjudication
    from sqlalchemy import event

    for i in range(50):
        for env in ("甲", "乙"):
            db.add(Entity(project_id=project.id, label=f"门店{i}", label_normalized=f"门店{i}",
                          uri=f"urn:test:{env}{i}", class_label="门店", props={"env": env}))
    db.flush()
    queries = []
    monkeypatch.setattr(rs, "_embeddings_fn", lambda *_: None)
    def trace(conn, cursor, statement, *args):
        if "FROM review_items" in statement:
            queries.append(statement)
    conn = db.connection()
    event.listen(conn, "before_cursor_execute", trace)
    try:
        result = rs.run_resolution(project.id, db=db, blocking="exact")
        assert result["review_created"] == 50 and len(queries) == 1
    finally:
        event.remove(conn, "before_cursor_execute", trace)
    assert rs.run_resolution(project.id, db=db, blocking="exact")["review_created"] == 0
    run_auto_adjudication(project.id, db=db, level="fast")
    assert db.query(ReviewItem).filter_by(project_id=project.id, status="pending", priority="high").count() == 50


def test_repeated_numbered_objects_skip_pairwise_phonetic_comparisons(monkeypatch):
    from app.adapters import resolution
    monkeypatch.setattr(resolution, "_pinyin_similar", lambda *_: 1/0)
    rows = [dict(id=i, label=f"协议{i}号", class_label="协议") for i in range(3000)]
    assert not resolution.detect_duplicates(rows)


def test_step_details_exclude_ordinary_edges_and_explain_identity(db, project, user):
    from app.api.ai_actions import build_step_details
    from app.tasks.pipeline_tasks import _sub_step_result

    edge = {"domain": "应用", "range": "主机", "label": "部署于",
            "_source_chunk_index": 0, "evidence": '{"from":"订单系统","to":"主机1"}'}
    project.graph_data = {"schema": {"object_properties": [edge], "classes": [{"label": "应用"}, {"label": "主机"}]}}
    db.flush()
    assert not build_step_details(project.id, "schema", "stitch", 20, user, db)["items"]
    assert _sub_step_result("schema", "stitch", {"stitched_relations": 0}) == "未新增跨段落关系"
    project.graph_data = {"schema": {"object_properties": [edge, dict(edge, _stitched=True)]},
                          "identity_discovery": {"limited": True, "decisions": [{
                              "type": "主机", "labels": ["主机1", "主机1"], "canonical": "one",
                              "decision": "SAME", "evidence": {"model_verdict": "SAME",
                              "shared_fields": ["interface_name", "ip"]}}]}}
    db.flush()
    result = build_step_details(project.id, "schema", "stitch", 20, user, db)
    assert result["total"] == 1 and "终点：主机1" in result["items"][0]["detail"]
    result = build_step_details(project.id, "resolution", "detect", 20, user, db)
    assert result["notice"] and result["total"] == 1
    assert "接口名称、IP 地址一致" in result["items"][0]["detail"]


def test_skipped_validation_is_not_a_violation():
    from app.api.pipeline import _decision_row
    from app.infrastructure.database import ReviewItem
    row = _decision_row(ReviewItem(item_type="conflict_axiom", status="approved",
        payload={"conflict_type": "logical", "conflicting_values": [
            "数据图 120000 三元组超过护栏 100000，本轮跳过 SHACL 验证"]},
        result_ref={"auto_rule": "conflict_axiom:fast"}))
    assert row["outcome"] == "已跳过检查"
    assert "120,000" in row["details"][0][1]


def test_build_decisions_separate_model_rule_and_tasks(db, project, user, monkeypatch):
    from app.api import pipeline
    from app.infrastructure.database import ReviewItem

    monkeypatch.setattr(pipeline, "pipeline_running_task_id", lambda _: "current")
    for task, rule in [("old", "llm_review:entity_merge"), ("current", "llm_review:entity_merge"),
                       ("current", "stale_merge")]:
        db.add(ReviewItem(project_id=project.id, item_type="entity_merge", payload={},
                          status="rejected", result_ref={"build_task_id": task, "auto_rule": rule,
                          "build_stage": "conflicts" if rule == "stale_merge" else "adjudicate"}))
    db.flush()
    result = pipeline.pipeline_decisions(project.id, "current", "model", 1, user, db)
    assert (result["total"], result["models"]) == (2, 1)
    assert [r["outcome"] for r in result["items"]] == ["保持独立"]
    rules = pipeline.pipeline_decisions(project.id, "current", "rule", 1, user, db)
    assert [r["outcome"] for r in rules["items"]] == ["已跳过"]
    final = pipeline.pipeline_decisions(project.id, "current", "all", 1, user, db, stage="adjudicate")
    assert final["total"] == final["models"] == 1
    conflict = pipeline.pipeline_decisions(project.id, "current", "all", 1, user, db, stage="conflicts")
    assert conflict["total"] == 1 and conflict["models"] == 0
    row = pipeline._decision_row(ReviewItem(item_type="conflict_axiom", status="approved",
        reason="logical 冲突: shacl", result_ref={"auto_rule": "conflict_axiom:fast"}))
    assert row["subject"] == "数据一致性检查" and not row["details"]
    assert "未单独调用大模型复核" in row["reason"]


def test_auto_review_filter_precedes_pagination(db, project, user):
    from app.api.reviews import list_project_reviews
    from app.infrastructure.database import ReviewItem

    items = [
        ReviewItem(project_id=project.id, item_type="new_class", payload={},
                   priority="medium", status=status, result_ref=ref)
        for status, ref in [("approved", {}), ("rejected", {"auto_rule": "llm"}),
                            ("approved", {"auto_rule": "llm"})]
    ]
    db.add_all(items)
    db.flush()
    for offset in (0, 1):
        result = list_project_reviews(project.id, status=None, type=None, priority=None,
                                      offset=offset, limit=1, auto_only=True, db=db, current_user=user)
        assert result["total"] == 2
        assert result["items"][0]["id"] == items[1 + offset].id


def test_shared_acceptance_requires_meeting_and_targets_with_gap():
    import json

    from app.adapters.graph_paths import Edge, PathIndex, Vertex
    from app.services.cq_acceptance import assess, criterion

    vertices = [
        Vertex(1, "个案查询服务数据库", "微服务", {"level": 0}, 1, 0),
        Vertex(2, "vm-a", "虚拟机", {"ip": "10.0.0.1"}, 1, 0),
        Vertex(3, "SW-1", "SAN交换机", {"name": "SW-1", "ip": "10.0.1.1"}, 1, 0),
        Vertex(4, "业务系统", "微服务", {"level": 0}, 1, 0),
        Vertex(5, "目标数据库", "微服务", {"level": 1}, 1, 0),
        Vertex(6, "vm-b", "虚拟机", {"ip": "10.0.0.2"}, 1, 0),
        Vertex(7, "SW-1 [B]", "SAN交换机", {"name": "SW-1", "ip": "10.0.1.1"}, 1, 0),
    ]
    edges = [Edge(a, "连接", b, a)
             for a, b in ((1, 2), (2, 3), (4, 5), (5, 6), (6, 7))]
    graph = PathIndex(vertices, edges, {1: "拓扑.xlsx"})

    spec = {"expected_shared": {
        "anchor": "个案查询服务数据库", "targets": ["目标数据库"],
        "meetings": ["SW-1"], "hops": 4}}
    parsed = criterion(json.dumps(spec, ensure_ascii=False))
    ok = assess(graph, parsed)
    assert ok["answerable"] and ok["coverage"] == 1.0 and ok["source_count"] == 1

    bad_meeting = assess(graph, {"expected_shared": {
        "anchor": "个案查询服务数据库", "targets": ["目标数据库"],
        "meetings": ["SW-9"], "hops": 4}})
    assert not bad_meeting["answerable"]
    assert bad_meeting["gap"] == "meeting_mismatch"
    assert bad_meeting["needs_rebuild"] is False

    missing_target = assess(graph, {"expected_shared": {
        "anchor": "个案查询服务数据库", "targets": ["不存在的库"],
        "meetings": ["SW-1"], "hops": 4}})
    assert not missing_target["answerable"]
    assert missing_target["gap"] == "target_missing"
    assert missing_target["needs_rebuild"] is True

    from app.services.cq_acceptance import repair_plan
    plan = repair_plan(graph, {"expected_shared": {
        "anchor": "个案查询服务数据库", "targets": ["不存在的库"],
        "meetings": ["SW-1"], "hops": 4}}, missing_target)
    assert plan and plan["execute"] == "rerun_extraction"
    assert plan["entities"] and plan["gap"] == "target_missing"


def test_cq_repair_defaults_to_dry_run_and_requires_switch(monkeypatch):
    """补抽执行器默认拒绝真正重抽；未开开关时返回 refused、不写数据。"""
    from app.services.cq_repair import execute_repair_plan

    monkeypatch.delenv("CQ_REPAIR_ALLOW_REEXTRACT", raising=False)
    refused = execute_repair_plan(None, 412, {"entities": []}, mode="reextract")
    assert refused["refused"] and refused["persisted"] is False
    try:
        execute_repair_plan(None, 412, {}, mode="bogus")
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("非法 mode 应抛 ValueError")


def test_cq_repair_apply_requires_persist_switch(monkeypatch):
    """apply 模式必须同时开启重抽与持久化开关；缺一个都拒绝且不写数据。"""
    from app.services.cq_repair import execute_repair_plan

    plan = {"entities": []}
    monkeypatch.setenv("CQ_REPAIR_ALLOW_REEXTRACT", "1")
    monkeypatch.delenv("CQ_REPAIR_PERSIST", raising=False)
    refused = execute_repair_plan(None, 412, plan, mode="apply")
    assert "CQ_REPAIR_PERSIST" in (refused.get("refused") or "")
    assert refused["persisted"] is False

    monkeypatch.delenv("CQ_REPAIR_ALLOW_REEXTRACT", raising=False)
    refused2 = execute_repair_plan(None, 412, plan, mode="apply")
    assert "CQ_REPAIR_ALLOW_REEXTRACT" in (refused2.get("refused") or "")


def test_repair_scoped_evidence_and_failure(db, project, monkeypatch):
    from datetime import datetime
    from app.infrastructure.database import UploadedDocument, DocumentChunk, PipelineIssue
    from app.services.cq_repair import execute_repair_plan, _target_rows
    from app.adapters import extraction

    project.graph_data = {"schema": {"classes": [{"label": "机构"}]}}
    doc = UploadedDocument(project_id=project.id, filename="资料.txt", file_path="local")
    db.add(doc)
    db.flush()
    db.add(DocumentChunk(document_id=doc.id, chunk_index=7, text="甲机构"))
    db.flush()
    plan = {"entities": [{"doc": doc.id, "chunk": 7}]}
    assert not _target_rows(db, project.id + 1, plan)
    monkeypatch.setenv("CQ_REPAIR_ALLOW_REEXTRACT", "1")
    monkeypatch.setenv("CQ_REPAIR_PERSIST", "1")
    result = extraction.ExtractionResult(failed_chunks=1)
    monkeypatch.setattr(extraction, "extract_instances", lambda *a, **k: result)
    def apply():
        return execute_repair_plan(db, project.id, plan, mode="apply")
    failed = apply()
    assert failed["error"] and not failed["stopped"]
    result.failed_chunks = 0
    result.entities.append(extraction.ExtractedEntity(label="甲机构", class_label="机构", evidence="甲机构"))
    assert apply()["staged_created"] == 1
    evidence = db.query(PipelineIssue).filter_by(project_id=project.id, code="cq_repair_candidate").one().evidence
    assert evidence["source_document_id"] == doc.id and evidence["chunk_no"] == 7
    assert apply()["status"] == "no_change"
    doc.deleted_at = datetime.now()
    db.flush()
    assert apply()["refused"]


def test_cq_review_append_and_recheck(db, project, user):
    import hashlib
    import json
    from app.infrastructure.database import (
        CompetencyQuestion, DocumentChunk, Entity, Project, ReviewItem, UploadedDocument,
    )
    from app.services.cq_repair import _stage_candidates
    from app.services.review_service import decide_item
    from app.services.graph_rows import append_graph_rows

    text = "云杉公司签署远航合同"
    doc = UploadedDocument(project_id=project.id, filename="合同.txt", file_path="local")
    db.add(doc)
    db.flush()
    db.add(DocumentChunk(document_id=doc.id, chunk_index=1, text=text))
    cq = CompetencyQuestion(project_id=project.id, question="云杉公司签署什么合同？", enabled=True,
                            answer_criteria=json.dumps({"expected_path": {
                                "subject": "云杉公司", "predicates": ["签署"], "targets": ["远航合同"]}}))
    db.add(cq)
    nodes = [
        dict(id="class", data=dict(label="合同", type="owl:Class")),
        dict(id="start", data=dict(label="云杉公司", class_label="公司", type="owl:NamedIndividual",
             source_document_id=doc.id, source_chunk_no=1, source_quote=text)),
    ]
    gd = dict(nodes=nodes, edges=[], schema=dict(classes=[dict(label="公司"), dict(label="合同")],
              object_properties=[dict(label="签署", domain="公司", range="合同")]))
    db.query(Project).filter_by(id=project.id).update({"graph_data": gd}, synchronize_session=False)
    append_graph_rows(db, project.id, nodes, [], {})
    original_id = db.query(Entity.id).filter_by(project_id=project.id, label="云杉公司").scalar()
    base = dict(source_document_id=doc.id, chunk_index=1, evidence=text,
                source_digest=hashlib.sha256(text.encode()).hexdigest())
    assert _stage_candidates(db, project.id, [
        dict(base, label="远航合同", class_label="合同"),
        dict(base, subject_label="云杉公司", predicate="签署", object_label="远航合同")
    ], "edge_missing", cq.id) == (2, 0)
    a, b = db.query(ReviewItem).filter_by(project_id=project.id).order_by(ReviewItem.id).all()
    assert not decide_item(a, user, "approve", db=db)["effect"]["cq_recheck"]["answerable"]
    decision = decide_item(b, user, "approve", db=db)["effect"]
    assert decision["cq_recheck"]["answerable"] and decision["evaluation_id"]
    assert db.query(Entity.id).filter_by(project_id=project.id, label="云杉公司").scalar() == original_id


def test_extraction_prefixed_json_is_not_empty():
    from app.infrastructure.llm_client import LLMClient
    from app.adapters.extraction import _validate_instance_payload
    raw = 'The example {} is not a result. {"entities":[{"label":"乙","props":{},"evidence":"乙{公司"}],"relations":[]} END'
    result = LLMClient._repair_truncated_json(None, raw)
    assert _validate_instance_payload(result)[0]["entities"][0]["label"] == "乙"
    assert _validate_instance_payload({})[0] is None
    assert _validate_instance_payload(dict(classes=[], instances=[], object_types=[], link_types=[], links=[]))[0] is None
    assert _validate_instance_payload(dict(entities=[], relations=[]))[0] is not None
