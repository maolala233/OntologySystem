# tests/unit/test_methodology_pipeline.py - 外部方法论接入件（2026-11-08）回归
# 覆盖：CQ 自动生成（素材/解析/入库跳过）／业务规则挖掘落库。
import json

from app.services.cq_service import (
    _cq_material,
    _parse_cq_payload,
    generate_cqs,
)


def test_cq_material_bounded_and_structured():
    classes = [{"label": f"类{i}", "definition": "定义" * 30} for i in range(200)]
    schema = {"classes": classes,
              "object_properties": [{"label": "包含", "domain": "类1", "range": "类2"},
                                    {"label": "", "domain": None, "range": None}]}
    material = _cq_material(schema)
    assert len(material) < 14000
    assert "- 类0" in material and "包含" in material
    assert material.count("\n- ") < 200  # 类预算截断生效


def test_parse_cq_payload_strict():
    assert _parse_cq_payload({"questions": [
        {"question": "哪些产品支持自助还款？", "answer_criteria": "返回产品清单"},
        {"question": ""},
        "not-a-dict",
    ]}) == [{"question": "哪些产品支持自助还款？", "answer_criteria": "返回产品清单"}]
    assert _parse_cq_payload(None) == []
    assert _parse_cq_payload({"questions": "no"}) == []


class _StubLLM:
    """与 LLMClient 同形的测试桩（generate_cqs 调 call_llm）。"""

    def __init__(self, payload):
        self._payload = payload
        self.calls = []

    def call_llm(self, system_prompt=None, user_prompt=None, json_schema=None,
                 timeout=None, stream=True, max_retries=3):
        self.calls.append(user_prompt)
        return self._payload


def test_generate_cqs_skips_when_manual_assets_exist(db, project):
    from app.services.cq_service import create_cqs

    create_cqs(db, project.id, [{"question": f"问题{i}"} for i in range(6)],
               created_by=None)
    res = generate_cqs(db, project.id, llm=_StubLLM({"questions": []}))
    assert res["generated"] == 0 and "已有" in res["skipped"]


def test_generate_cqs_end_to_end(db, project):
    from app.infrastructure.database import Project

    project.graph_data = {"schema": {
        "classes": [{"label": "贷款合同", "definition": "贷款合同"},
                    {"label": "产品", "definition": ""}],
        "object_properties": [{"label": "签署", "domain": "客户", "range": "贷款合同"}],
    }}
    db.commit()

    stub = _StubLLM({"content": json.dumps({"questions": [
        {"question": "客户签署了哪些贷款合同？", "answer_criteria": "返回签署关系对"},
        {"question": "发票开具记录", "answer_criteria": ""},
    ]}, ensure_ascii=False)})

    res = generate_cqs(db, project.id, llm=stub)
    assert res["generated"] == 2  # 两条都合法入库（空 question 会被过滤）
    assert stub.calls and "贷款合同" in stub.calls[0] and "签署" in stub.calls[0]
    from app.services.cq_service import list_cqs

    rows = list_cqs(db, project.id)
    assert rows[0].question == "客户签署了哪些贷款合同？"
    assert rows[0].source == "auto"


def test_mine_business_rules(db, project, monkeypatch):
    from app.infrastructure.database import OntologyRule
    from app.tasks.pipeline_tasks import _mine_business_rules

    from app.infrastructure.database import DocumentChunk, UploadedDocument
    quote = "若保证金账户关联质押合同，则担保。"
    doc = UploadedDocument(project_id=project.id, filename="规则.txt", file_path="/tmp/r2.txt",
                           parse_status="parsed")
    db.add(doc); db.flush()
    db.add(DocumentChunk(document_id=doc.id, chunk_index=0, text=quote, char_start=0,
                         char_end=len(quote)))
    monkeypatch.setattr(
        "app.services.reasoning_service.llm_rule_suggestions",
        lambda db_, proj, doc_rules=None: ([
            {"name": "质押即担保", "if_subject_class": "保证金账户",
             "if_predicate": "关联", "if_object_class": "质押合同",
             "then_predicate": "担保", "support": 3, "confidence": 0.9},
            {"bad": "shape"},
        ], {"parsed": 1, "parse_rejected": 0}),
    )
    project.graph_data = {"schema": {
        "classes": [{"label": "保证金账户"}, {"label": "质押合同"}],
        "object_properties": [{"label": "关联", "domain": "保证金账户", "range": "质押合同"}],
        "business_rules": [{"statement": quote, "kind": "约束", "evidence": quote}]}}
    db.commit()
    res = _mine_business_rules(db, project.id)
    assert res["rules_added"] == 1
    rows = db.query(OntologyRule).filter(OntologyRule.project_id == project.id).all()
    assert len(rows) == 1 and rows[0].then_predicate == "担保"
    # 幂等再跑：同键候选由 parse 层去重（这里 mock 不带 existing 逻辑，验证追加不炸）
    res2 = _mine_business_rules(db, project.id)
    assert res2["rules_added"] == 1
