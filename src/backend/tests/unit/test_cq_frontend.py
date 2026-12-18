# tests/unit/test_cq_frontend.py - 方案二「CQ 前置 + SPARQL 真执行」回归
import json

from app.services.cq_service import (
    _cq_doc_material,
    _valid_cq_sparql,
    attach_sparql,
    evaluate_cqs,
    generate_cqs,
    list_cqs,
)
import pytest


class _StubLLM:
    """与 LLMClient 同形（call_llm）；按 system_prompt 关键词分发。"""

    def __init__(self, cq_payload=None, sparql_payload=None):
        self.cq_payload = cq_payload
        self.sparql_payload = sparql_payload

    def call_llm(self, system_prompt=None, user_prompt=None, json_schema=None,
                 timeout=None, stream=True, max_retries=3):
        if "SPARQL 专家" in system_prompt:
            return self.sparql_payload
        return self.cq_payload


def test_cq_doc_material_bounded():
    m = _cq_doc_material(["文档片段" * 100] * 30, domain="普惠金融", description="网银贷款")
    assert len(m) < 13000
    assert "普惠金融" in m and "网银贷款" in m


def test_valid_cq_sparql_guard():
    assert _valid_cq_sparql("SELECT ?x WHERE { ?x ?p ?o }")
    assert _valid_cq_sparql("ASK { ?x ?p ?o }")
    assert _valid_cq_sparql("prefix rdfs: <http://x> select ?x where { ?x ?p ?o }")
    assert not _valid_cq_sparql("INSERT DATA { <a> <b> <c> }")
    assert not _valid_cq_sparql("DELETE WHERE { ?x ?p ?o }")
    assert not _valid_cq_sparql("")
    assert not _valid_cq_sparql("CONSTRUCT { ?x ?p ?o } WHERE { ?x ?p ?o }")


def test_generate_cqs_from_docs_pre_schema(db, project):
    stub = _StubLLM(cq_payload={"content": json.dumps({"questions": [
        {"question": "有哪些贷款产品支持自助还款？", "answer_criteria": "返回产品清单"},
    ]}, ensure_ascii=False)})
    res = generate_cqs(db, project.id, llm=stub, doc_texts=["### Sheet: 产品\n| 产品 | ..."])
    assert res["generated"] == 1, f"res={res}"
    rows = list_cqs(db, project.id)
    assert rows[0].question == "有哪些贷款产品支持自助还款？"


def test_attach_sparql_persists_and_validates(db, project):
    from app.infrastructure.database import Project

    project.graph_data = {"schema": {"classes": [{"label": "贷款产品"}],
                                     "object_properties": []}}
    db.commit()
    from app.services.cq_service import create_cqs

    create_cqs(db, project.id, [{"question": "有哪些贷款产品？"}], created_by=None)
    stub = _StubLLM(sparql_payload={"queries": [
        {"question": "有哪些贷款产品？",
         "sparql": "SELECT ?x WHERE { ?x a <urn:onto:1:class/贷款产品> }"},
        {"question": "有哪些贷款产品？", "sparql": "INSERT DATA { <a> <b> <c> }"},  # 非法弃
        {"question": "不存在的问题", "sparql": "SELECT 1"},                       # 未知问题弃
    ]})
    res = attach_sparql(db, project.id, llm=stub)
    assert res["attached"] == 1, f"res={res}"
    row = list_cqs(db, project.id)[0]
    assert "贷款产品" in row.sparql


def test_evaluate_cqs_sparql_first_retrieval_fallback(db, project):
    from app.services.cq_service import create_cqs

    create_cqs(db, project.id, [
        {"question": "S 可答"}, {"question": "S 执行失败"}, {"question": "无模板"},
    ], created_by=None)
    rows = {c.question: c for c in list_cqs(db, project.id)}
    rows["S 可答"].sparql = "SELECT ?x WHERE { ?x a <urn:onto:1:class/合同> }"
    rows["S 执行失败"].sparql = "SELECT ?x WHERE { ?x a <urn:onto:1:class/不存在> }"
    db.commit()

    def fake_exec(sparql, project_id):
        if "不存在" in sparql:
            raise RuntimeError("boom")
        return {"type": "select", "columns": ["x"], "rows": [{"x": "a"}, {"x": "b"}],
                "row_count": 2}

    def fake_retrieve(query, db=None):
        assert query.question == "无模板"
        return [type("S", (), {"source_document_id": 1, "quote": "证据"})()]

    ev = evaluate_cqs(db, project.id, trigger="manual", llm_judge=False,
                      retrieve_fn=fake_retrieve, sparql_exec_fn=fake_exec)
    assert ev.mode == "sparql+retrieval"
    by_q = {r["question"]: r for r in ev.results}
    assert by_q["S 可答"]["mode"] == "sparql" and by_q["S 可答"]["answerable"] is True
    assert by_q["S 可答"]["source_count"] == 2
    assert by_q["S 执行失败"]["mode"] == "retrieval"   # 执行失败回落检索式
    assert by_q["无模板"]["mode"] == "retrieval"


def test_evaluate_cqs_ask_boolean(db, project):
    from app.services.cq_service import create_cqs

    create_cqs(db, project.id, [{"question": "存在吗"}], created_by=None)
    list_cqs(db, project.id)[0].sparql = "ASK { ?x ?p ?o }"
    db.commit()
    ev = evaluate_cqs(db, project.id, trigger="manual", llm_judge=False,
                      retrieve_fn=lambda q, db=None: [],
                      sparql_exec_fn=lambda s, p: {"type": "boolean", "value": True})
    assert ev.results[0]["answerable"] is True and ev.results[0]["mode"] == "sparql"


def test_ensure_rdf_graphs_store_busy_queues_event(db, project, monkeypatch):
    """锁被 worker-rdf 持有 → 登记 ttl.rebuild outbox，不抢锁。"""
    from app.infrastructure.database import OutboxEvent
    from app.services import cq_service

    def busy(sparql, project_id=None, limit=None):
        from app.services.oxigraph_sink import StoreBusy

        raise StoreBusy("locked by worker-rdf")

    monkeypatch.setattr("app.services.oxigraph_sink.query_sparql_standalone", busy)
    state = cq_service.ensure_rdf_graphs(project.id)
    assert state == "queued"
    # The emitter commits in its own transaction. Read through a fresh snapshot.
    from app.infrastructure.database import SessionLocal
    with SessionLocal() as reader:
        ev = (reader.query(OutboxEvent)
              .filter(OutboxEvent.aggregate_id == project.id,
                      OutboxEvent.event_type == "ttl.rebuild").all())
    assert len(ev) == 1
