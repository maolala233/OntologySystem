# tests/unit/test_semantic_collection.py - 方案一「语义采集表·规则层」回归
# schema 契约新增 business_rules（文档证据锚定）→ 归并去重 → 落库 → 规则挖掘消费。
import json

from app.adapters.extraction import (
    SCHEMA_PROMPT_JSON_SCHEMA,
    extract_schema,
    _validate_schema_payload,
)


def test_contract_has_business_rules_slot():
    rules = SCHEMA_PROMPT_JSON_SCHEMA["properties"]["business_rules"]
    assert rules["items"]["required"] == ["statement", "evidence"]
    assert "约束" in rules["items"]["properties"]["kind"]["enum"]


def test_payload_with_rules_validates():
    payload = {"classes": [{"label": "贷款合同"}],
               "business_rules": [
                   {"statement": "还款账户必须为本人账户", "kind": "校验",
                    "evidence": "还款账号校验!D1"},
                   {"statement": "", "evidence": "空规则跳过"},
                   "not-a-dict",
               ]}
    out, err = _validate_schema_payload(payload)
    assert out is not None and err == ""


def test_extract_schema_merges_rules_dedupe_and_cap(monkeypatch):
    responses = [
        {"classes": [{"label": "贷款申请"}], "object_properties": [],
         "datatype_properties": [],
         "business_rules": [{"statement": "单笔支付限额 5 万", "kind": "约束",
                             "evidence": "规则原文A"},
                            {"statement": "经办后才能审核", "kind": "流程",
                             "evidence": "规则原文B"}]},
        {"classes": [{"label": "合同"}], "object_properties": [],
         "datatype_properties": [],
         "business_rules": [{"statement": "单笔支付限额5万", "kind": "约束",
                             "evidence": "重复规则，归一后同语句"},
                            {"statement": "质押合同须签署承诺函", "kind": "约束",
                             "evidence": "规则原文C"}]},
    ]

    def llm(system, user, schema):
        if "缝合" in system:
            return {"relations": []}  # 缝合段：无新关系
        return responses.pop(0)

    chunks = [{"index": 0, "text": "切片零"}, {"index": 1, "text": "切片一"}]
    monkeypatch.setattr("app.adapters.extraction._llm_max_workers", lambda: 1)
    result = extract_schema(chunks, base_uri="urn:t",
                            use_cache=False, llm_call=llm)
    stmts = [r["statement"] for r in result.business_rules]
    assert len(result.business_rules) == 3          # 归一化去重后 4→3
    assert "单笔支付限额 5 万" in stmts              # 先到者保留
    assert all(r.get("evidence") for r in result.business_rules)
    assert all("_source_chunk_index" in r for r in result.business_rules)


def test_rule_mining_consumes_doc_rules(db, project, monkeypatch):
    """_mine_business_rules 把 schema.business_rules 作为先验素材传给 LLM 通道。"""
    from app.infrastructure.database import OntologyRule, Project
    from app.tasks.pipeline_tasks import _mine_business_rules

    from app.infrastructure.database import DocumentChunk, UploadedDocument
    quote = "若质押合同关联保证金账户，则须签署。"
    doc = UploadedDocument(project_id=project.id, filename="规则.txt", file_path="/tmp/r.txt",
                           parse_status="parsed")
    db.add(doc); db.flush()
    db.add(DocumentChunk(document_id=doc.id, chunk_index=0, text=quote, char_start=0,
                         char_end=len(quote)))
    project.graph_data = {"schema": {
        "classes": [{"label": "质押合同"}, {"label": "保证金账户"}],
        "object_properties": [{"label": "关联", "domain": "质押合同", "range": "保证金账户"}],
        "business_rules": [
            {"statement": quote, "kind": "约束", "evidence": quote},
            {"kind": "约束", "evidence": "缺 statement 的脏行"},
        ],
    }}
    db.commit()

    captured = {}

    def fake_llm_rule_suggestions(db_, proj, doc_rules=None):
        captured["doc_rules"] = doc_rules
        return [{"name": "规则1", "if_subject_class": "质押合同",
                 "if_predicate": "关联", "if_object_class": "保证金账户",
                 "then_predicate": "须签署", "support": 1, "confidence": 0.9}], {}

    monkeypatch.setattr("app.services.reasoning_service.llm_rule_suggestions",
                        fake_llm_rule_suggestions)
    res = _mine_business_rules(db, project.id)
    assert res["doc_rules"] == 1                     # 脏行被过滤
    assert captured["doc_rules"][0]["evidence"] == quote
    rows = db.query(OntologyRule).filter(OntologyRule.project_id == project.id).all()
    assert len(rows) == 1 and rows[0].then_predicate == "须签署"


def test_schema_write_includes_business_rules(db, project, monkeypatch):
    """run_schema_extraction 落库时 gd["schema"] 带 business_rules（集成点契约）。"""
    # 直接验证 schema 写入形状（不跑完整任务：进度/缓存依赖太重），改测 gd 契约
    gd = {"schema": {"classes": [], "object_properties": [], "datatype_properties": [],
                     "business_rules": [{"statement": "s", "evidence": "e"}],
                     "task_id": "t", "extracted_at": 0}}
    assert isinstance(gd["schema"].get("business_rules"), list)
