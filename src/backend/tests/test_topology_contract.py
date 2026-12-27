from types import SimpleNamespace

from app.adapters.retrieval import QAResult, RetrievalQuery, RetrievedSource
from app.services.topology_contract import (
    CONTRACT_VERSION,
    build_topology_result,
    serialize_qa_result,
)


def _t03_result(**kw):
    topo = {
        "mode": "peers", "anchor": 1, "targets_total": 1, "candidate_only": 0,
        "partial": False, "truncated": False,
        "nodes": [
            {"id": 1, "name": "DB-A", "kind": "数据库", "doc": 1, "chunk": 0},
            {"id": 2, "name": "VM-A", "kind": "虚拟机", "doc": 1, "chunk": 0},
            {"id": 3, "name": "HOST-1", "kind": "宿主机", "doc": 1, "chunk": 0},
            {"id": 4, "name": "VM-B", "kind": "虚拟机", "doc": 1, "chunk": 0},
            {"id": 5, "name": "DB-B", "kind": "数据库", "doc": 1, "chunk": 0},
        ],
        "edges": [
            {"src": 1, "dst": 2, "predicate": "运行在", "doc": 1, "file": "系统清单", "chunk": 0, "fact_id": 11},
            {"src": 2, "dst": 3, "predicate": "托管于", "doc": 1, "file": "资源清单", "chunk": 0, "fact_id": 12},
            {"src": 4, "dst": 3, "predicate": "托管于", "doc": 1, "file": "资源清单", "chunk": 0, "fact_id": 13},
            {"src": 5, "dst": 4, "predicate": "运行在", "doc": 1, "file": "系统清单", "chunk": 0, "fact_id": 14},
        ],
        "routes": [{"target": 5, "nodes": [1, 2, 3, 4, 5], "edges": [0, 1, 2, 3], "kind": "shared", "via": 3, "basis": "同一实例"}],
    }
    source = RetrievedSource(
        doc_file="资源清单", quote="HOST-1 共享", ref_type="graph_edge", predicate="共享资源候选",
        subject="DB-A", object="DB-B", object_count=1,
        topology=topo, verified_claims={"operation": "shared_meeting", "partial": False, "groups": []},
    )
    trace = [
        {"stage": "读取项目本体", "state": "done", "diagnostics": {"graph_generation": "gen-v1"}},
        {"stage": "查找共同对象", "state": "done", "tool": "common", "count": 1, "refs": [1]},
        {"stage": "生成答案", "state": "done", "stage": "生成答案"},
    ]
    q = RetrievalQuery(project_id=901, trace_id="req-T03", question="DB-A 和哪些数据库共用宿主机？")
    return QAResult(
        answer="DB-A 与 DB-B 通过 HOST-1 共用宿主机 [1]。", sources=[source], retrieval_trace=trace,
        model="test", latency_ms=12, confidence=0.9, **kw,
    ), q


def test_contract_t03_routes_direction_references_and_scope():
    result, q = _t03_result()
    contract = build_topology_result(result, question=q.question, query=q)
    assert contract["schema_version"] == CONTRACT_VERSION
    assert contract["snapshot_id"] == "project-901-gen-v1"
    assert contract["status"] == "ok"
    assert contract["intent"] == "shared_resource"
    assert contract["scope"]["anchor"] == "DB-A"
    assert contract["scope"]["resource_type"] == "宿主机"
    assert contract["targets"] == ["DB-B"]
    assert contract["total"] == 1 and contract["complete"] is True
    assert contract["routes_complete"] is True and contract["next_cursor"] is None
    route = contract["routes"][0]
    assert route["nodes"] == ["DB-A", "VM-A", "HOST-1", "VM-B", "DB-B"]
    assert route["via"] == "HOST-1" and route["kind"] == "shared"
    # Fact edges keep original direction even when traversal is reversed.
    assert [(e["src"], e["predicate"], e["dst"]) for e in route["edges"]] == [
        ("DB-A", "运行在", "VM-A"), ("VM-A", "托管于", "HOST-1"),
        ("VM-B", "托管于", "HOST-1"), ("DB-B", "运行在", "VM-B"),
    ]
    assert all(e["refs"] == [1] for e in route["edges"])
    assert route["edges"][1]["fact_id"] == 12


def test_contract_identity_match_is_not_fabricated_as_fact():
    result, q = _t03_result()
    topo = result.sources[0].topology
    topo["routes"][0]["nodes"] = [1, 5]
    topo["routes"][0]["edges"] = [None]
    contract = build_topology_result(result, question=q.question, query=q)
    edge = contract["routes"][0]["edges"][0]
    assert edge["non_factual"] is True and edge["predicate"] is None
    assert edge["kind"] == "identity_match"


def test_contract_rule_inference_has_traceable_premises():
    src = RetrievedSource(
        doc_file="资源清单", quote="规则推导", ref_type="inference", evidence_kind="inference",
        subject="VM-A", predicate="运行在该宿主机", object="HOST-1",
        verified_claims={
            "operation": "rule_proof", "rule_id": 13, "rule": "若虚拟机托管于宿主机，则虚拟机运行在该宿主机",
            "src": 2, "dst": 3, "conclusion": "运行在该宿主机",
            "premises": [{"fact_id": 12, "src": 2, "predicate": "托管于", "dst": 3, "file": "资源清单", "chunk": 0}],
        },
        topology={
            "mode": "pair", "anchor": 2, "targets_total": 1, "candidate_only": 0, "partial": False, "truncated": False,
            "nodes": [{"id": 2, "name": "VM-A", "kind": "虚拟机"}, {"id": 3, "name": "HOST-1", "kind": "宿主机"}],
            "edges": [{"src": 2, "dst": 3, "predicate": "托管于", "doc": 1, "file": "资源清单", "chunk": 0, "fact_id": 12}],
            "routes": [{"target": 3, "nodes": [2, 3], "edges": [0], "kind": "direct", "via": None, "basis": ""}],
        },
    )
    res = QAResult(answer="VM-A 运行在 HOST-1 [1]。", sources=[src], retrieval_trace=[{"tool": "apply_rules", "diagnostics": {"graph_generation": "g"}}])
    c = build_topology_result(res, question="虚拟机托管于宿主机能推出什么？")
    assert c["intent"] == "rule_inference"
    inf = c["inferences"][0]
    assert inf["rule_id"] == 13 and inf["premise_ids"] == [12]
    assert inf["conclusion"]["src"] == "VM-A" and inf["conclusion"]["dst"] == "HOST-1"
    assert inf["conclusion"]["predicate"] == "运行在该宿主机"
    assert inf["refs"] == [1]


def test_contract_status_ambiguous_not_found_partial_and_unavailable():
    amb = QAResult(answer="请选择", sources=[RetrievedSource(doc_file="", quote="同名记录需要消歧。请用带作用域的完整名称或 #编号 指定端点。", ref_type="graph_node")], retrieval_trace=[{"stage": "核对同名对象", "state": "done"}])
    assert build_topology_result(amb, question="SW-01 是哪台设备？")["status"] == "ambiguous"
    nf = QAResult(answer="未定位", sources=[RetrievedSource(doc_file="", quote="未能在当前图谱中定位指定端点，请核对节点名称或 #编号。", ref_type="graph_node")], retrieval_trace=[])
    assert build_topology_result(nf, question="APP-Z 部署在哪里？")["status"] == "object_not_found"
    result, q = _t03_result()
    result.sources[0].topology["partial"] = True
    result.sources[0].topology["truncated"] = True
    c = build_topology_result(result, question=q.question, query=q)
    assert c["status"] == "partial" and c["complete"] is False
    assert c["truncated_reason"]
    failed = QAResult(answer="模型服务不可用", sources=[], failed=True, retrieval_trace=[{"stage": "本轮未完成", "state": "error"}])
    assert build_topology_result(failed, question="问")["status"] == "unavailable"


def test_serialize_qa_result_is_single_contract_for_modes():
    result, q = _t03_result()
    payload = serialize_qa_result(result, question=q.question, query=q)
    assert payload["result"] is result.result
    assert payload["quality"] == "complete"
    for key in ("answer", "sources", "confidence", "reasoning_path", "retrieval_trace", "model", "failed", "result"):
        assert key in payload
    # History replay with a stored contract returns the same serialized contract.
    from app.api.qa import _history_result_contract
    row = SimpleNamespace(result=payload["result"], answer=result.answer, sources=[], retrieval_trace=[],
                          status="ok", model="test", latency_ms=1, confidence=0.9, question=q.question, project_id=901)
    assert _history_result_contract(row, []) is payload["result"]
    old = SimpleNamespace(result=None, answer="DB-A 与 DB-B 共用宿主机", sources=[s.model_dump() for s in result.sources],
                          retrieval_trace=result.retrieval_trace, status="ok", model="test", latency_ms=1,
                          confidence=0.9, question=q.question, project_id=901)
    rebuilt = _history_result_contract(old, [s.model_dump() for s in result.sources])
    assert rebuilt["schema_version"] == CONTRACT_VERSION and rebuilt["targets"] == ["DB-B"]


def test_contract_t14_301_targets_total_separate_from_shown_routes():
    nodes = [{"id": 1, "name": "A", "kind": "系统", "doc": 1, "chunk": 0}]
    routes = []
    edges = []
    for i in range(2, 303):  # 301 unique targets
        nodes.append({"id": i, "name": f"T{i}", "kind": "系统", "doc": 1, "chunk": 0})
        edges.append({"src": 1, "dst": i, "predicate": "连接", "doc": 1, "file": "f", "chunk": 0})
        if i < 130:  # materialized route subset only
            routes.append({"target": i, "nodes": [1, i], "edges": [i - 2], "kind": "direct", "via": None, "basis": ""})
    topo = {"mode": "peers", "anchor": 1, "targets_total": 301, "candidate_only": 0,
            "partial": False, "truncated": True, "nodes": nodes, "edges": edges, "routes": routes}
    src = RetrievedSource(doc_file="f", quote="301", ref_type="graph_edge", predicate="关联路径", topology=topo)
    res = QAResult(answer="共 301 个目标，展示部分 [1]。", sources=[src], retrieval_trace=[{"tool": "related", "diagnostics": {"graph_generation": "g"}}])
    c = build_topology_result(res, question="A 和哪些系统相关？")
    assert c["total"] == 301
    assert c["complete"] is False and c["routes_complete"] is False
    assert c["truncated_reason"]
    assert len(c["targets"]) < 301


def test_contract_t15_different_qualifier_and_identifier_not_merged():
    from app.services.identity_discovery import _alias_pair_ok, candidates
    base = {"class_label": "交换机", "source_document_id": 1, "source_chunk_no": 0,
            "source_quote": "设备 SW-01 型号 [标准版]，设备序列号 S002。"}
    a = {**base, "label": "SW-01", "properties": {"设备序列号": "S001"}}
    b = {**base, "label": "SW-01 型号 [标准版]", "properties": {"设备序列号": "S002"}}
    assert not _alias_pair_ok(a, b)
    c = {**base, "label": "SW-01 [标准版]", "properties": {"设备序列号": "S001"}}
    d = {**base, "label": "SW-01 [专业版]", "properties": {"设备序列号": "S001"}}
    assert not _alias_pair_ok(c, d)
    groups, _c, _n, _s, alias = candidates({"a": a, "b": b}, [], {})
    assert not alias


def test_identical_display_names_keep_distinct_ids_and_mixed_negative_note():
    result, query = _t03_result()
    topo = result.sources[0].topology
    topo["nodes"].append(dict(topo["nodes"][-1], id=6))
    topo["edges"].append(dict(topo["edges"][-1], src=6))
    topo["routes"].append(dict(topo["routes"][0], target=6, nodes=[1,2,3,4,6], edges=[0,1,2,4]))
    topo["targets_total"] = 2
    result.sources[0].verified_claims["groups"] = [{"peers":["DB-B"]}]
    result.sources.append(RetrievedSource(doc_file="", quote="在本次范围内未找到连接路径", ref_type="graph_node"))
    out = build_topology_result(result, question=query.question, query=query)
    assert out["target_ids"] == ["5","6"] and out["total"] == 2
    assert len(out["routes"]) == 2 and out["status"] == "ok"


def test_partial_answer_cannot_report_complete_routes_as_complete_answer():
    result, query = _t03_result()
    result.retrieval_trace[-1]["quality"] = "partial"
    out = build_topology_result(result, question=query.question, query=query)
    assert out["status"] == "partial" and not out["complete"]


def test_snapshot_is_shared_with_history_without_double_prefix():
    result, query = _t03_result()
    query.retrieval_snapshot = "snap-active"
    assert serialize_qa_result(result, query=query)["result"]["snapshot_id"] == "snap-active"
    assert build_topology_result(result, query=query, snapshot_id="snap-explicit")["snapshot_id"] == "snap-explicit"
    assert "retrieval_snapshot" not in query.model_dump()
