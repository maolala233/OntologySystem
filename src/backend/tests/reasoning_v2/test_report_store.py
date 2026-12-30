"""R2/R3/R5 report, cache, paging/export and persistence tests (T10/T11)."""
from __future__ import annotations

import pytest

from app.adapters.retrieval import RetrievalQuery
from app.infrastructure.database import (
    Entity, OntologyRule, Project, ProvenanceRecord, Relation, UploadedDocument, DocumentChunk,
)
from app.services.inference_report import _CACHE, get_report
from app.services.reasoning_v2.rules import RuleV2
from app.services.reasoning_v2.store import (
    load_rules, rule_digest, save_rules, set_rule_state,
)

from .helpers import fixture_b, implication, rule


def _seed_contract_project(db, user):
    graph, schema, rule_b = fixture_b()
    proj = Project(name="contract-report", owner_id=user.id, graph_version=1,
                   graph_data={"nodes": [], "edges": [], "schema": {
                       "classes": schema["classes"],
                       "object_properties": schema["object_properties"],
                   }})
    db.add(proj)
    db.flush()
    id_map = {}
    doc = UploadedDocument(project_id=proj.id, filename="contract.txt", file_path="/tmp/c.txt",
                           parse_status="parsed")
    db.add(doc)
    db.flush()
    db.add(DocumentChunk(document_id=doc.id, chunk_index=0, text="合同资料",
                         char_start=0, char_end=4))
    for nid, node in graph.nodes.items():
        ent = Entity(project_id=proj.id, uri=f"urn:test:{nid}", label=node.label,
                     label_normalized=node.label, class_label=node.kind,
                     is_class_node=False, status="auto")
        db.add(ent)
        db.flush()
        id_map[nid] = ent.id
        db.add(ProvenanceRecord(project_id=proj.id, target_type="entity", target_id=ent.id,
                                source_document_id=doc.id, chunk_index=0,
                                evidence_text=f"{node.label} 合同资料", extraction_method="json",
                                checksum="x"))
    for idx, f in enumerate(graph.facts):
        rel = Relation(project_id=proj.id, subject_id=id_map[f.src],
                       predicate=f.predicate, object_id=id_map[f.dst],
                       is_class_edge=False, status="auto", props={"doc_id": doc.id,
                       "chunk_index": 0, "evidence_text": "合同资料"})
        db.add(rel)
        db.flush()
        db.add(ProvenanceRecord(project_id=proj.id, target_type="relation", target_id=rel.id,
                                source_document_id=doc.id, chunk_index=0,
                                evidence_text=f"{f.predicate} 合同资料", extraction_method="json",
                                checksum="y"))
    rule_b.scope = {"project_id": proj.id, "snapshot": "v1"}
    save_rules(db, proj.id, [rule_b], snapshot="v1")
    db.commit()
    return proj, rule_b


def _query(proj_id):
    return RetrievalQuery(project_id=proj_id, question="项目推理分析")


def test_report_paging_export_union_and_snapshot_conflict(db, user):
    proj, rule_b = _seed_contract_project(db, user)
    _CACHE.clear()
    report = get_report(db, _query(proj.id))
    assert report.summary["facts"] == 4
    assert report.summary["rules_executable"] >= 1
    assert report.summary["counts"]["path"] >= 1
    # Deterministic pagination over page 1..n.
    first = report.page("rule", limit=1, offset=0)
    all_items, offset = [], 0
    while True:
        page = report.page("rule", limit=1, offset=offset, recount=False)
        if not page["items"]:
            break
        all_items.extend(page["items"])
        offset += 1
    page_ids = [i["id"] for i in all_items]
    # Export path uses after_id + limit 1.
    export_ids, cursor = [], None
    while True:
        page = report.page("rule", after_id=cursor, limit=1, recount=False)
        if not page["items"]:
            break
        export_ids.extend(i["id"] for i in page["items"])
        cursor = page["items"][-1]["id"]
    assert sorted(page_ids) == sorted(export_ids) and len(page_ids) == 2
    assert first["total"] == 2
    items = report.page("rule", limit=10)["items"]
    assert {i["subject"] for i in items} == {"客户甲", "客户乙"}
    assert all(i["predicate"] == "合同关联产品" for i in items)
    assert all(i["premises"] for i in items)
    # Snapshot conflict is explicit (409), never silently attaches new data.
    from app.api.qa import _report_response
    from app.core.exceptions import APIError
    with pytest.raises(APIError) as exc:
        _report_response(db, proj.id, "stale-snapshot", "", "", 0, 10, None, False, False)
    assert exc.value.code == "QA_SNAPSHOT_CHANGED"
    # Cache hit returns the same immutable report object.
    assert get_report(db, _query(proj.id)) is report


def test_store_preserves_manual_decisions_and_merges_evidence(db, user):
    proj = Project(name="rule-store", owner_id=user.id, graph_data={})
    db.add(proj)
    db.commit()
    r = implication("r1", "客户", "合同",
                    [{"s": "x", "p": "签署", "o": "y"}],
                    {"s": "x", "p": "关联", "o": "y"},
                    evidence=[{"quote": "q1", "document_id": 1}])
    saved = save_rules(db, proj.id, [r])
    assert saved["created"] == 1
    # Duplicate semantics merge evidence, no duplicate row.
    r2 = RuleV2.from_dict(r.to_dict())
    r2.evidence = [{"quote": "q2", "document_id": 2}]
    saved2 = save_rules(db, proj.id, [r2])
    assert saved2["created"] == 0 and saved2["merged"] == 1
    loaded = load_rules(db, proj.id, include_schema_axioms=False)
    assert len(loaded) == 1 and len(loaded[0].evidence) == 2
    # Manual disable is preserved against automatic re-discovery.
    set_rule_state(db, proj.id, "r1", "disabled", reason="人工停用")
    db.flush()
    saved3 = save_rules(db, proj.id, [r])
    assert saved3["manual_preserved"] == 1
    loaded2 = load_rules(db, proj.id, include_schema_axioms=False)
    assert loaded2[0].state == "disabled"
    # Legacy rule adapter keeps disabled state.
    legacy = OntologyRule(project_id=proj.id, name="旧规则", if_subject_class="A",
                          if_predicate="p", if_object_class="B",
                          then_predicate="q", enabled=False)
    db.add(legacy)
    db.commit()
    loaded3 = load_rules(db, proj.id, include_schema_axioms=False)
    legacy_rules = [x for x in loaded3 if x.id.startswith("legacy:")]
    assert len(legacy_rules) == 1 and legacy_rules[0].state == "disabled"
    # Re-enabling manually persists and is reflected in digest.
    set_rule_state(db, proj.id, "r1", "active", reason="人工授权启用")
    db.flush()
    digest1 = rule_digest(load_rules(db, proj.id, include_schema_axioms=False))
    set_rule_state(db, proj.id, "r1", "disabled", reason="人工停用")
    db.flush()
    digest2 = rule_digest(load_rules(db, proj.id, include_schema_axioms=False))
    assert digest1 != digest2


def test_legacy_adapter_maps_every_field_and_roundtrip():
    legacy = {"id": 7, "name": "若签署，则关联", "if_subject_class": "客户",
              "if_predicate": "签署", "if_object_class": "合同",
              "then_predicate": "关联", "enabled": True}
    from app.services.reasoning_v2.rules import adapt_legacy_rules
    rules = adapt_legacy_rules([legacy], project_id=1, snapshot="v1")
    assert len(rules) == 1
    r = rules[0]
    assert r.kind == "implication" and r.origin == "manual"
    assert r.body == [{"s": "x", "p": "签署", "o": "y"}]
    assert r.head == {"s": "x", "p": "关联", "o": "y"}
    assert r.variables == {"x": "客户", "y": "合同"}
    assert r.scope.get("legacy_id") == 7
    assert RuleV2.from_dict(r.to_dict()).fingerprint() == r.fingerprint()


def test_t10_stale_snapshot_write_rejected_and_replay_cached(db, user, monkeypatch):
    import app.services.reasoning_v2.discovery as discovery_mod
    from app.infrastructure.database import Project as P
    from app.tasks.pipeline_tasks import _mine_business_rules

    proj = P(name="stale-write", owner_id=user.id, graph_version=1,
             graph_data={"nodes": [], "edges": [], "schema": {
                 "classes": [{"label": "客户"}, {"label": "合同"}],
                 "object_properties": [{"label": "签署", "domain": "客户", "range": "合同"}]}})
    db.add(proj)
    db.commit()
    original = discovery_mod.discover

    def racing(graph, schema, **kw):
        db.query(P).filter(P.id == proj.id).update(
            {P.graph_version: P.graph_version + 1})
        db.flush()
        return original(graph, schema, **kw)

    monkeypatch.setattr(discovery_mod, "discover", racing)
    res = _mine_business_rules(db, proj.id)
    assert res["skipped"] == "graph_changed" and res["complete"] is False
    db.rollback()
    # Fresh replay (no racer) yields an auditable four-channel result and caches it.
    monkeypatch.setattr(discovery_mod, "discover", original)
    first = _mine_business_rules(db, proj.id)
    assert "channels" in first and first.get("complete") is True
    second = _mine_business_rules(db, proj.id)
    assert second.get("cached") is True
    assert set(second["channels"]) == {"document_rules", "axioms",
                                       "structural_paths", "statistical_patterns"}
