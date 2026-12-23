"""Connectivity is a presentation over source edges, never a mutation of the ontology."""

import json
from types import SimpleNamespace

from app.adapters import connectivity, retrieval
from app.adapters.graph_paths import Edge, PathIndex, Vertex


def labs():
    vertices, edges = [], []
    for i, label in enumerate(("星桥研究院", "秋实科研中心", "星河实验中心"), 1):
        vertices.extend(
            [
                Vertex(i, label, "机构", {"level": 0}, i, 0),
                Vertex(i + 10, f"实验组{i}号", "实验组", {}, i, 1),
                Vertex(i + 20, f"分析仪 [{i}]", "设备", {"name": "分析仪", "ip": "192.0.2.10"}, i, 2),
            ]
        )
        edges.extend([Edge(i, "设有", i + 10, 1, i), Edge(i + 10, "使用", i + 20, 2, i)])
    vertices.append(Vertex(31, "联合中心", "基地", {}, 1, 3))
    edges.extend([Edge(11, "驻扎", 31, 3, 1), Edge(12, "驻扎", 31, 3, 2)])
    g = PathIndex(vertices, edges, {i: f"实验台账{i}" for i in (1, 2, 3)})
    g.freeze()
    return g


def check_routes(graph, data):
    assert data and data["routes"]
    for r in data["routes"]:
        assert len(r["nodes"]) == len(r["edges"]) + 1
        assert r["nodes"][0] == data["anchor"] and r["nodes"][-1] == r["target"]
        assert r["edges"].count(None) == int(r["kind"] in {"candidate", "identity"})
        for src, dst, index in zip(r["nodes"], r["nodes"][1:], r["edges"]):
            if index is None:
                continue
            e = data["edges"][index]
            assert {src, dst} == {e["src"], e["dst"]}
            assert any(
                edge.dst == e["dst"] and edge.predicate == e["predicate"] and edge.chunk == e["chunk"]
                for edge in graph.down[e["src"]]
            )


def test_overview_distinguishes_shared_object_and_matching_records_without_rules():
    graph = labs()
    question = "星桥研究院和哪些机构相关，联通拓扑图能输出吗，从机构到机构的"
    for inference in (True, False):
        result = graph.sources(question, 3, use_inferred=inference)
        data = result[0].topology
        check_routes(graph, data)
        assert data["targets_total"] == 2 and data["candidate_only"] == 1
        assert {(r["target"], r["kind"]) for r in data["routes"]} == {(2, "shared"), (2, "candidate"), (3, "candidate")}
        verified = graph.sources(question, 3, include_candidates=False, use_inferred=inference)[0].topology
        assert [r["target"] for r in verified["routes"]] == [2]
    assert graph.sources(question, 1)[0].predicate == "连通范围核对"


def test_pair_checks_direction_and_disambiguation_within_snapshot():
    graph = labs()
    result = graph.sources("实验组1号 到 实验组3号之间如何联通？", 2)
    data = result[0].topology
    check_routes(graph, data)
    assert [r["target"] for r in data["routes"]] == [13]
    r = data["routes"][0]
    assert r["nodes"] == (11, 21, 23, 13)
    assert data["edges"][r["edges"][-1]]["src"] == 13
    assert not graph.sources("实验组1号和实验组3号直接连接吗？", 8)
    assert not graph.sources("实验组1号到实验组3号有哪些路径？", 2, include_candidates=False)
    ambiguity = graph.sources("实验组1号到分析仪的连接路径", 2)[0]
    assert "消歧" in ambiguity.quote and "#21" in ambiguity.quote and not ambiguity.topology
    answer = graph.sources("「实验组1号」(#11) 到 「分析仪 [1]」(#21) 之间如何连接？请展示逐跳拓扑图。", 2)
    assert answer[0].topology["routes"][0]["kind"] == "direct"
    assert "定位" in graph.sources("#11 到 #88888 的拓扑", 3)[0].quote
    assert "定位" in graph.sources("实验组1号到不存在的名称之间如何连通", 3)[0].quote


def test_pair_mixed_arrows_and_parallel_predicates_never_invent_reverse_edges():
    graph = PathIndex(
        [Vertex(i, f"主体{i}号", "组织", {}, 9, 1) for i in range(1, 5)],
        [Edge(2, "参与", 1, 1), Edge(2, "支持", 3, 2), Edge(4, "支持", 3, 3), Edge(2, "承办", 1, 1)],
        {9: "活动安排"},
    )
    data = graph.sources("主体1号到主体4号之间怎么连通？", 3)[0].topology
    check_routes(graph, data)
    assert data["routes"][0]["kind"] == "mixed"
    assert not graph.sources("主体1号到主体4号之间怎么连通？", 2)
    direct = graph.sources("主体1号到主体2号的拓扑图", 2)[0].topology
    assert {e["predicate"] for e in direct["edges"]} == {"承办", "参与"}
    assert all(e["src"] == 2 for e in direct["edges"])


def test_direct_and_shared_targets_merge_and_preserve_direction():
    g = PathIndex(
        [Vertex(i, f"组织{i}号", "组织", {}, 9, 1) for i in (1, 2, 3)] + [Vertex(4, "档案楼", "楼", {}, 9, 1)],
        [Edge(2, "委托", 1, 2), Edge(1, "使用", 4, 2), Edge(3, "使用", 4, 3)],
        {9: "场所名册"},
    )
    t = g.sources("组织1号和哪些组织相关", 4)[0].topology
    assert {r["target"] for r in t["routes"]} == {2, 3}
    assert t["targets_total"] == 2
    check_routes(g, t)
    t = g.sources("组织1号和组织3号之间的路径", 2)[0].topology
    assert t["routes"][0]["nodes"] == (1, 4, 3)


def test_common_parent_and_declared_identity_survive_strict_candidate_filter():
    g = PathIndex(
        [
            Vertex(1, "甲科室", "科室", {}, 1, 1),
            Vertex(2, "乙科室", "科室", {}, 2, 1),
            Vertex(3, "上级机构", "医院", {}, 1, 1),
            Vertex(4, "中心甲", "实验室", {}, 1, 2, mapped_identity="lab"),
            Vertex(5, "中心乙", "实验室", {}, 2, 2, mapped_identity="lab"),
        ],
        [Edge(3, "设有", 1, 2, 1), Edge(3, "设有", 2, 2, 2), Edge(1, "使用", 4, 2, 1), Edge(2, "使用", 5, 2, 2)],
        {1: "甲", 2: "乙"},
    )
    g.freeze()
    data = g.sources("甲科室到乙科室的连接路径", 3, include_candidates=False)[0].topology
    check_routes(g, data)
    assert {r["kind"] for r in data["routes"]} == {"identity", "upstream"}
    assert data["candidate_only"] == 0


def test_history_uses_only_saved_paths_and_does_not_edit_sources():
    g = labs()
    saved = json.loads(
        json.dumps([s.model_dump(exclude={"topology"}) for s in g.sources("星桥研究院和哪些机构相关？", 4)])
    )
    restored = connectivity.history_sources(saved)
    t = next(s["topology"] for s in restored if s.get("topology"))
    check_routes(g, t)
    assert t["historical"] and t["targets_total"] == 2
    assert not any(s.get("topology") for s in saved)
    assert connectivity.history_sources(restored) is restored
    malformed = [{"predicate": "共享资源候选", "path_details": [None]}]
    assert connectivity.history_sources(malformed) is malformed


def test_topology_reaches_model_mcp_and_stream_even_on_model_failure(monkeypatch):
    from app.adapters import graph_paths
    from app.services.mcp_graph_tools import semantic_search

    graph = labs()
    q = "星桥研究院和哪些机构相关？请输出拓扑图。"
    query = retrieval.RetrievalQuery(project_id=9, question=q, qa_mode="grounded")
    monkeypatch.setattr(graph_paths, "path_sources", lambda db, query, **kw: graph.sources(query.question, 4))
    sources = graph.sources(q, 4)
    assert retrieval._shared_answer_violation(q, sources, "查不到直接关系，画不出来。[1]")
    assert retrieval._shared_answer_violation(q, sources, "秋实科研中心 [1]")
    prompt = retrieval._build_user_prompt(q, sources)
    assert "秋实科研中心" in prompt and "星河实验中心" in prompt and "非原文边" in prompt
    items = semantic_search(object(), 9, {"queryText": q})["items"]
    assert items[0]["topology"] == sources[0].topology
    bad = SimpleNamespace(
        call_llm_stream=lambda **kw: iter(["无法画图 [1]"]), call_llm_text=lambda **kw: "画不出来 [1]"
    )
    events = list(retrieval.iter_answer(query, db=object(), llm=bad))
    # P0：模型输出未通过校验时不发布草稿，降级为已核验拓扑摘要，确定性题零依赖模型
    assert events[-1][0] == "done"
    assert "无法画图" not in events[-1][1].answer and "画不出来" not in events[-1][1].answer
    assert events[2][1][0].topology == sources[0].topology
    q = "实验组1号和实验组3号之间如何连通？"
    sources = graph.sources(q, 4)
    assert retrieval._shared_answer_violation(q, sources, "实验组1号和实验组3号共享的两台设备名称匹配。[1]")
    assert not retrieval._shared_answer_violation(q, sources, "实验组1号和实验组3号分别使用的设备记录名称和IP一致。[1]")


def test_budget_and_large_fanout_are_explicit_and_bounded(monkeypatch):
    graph = PathIndex(
        [Vertex(i, f"对象{i}号", "站点", {}, 9, i) for i in range(1, 220)],
        [Edge(1, "联系", i, i) for i in range(2, 220)],
        {9: "名册"},
    )
    data = graph.sources("对象1号拓扑图", 2)[0].topology
    assert data["targets_total"] == 218 and data["truncated"] and not data["partial"]
    assert len(data["routes"]) == connectivity._MAX_TARGETS
    monkeypatch.setattr(connectivity, "_MAX_EDGES", 3)
    small = graph.sources("对象1号拓扑图", 2)[0].topology
    assert small["partial"] and small["targets_total"] == 3


def test_topology_guard_allows_naming_shared_evidence_and_disclaimer():
    """仅字段匹配的拓扑回答：引用“共享资源记录”或写“非原文直连边/不能据此认定”不算越界结论。"""
    data = {
        "nodes": [{"id": 1, "name": "个案查询服务数据库"}, {"id": 2, "name": "信息技术管理系统数据库"}],
        "routes": [{"anchor": 1, "target": 2}],
        "candidate_only": 1,
        "targets_total": 1,
    }
    answer = (
        "根据关联查询，个案查询服务数据库与信息技术管理系统数据库的类别、名称和 IP 一致"
        "（均为候选，依据为共享资源记录，非原文直连边），仅有字段匹配，不能据此认定直接业务调用 [1]。"
    )
    assert connectivity.answer_violation(data, answer, [1], 1) == ""
    assert connectivity.answer_violation(
        data,
        "个案查询服务数据库与信息技术管理系统数据库均通过共享 SAN交换机记录关联，但两侧类别、名称和 IP 一致（候选匹配）[1]。",
        [1], 1,
    ) == ""
    assert connectivity.answer_violation(
        data, "个案查询服务数据库与信息技术管理系统数据库共用同一台设备 [1]。", [1], 1
    )
