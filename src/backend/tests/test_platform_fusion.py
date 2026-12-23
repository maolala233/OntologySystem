from types import SimpleNamespace

from app.adapters.graph_paths import Edge, PathIndex, Vertex
from app.adapters.object_identity import identity_map
from app.adapters.retrieval import RetrievalQuery
from app.adapters.rule_llm import parse_rule_suggestions
from app.services import graph_agent as agent
from app.services.graph_agent import SessionTools
from app.services.reasoning_service import mine_rule_suggestions


def test_global_mapping_retains_documents_scopes_and_conflicts():
    def entry(i, **props):
        return {"id": str(i), "data": {"class_label": "出版社", "source_document_id": i, "properties": props}}

    records = [
        entry(1, global_id="ABC"),
        entry(2, global_id="ABC"),
        entry(3, global_id="ABC", tenant="B"),
        entry(4, id="1"),
        entry(5, id="1"),
        entry(6, uuid="xyz", ip="A"),
        entry(7, uuid="xyz", ip="B"),
    ]
    snapshot = identity_map(records, {}, 9)
    assert snapshot == identity_map(records[::-1], {}, 9)
    assert [o["members"] for o in snapshot["objects"]] == [["1", "2"]]
    assert snapshot["conflicts"] == [{"members": ["6", "7"], "fields": ["ip"]}]
    assert len(records) == 7


def test_invalid_rule_signatures_do_not_reach_agent():
    schema = {
        "classes": [{"id": k, "label": k} for k in ("作者", "书籍", "出版社")],
        "object_properties": [{"label": "著作", "domain": "作者", "range": "书籍"}],
    }
    raw = dict(
        if_subject_class="作者",
        if_object_class="书籍",
        if_predicate="著作",
        then_predicate="拥有版权",
        llm_reason="示例约束",
    )
    bad = dict(raw, then_predicate="出版社发行书籍")
    accepted, rejected = parse_rule_suggestions({"rules": [raw, bad, dict(raw, if_subject_class="出版社")]}, schema)
    assert len(accepted) == 1 and len(rejected) == 2
    state = SessionTools(
        chain(4), RetrievalQuery(project_id=9, question="测试"), [SimpleNamespace(**bad, project_id=9, enabled=True)]
    )
    assert not state.rules


def test_cooccurrence_on_different_objects_is_not_an_implication():
    entities = [SimpleNamespace(id=i, class_label="作者" if i < 3 else "书籍") for i in range(1, 5)]
    relations = [
        SimpleNamespace(subject_id=i, predicate=p, object_id=j) for i in (1, 2) for p, j in (("著作", 3), ("编辑", 4))
    ]

    def suggestions():
        records = iter([entities, relations])
        db = SimpleNamespace(
            query=lambda *_: SimpleNamespace(filter=lambda *_: SimpleNamespace(all=lambda: next(records)))
        )
        return mine_rule_suggestions(db, SimpleNamespace(id=4))

    assert suggestions() == []
    for r in relations:
        r.object_id = 3
    assert len(suggestions()) == 2


def chain(size):
    nodes = [
        Vertex(i, f"记录{i}", {1: "作者", size: "书籍", size - 1: "出版社"}.get(i, "流程"), {}, 1, i)
        for i in range(1, size + 1)
    ]
    edges = [Edge(i, "经由", i + 1, i, 1) for i in range(1, size)]
    graph = PathIndex(
        nodes, edges + [Edge(3, "回退", 2, 3, 1), Edge(1, "候选", size, 1, 1, status="candidate")], {1: "资料"}
    )
    graph.freeze()
    return graph


def test_agent_deep_directed_path_and_explicit_limit():
    graph = chain(151)
    q = RetrievalQuery(project_id=9, question="#1 到 #151 的连接路径")
    state = SessionTools(graph, q, [])
    obs = state.execute("paths", {"source": 1, "target": 151})
    assert len(obs.sources[0].topology["routes"][0]["edges"]) == 150
    assert not state.execute("paths", {"source": 1, "target": 151, "hops": 5}).sources[0].topology


def test_class_overview_reaches_root_beyond_two_layers():
    state = SessionTools(chain(12), RetrievalQuery(project_id=9, question="出版社和书籍层面能推出什么"), [])
    refs = state.class_connections()
    assert any(r["target"] == 1 for r in refs[1].topology["routes"])


def test_snapshot_persisted_and_invalidated_after_edit(db, project):
    db.info["defer_graph_rows"] = True
    nodes = [
        {"id": str(i), "data": {"class_label": "著作", "source_document_id": i, "properties": {"global_id": "book-77"}}}
        for i in (1, 2)
    ]
    project.graph_data = {"nodes": nodes, "edges": []}
    db.commit()
    db.refresh(project)
    assert project.graph_data["identity_map"]["objects"][0]["members"] == ["1", "2"]
    project.graph_data = {**project.graph_data, "nodes": nodes[:1]}
    db.commit()
    db.refresh(project)
    assert "identity_map" not in project.graph_data


def test_natural_language_hop_limit_applies_before_retrieval():
    q = RetrievalQuery(project_id=9, question="#1 到 #12 的连接路径，最多10跳")
    state = SessionTools(chain(12), q, [])
    assert not state.execute("paths", {"source": 1, "target": 12}).sources[0].topology


def test_role_chains_resolve_each_microservice_to_typed_host_chain():
    nodes = [
        Vertex(1, "个案查询服务数据库", "微服务", {}, 1, 1),
        Vertex(2, "zhhtadhpidb1", "虚拟机", {}, 1, 1),
        Vertex(3, "zhhtmissdn1e7", "宿主机", {}, 1, 1),
        Vertex(4, "信息技术管理系统数据库", "微服务", {}, 1, 2),
        Vertex(5, "zhgldb", "虚拟机", {}, 1, 2),
        Vertex(6, "zhhtonyw12esx02", "宿主机", {}, 1, 2),
    ]
    edges = [
        Edge(1, "微服务连接虚拟机", 2, 0, 1),
        Edge(2, "虚拟机连接宿主机", 3, 0, 1),
        Edge(4, "微服务连接虚拟机", 5, 1, 1),
        Edge(5, "虚拟机连接宿主机", 6, 1, 1),
    ]
    g = PathIndex(nodes, edges, {1: "资产表"})
    g.freeze()
    st = SessionTools(
        g, RetrievalQuery(project_id=9, question="两个微服务各自经过哪台虚拟机，最终连接到哪台宿主机？"), []
    )
    chains = st.role_chains()
    assert len(chains) == 2
    rows = [agent._typed_route(c.topology, c.topology["routes"][0]) for c in chains]
    assert "微服务 个案查询服务数据库 —微服务连接虚拟机→ 虚拟机 zhhtadhpidb1 —虚拟机连接宿主机→ 宿主机 zhhtmissdn1e7" in rows[0]
    assert "微服务 信息技术管理系统数据库 —微服务连接虚拟机→ 虚拟机 zhgldb —虚拟机连接宿主机→ 宿主机 zhhtonyw12esx02" in rows[1]
    st.sources.extend(chains)
    assert "宿主机" not in agent._answer_type_violation(st, rows[0] + " [1]")
    assert "对象类型写错" in agent._answer_type_violation(st, "个案查询服务数据库部署于宿主机 zhhtadhpidb1 [1]")
    fallback = agent._fallback_answer(chains, st.query.question)
    assert "zhhtmissdn1e7" in fallback and "zhhtonyw12esx02" in fallback and "[1]" in fallback and "[2]" in fallback


def test_reupload_reanchors_incremental_schema_to_new_document():
    from app.services.schema_evolution import merge_schema

    existing = {
        "source_document_ids": [11],
        "classes": [{"label": "微服务", "source_document_id": 11, "source_chunk_no": 0}],
        "object_properties": [{"label": "微服务连接虚拟机", "domain": "微服务", "range": "虚拟机",
                               "source_document_id": 11, "source_chunk_no": 0}],
    }
    incoming = {
        "classes": [{"label": "微服务", "source_document_id": 12, "source_chunk_no": 3}],
        "object_properties": [{"label": "微服务连接虚拟机", "domain": "微服务", "range": "虚拟机",
                               "source_document_id": 12, "source_chunk_no": 3}],
    }
    merged, diff = merge_schema(existing, incoming, changed_doc_ids=[12], active_doc_ids=[12])
    assert merged["classes"][0]["source_document_id"] == 12
    assert merged["object_properties"][0]["source_document_id"] == 12
    assert diff["removal_candidates"] == []


def test_answer_missing_heuristic_ignores_other_resources_negative():
    from app.services.graph_agent import _MISSING

    assert _MISSING.search("未找到岗位和系统。")
    assert _MISSING.search("无法确认该系统的宿主机。")
    assert not _MISSING.search("未发现其他类型的共同资源，共同资源为两台交换机。")
    assert not _MISSING.search("未发现额外共同设备。")
