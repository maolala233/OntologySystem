from app.adapters.graph_paths import Edge, PathIndex, Vertex


def node(i, name, kind, **props):
    return Vertex(i, name, kind, props, 9, i)


def paths():
    return PathIndex(
        [
            node(1, "支付服务数据库", "微服务", system_code="PAY01"),
            node(2, "payvm1", "虚拟机", ip_label="PAY:DB:SC:DBS:MYSQL-1", ip="10.1.1.2"),
            node(3, "payvm2", "虚拟机", ip_label="PAY:DB:SC:IMD:Redis"),
            node(4, "host01", "宿主机"),
            node(5, "group1", "主机组"),
            node(6, "pool1", "存储池"),
            node(7, "disk1", "存储节点"),
            node(8, "服务乙", "微服务", system_code="PAY010"),
            node(9, "payvm3", "虚拟机", ip_label="PAY:DB:SC:DBS:MYSQL"),
            node(10, "host02", "宿主机"),
        ],
        [Edge(a, "连接", b, a) for a, b in [(1, 2), (1, 3), (2, 4), (3, 4), (4, 5), (5, 6), (6, 7), (8, 9), (9, 10)]],
        {9: "拓扑.xlsx"},
    )


def test_role_on_vertex_is_not_a_database_edge_or_a_site_code():
    graph = paths()
    (src,) = graph.sources("PAY01 的虚拟机中，哪些是数据库类型？", 8)
    assert src.object_count == 1
    assert "payvm1" in src.quote and "MYSQL-1" in src.quote and "10.1.1.2" in src.quote
    assert "payvm2" not in src.quote and "payvm3" not in src.quote
    (src,) = graph.sources("支付服务数据库有哪些虚拟机？", 8)
    assert src.object_count == 2
    assert "payvm2" in src.quote and "payvm3" not in src.quote
    assert not graph.paths("NOTPAY01 有多少数据库虚拟机？", 8)
    assert not graph.paths("PAY01 和 payvm3 有什么联系？", 8)


def test_directed_paths_include_intermediate_nodes_and_respect_depth():
    graph = paths()
    assert not graph.sources("PAY01 经虚拟机连接哪个存储节点？", 4)
    (src,) = graph.sources("PAY01 经虚拟机连接哪个存储节点？", 5)
    assert src.entities == ["支付服务数据库", "payvm1", "host01", "group1", "pool1", "disk1"]
    assert src.source_document_id == 9 and src.chunk_index == 6
    (src,) = graph.sources("10.1.1.2 属于哪个微服务？", 8)
    assert "←" in src.quote and src.entities == ["payvm1", "支付服务数据库"]
    assert not graph.paths("payvm1 到 payvm2 的路径", 8)
    assert graph.sources("PAY01 连接几个宿主机？", 8)[0].object_count == 1


def test_fan_out_is_counted_before_display_limit():
    vertices = [node(1, "馆藏部", "部门")] + [node(i, f"展柜编号-{i}", "展柜") for i in range(2, 303)]
    vertices.append(node(303, "孤本甲", "手稿"))
    edges = [Edge(1, "管理", i, i) for i in range(2, 303)] + [Edge(302, "收藏", 303, 304)]
    graph = PathIndex(vertices, edges, {9: "文献档案"})
    (src,) = graph.sources("馆藏部管理哪些展柜", 8)
    assert src.object_count == 301 and "仅展示" in src.quote
    assert "孤本甲" in graph.sources("馆藏部经展柜收藏哪些手稿", 8)[0].quote


def test_gap_reports_only_the_depth_requested():
    graph = paths()
    (src,) = graph.sources("PAY01 直接连接哪个宿主机？", 8, explain_gap=True)
    assert "1 跳内未找到" in src.quote and "host01" not in src.quote
    (src,) = graph.sources("PAY01 间接连接哪个宿主机？", 8, explain_gap=True)
    assert "host01" in src.quote


def test_layered_import_retains_type_and_uses_specific_categories():
    import json

    from app.adapters.explicit_graph import ExplicitGraphs
    from app.adapters.extraction import SchemaExtractionResult
    from app.tasks.extract_tasks import _tbox_from_graph

    raw = json.dumps(
        {
            "nodes": [
                dict(id=1, name="左端", category="交换机", type="平台", level=0),
                dict(id=2, name="右端", category="端口", type="平台", level=1),
            ],
            "edges": [{"from": 1, "to": 2}, {"from": 2, "to": 1, "relation": "回连"}],
        }
    )
    chunk = dict(
        text=raw,
        index=0,
        doc="站点",
        meta=dict(
            record_format="graph",
            record_start=0,
            record_end=len(raw),
            fragment_start=0,
            json_start=0,
            json_end=len(raw),
        ),
    )
    scan = ExplicitGraphs()
    assert not scan.consume([chunk])
    schema = SchemaExtractionResult()
    scan.merge_schema(schema)
    tbox = _tbox_from_graph({"schema": dict(**schema.model_dump(), explicit_graph=True, layered_graph=True)})
    items = ExplicitGraphs()
    assert not items.consume([chunk], tbox=tbox)
    assert [item.class_label for item in items.entities] == ["交换机", "端口"]
    assert items.entities[1].props["type"] == "平台"
    assert [r.predicate for r in items.relations] == ["交换机连接端口", "回连"]
    old = dict(explicit_graph=True, classes={"平台": []}, object_properties={"连接": {}, "回连": {}})
    legacy = ExplicitGraphs()
    assert not legacy.consume([chunk], tbox=old)
    assert legacy.relations[0].predicate == "连接"


def test_retrieval_keeps_paths_before_text_for_count_and_stream_errors(monkeypatch):
    from app.adapters import graph_paths, retrieval

    graph = paths()
    monkeypatch.setattr(
        graph_paths, "path_sources", lambda db, q, **kw: graph.sources(q.question, q.max_expansion_hops, **kw)
    )
    monkeypatch.setattr(retrieval, "_vector_sources", lambda *_: [])
    monkeypatch.setattr(retrieval, "_keyword_sources", lambda *_: [])

    class Offline:
        def call_llm_stream(self, **kwargs):
            raise ConnectionError("offline")

        def call_llm_text(self, **kwargs):
            raise ConnectionError("offline")

    q = retrieval.RetrievalQuery(project_id=4, question="PAY01 的虚拟机接了多少个主机组？", qa_mode="grounded")
    result = retrieval.query_with_reasoning(q, db=object())
    # P0：确定性路径题不再依赖模型，离线也返回已核验路径证据
    assert not result.failed and "主机组" in result.answer
    events = list(retrieval.iter_answer(q, db=object(), llm=Offline()))
    assert events[-1][0] == "done" and not any(k == "error" for k, _ in events)
    assert "主机组" in events[-1][1].answer


def test_both_modes_generate_from_path_evidence(monkeypatch):
    from app.adapters import graph_paths, retrieval

    graph = paths()
    monkeypatch.setattr(
        graph_paths, "path_sources", lambda db, q, **kw: graph.sources(q.question, q.max_expansion_hops, **kw)
    )

    def unexpected(*args):
        raise AssertionError("anchored path should not require vector search")

    monkeypatch.setattr(retrieval, "_vector_sources", unexpected)
    q = retrieval.RetrievalQuery(project_id=4, question="支付服务数据库（PAY01）对应哪些虚拟机和宿主机？", qa_mode="grounded")

    class Model:
        model = "test-model"

        def call_llm_text(self, **kwargs):
            assert "2 跳路径" in kwargs["user_prompt"] and "间接关联" in kwargs["user_prompt"]
            return "模型综合结果 [1]"

        def call_llm_stream(self, **kwargs):
            yield self.call_llm_text(**kwargs)

    sync = retrieval.query_with_reasoning(q, db=object(), llm=Model())
    events = list(retrieval.iter_answer(q, db=object(), llm=Model()))
    assert events[-1][1].answer == sync.answer
    assert sync.answer == "模型综合结果 [1]" and sync.model == "test-model"
    assert "payvm1" in sync.sources[0].quote and "payvm3" not in sync.sources[0].quote
    assert sync.sources[0].object_count == 1
    assert sync.retrieval_trace[-1]["stage"] == "大模型综合"


def test_cross_record_text_hits_do_not_mix(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.adapters import retrieval

    db = MagicMock()
    rows = [
        SimpleNamespace(
            document_id=9,
            chunk_index=i,
            text=f"记录 {i}",
            char_start=0,
            char_end=5,
            meta={"record_format": "graph", "record_start": i},
        )
        for i in [1, 2, 3]
    ]
    db.query.return_value.join.return_value.filter.return_value = rows
    q = retrieval.RetrievalQuery(project_id=4, question="PAY01 对应哪个数据库虚拟机？")
    graph = paths().sources(q.question, 8)
    hits = [
        retrieval.RetrievedSource(doc_file="拓扑.xlsx", quote="", source_document_id=9, chunk_index=i) for i in (2, 3)
    ]
    retrieval._document_context(hits, q, db, graph)
    assert [s.chunk_index for s in hits] == [2]


def test_missing_edge_does_not_borrow_host_from_another_pod():
    graph = PathIndex(
        [
            node(1, "办公系统", "微服务"),
            node(2, "app-redis-0", "容器Pod"),
            node(3, "node-alpha", "容器Node节点"),
            node(4, "app-api-0", "容器Pod"),
            node(5, "node-beta", "容器Node节点"),
            node(6, "host-beta", "宿主机"),
        ],
        [Edge(a, "连接", b, a) for a, b in [(1, 2), (2, 3), (1, 4), (4, 5), (5, 6)]],
        {9: "拓扑.xlsx"},
    )
    (src,) = graph.sources("办公系统的 Redis Pod 对应哪台宿主机？", 8, explain_gap=True)
    assert "未找到" in src.quote and "node-alpha" in src.quote and "host-beta" not in src.quote
    assert graph.sources("办公系统的 Redis Pod 对应哪台宿主机？", 8) == []


def test_shared_paths_are_scoped_candidates_with_both_documents():
    from app.adapters.shared_paths import shared_sources

    vertices = []
    edges = []
    for i, name in enumerate(["服务甲", "服务乙", "服务丙"], 1):
        vertices.extend(
            [
                Vertex(i, name, "服务", {}, i, 0),
                Vertex(i + 10, f"实例{i}", "实例", {}, i, 1),
                Vertex(i + 20, "设备", "设备", {"name": "设备", "ip": "10.1.2.3"}, i, 2),
            ]
        )
        edges.extend([Edge(i, "包含", i + 10, 3), Edge(i + 10, "使用", i + 20, 4)])
    graph = PathIndex(vertices, edges, {i: str(i) for i in range(1, 4)})
    q = "服务甲与服务乙有哪些关系？"
    hits = graph.sources(q, 5)
    assert {s.source_document_id for s in hits} == {1, 2}
    assert all(s.evidence_kind == "inference" and s.path_chunks == [0, 1, 2, 3, 4] for s in hits)
    assert all("服务丙" not in s.quote and "类别、名称和IP一致" in s.quote for s in hits)
    # 预算分离（指南 §4.1）：两侧路径各 2 条边、身份跳 1 次各自记账，
    # hops=3 即可覆盖（旧实现按"左深+右深+身份跳"总成本 2+2+1 比较，会误淘汰）。
    assert graph.sources(q, 2)  # 每侧恰好两跳
    assert graph.sources(q, 3)
    assert graph.sources(q, 5, use_inferred=False)
    assert not graph.sources(q, 5, include_candidates=False)
    assert not graph.sources("服务甲与服务乙直接连接吗", 8)
    graph.nodes[22].props["env"] = "test"
    assert not shared_sources(graph, q, 5)
    graph.nodes[22].props = {"name": "设备", "id": 1}
    assert not shared_sources(graph, q, 5)
    graph.nodes[21].props = graph.nodes[22].props = {"global_id": "asset-101"}
    assert len(shared_sources(graph, q, 5)) == 2


def test_shared_target_filters_peers_not_meeting_nodes():
    """目标（数据库）约束作用在被找的端点；共同节点（SAN 交换机）不受类别限制。"""
    from app.adapters.shared_paths import shared_sources

    vertices = [
        node(1, "个案查询服务数据库", "微服务", level=0, system_code="ODAPCIDB"),
        node(2, "zhhtadhpidb1", "虚拟机", ip="26.21.0.73"),
        Vertex(3, "HT41-X68-R023", "SAN交换机",
               {"name": "HT41-X68-R023", "ip": "10.11.79.24"}, 9, 3),
        node(4, "信息技术管理系统数据库", "微服务", level=0, system_code="ITCMSWDB"),
        node(5, "zhgldb", "虚拟机", ip="22.4.8.96"),
        Vertex(6, "HT41-X68-R023 [ITCMSWDB]", "SAN交换机",
               {"name": "HT41-X68-R023", "ip": "10.11.79.24"}, 9, 6),
        node(7, "其他业务系统", "微服务", level=0, system_code="OTHER"),
        node(8, "othervm", "虚拟机", ip="10.0.0.9"),
        Vertex(9, "HT41-X68-R023 [OTHER]", "SAN交换机",
               {"name": "HT41-X68-R023", "ip": "10.11.79.24"}, 9, 9),
    ]
    edges = [Edge(a, "连接", b, a)
             for a, b in ((1, 2), (2, 3), (4, 5), (5, 6), (7, 8), (8, 9))]
    graph = PathIndex(vertices, edges, {9: "拓扑.xlsx"})

    q = "个案查询服务数据库和哪些数据库有共同关系？"
    hits = graph.sources(q, 4)
    text = "\n".join(s.quote for s in hits)
    assert "信息技术管理系统数据库" in text
    assert "10.11.79.24" in text
    claims = hits[0].verified_claims
    assert claims and claims["groups_total"] == 1
    assert "信息技术管理系统数据库" in claims["groups"][0]["peers"]
    assert "其他业务系统" not in claims["groups"][0]["peers"]
    assert "HT41-X68-R023" in claims["groups"][0]["meetings"]
    assert claims["groups"][0]["direct_edges"] == 0
    assert claims["direct_relation"]["total"] == 0
    # 目标词"数据库"约束的是 peer：同交换机的其他业务系统不应被当作答案
    assert "其他业务系统" not in text
    # 直接关系问题不能拿共享资源充当证据
    assert not graph.sources("个案查询服务数据库和信息技术管理系统数据库直接调用吗", 8)


def test_shared_empty_reports_scope_instead_of_plain_path():
    """共享意图未命中时给出"已核对、未记录"的空状态，不回退普通单跳答案。"""
    vertices = [
        node(1, "个案查询服务数据库", "微服务", level=0, system_code="ODAPCIDB"),
        node(2, "vm-a", "虚拟机", ip="10.0.0.1"),
        Vertex(3, "SW-A", "SAN交换机", {"name": "SW-A", "ip": "10.0.1.1"}, 9, 3),
        node(4, "另一系统数据库", "微服务", level=0, system_code="OTHERDB"),
        node(5, "vm-b", "虚拟机", ip="10.0.0.2"),
        Vertex(6, "SW-B", "SAN交换机", {"name": "SW-B", "ip": "10.0.1.2"}, 9, 6),
    ]
    edges = [Edge(a, "连接", b, a) for a, b in ((1, 2), (2, 3), (4, 5), (5, 6))]
    graph = PathIndex(vertices, edges, {9: "拓扑.xlsx"})

    hits = graph.sources("个案查询服务数据库和哪些数据库有共同关系？", 4)
    text = "\n".join(s.quote for s in hits)
    assert "未记录" in text and "共享关系" in text
    assert "zhhtadhpidb1" not in text and "vm-a" not in text


def test_followup_preserves_full_label_and_numbered_scope():
    from app.api.qa import _followup

    graph = PathIndex(
        [
            node(1, "资产中心", "应用", system_code="SYS1"),
            node(2, "CMDB服务", "应用", system_code="SYS2"),
            node(3, "主机甲", "主机", global_id="AA"),
            node(4, "主机乙", "主机", global_id="AA"),
        ],
        [Edge(1, "使用", 3, 2), Edge(2, "使用", 4, 3)],
        {9: "运维"},
    )
    sources = []
    for text in [
        "SYS1和SYS2的关系",
        "这些共享资源具体有哪些",
        "3. 它们分别经过哪些中间节点",
        "1. 如果这些节点故障影响谁",
    ]:
        question = _followup(text, sources)
        sources = [s.model_dump() for s in graph.sources(question, 17)]
        assert sources[0]["object_count"] == 1 and len(sources[0]["path_details"]) == 2
    assert _followup("其他问题", sources) == "其他问题"


def test_prose_chain_keeps_source_document_per_edge():
    graph = PathIndex(
        [Vertex(i, label, "服务", {}, i, 0) for i, label in enumerate(["网关甲", "应用乙", "数据库丙"], 1)],
        [Edge(1, "访问", 2, 2, 1, (2, 3), "网关甲访问应用乙"), Edge(2, "连接", 3, 4, 2, (), "应用乙连接数据库丙")],
        {1: "手册", 2: "部署说明", 3: "台账"},
    )
    (hit,) = graph.sources("网关甲到数据库丙有哪些路径", 8)
    assert [e["doc"] for e in hit.path_details[0]["edges"]] == [1, 2]
    assert hit.path_chunks == [0, 2, 3]


def test_generated_operations_files_to_mcp(db, project, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.adapters import retrieval
    from app.adapters.chunking import ChunkParams, chunk_text
    from app.adapters.extraction import extract_instances
    from app.infrastructure.database import UploadedDocument, DocumentChunk
    from app.services.parser import process_files
    from app.services.graph_rows import sync_project_rows
    from app.services.mcp_graph_tools import semantic_search
    from app.tasks.extract_tasks import _build_instance_edges, _build_instance_nodes

    rows, docs = [], []
    pairs = [("订单入口", "订单中台"), ("订单中台", "库存服务")]
    for i, (a, b) in enumerate(pairs):
        path = tmp_path / f"运维手册{i}.txt"
        path.write_text(f"{a}调用{b}。", encoding="utf-8")
        doc = UploadedDocument(project_id=project.id, filename=path.name, file_path=str(path))
        db.add(doc)
        db.flush()
        text = process_files([str(path)])
        (chunk,) = chunk_text(text, ChunkParams(chunk_size=512))
        rows.append(dict(index=i, doc=path.name, chunk_no=0, document_id=doc.id, text=chunk.text))
        db.add(DocumentChunk(document_id=doc.id, chunk_index=0, text=chunk.text))
        docs.append(SimpleNamespace(document_id=doc.id, chunk_index=0))

    def fixture(system, user, schema):
        if "请补抽" in user:
            return {"entities": [], "relations": []}
        a, b = next((a, b) for a, b in pairs if f"{a}调用{b}。" in user)
        return dict(
            entities=[dict(label=x, class_label="服务", evidence=x, confidence=0.97) for x in (a, b)],
            relations=[
                dict(subject_label=a, object_label=b, predicate="调用", confidence=0.96, evidence=f"{a}调用{b}。")
            ],
        )

    tbox = {"classes": {"服务": []}, "object_properties": {"调用": {"domain": "服务", "range": "服务"}}}
    result = extract_instances(rows, tbox, "urn:ops", llm_call=fixture, use_cache=False)
    nodes, _, by_label = _build_instance_nodes(result.entities, rows, docs)
    edges = _build_instance_edges(result.relations, by_label, rows, docs)
    assert len(nodes) == 3 and len(edges) == 2
    sync_project_rows(db, project.id, dict(nodes=nodes, edges=edges))
    db.flush()
    monkeypatch.setattr(retrieval, "_vector_sources", lambda *_: [])
    monkeypatch.setattr(retrieval, "_keyword_sources", lambda *_: [])
    response = semantic_search(db, project.id, {"queryText": "订单入口到库存服务的路径"})
    hit = response["items"][0]
    assert [e["doc"] for e in hit["paths"][0]["edges"]] == [d.document_id for d in docs]
    assert hit["evidenceKind"] == "fact"


def test_path_rules_respect_direction_and_disabled_rules(db, project):
    from app.infrastructure.database import OntologyRule
    from app.adapters.retrieval import RetrievalQuery, _path_rules

    db.add(
        OntologyRule(
            project_id=project.id,
            name="归属",
            if_subject_class="微服务",
            if_predicate="连接",
            if_object_class="虚拟机",
            then_predicate="关联",
            enabled=True,
        )
    )
    db.flush()
    graph = paths()
    q = RetrievalQuery(project_id=project.id, question="payvm1属于哪个微服务？")
    sources = graph.sources(q.question, 8)
    (proof,) = _path_rules(q, db, sources)
    assert proof.subject == "支付服务数据库" and proof.object == "payvm1"
    assert proof.evidence_kind == "inference" and proof.predicate == "关联"
    # P0.4 业务推理：列明前提事实与规则 ID
    assert proof.verified_claims["operation"] == "rule_proof"
    assert proof.verified_claims["rule_id"] and proof.verified_claims["premise"] == "连接"
    for kind in ("间接路径", "共享资源候选"):
        assert not _path_rules(q, db, [s.model_copy(update={"predicate": kind}) for s in sources])
    q.use_inferred = False
    assert not _path_rules(q, db, sources)


def test_rule_engine_ignores_disabled_and_unrelated_predicates(db, project):
    from app.infrastructure.database import OntologyRule, Entity, Relation
    from app.services.reasoning_service import _run_rules

    entities = [
        Entity(project_id=project.id, label=name, label_normalized=name, uri="urn:" + name, class_label="应用")
        for name in ["网关", "结算"]
    ]
    db.add_all(entities)
    db.flush()
    db.add(Relation(project_id=project.id, subject_id=entities[0].id, object_id=entities[1].id, predicate="调用"))
    for name, pred, enabled in [("合法", "调用", True), ("禁用", "调用", False), ("无关", "连接", True)]:
        db.add(
            OntologyRule(
                project_id=project.id,
                name=name,
                if_subject_class="应用",
                if_object_class="应用",
                if_predicate=pred,
                then_predicate="依赖",
                enabled=enabled,
            )
        )
    db.flush()
    (result,) = _run_rules(db, project, [], [])
    assert result["rule_name"] == "合法" and result["predicate_label"] == "依赖"


def test_direct_question_checks_both_roots_without_namespace_fallback():
    from app.adapters.retrieval import _paths_sufficient, _build_user_prompt

    nodes = [
        node(1, "甲系统", "服务", system_code="APP01"),
        node(2, "乙系统", "服务", system_code="APP02"),
        node(3, "app01", "命名空间"),
        node(4, "甲设备", "节点", global_id="001"),
        node(5, "乙设备", "节点", global_id="001"),
    ]
    edges = [Edge(1, "连接", 3, 1), Edge(3, "连接", 4, 2), Edge(2, "连接", 5, 3)]
    q = "APP01 和 APP02 是否存在直接业务调用关系？"
    refs = PathIndex(nodes, edges, {9: "部署清单"}).sources(q, 17, explain_gap=True)
    from app.adapters.retrieval import _retrieval_trace

    assert [s.predicate for s in refs] == ["直接关系核对", "共享资源候选"]
    assert "global_id=001" in refs[1].quote
    prompt = _build_user_prompt(q, refs)
    assert "global_id=001" in prompt and "不能单独证明" in prompt
    assert "用一句话回答" not in prompt
    assert PathIndex(nodes, edges, {9: "部署清单"}).sources(q, 17, explain_gap=True, use_inferred=False) == refs
    assert PathIndex(nodes, edges, {9: "部署清单"}).sources(q, 17, explain_gap=True, include_candidates=False) == refs[:1]
    refs = refs[:1]
    check, synthesis = _retrieval_trace(refs, q)
    assert (check["stage"], check["count"], check["refs"]) == ("直接关系核对", 0, [1])
    assert synthesis["count"] == 1
    assert "不代表" not in _build_user_prompt(q, refs)
    assert _paths_sufficient(q, refs) and "用一句话回答" in _build_user_prompt(q, refs)
    assert "共享" not in _build_user_prompt(q, refs) and "疑似" not in _build_user_prompt(q, refs)
    graph = PathIndex(nodes, edges + [Edge(2, "调用", 1, 4)], {9: "部署清单"})
    assert graph.sources(q, 17, explain_gap=True)[0].predicate == "关联路径"


def test_pair_preserves_parallel_predicates_direction_and_indirect_evidence():
    graph = PathIndex(
        [node(1, "甲机构", "机构"), node(2, "乙机构", "机构"), node(3, "丙机构", "机构")],
        [
            Edge(1, "合作", 2, 1),
            Edge(2, "投资", 1, 2),
            Edge(1, "赞助", 2, 3),
            Edge(1, "投资", 3, 4),
            Edge(3, "投资", 2, 5),
        ],
        {9: "投资记录"},
    )
    q = "甲机构是否直接投资乙机构？"
    direct, via = graph.sources(q, 8, explain_gap=True)
    assert {p["edges"][0]["predicate"] for p in direct.path_details} == {"投资", "合作", "赞助"}
    assert "投资 ←" in direct.quote
    assert via.predicate == "间接路径" and "丙机构" in via.quote
    assert graph.sources(q, 1, explain_gap=True) == [direct]
    assert graph.sources("只看直接关系，" + q, 8, explain_gap=True) == [direct]


def test_common_object_and_missing_direct_relation_reach_model(monkeypatch):
    from app.adapters import graph_paths, retrieval

    graph = PathIndex(
        [node(1, "甲公司", "公司"), node(2, "乙公司", "公司"), node(3, "创新中心", "机构")],
        [Edge(1, "资助", 3, 1), Edge(2, "资助", 3, 2)],
        {9: "年报"},
    )
    monkeypatch.setattr(graph_paths, "path_sources", lambda db, q, **kw: graph.sources(q.question, 8, **kw))
    query = retrieval.RetrievalQuery(project_id=1, question="甲公司与乙公司是否有直接投资关系？", qa_mode="grounded")

    class Model:
        model = "offline-test"

        def call_llm_text(self, **kwargs):
            prompt = kwargs["user_prompt"]
            assert "直接关系均为 0 条" in prompt and "同一实例" in prompt and "创新中心" in prompt
            assert "资助" in prompt and "方向正确" in prompt
            return "模型输出 [2][1]"

        def call_llm_stream(self, **kwargs):
            yield self.call_llm_text(**kwargs)

    payload = retrieval.retrieve_structured(query, db=object())
    assert [r["predicate"] for r in payload["results"]] == ["直接关系核对", "共享资源候选"]
    sync = retrieval.query_with_reasoning(query, db=object(), llm=Model())
    stream = list(retrieval.iter_answer(query, db=object(), llm=Model()))
    assert sync.answer == stream[-1][1].answer == "模型输出 [2][1]"
    assert [s["stage"] for s in sync.retrieval_trace] == ["直接关系核对", "共同关联", "大模型综合"]


def test_shared_target_can_be_mid_layer_not_only_root():
    """目标对象处于图中间层时也要能作为端点返回（指南 P0-3）。"""
    vertices = [
        node(1, "个案查询服务", "微服务", level=0, system_code="SVC"),
        node(2, "vm-a", "虚拟机", ip="10.0.0.1"),
        Vertex(3, "SW-1", "SAN交换机", {"name": "SW-1", "ip": "10.0.1.1"}, 9, 3),
        node(4, "业务系统", "微服务", level=0, system_code="BIZ"),
        node(5, "目标数据库", "微服务", level=1, system_code="TDB"),
        node(6, "vm-b", "虚拟机", ip="10.0.0.2"),
        Vertex(7, "SW-1 [TDB]", "SAN交换机",
               {"name": "SW-1", "ip": "10.0.1.1"}, 9, 7),
    ]
    edges = [Edge(a, "连接", b, a)
             for a, b in ((1, 2), (2, 3), (4, 5), (5, 6), (6, 7))]
    graph = PathIndex(vertices, edges, {9: "拓扑.xlsx"})

    hits = graph.sources("个案查询服务和哪些数据库有共同关系？", 4)
    assert "目标数据库" in "\n".join(s.quote for s in hits)


def test_shared_peer_records_dedupe_by_identity():
    """同一已确认对象的多条记录只保留一个端点代表（指南 P0-3）。"""
    vertices = [
        node(1, "个案查询服务数据库", "微服务", level=0, system_code="ODAPCIDB"),
        node(2, "vm-a", "虚拟机", ip="10.0.0.1"),
        Vertex(3, "SW-1", "SAN交换机", {"name": "SW-1", "ip": "10.0.1.1"}, 9, 3),
        Vertex(4, "信息技术管理系统数据库", "微服务",
               {"name": "信息技术管理系统数据库", "ip": "10.9.9.9", "level": 1}, 9, 4),
        Vertex(5, "ITCMSWDB-副本", "微服务",
               {"name": "信息技术管理系统数据库", "ip": "10.9.9.9", "level": 1}, 9, 5),
        node(6, "vm-b", "虚拟机", ip="10.0.0.2"),
        node(7, "vm-c", "虚拟机", ip="10.0.0.3"),
        Vertex(8, "SW-1 [ITCMSWDB]", "SAN交换机",
               {"name": "SW-1", "ip": "10.0.1.1"}, 9, 8),
    ]
    edges = [Edge(a, "连接", b, a)
             for a, b in ((1, 2), (2, 3), (4, 6), (6, 8), (5, 7), (7, 8))]
    graph = PathIndex(vertices, edges, {9: "拓扑.xlsx"})

    text = "\n".join(s.quote for s in graph.sources(
        "个案查询服务数据库和哪些数据库有共同关系？", 4))
    assert "信息技术管理系统数据库" in text
    assert "ITCMSWDB-副本" not in text      # 同身份副本不重复展示
    assert "涉及 2 个起点" in text          # 锚点 + 一个端点代表


def test_shared_answer_guard_requires_meeting_and_no_direct_claim():
    """P0-4 一致性校验：必须覆盖已验证共同资源，且不得把共享表述成直接调用。"""
    from app.adapters.retrieval import RetrievedSource, _shared_answer_violation

    src = RetrievedSource(
        doc_file="拓扑.xlsx",
        quote="共 1 组资源记录匹配",
        predicate="共享资源候选",
        path_details=[
            {"group": 1, "basis": "类别、名称和IP一致", "nodes": [
                {"id": 1, "name": "个案查询服务数据库"},
                {"id": 2, "name": "zhhtadhpidb1"},
                {"id": 3, "name": "HT41-X68-R023"}]},
            {"group": 1, "basis": "类别、名称和IP一致", "nodes": [
                {"id": 4, "name": "信息技术管理系统数据库"},
                {"id": 5, "name": "zhgldb"},
                {"id": 3, "name": "HT41-X68-R023"}]},
        ],
    )
    q = "个案查询服务数据库和哪些数据库有共同关系？"
    assert _shared_answer_violation(
        q, [src],
        "两个数据库分别经 zhhtadhpidb1 和 zhgldb 共用交换机 HT41-X68-R023，"
        "它们之间没有直接调用关系 [1]。") == ""
    assert "未提及" in _shared_answer_violation(
        q, [src], "个案查询服务数据库连接了一台虚拟机。")
    assert "直接调用" in _shared_answer_violation(
        q, [src], "HT41-X68-R023 说明两个数据库存在直接调用关系。")
    other = RetrievedSource(doc_file="x", quote="…", predicate="关联路径")
    assert _shared_answer_violation(q, [other], "随便答") == ""


def test_shared_guard_allows_disclaimer_about_direct_relation():
    """407/411 实测误杀：回答明确写“非原文直接边/不代表直接调用”时不能判违例。"""
    from app.adapters.retrieval import RetrievedSource, _shared_answer_violation

    claims = {"operation": "shared_meeting", "groups_total": 0, "targets_total": 0,
              "paths_total": 0, "groups": [], "direct_relation": None}
    src = RetrievedSource(
        doc_file="微服务物理拓扑200套.xlsx", quote="q", predicate="共享资源候选",
        verified_claims=claims,
    )
    q = "个案查询服务数据库和哪些系统有关系"
    draft1 = (
        "根据关联查询，个案查询服务数据库通过关联对象匹配到 6 个相关系统（均为候选，"
        "依据为共享资源记录的类别、名称和 IP 一致，非原文直连边）[1][2]。"
        "各系统与该数据库的连通均经由虚拟机及交换机中间节点实现，仅有字段匹配，"
        "而非系统间直接业务调用，不能据此认定直接业务调用 [1][2]。"
    )
    draft2 = (
        "根据图谱关联查询，个案查询服务数据库与其他系统的关联对象共 6 个"
        "（均为通过中间节点跨记录匹配，非原文直接边）[1][2]。"
        "仅表示两侧记录字段相同，不代表同一实物或直接业务调用 [1][2]。"
    )
    assert _shared_answer_violation(q, [src, src], draft1) == ""
    assert _shared_answer_violation(q, [src, src], draft2) == ""


def test_shared_claims_peer_coverage_guard():
    """结构化事实包里的目标（peer）也要被回答覆盖到。"""
    from app.adapters.retrieval import RetrievedSource, _shared_answer_violation

    claims = {
        "operation": "shared_meeting", "groups_total": 1, "targets_total": 2,
        "paths_total": 2, "groups_truncated": False, "direct_relation": None,
        "groups": [{
            "group": 1, "basis": "类别、名称和IP一致 10.11.79.24",
            "meetings": ["HT41-X68-R023"],
            "peers": ["信息技术管理系统数据库"],
            "anchors": ["个案查询服务数据库"], "paths": [],
        }],
    }
    src = RetrievedSource(doc_file="t", quote="q", predicate="共享资源候选",
                          verified_claims=claims)
    q = "个案查询服务数据库和哪些数据库有共同关系？"
    assert "目标对象" in _shared_answer_violation(
        q, [src], "HT41-X68-R023 被两个库共用。")
    assert _shared_answer_violation(
        q, [src],
        "信息技术管理系统数据库与个案查询服务数据库共用交换机 HT41-X68-R023 [1]。") == ""


def test_shared_guard_allows_direct_claim_when_edges_exist():
    """事实包显示存在直接边时，不把"直接关系"表述判为违例。"""
    from app.adapters.retrieval import RetrievedSource, _shared_answer_violation

    claims = {
        "operation": "shared_meeting", "groups_total": 1, "targets_total": 1,
        "paths_total": 2, "groups_truncated": False,
        "direct_relation": {"total": 2},
        "groups": [{
            "group": 1, "basis": "同一实例",
            "meetings": ["SW-1"], "peers": ["目标数据库"],
            "anchors": ["个案查询服务数据库"], "paths": [],
            "direct_edges": 2,
        }],
    }
    src = RetrievedSource(doc_file="t", quote="q", predicate="共享资源候选",
                          verified_claims=claims)
    q = "个案查询服务数据库和哪些数据库有共同关系？"
    assert _shared_answer_violation(
        q, [src],
        "目标数据库与个案查询服务数据库存在直接连接，同时共用 SW-1 [1]。") == ""


def test_shared_guard_skips_coverage_for_direct_question():
    """直接关系问题只回答"没有"不应被判失败（覆盖断言只对共享意图生效）。"""
    from app.adapters.retrieval import RetrievedSource, _shared_answer_violation

    claims = {
        "operation": "shared_meeting", "groups_total": 1, "targets_total": 1,
        "paths_total": 2, "groups_truncated": False,
        "direct_relation": {"total": 0},
        "groups": [{
            "group": 1, "basis": "同一实例", "meetings": ["SW-1"],
            "peers": ["目标数据库"], "anchors": ["个案查询服务数据库"],
            "direct_edges": 0, "paths": [],
        }],
    }
    src = RetrievedSource(doc_file="t", quote="q", predicate="共享资源候选",
                          verified_claims=claims)
    assert _shared_answer_violation(
        "个案查询服务数据库和目标数据库有直接调用关系吗？", [src],
        "没有直接调用关系。") == ""
    # 但共享意图问题仍然要求覆盖共同资源
    assert "未提及" in _shared_answer_violation(
        "个案查询服务数据库和哪些数据库有共同关系？", [src], "没有直接调用关系。")


def test_shared_upstream_direction_finds_common_dependency():
    """问"共同上游"时从交点向前找端点（指南 P0-3 双向检索）。"""
    vertices = [
        Vertex(1, "共享父服务", "平台", {"level": 0}, 9, 1),
        Vertex(2, "数据库A", "微服务", {"level": 1}, 9, 2),
        Vertex(3, "数据库B", "微服务", {"level": 1}, 9, 3),
    ]
    edges = [Edge(1, "提供服务", 2, 1), Edge(1, "提供服务", 3, 2)]
    graph = PathIndex(vertices, edges, {9: "拓扑.xlsx"})

    text = "\n".join(s.quote for s in graph.sources(
        "数据库A和哪些数据库有共同上游？", 4))
    assert "数据库B" in text

    from app.services.cq_acceptance import assess

    spec = {"expected_shared": {
        "anchor": "数据库A", "targets": ["数据库B"],
        "meetings": ["共享父服务"], "hops": 4, "direction": "upstream"}}
    result = assess(graph, spec)
    assert result["answerable"] and result["coverage"] == 1.0


def test_shared_guard_checks_group_count_and_citation():
    """回答里的组数要与事实包一致，且共享答案必须带 [n] 引用。"""
    from app.adapters.retrieval import RetrievedSource, _shared_answer_violation

    claims = {
        "operation": "shared_meeting", "groups_total": 3, "targets_total": 1,
        "paths_total": 6, "groups_truncated": False,
        "direct_relation": {"total": 0},
        "groups": [{
            "group": 1, "basis": "同一实例", "meetings": ["SW-1"],
            "peers": ["目标数据库"], "anchors": ["个案查询服务数据库"],
            "direct_edges": 0, "paths": [],
        }],
    }
    src = RetrievedSource(doc_file="t", quote="q", predicate="共享资源候选",
                          verified_claims=claims)
    q = "个案查询服务数据库和哪些数据库有共同关系？"
    assert "组数" in _shared_answer_violation(
        q, [src], "目标数据库 与个案查询服务数据库共用 SW-1，共 2 组资源 [1]。")
    assert "引用编号" in _shared_answer_violation(
        q, [src], "目标数据库 与个案查询服务数据库共用 SW-1，共 3 组资源。")
    assert _shared_answer_violation(
        q, [src], "目标数据库 与个案查询服务数据库共用 SW-1，共 3 组资源 [1]。") == ""


def test_shared_feature_flags_can_disable_paths_and_guard(monkeypatch):
    """指南 §9：共享检索/上游方向/答案校验均可独立关闭，便于灰度与回退。"""
    from app.adapters.retrieval import RetrievedSource, _shared_answer_violation
    from app.adapters.shared_paths import shared_sources

    vertices = [
        Vertex(1, "共享父服务", "平台", {"level": 0}, 9, 1),
        Vertex(2, "数据库A", "微服务", {"level": 1}, 9, 2),
        Vertex(3, "数据库B", "微服务", {"level": 1}, 9, 3),
    ]
    graph = PathIndex(vertices, [Edge(1, "提供服务", 2, 1), Edge(1, "提供服务", 3, 2)],
                      {9: "拓扑.xlsx"})
    q = "数据库A和哪些数据库有共同上游？"
    assert shared_sources(graph, q, 4)

    monkeypatch.setenv("SHARED_UPSTREAM_ENABLED", "0")
    assert not shared_sources(graph, q, 4)
    monkeypatch.delenv("SHARED_UPSTREAM_ENABLED")

    monkeypatch.setenv("SHARED_RETRIEVAL_ENABLED", "0")
    assert not shared_sources(graph, q, 4)
    monkeypatch.delenv("SHARED_RETRIEVAL_ENABLED")

    claims = {
        "operation": "shared_meeting", "groups_total": 1, "targets_total": 1,
        "paths_total": 1, "groups_truncated": False,
        "direct_relation": {"total": 0},
        "groups": [{"group": 1, "basis": "同一实例", "meetings": ["共享父服务"],
                    "peers": ["数据库B"], "anchors": ["数据库A"],
                    "direct_edges": 0, "paths": []}],
    }
    src = RetrievedSource(doc_file="t", quote="q", predicate="共享资源候选",
                          verified_claims=claims)
    assert _shared_answer_violation(q, [src], "随便答")
    monkeypatch.setenv("SHARED_ANSWER_GUARD_ENABLED", "0")
    assert _shared_answer_violation(q, [src], "随便答") == ""


def supply_graph():
    vertices = [node(i, name, kind) for i, name, kind in [
        (1, "华南公司", "供应商"), (2, "华北公司", "供应商"), (3, "东区一号", "仓库"),
        (4, "运输甲社", "承运商"), (5, "西北公司", "供应商")]]
    edges = [Edge(a, r, b, a) for a, b, r in [
        (1, 3, "使用"), (2, 3, "使用"), (5, 3, "使用"), (1, 4, "委托"),
        (2, 4, "委托"), (1, 2, "关联")]]
    return PathIndex(vertices, edges, {9: "合同"})


def test_shared_constraints_and_facts_without_inference():
    g = supply_graph()
    for inferred in (True, False):
        r = g.sources("华南公司和哪些供应商共用仓库", 4, use_inferred=inferred)
        c = r[0].verified_claims
        assert c["groups_total"] == 1 and c["targets_total"] == 2
        assert c["groups"][0]["meetings"] == ["东区一号"]
    assert "未完成核验" in g.sources("华南公司和哪些供应商共用冷库", 4)[0].quote
    c = g.sources("华南公司与华北公司共同使用哪些仓库", 4)[0].verified_claims
    assert c["groups_total"] == 1 and c["direct_relation"]["total"] == 1


def test_rejected_stream_never_emits_draft(monkeypatch):
    from app.adapters import retrieval
    graph = supply_graph()
    q = "华南公司和哪些供应商共用仓库"
    refs = graph.sources(q, 4)
    assert retrieval._shared_answer_violation(q, refs, "华南公司没有共用仓库，华北公司和西北公司共用东区一号[1]")
    for draft in ("华南公司与华北公司共用东区一号，直接调用华北公司[1]", "华北公司共用东区一号[999]"):
        assert retrieval._shared_answer_violation(q, refs, draft)
    monkeypatch.setattr(retrieval, "retrieve", lambda *a, **k: refs)
    monkeypatch.setattr(retrieval, "_augment_with_qa_tools", lambda q,s,*a: (s, [], 0, {}))

    class Model:
        model = "mock"
        def call_llm_stream(self, **kwargs):
            yield draft
        def call_llm_text(self, **kwargs):
            return draft

    query = retrieval.RetrievalQuery(project_id=1, question=q)
    events = list(retrieval.iter_answer(query, llm=Model()))
    # P0：未通过证据核验的草稿绝不发布；降级为已核验事实摘要（带引用）
    assert events[-1][0] == "done" and draft not in events[-1][1].answer
    result = retrieval.query_with_reasoning(query, llm=Model())
    assert not result.failed and draft not in result.answer
    assert result.answer and "[1]" in result.answer
    assert result.retrieval_log.get("degradation") == "answer_validation_failed"
    assert graph.sources("华南公司是否直接调用华北公司", 4, explain_gap=True)[0].predicate == "直接关系核对"


def test_independent_shared_cq():
    from app.services.cq_acceptance import assess_shared
    graph = supply_graph()
    q = "华南公司和哪些供应商共用仓库"
    spec = dict(anchor="华南公司", targets=["华北公司"])
    assert assess_shared(graph, spec, question=q)["answerable"]
    spec["mode"] = "exact"
    diff = assess_shared(graph, spec, question=q)
    assert not diff["answerable"] and "多出目标：西北公司" in diff["missing"]
    spec["targets"].append("西北公司")
    assert assess_shared(graph, spec, question=q)["answerable"]
    spec["pairs"] = [["华北公司", "运输甲社"], ["西北公司", "东区一号"]]
    assert not assess_shared(graph, spec, question=q)["answerable"]
    assert assess_shared(graph, dict(anchor="华南公司", mode="min_count", min_targets=2),
                         question=q)["answerable"]


def test_shared_directory_more_than_twenty_and_complete_cq():
    from app.services.cq_acceptance import assess_shared
    vs = [node(1, "华南公司", "供应商"), node(2, "华北公司", "供应商")]
    vs.extend(node(i + 3, f"仓库{i:02}", "仓库") for i in range(25))
    g = PathIndex(vs, [Edge(a, "使用", b, a) for a in (1, 2) for b in range(3, 28)], {9: "仓单"})
    g.freeze()
    q = "华南公司和哪些供应商共用仓库"
    c = g.sources(q, 4)[0].verified_claims
    assert c["confirmed_total"] == 1 and c["candidate_total"] == 0
    assert c["groups_total"] == len(c["groups"]) == 25
    assert assess_shared(g, dict(anchor="华南公司", targets=["华北公司"],
                                 meetings=[v.label for v in vs[2:]], mode="exact"), question=q)["answerable"]


def test_shared_search_budget_returns_partial_state(monkeypatch):
    """预算耗尽的检索只返回已核验部分并标记 partial（指南 §7.2）。"""
    from app.adapters.shared_paths import shared_sources

    vertices = [
        Vertex(1, "服务甲", "微服务", {"level": 0}, 9, 1),
        Vertex(2, "设备", "设备", {"name": "设备", "ip": "10.1.2.3"}, 9, 2),
        Vertex(3, "服务乙", "微服务", {"level": 0}, 9, 3),
    ]
    graph = PathIndex(vertices,
                      [Edge(1, "使用", 2, 1), Edge(3, "使用", 2, 2)],
                      {9: "拓扑.xlsx"})
    import time as _time

    calls = {"n": 0}

    def fake_clock():
        calls["n"] += 1
        return 0.0 if calls["n"] == 1 else 100.0

    monkeypatch.setenv("SHARED_SEARCH_BUDGET_S", "5")
    monkeypatch.setattr(_time, "monotonic", fake_clock)
    stats: dict = {}
    out = shared_sources(graph, "服务甲和哪些服务有共同关系？", 4, explain=stats)
    assert out == []
    assert stats.get("reason") == "budget_exceeded"


def test_db_role_inferred_from_vm_labels_without_name():
    """名称不含"数据库"的数据库系统按同系统 VM 的 DBS ip_label 识别；承载平台不算。"""
    vertices = [
        node(1, "个案查询服务数据库", "微服务", level=0, system_code="ODA"),
        Vertex(2, "vm-a", "虚拟机", {"ip_label": "ODA:HT:DBS:DB2", "system_code": "ODA"}, 9, 2),
        Vertex(3, "SW-1", "SAN交换机", {"name": "SW-1", "ip": "10.0.1.1"}, 9, 3),
        node(4, "宁波分行挖掘环境数据服务", "微服务", level=0, system_code="NBW"),
        Vertex(5, "vm-b", "虚拟机", {"ip_label": "NBW:HT:DBS:SQLSERVER", "system_code": "NBW"}, 9, 5),
        Vertex(6, "SW-1 [NBW]", "SAN交换机", {"name": "SW-1", "ip": "10.0.1.1"}, 9, 6),
        node(7, "新服务流程平台", "微服务", level=0, system_code="NSDK"),
        Vertex(8, "vm-c", "虚拟机", {"ip_label": "CMDB:HT:DBS:mgo", "system_code": "NSDK"}, 9, 8),
        Vertex(9, "SW-1 [NSDK]", "SAN交换机", {"name": "SW-1", "ip": "10.0.1.1"}, 9, 9),
    ]
    edges = [Edge(a, "连接", b, a)
             for a, b in ((1, 2), (2, 3), (4, 5), (5, 6), (7, 8), (8, 9))]
    graph = PathIndex(vertices, edges, {9: "拓扑.xlsx"})
    graph.freeze()
    targets = graph.resolve_term("数据库")
    assert 4 in targets and 1 in targets
    assert 7 not in targets  # 平台承载别的系统的 DB，不是数据库角色
    text = "\n".join(s.quote for s in graph.sources(
        "个案查询服务数据库和哪些数据库有共同关系？", 4))
    assert "宁波分行挖掘环境数据服务" in text
    assert "新服务流程平台" not in text


def test_role_resolver_is_rule_driven_for_other_roles():
    """角色解析是规则驱动的：中间件同样按 VM 的 MQ/Kafka 标记识别，非单点补丁。"""
    vertices = [
        node(1, "支付系统", "微服务", level=0, system_code="PAY"),
        Vertex(2, "vm-mq", "虚拟机",
               {"ip_label": "PAY:HT:MQ:kafka", "system_code": "PAY"}, 9, 2),
        node(3, "普通业务系统", "微服务", level=0, system_code="BIZ"),
    ]
    graph = PathIndex(vertices, [Edge(1, "包含", 2, 0)], {9: "拓扑.xlsx"})
    graph.freeze()
    ids = graph.resolve_term("中间件")
    assert 1 in ids and 3 not in ids


def test_topology_question_combines_paths_and_peer_systems():
    """"和哪些系统相关/输出拓扑" = 拓扑路径 + 共享基础设施上的关联系统。"""
    vertices = [
        node(1, "甲服务", "微服务", level=0, system_code="A"),
        node(2, "vm-a", "虚拟机", ip="10.0.0.1"),
        Vertex(3, "SW-1", "SAN交换机", {"name": "SW-1", "ip": "10.0.1.1"}, 9, 3),
        node(4, "乙系统", "微服务", level=0, system_code="B"),
        node(5, "vm-b", "虚拟机", ip="10.0.0.2"),
        Vertex(6, "SW-1 [B]", "SAN交换机", {"name": "SW-1", "ip": "10.0.1.1"}, 9, 6),
    ]
    edges = [Edge(1, "连接", 2, 1), Edge(2, "连接", 3, 2),
             Edge(4, "连接", 5, 3), Edge(5, "连接", 6, 4)]
    graph = PathIndex(vertices, edges, {9: "拓扑.xlsx"})
    hits = graph.sources("甲服务和哪些系统相关，能输出一下拓扑关系吗？", 4)
    preds = {h.predicate for h in hits}
    assert "关联路径" in preds and "共享资源候选" in preds
    peers = {p for h in hits if h.verified_claims
             for grp in h.verified_claims.get("groups", []) for p in grp.get("peers", [])}
    assert "乙系统" in peers


def test_guard_accepts_negated_direct_claim():
    """"不是直接相连/并非直接关系"属于否定表述，不应判为正向直接断言。"""
    from app.adapters.retrieval import RetrievedSource, _shared_answer_violation

    claims = {
        "operation": "shared_meeting", "groups_total": 1, "targets_total": 1,
        "paths_total": 1, "groups_truncated": False,
        "direct_relation": {"total": 0},
        "groups": [{"group": 1, "basis": "同一实例", "meetings": ["SW-1"],
                    "peers": ["目标数据库"], "anchors": ["个案查询服务数据库"],
                    "direct_edges": 0, "paths": []}],
    }
    src = RetrievedSource(doc_file="t", quote="q", predicate="共享资源候选",
                          verified_claims=claims)
    q = "个案查询服务数据库和哪些数据库有共同关系？"
    assert _shared_answer_violation(
        q, [src], "目标数据库与个案查询服务数据库不是直接相连，只是共用 SW-1 [1]。") == ""
    assert _shared_answer_violation(
        q, [src], "目标数据库与个案查询服务数据库并非直接关系，共用 SW-1 [1]。") == ""


def test_class_anchor_enumerates_instance_topology():
    """类名当锚点（无同名实例）：枚举该类实例的邻接，触发拓扑回答。"""
    vertices = [
        Vertex(1, "预案五：惠通职场切换", "职场切换预案", {"level": 0}, 9, 1),
        Vertex(2, "惠通职场", "职场", {"level": 1}, 9, 2),
        Vertex(3, "马坡职场", "职场", {"level": 1}, 9, 3),
    ]
    graph = PathIndex(vertices,
                      [Edge(1, "切换处置", 2, 1), Edge(1, "切换处置", 3, 2)],
                      {9: "预案.pdf"})
    hits = graph.sources("职场切换预案涉及哪些岗位和系统？", 4)
    assert hits and hits[0].predicate == "关联路径"
    assert "惠通职场" in hits[0].quote or "马坡职场" in hits[0].quote


def test_class_anchor_missing_reports_graph_gap():
    """类/主题未入图时给出图谱核对"未记录"，不把文本检索当图谱事实。"""
    graph = PathIndex([Vertex(1, "惠通职场", "职场", {"level": 0}, 9, 1)],
                      [], {9: "预案.pdf"})
    hits = graph.sources("职场切换预案涉及哪些岗位和系统？", 4)
    assert hits and hits[0].predicate == "关系核对"
    assert "未记录" in hits[0].quote


def test_followup_recognizes_inline_reference_not_only_at_start():
    """411 实测：'能具体每一项…' / '我指的是上面的…' 也要继承上一轮锚点。"""
    from app.api.qa import _followup

    sources = [{"predicate": "关联路径", "context_labels": ["宁波分行挖掘环境数据服务"],
                "context_types": []}]
    assert _followup("能具体每一项介绍一下吗", sources) == (
        "围绕「宁波分行挖掘环境数据服务」的关联对象，能具体每一项介绍一下吗")
    assert _followup("我指的是上面的系统间关联情况介绍一下", sources) == (
        "围绕「宁波分行挖掘环境数据服务」的关联对象，系统间关联情况介绍一下")
    assert _followup("其他问题", sources) == "其他问题"
    assert _followup("这个数据集里有哪些微服务系统？", sources) == "这个数据集里有哪些微服务系统？"


def test_shared_guard_distinguishes_no_additional_peers_from_denied_fact():
    from app.adapters.retrieval import RetrievedSource, _shared_answer_violation
    src = RetrievedSource(doc_file="t", quote="q", predicate="共享资源候选", verified_claims={
        "operation": "shared_meeting", "groups_total": 1, "targets_total": 1,
        "groups": [{"confirmed": True, "meetings": ["设施甲"], "paths": [],
                    "peers": ["机构乙"], "anchors": ["机构甲"]}]})
    q = "机构甲和哪些机构共用设施？"
    assert not _shared_answer_violation(q, [src], "机构甲与机构乙共用设施甲 [1]。未发现其他机构共用。")
    assert _shared_answer_violation(q, [src], "机构甲没有与机构乙共用设施甲 [1]。")
