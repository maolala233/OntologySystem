from app.adapters.extraction import extract_schema, ExtractedRelation
from app.tasks.extract_tasks import _build_instance_edges


def test_same_type_does_not_imply_same_instance():
    def llm(*args, **kwargs):
        return {"classes": [{"label": "企业", "properties": []}],
                "object_properties": [{"domain": "企业", "range": "企业", "label": "投资",
                                       "evidence": "甲投资乙"}]}
    result = extract_schema([{"index": 0, "text": "甲投资乙，乙投资丙，丙投资甲。"}],
                            base_uri="urn:test", use_cache=False, llm_call=llm)
    assert [(o["domain"], o["label"], o["range"]) for o in result.object_properties] == [("企业", "投资", "企业")]
    facts = [ExtractedRelation(subject_label=a, predicate="投资", object_label=b,
                          evidence=a+"投资"+b, chunk_index=0) for a,b in zip("甲乙丙","乙丙甲")]
    edges = _build_instance_edges(facts, dict(zip("甲乙丙","123")))
    assert {(e["source"],e["target"]) for e in edges} == {("1","2"),("2","3"),("3","1")}


def test_conflicting_identifiers_in_one_chunk_use_exact_quote_only():
    from app.adapters.extraction import ExtractedEntity
    from app.adapters.shared_paths import separate_conflicts
    nodes = [ExtractedEntity(label="原件", class_label="合同", props={"版本": v},
                             evidence=f"甲签署原件{v}") for v in ("初版", "修订版")]
    edges = [ExtractedRelation(subject_label="甲", predicate="签署", object_label="原件", evidence=q)
             for q in ("甲签署原件修订版", "甲签署原件")]
    assert separate_conflicts(nodes, edges, {0: 123}) == (1, 1)
    assert edges[0].object_label == nodes[1].label != nodes[0].label


def test_document_windows_are_versioned_and_byte_safe():
    from app.adapters.chunking import chunk_text, ChunkParams
    from app.services.document_pipeline import annotate_record_sources
    text = "### Sheet: 订单\n\n| 主体 | 内容 |\n| --- | --- |\n| 甲 | " + "字" * 28000 + "乙签署合同 |\n"
    chunks = chunk_text(text, ChunkParams(chunk_size=1024))
    annotate_record_sources(chunks, text, 8, "v1", "a.xlsx")
    records = [c for c in chunks if "record_id" in c.meta]
    assert len(records) > 1 and len({c.meta["record_id"] for c in records}) == 1
    assert all(c.meta["sheet"] == "订单" and len(c.text.encode()) < 65536 for c in records)
    assert "乙签署合同" in records[-1].text
    original = records[0].meta["record_id"]
    annotate_record_sources(chunks, text, 9, "v2", "a.xlsx")
    assert records[0].meta["record_id"] != original


def test_document_alias_requires_unique_active_file():
    from unittest.mock import Mock
    from app.services.graph_rows import _doc_index
    db = Mock()
    db.execute.return_value.all.return_value = [(1, "合同"), (2, "合同"), (3, "附录")]
    assert _doc_index(db, 7) == ({"附录": 3}, {1, 2, 3})


def test_different_pair_veto_is_order_independent():
    from app.services.identity_discovery import project_fusion
    nodes = [{"id": i, "data": {"label": i, "class_label": "文件"}} for i in "abc"]
    report = {"decisions": [
        {"decision": "DIFFERENT", "members": ["b","a"]},
        {"decision": "SAME", "members": ["a","b","c"], "conflicts": []},
    ]}
    assert project_fusion(nodes, [], report)[0] == nodes
    assert report["merged"] == 0


def test_unmatched_stitch_quote_does_not_create_relation():
    def llm(system, *args):
        if "缝合" in system:
            return {"relations": [{"label": "担保", "domain": "申请", "range": "合同", "evidence": "虚构依据"}]}
        return {"classes": [{"label": "申请"}, {"label":"合同"}], "object_properties": []}
    result = extract_schema([{"index": i, "text": "申请、合同"} for i in range(2)],
                            base_uri="urn:t", use_cache=False, llm_call=llm)
    assert not result.object_properties


def test_rule_direction_and_multi_domain():
    from app.services.rule_scope import declared_signatures, valid_implication
    schema = {"classes": [{"id": "a", "label": "机构"}, {"label": "合同"}, {"label": "个人"}],
              "object_properties": [{"domain": ["a", "个人"], "label": "签署", "range": "合同"},
                                    {"domain": "合同", "label": "属于", "range": "机构"}]}
    args = declared_signatures(schema)
    assert valid_implication(("机构", "签署", "合同"), "签订", *args)
    assert not valid_implication(("机构", "签署", "合同"), "属于", *args)
    assert not valid_implication(("合同", "签署", "机构"), "签订", *args)
    assert not valid_implication(("机构", "签署", "合同"), "机构授权个人", *args)


def test_recover_structured_output_and_require_corroboration(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from app.services.identity_discovery import discover, project_fusion
    from app.infrastructure.llm_client import LLMClient
    from app.adapters import provider
    from app.services import cq_service
    monkeypatch.setattr(provider, "resolve_provider", lambda *a, **kw: SimpleNamespace(
        model_name="test", api_key="", base_url="http://localhost", params={}))
    monkeypatch.setattr(cq_service, "repair_questions", lambda *a: [])
    monkeypatch.setattr(LLMClient, "__init__", lambda self, **kw: None)
    records = [{"id": str(i), "data": {"label": name, "class_label": "档案",
                "source_document_id": 1, "source_quote": f"{name} 序列号 A001，括号为来源备注",
                "properties": {"序列号": "A001"}}} for i, name in enumerate(["档案甲", "档案甲 [分馆]"])]
    for expected in [1, 0]:
        if not expected:
            records[1]["data"]["source_quote"] = "档案甲 [分馆]"
        model = Mock(side_effect=[Exception("structured_output_failed"),
                     {"content": "0|SAME|序列号|依据原文序列号"}])
        monkeypatch.setattr(LLMClient, "call_llm", model)
        monkeypatch.setattr(LLMClient, "call_llm_text", model)
        report = discover(Mock(), 99, None, records, [], {}, {}, lambda: None)
        project_fusion(records, [], report)
        assert report["merged"] == expected and model.call_count == 2


def test_transitive_cycle_does_not_invent_self_edges():
    from app.services.axiom_store import _materialize_transitive_closure
    graph = {"edges": [{"source": a, "target": b, "data": {"relation": p}}
                       for a, b, p in [("a","b","r"), ("b","a","r"),
                                       ("b","c","r"), ("a","c","other")]]}
    assert _materialize_transitive_closure(graph, "r") == 1
    edge = graph["edges"][-1]
    assert (edge["source"], edge["target"]) == ("a", "c")
    assert edge["data"]["inferred"]


def test_rebuild_keeps_manual_but_rechecks_statistical_axioms():
    from app.services.axiom_store import carry_over_axioms
    old = {"object_properties": [{"label":"p", "functional":True, "inverse_functional":True}]}
    new = {"object_properties": [{"label":"p"}]}
    carry_over_axioms(old, new, records={"functional:p":{"origin":"manual"},
                                        "inverse_functional:p":{"origin":"derived"}})
    assert new["object_properties"] == [{"label":"p", "functional":True}]


def test_fusion_rechecks_old_unique_estimates_but_preserves_manual_constraints():
    from app.services.axiom_store import retire_conflicting_estimates
    for origin in ("statistical", "derived", "manual", "document"):
        op = {"label": "p", "inverse_functional": True}
        graph = {"schema": {"object_properties": [op]},
                 "data": {"axiom_records": {"inverse_functional:p": {"origin": origin}}},
                 "nodes": [{"id": i, "data": {"class_label": "X"}} for i in range(3)],
                 "edges": [{"source": i, "target": 2, "data": {"relation": "p",
                            "axioms": {"inverse_functional": True}}} for i in range(2)]}
        graph["edges"][1]["data"]["inferred"] = True
        assert not retire_conflicting_estimates(graph)
        graph["edges"][1]["data"]["inferred"] = False
        removed = origin in ("statistical", "derived")
        assert bool(retire_conflicting_estimates(graph)) == removed
        assert ("inverse_functional" in op) != removed
        assert not retire_conflicting_estimates(graph)


def test_prose_predicate_specificity_preserves_other_actions_and_sources():
    from app.adapters.extraction import ExtractedEntity, ExtractedRelation, consolidate_prose_relations
    entities = [ExtractedEntity(label="乙", class_label="仓库")]
    def edge(name, chunk=0):
        return ExtractedRelation(subject_label="甲", object_label="乙", predicate=name,
                                 chunk_index=chunk, locator={"kind":"prose"},
                                 evidence="甲存放在仓库乙，甲租用乙。")
    edges = [edge("存放于"), edge("存放在仓库中"), edge("租用"), edge("存放于", 1)]
    assert consolidate_prose_relations(edges, entities) == edges[1:]
    edges[0].props = {"日期": "昨天"}
    assert consolidate_prose_relations(edges, entities) == edges


def test_same_span_alias_merges_short_and_type_prefixed_without_versions(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from app.adapters import provider
    from app.infrastructure.llm_client import LLMClient
    from app.services import cq_service
    from app.services.identity_discovery import candidates, discover, project_fusion

    q = "合同 C01 与 C02 均由甲公司签署。"
    q2 = "合同 C01 [第一版] 和合同 C01 [第二版] 是两个独立版本。"
    rows = [("C01", q), ("C02", q), ("合同C01", q),
            ("C01 [第一版]", q2), ("C01 [第二版]", q2),
            ("合同C01[第一版]", q2), ("合同C01[第二版]", q2)]
    nodes = {
        str(i): {"label": lab, "class_label": "采购合同", "source_document_id": 9,
                 "source_chunk_no": 0, "source_quote": quote, "properties": {},
                 "locator": {"kind": "prose", "parts": [{"quote": quote}]}}
        for i, (lab, quote) in enumerate(rows)
    }
    groups, _counts, _neighbors, _sigs, alias_keys = candidates(nodes, [], {})
    assert alias_keys == {("0", "2"), ("3", "5"), ("4", "6")}
    assert ("3", "4") not in groups and ("0", "1") not in groups
    monkeypatch.setattr(provider, "resolve_provider", lambda *a, **kw: SimpleNamespace(
        model_name="test", api_key="", base_url="http://localhost", params={}))
    monkeypatch.setattr(cq_service, "repair_questions", lambda *a: [])
    monkeypatch.setattr(LLMClient, "__init__", lambda self, **kw: None)
    model = Mock(return_value={"classes": [], "paths": [], "decisions": [
        {"group": "0", "decision": "SAME", "reason": "同一原文跨度，类型前缀与原名指同一合同"},
        {"group": "1", "decision": "SAME", "reason": "同版本限定"},
        {"group": "2", "decision": "SAME", "reason": "同版本限定"},
    ]})
    monkeypatch.setattr(LLMClient, "call_llm", model)
    report = discover(Mock(), 9, None, [{"id": k, "data": dict(v)} for k, v in nodes.items()],
                      [], {}, {}, lambda: None)
    assert all(d["method"] == "alias_span" for d in report["decisions"] if d["decision"] == "SAME")
    merged, _ = project_fusion([{"id": k, "data": dict(v)} for k, v in nodes.items()], [], report)
    assert report["merged"] == 3
    labels = sorted(n["data"]["label"] for n in merged)
    assert labels == ["C01", "C01 [第一版]", "C01 [第二版]", "C02"]
    c01 = next(n for n in merged if n["data"]["label"] == "C01")
    assert c01["data"]["aliases"] == ["合同C01"]
    assert len(c01["data"]["identity_records"]) == 2
    assert c01["data"]["locator"]


def test_alias_guard_rejects_different_id_domain_and_parallel_objects():
    from app.services.identity_discovery import _alias_group_ok
    base = {"class_label": "采购合同", "source_document_id": 1, "source_chunk_no": 0,
            "source_quote": "合同 C01 与 C02 均由甲公司签署。"}
    rec = lambda label, **kw: {**base, "label": label, **kw}
    assert not _alias_group_ok([rec("C01"), rec("C010")], "采购合同")
    assert not _alias_group_ok([rec("C01"), rec("C02")], "采购合同")
    assert not _alias_group_ok([rec("C01"), rec("合同C01 [第一版]")], "采购合同")
    assert not _alias_group_ok(
        [rec("C01"), rec("合同C01", source_document_id=2, source_quote="另一域 合同 C01")],
        "采购合同")
    assert not _alias_group_ok([rec("甲公司"), rec("公司")], "公司")


def test_span_identity_requires_same_location_and_full_quote():
    from app.services.identity_discovery import _alias_group_ok
    a = dict(class_label="采购合同", source_document_id=1, source_chunk_no=0,
             label="C01", source_quote="原" * 510, source_char_start=0, source_char_end=510)
    b = dict(a, label="合同C01")
    assert _alias_group_ok([a,b], "采购合同")
    for changed in (dict(source_quote="原"*510+"另一处"), dict(source_char_start=600,source_char_end=1110)):
        assert not _alias_group_ok([a,dict(b,**changed)], "采购合同")


def test_same_label_different_class_is_not_an_identity_candidate():
    from app.services.identity_discovery import candidates
    base = {"label": "共享设备", "source_document_id": 1, "source_chunk_no": 0,
            "source_quote": "主机共享设备编号 X1；应用共享设备编号 X1。",
            "source_char_start": 0, "source_char_end": 18,
            "properties": {"编号": "X1"}}
    nodes = {"1": dict(base, class_label="主机"), "2": dict(base, class_label="应用")}
    groups, _counts, _neighbors, _signatures, alias_keys = candidates(nodes, [], {})
    assert not alias_keys
    assert not any("1" in ids and "2" in ids for ids in groups)


def test_cross_span_definition_requires_model_approval_and_unique_identity(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from app.adapters import provider
    from app.infrastructure.llm_client import LLMClient
    from app.services import cq_service
    from app.services.identity_discovery import discover, project_fusion
    from app.services.identity_evidence import definition_candidates

    monkeypatch.setattr(provider, "resolve_provider", lambda *a, **kw: SimpleNamespace(
        model_name="test", api_key="", base_url="http://localhost", params={}))
    monkeypatch.setattr(cq_service, "repair_questions", lambda *a: [])
    monkeypatch.setattr(LLMClient, "__init__", lambda self, **kw: None)
    for vote in ("SAME", "DIFFERENT"):
        rows = [("项目A", "说明：项目A即蓝海计划。"), ("项目A蓝海计划", "项目A蓝海计划由甲牵头。")]
        nodes = [{"id": str(i), "data": {"label": label, "class_label": "计划",
                 "source_document_id": i+1, "source_chunk_no": 0,
                 "source_quote": quote, "properties": {}}} for i,(label,quote) in enumerate(rows)]
        model = Mock(return_value={"classes": [], "paths": [], "decisions": [
            {"group": "0", "decision": vote, "reason": "核对原文定义与对象范围"}]})
        monkeypatch.setattr(LLMClient, "call_llm", model)
        report = discover(Mock(), 9, None, nodes, [], {}, {}, lambda: None)
        assert report["decisions"][0]["method"] == "explicit_definition"
        merged, _ = project_fusion(nodes, [], report)
        assert len(merged) == (1 if vote == "SAME" else 2)
    mapping = {n["id"]: n["data"] for n in nodes}
    mapping["2"] = dict(mapping["1"])
    assert not definition_candidates(mapping, [(1, 0, "项目A即蓝海计划。")])


def test_only_confirmed_edges_and_endpoints_can_supply_rules(db, project):
    from app.infrastructure.database import Entity, Relation, OntologyRule
    from app.services.reasoning_service import _run_rules, _abox_into_graph
    from rdflib import Graph, URIRef

    a,b = [Entity(project_id=project.id, label=kind, label_normalized=kind,
                  class_label=kind, uri=f"urn:org:{i}", status="approved")
           for i,kind in enumerate(("机构", "实验室"))]
    db.add_all([a,b])
    db.flush()
    link = Relation(project_id=project.id, subject_id=a.id, predicate="建设", object_id=b.id)
    rule = OntologyRule(project_id=project.id, name="建设蕴含参与", if_subject_class=a.class_label,
                        if_object_class=b.class_label, if_predicate="建设", then_predicate="参与")
    db.add_all([link,rule])
    for edge_status, node_status, valid in [
        ("pending_review","approved",False), ("approved","pending_review",False),
        ("approved","merged",False), ("auto","auto",True), ("rejected","auto",False),
        ("approved","approved",True),
    ]:
        link.status, b.status = edge_status, node_status
        db.flush()
        graph = Graph()
        _abox_into_graph(graph, db, project)
        assert bool(list(graph.triples((URIRef(a.uri),None,URIRef(b.uri))))) == valid
        inferred = _run_rules(db, project, [], [])
        assert [r["predicate_label"] for r in inferred] == (["参与"] if valid else [])
