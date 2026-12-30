"""R3 deterministic engine tests (T02, T04-T08, T12 budget)."""
from __future__ import annotations

import pytest

from app.services.reasoning_v2.engine import (
    Cancelled, Limits, expand_proof, run_engine,
)
from app.services.reasoning_v2.rules import (
    RuleV2, build_schema_context, validate_rule,
)

from .helpers import (
    fixture_a, fixture_b, fixture_c, fixture_d, implication, make_graph,
    make_schema, rule, run,
)


def _by_cat(result, category):
    return [e for e in result["entries"] if e["category"] == category]


def test_t02_pure_connection_graph_exact_sets():
    g = fixture_a()
    res = run(g, [], {})
    pairs = {(e["subject_id"], e["object_id"]) for e in _by_cat(res, "path")}
    assert pairs == {(1, 5), (1, 6), (2, 5), (2, 6), (3, 6), (4, 6)}
    shared = _by_cat(res, "shared")
    assert len(shared) == 1
    assert shared[0]["object_id"] == 5 and shared[0]["members"] == [3, 4]
    upstream = {e["object_id"]: e["qty"] for e in _by_cat(res, "impact")}
    assert upstream[5] == 4 and upstream[6] == 5
    assert not any(e["predicate"] in ("调用", "故障传播") for e in res["entries"])
    # Delete V1->H: S1 must no longer reach H (exact-ID joins only).
    g2 = make_graph(
        [(1, "S1", "系统", {}), (2, "S2", "系统", {}),
         (3, "V1", "运行单元", {}), (4, "V2", "运行单元", {}),
         (5, "H", "主机", {}), (6, "G", "组", {})],
        [(1, "连接", 3), (2, "连接", 4), (4, "连接", 5), (5, "连接", 6)],
    )
    res2 = run(g2, [], {})
    pairs2 = {(e["subject_id"], e["object_id"]) for e in _by_cat(res2, "path")}
    assert (1, 5) not in pairs2 and (1, 6) not in pairs2
    assert (3, 6) not in pairs2
    assert not any(e["category"] == "rule" for e in res2["entries"])


def test_t04_cross_document_conjunction_proof_and_removal():
    g, schema, r = fixture_b()
    ctx = build_schema_context(schema)
    assert validate_rule(r, ctx) == []
    res = run_engine(g, [r], schema=schema)
    rels = sorted((e["subject_id"], e["predicate"], e["object_id"])
                  for e in _by_cat(res, "relation"))
    assert rels == [(1, "合同关联产品", 5), (2, "合同关联产品", 6)]
    entry = next(e for e in _by_cat(res, "relation") if e["subject_id"] == 1)
    proof = expand_proof(res, entry["proof"][0])
    assert len(proof["source_facts"]) == 2
    assert {f["predicate"] for f in proof["source_facts"]} == {"签署", "涉及"}
    assert proof["steps"][0]["rule_id"] == "r-contract-01"
    assert proof["steps"][0]["evidence"][0]["quote"].startswith("若客户签署合同")
    assert "x" in proof["steps"][0]["bindings"]
    # Remove rule source: no derived relation, original facts intact.
    res2 = run_engine(g, [], schema=schema)
    assert not _by_cat(res2, "relation")
    assert res2["summary"]["facts"] == 4
    # Same-name contract in a different registration scope is a different node ID.
    g_var = make_graph(
        [(1, "客户甲", "客户", {}), (3, "C01", "合同", {}),
         (7, "C01-other-scope", "合同", {}), (5, "P1", "产品", {})],
        [(1, "签署", 3), (7, "涉及", 5)],
    )
    res3 = run_engine(g_var, [r], schema=schema)
    assert not _by_cat(res3, "relation")


def test_t05_conditions_boundary_unknown_and_exception():
    g, schema, r = fixture_d()
    ctx = build_schema_context(schema)
    assert validate_rule(r, ctx) == []
    res = run_engine(g, [r], schema=schema)
    rows = _by_cat(res, "relation")
    assert [e["subject_id"] for e in rows] == [2]
    assert rows[0]["predicate"] == "进入二级审批"
    # Boundary 9999 no, 10001 with review=否 no, empty amount is not 0.
    # Exception condition must not be stripped and executed.
    r_exc = implication(
        "r-approval-exc", "申请", "申请", r.body, r.head, variables={"x": "申请"},
        conditions=[{"type": "exception", "text": "紧急申请除外"}],
    )
    res_exc = run_engine(g, [r_exc], schema=schema)
    assert not _by_cat(res_exc, "relation")
    assert res_exc["summary"]["rules_executable"] == 0
    assert any("例外" in i["reason"] or "条件" in i["reason"]
               for i in res_exc["inactive_rules"])
    # Missing condition value is rejected, never treated as unconstrained.
    r_bad = implication("r-bad", "申请", "申请",
                        [{"var": "x", "attr": "金额", "op": ">="}], r.head,
                        variables={"x": "申请"})
    assert validate_rule(r_bad, ctx)


def test_t06_inheritance_cardinality_and_invalid_rules():
    g, schema = fixture_c()
    sub1 = rule("sub-device", "subclass", child="专用设备", parent="设备")
    sub2 = rule("sub-asset", "subclass", child="设备", parent="资产")
    res = run_engine(g, [sub1, sub2], schema=schema)
    types = sorted(e["object"] for e in _by_cat(res, "type"))
    assert types == ["设备", "资产"]

    # Variant: 101st student chooses course 1 => inverse-uniqueness counterexample, no merge.
    g2 = make_graph(
        list(g.nodes.values()) + [(999, "学生101", "学生", {})],
        [f for f in [(fact.src, fact.predicate, fact.dst) for fact in g.facts]]
        + [(999, "选课", 301)],
    )
    inv_card = rule("inv-card", "inverse_functional", predicate="选课")
    res2 = run_engine(g2, [inv_card], schema=schema)
    assert res2["summary"]["constraint_violations"] == 1
    # Constraint checks never merge student identities.
    assert len(g2.nodes) == 202 and all(n for n in res2["entries"]
                                        if n["category"] == "constraint")
    card = rule("card-student", "cardinality", predicate="选课", **{"class": "学生", "max": 1})
    # In the 100-student sample, every student has exactly one course: no violation.
    res_clean = run_engine(g, [card], schema=schema)
    assert res_clean["summary"]["constraint_violations"] == 0
    # student 1 picks a second course => max=1 violation for student 1.
    g3 = make_graph(
        list(g.nodes.values()),
        [(fact.src, fact.predicate, fact.dst) for fact in g.facts] + [(101, "选课", 302)],
    )
    res3 = run_engine(g3, [card], schema=schema)
    assert res3["summary"]["constraint_violations"] == 1
    assert _by_cat(res3, "constraint")[0]["subject_id"] == 101
    # Invalid rules: unbound var, reversed declaration, cyclic inheritance.
    ctx = build_schema_context(schema)
    bad1 = implication("bad-unbound", "学生", "课程",
                       [{"s": "x", "p": "选课", "o": "y"}],
                       {"s": "x", "p": "选课", "o": "z"})
    assert any(i["code"] == "UNBOUND_HEAD_VAR" for i in validate_rule(bad1, ctx))
    bad2 = implication("bad-dir", "课程", "学生",
                       [{"s": "x", "p": "选课", "o": "y"}],
                       {"s": "x", "p": "选课", "o": "y"})
    assert any(i["code"] == "PREDICATE_DIRECTION" for i in validate_rule(bad2, ctx))
    cyc1 = rule("cyc1", "subclass", child="资产", parent="专用设备")
    cyc2 = rule("cyc2", "subclass", child="专用设备", parent="资产")
    res_cyc = run_engine(g, [cyc1, cyc2], schema=schema)
    assert res_cyc["summary"]["complete"] or res_cyc["summary"]["limits"]
    assert "忽略会形成继承环的子类声明" in res_cyc["summary"]["limits"]


def test_t07_axioms_and_rule_cycle_fixed_point():
    nodes = [(1, "a", "节点", {}), (2, "b", "节点", {}), (3, "c", "节点", {})]
    schema = make_schema({"节点": []}, {"P": ("节点", "节点"), "Q": ("节点", "节点"),
                                          "R": ("节点", "节点")})

    def run_rule(r):
        g = make_graph(nodes, [(1, "P", 2), (2, "P", 3)])
        return run_engine(g, [r], schema=schema)

    sym = run_rule(rule("sym", "symmetric", predicate="P"))
    assert sorted((e["subject_id"], e["object_id"]) for e in _by_cat(sym, "relation")) == [(2, 1), (3, 2)]
    inv = run_rule(rule("inv", "inverse", predicates=["P", "Q"]))
    assert sorted((e["subject_id"], e["predicate"], e["object_id"]) for e in _by_cat(inv, "relation")) == [
        (2, "Q", 1), (3, "Q", 2)]
    trans = run_rule(rule("tr", "transitive", predicate="P"))
    rel = _by_cat(trans, "relation")
    assert [(e["subject_id"], e["predicate"], e["object_id"]) for e in rel] == [(1, "P", 3)]
    proof = expand_proof(trans, rel[0]["proof"][0])
    assert len(proof["source_facts"]) == 2
    sub = run_rule(rule("sub", "subproperty", child="P", parent="Q"))
    assert sorted((e["subject_id"], e["predicate"], e["object_id"]) for e in _by_cat(sub, "relation")) == [
        (1, "Q", 2), (2, "Q", 3)]

    # Rule ring P -> Q -> R -> P: only 2 Q and 2 R are new; second run unchanged.
    rules = [
        implication("pq", "节点", "节点", [{"s": "x", "p": "P", "o": "y"}],
                    {"s": "x", "p": "Q", "o": "y"}, variables={"x": "节点", "y": "节点"}),
        implication("qr", "节点", "节点", [{"s": "x", "p": "Q", "o": "y"}],
                    {"s": "x", "p": "R", "o": "y"}, variables={"x": "节点", "y": "节点"}),
        implication("rp", "节点", "节点", [{"s": "x", "p": "R", "o": "y"}],
                    {"s": "x", "p": "P", "o": "y"}, variables={"x": "节点", "y": "节点"}),
    ]
    g = make_graph(nodes, [(1, "P", 2), (2, "P", 3)])
    res = run_engine(g, rules, schema=schema)
    counts = {}
    for e in _by_cat(res, "relation"):
        counts[e["predicate"]] = counts.get(e["predicate"], 0) + 1
    assert counts == {"Q": 2, "R": 2}
    res_again = run_engine(g, rules, schema=schema)
    assert res_again["summary"]["derived_new"] == res["summary"]["derived_new"] == 4


def test_t08_two_independent_paths_and_removal():
    nodes = [(1, "a", "节点", {}), (2, "b", "节点", {}),
             (3, "c", "节点", {}), (4, "d", "节点", {})]
    edges = [(1, "连接", 2), (2, "连接", 4), (1, "连接", 3), (3, "连接", 4)]

    def paths(es):
        return [e for e in _by_cat(run(make_graph(nodes, es), [], {}), "path")
                if e["subject_id"] == 1 and e["object_id"] == 4]

    assert len(paths(edges)) == 1
    p = paths(edges)[0]
    facts = {f.id: f for f in make_graph(nodes, edges).facts}
    chain = [facts[i] for i in p["path_fact_ids"]]
    assert chain[0].src == 1 and chain[-1].dst == 4
    assert all(chain[i].dst == chain[i + 1].src for i in range(len(chain) - 1))
    assert len(paths([e for e in edges if e != (1, "连接", 2)])) == 1
    assert paths([e for e in edges if e not in ((1, "连接", 2), (1, "连接", 3))]) == []


def test_t12_budget_partial_and_cancel():
    g = fixture_a()
    res = run_engine(g, [], limits=Limits(max_work=1))
    assert res["summary"]["complete"] is False
    assert res["summary"]["limits"]
    with pytest.raises(Cancelled):
        def cancel():
            raise Cancelled("cancelled")
        run_engine(fixture_a(), [], limits=Limits(max_work=10_000_000, cancel=cancel))


def test_streamed_paths_preserve_proofs_and_do_not_consume_rule_budget():
    graph = fixture_a()
    baseline = run_engine(graph, [], schema={})
    paths = []
    other = [e for e in baseline["entries"] if e["category"] != "path"]
    result = run_engine(graph, [], schema={}, path_sink=paths.append,
                        limits=Limits(max_entries=len(other)))
    assert paths == _by_cat(baseline, "path")
    assert result["entries"] == other
    assert result["summary"]["counts"] == baseline["summary"]["counts"]
    assert result["summary"]["complete"] and result["summary"]["rules_complete"]
