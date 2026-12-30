"""Release gates. All examples are synthetic and need neither a model nor a database."""
import pytest

from app.services.reasoning_v2.discovery import parse_document_statement
from app.services.reasoning_v2.engine import run_engine, Limits
from app.services.reasoning_v2.quality import verify_document_rule, may_auto_enable
from .helpers import fixture_b, make_graph, make_schema, rule


def execute(g, schema, r, **limits):
    return run_engine(g, [r], schema=schema, include_structure=False, limits=Limits(**limits))


@pytest.mark.parametrize("state", ["disabled", "quarantined", "rejected", "stale", "candidate"])
def test_schema_does_not_reactivate_inheritance(state):
    schema = make_schema({"研究员": ["员工"], "员工": []}, {})
    r = rule("sub", "subclass", child="研究员", parent="员工")
    r.state = state
    result = execute(make_graph([(1, "甲", "研究员")], []), schema, r)
    assert result["summary"]["rules_executable"] == 0
    assert result["entries"] == []


def test_missing_extra_attribute_never_matches():
    g, schema, r = fixture_b()
    r.conditions = [dict(type="attribute", var="x", attr="金额", op=">=", value=10000)]
    assert not execute(g, schema, r)["entries"]
    g.nodes[1].props["金额"] = "10000.00"
    g.nodes[2].props["金额"] = "9999.99999999999999999"
    assert [e["subject"] for e in execute(g, schema, r)["entries"]] == ["客户甲"]


def test_timestamp_comparison_requires_zone():
    g, schema, r = fixture_b()
    r.conditions = [dict(type="datetime", var="x", attr="登记", op=">=", value="2026-01-01T00:00:00Z")]
    g.nodes[1].props["登记"] = "2026-01-01T08:00:00+08:00"
    g.nodes[2].props["登记"] = "2026-01-01T08:00:00"
    assert [e["subject_id"] for e in execute(g, schema, r)["entries"]] == [1]


def test_distinct_counts_are_not_path_counts_or_top_200():
    schema = make_schema({"站点": []}, {"P": ("站点", "站点"), "Q": ("站点", "站点")})
    graph = make_graph([(i, str(i), "站点") for i in range(1, 205)],
                       [(i, "P", j) for i in range(1, 202) for j in (202, 203)]
                       + [(202, "Q", 204), (203, "Q", 204)])
    r = rule("agg", "aggregate", group_by=["x"], count_var="z")
    r.variables = dict.fromkeys("xyz", "站点")
    r.body = [dict(s="x", p="P", o="y"), dict(s="y", p="Q", o="z")]
    r.head = {"op": "count_distinct", "var": "z"}
    res = execute(graph, schema, r)
    assert res["summary"]["complete"]
    assert len(res["entries"]) == 201
    assert all(e["qty"] == 1 and e["members"] == [204] for e in res["entries"])
    cutoff = execute(graph, schema, r, max_entries=200)
    assert not cutoff["summary"]["complete"] and cutoff["summary"]["limits"]


def test_dropped_conjunct_and_unresolved_evidence_cannot_activate():
    _, _, r = fixture_b()
    original = r.evidence[0]["quote"]
    for quote, extra in [(original.replace("，则", "且客户等级为金卡，则"), []),
                         (original, [{"quote": "丢失的依据"}])]:
        result = verify_document_rule(r, [{"quote": quote}, *extra],
                                      [{"document_id": 5, "chunk_index": 1, "text": quote}])
        assert not result["verified"] and not may_auto_enable(r, result)[0]


def test_three_roles_of_one_type_are_not_unified():
    schema = make_schema({"组织": []}, {"投资": ("组织", "组织"), "间接持有": ("组织", "组织")})
    text = "若组织甲投资组织乙且组织乙投资组织丙，则组织甲间接持有组织丙。"
    r, reason = parse_document_statement({"statement": text, "evidence": text}, schema)
    assert r is not None and not reason and len(r.variables) == 3
    r.state = "active"
    graph = make_graph([(i, str(i), "组织") for i in (1, 2, 3)], [(1, "投资", 2), (2, "投资", 3)])
    assert [(e["subject_id"], e["object_id"]) for e in execute(graph, schema, r)["entries"]] == [(1, 3)]
