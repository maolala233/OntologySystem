from types import SimpleNamespace

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.services.cq_quality import kind, check_judgment, decorate
from app.services.cq_service import _parse_cq_payload, _bounded_document_text, _keyword_batch


def test_example_intent_is_separate_from_example_criteria():
    assert kind("有哪些授权主体？", "例如甲、乙") == "collection"
    assert kind("请举例说明有哪些授权主体？") == "example"
    assert kind("请列出全部主体并举例。") == "collection"
    assert kind("合同A的金额是多少？") == "fact"
    assert kind("合同A是否需要审批？") == "inference"
    assert kind("归档 update_time 是多少？", hint="collection") == "fact"
    raw = {"question": "合同涉及哪些客户？", "answer_criteria": "甲、乙等，只有两个"}
    items = _parse_cq_payload({"questions": [raw, raw, {}, None]})
    assert len(items) == 1 and "甲、乙" not in items[0]["answer_criteria"]


def verdict(ev, k, **kwargs):
    r = {"answerable": True, "answer": kwargs.pop("answer", "甲"), "coverage": 1}
    check_judgment(r, kwargs, ev, k)
    return r


def test_collection_proof_and_counterexamples():
    ev = "常见材料例如甲、乙，包括但不限于以上两项。"
    assert verdict(ev, "example", example_quote=ev)["answerable"]
    assert not verdict(ev, "collection", scope_quote=ev, set_complete=True)["answerable"]
    assert not verdict(ev, "collection", scope_quote="材料共两项", set_complete=True)["answerable"]
    assert not verdict("材料共两项：甲、乙", "collection", scope_quote="材料共两项", set_complete=True)["answerable"]
    assert verdict("材料共两项：甲、乙", "collection", scope_quote="材料共两项", set_complete=True, answer="乙、甲")[
        "answerable"
    ]


def test_inference_requires_anchored_conditions():
    ev = "所有合同须复核，临时合同豁免。甲为临时合同。"
    kw = dict(
        rule="所有合同须复核，临时合同豁免", premise="甲为临时合同", conditions_checked=True, reasoning="适用豁免"
    )
    assert verdict(ev, "inference", **kw)["derivation"]["reasoning"] == "适用豁免"
    assert not verdict(ev, "inference", **dict(kw, conditions_checked=False))["answerable"]
    assert not verdict(ev, "inference", **dict(kw, rule="虚构规则"))["answerable"]


def test_empty_is_not_missing_retrieval():
    cq = SimpleNamespace(question="联系电话是什么？", answer_criteria="")
    result = verdict("联系电话未提供", "fact", missing_quote="联系电话未提供")
    decorate(result, cq)
    assert result["assessment"] == "source_missing" and not result["answerable"]
    other = {"answerable": False, "inventory": {"missing": 1, "empty": 1}}
    decorate(other, cq)
    assert other["assessment"] == "partial"


def test_document_windows_and_missing_fragment():
    with Session(create_engine("sqlite://")) as db:
        db.execute(
            text(
                "create table uploaded_documents(id integer,filename text,project_id integer,deleted_at text,parse_status text)"
            )
        )
        db.execute(text("create table document_chunks(document_id integer,chunk_index integer,text text,meta json)"))
        db.execute(text("create table projects(id integer,graph_data json)"))
        db.execute(
            text(
                "insert into uploaded_documents values(1,'制度.docx',1,NULL,'parsed'),(2,'补充.pdf',1,NULL,'parsed'),(3,'私密.pdf',2,NULL,'parsed')"
            )
        )
        db.execute(
            text(
                "insert into document_chunks values(1,0,'适用条件',NULL),(1,1,'采购审批',NULL),(1,2,'例外条款',NULL),(2,0,'其他内容',NULL),(3,0,'采购审批私密',NULL)"
            )
        )
        assert "其他内容" in _bounded_document_text(db, 1)
        ev = _keyword_batch(db, 1, ["采购审批"], max_chunks=1)["采购审批"]
        assert "适用条件" in ev and "例外条款" in ev and "私密" not in ev and "其他内容" not in ev
        db.execute(text("delete from document_chunks where chunk_index=1"))
        assert not _bounded_document_text(db, 1)
        db.execute(text("update document_chunks set text=:t where chunk_index=0"), dict(t="合同" * 10000))
        assert not _bounded_document_text(db, 1)


def test_sampled_reference_does_not_become_a_unique_value_or_a_universal_premise():
    items = _parse_cq_payload(
        {
            "questions": [
                {"question": "合同A的签署机构均为甲方，是否需要复核？", "answer_criteria": "不需要复核"},
                {"question": "账户B的所属机构是什么？", "answer_criteria": "答案给出机构甲。"},
            ]
        }
    )
    assert len(items) == 1
    assert "机构甲" not in items[0]["answer_criteria"]
    assert "同名对象" in items[0]["answer_criteria"]
