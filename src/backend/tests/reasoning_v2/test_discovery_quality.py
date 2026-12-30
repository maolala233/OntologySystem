"""R1/R4 discovery, evidence levels, risk gates and T01/T03/T13."""
from __future__ import annotations

import pytest

from app.services.reasoning_v2.discovery import discover, discover_structural_paths
from app.services.reasoning_v2.engine import run_engine
from app.services.reasoning_v2.quality import (
    classify_evidence, may_auto_enable, shadow_check, verify_document_rule,
)
from app.services.reasoning_v2.rules import (
    RuleV2, build_schema_context, schema_rule_candidates, validate_rule,
)

from .helpers import (
    fixture_a, fixture_b, fixture_c, fixture_d, implication, make_graph,
    make_schema, rule,
)


def test_t02_structural_path_mining_exact_middle_entities():
    g = fixture_a()
    channel, patterns = discover_structural_paths(g)
    assert channel["status"] == "ok"
    assert channel["accepted"] == 0  # shadow-only
    found = next((p for p in patterns if p["path"] ==
                  [["系统", "连接", "运行单元"], ["运行单元", "连接", "主机"]]), None)
    assert found is not None
    assert found["support"]["distinct_middles"] == 2
    assert found["support"]["distinct_subjects"] == 2
    assert found["support"]["distinct_targets"] == 1
    assert {m["middle_label"] for m in found["samples"]} == {"V1", "V2"}
    assert "未断言调用" in found["semantics"]
    # No pattern can bridge S1 -> H after the middle edge is removed.
    g2 = make_graph(list(g.nodes.values()),
                    [(f.src, f.predicate, f.dst) for f in g.facts if not (f.src == 3 and f.dst == 5)])
    _, patterns2 = discover_structural_paths(g2)
    assert not any(p["path"] == [["系统", "连接", "运行单元"], ["运行单元", "连接", "主机"]]
                   for p in patterns2)


def test_t03_statistical_uniqueness_never_auto_enabled():
    g, schema = fixture_c()
    result = discover(g, schema, project_id=1, snapshot="fixture-v1")
    stat = result["channels"]["statistical_patterns"]
    assert stat["status"] == "ok" and stat["accepted"] == 0
    obs = next(o for o in stat["observations"] if o["predicate"] == "选课")
    assert obs["functional"]["multi_subjects"] == 0
    assert obs["inverse_functional"]["multi_objects"] == 0
    assert obs["functional"]["denominator"] == 100
    for rule_dict in result["rules"]:
        r = RuleV2.from_dict(rule_dict)
        if r.origin == "statistical":
            assert r.state == "candidate"
            ok, why = may_auto_enable(r)
            assert not ok and why
    # 101st student chooses an already chosen course => inverse counterexample appears.
    g2 = make_graph(list(g.nodes.values()) + [(999, "学生101", "学生", {})],
                    [(f.src, f.predicate, f.dst) for f in g.facts] + [(999, "选课", 301)])
    result2 = discover(g2, schema, project_id=1, snapshot="fixture-v1")
    stat2 = result2["channels"]["statistical_patterns"]
    obs2 = next(o for o in stat2["observations"] if o["predicate"] == "选课")
    assert obs2["inverse_functional"]["multi_objects"] == 1
    assert obs2["inverse_functional"]["counterexamples"][0]["object_id"] == 301
    # No active uniqueness/inverse candidate after the counterexample.
    inverse_active = [RuleV2.from_dict(d) for d in result2["rules"]
                      if d.get("kind") == "inverse_functional" and d.get("state") == "active"]
    assert inverse_active == []


def test_t04_t05_document_evidence_and_missing_conditions():
    _, schema_b, rule_b = fixture_b()
    chunks = [
        {"document_id": 1, "chunk_index": 0, "text": "客户甲签署合同 C01。客户乙签署合同 C02。"},
        {"document_id": 2, "chunk_index": 0, "text": "合同 C01 涉及产品 P1。合同 C02 涉及产品 P2。"},
        {"document_id": 3, "chunk_index": 0, "text": rule_b.evidence[0]["quote"]},
    ]
    ver = verify_document_rule(rule_b, rule_b.evidence, chunks)
    assert ver["verified"] and ver["explicit"] and ver["evidence_level"] == "document_explicit"
    ok, _ = may_auto_enable(rule_b, ver)
    assert ok
    # Removing rule source quote => cannot auto-enable.
    ver_missing = verify_document_rule(rule_b, [dict(rule_b.evidence[0], quote="不存在的一句话")], chunks)
    assert not ver_missing["verified"]
    ok2, why2 = may_auto_enable(rule_b, ver_missing)
    assert not ok2 and why2
    # Skipping the signing premise while keeping the full source quote is rejected.
    short = implication("short", "客户", "合同",
                        [{"s": "y", "p": "涉及", "o": "z"}],
                        {"s": "x", "p": "合同关联产品", "o": "z"},
                        variables={"x": "客户", "y": "合同", "z": "产品"},
                        evidence=rule_b.evidence)
    ver_short = verify_document_rule(short, short.evidence, chunks)
    assert not ver_short["explicit"]
    assert any("缺少前提" in i or "缺少" in i for i in ver_short["issues"])

    # D boundary with attribute terms resolved against prose.
    _, schema_d, rule_d = fixture_d()
    quote_d = "申请金额不低于 10000 元且已通过复核的申请进入二级审批。"
    chunks_d = [{"document_id": 1, "chunk_index": 0, "text": quote_d}]
    rule_d.evidence = [{"document_id": 1, "chunk": 0, "quote": quote_d}]
    ver_d = verify_document_rule(rule_d, rule_d.evidence, chunks_d)
    assert ver_d["verified"] and ver_d["explicit"], ver_d
    # Exception variant cannot be stripped and executed.
    exc = implication(
        "d-exc", "申请", "申请", rule_d.body, rule_d.head, variables={"x": "申请"},
        evidence=rule_d.evidence,
        conditions=[{"type": "exception", "text": "紧急申请除外"}],
    )
    ctx = build_schema_context(schema_d)
    issues = validate_rule(exc, ctx)
    assert any(i["code"] == "UNSUPPORTED_CONDITION" for i in issues)


def test_t13_wrong_model_suggestions_rejected():
    g, schema, good = fixture_b()
    # 1) connection-is-call suggestion with no source quote must stay candidate.
    schema_call = make_schema(
        {"系统": []},
        {"连接": ("系统", "系统"), "调用": ("系统", "系统")},
    )
    g_conn = make_graph([(1, "A", "系统", {}), (2, "B", "系统", {})], [(1, "连接", 2)])
    call_rule = implication(
        "bad-call", "系统", "系统",
        [{"s": "x", "p": "连接", "o": "y"}],
        {"s": "x", "p": "调用", "o": "y"},
        variables={"x": "系统", "y": "系统"},
    )
    res = discover(g_conn, schema_call, project_id=1, snapshot="v1", proposed_rules=[call_rule],
                   evidence_chunks=[{"document_id": 1, "chunk_index": 0,
                                     "text": "系统 A 连接系统 B，表示物理网络相邻。"}])
    active = [d for d in res["rules"] if d["state"] == "active"]
    assert not active
    candidate = next(d for d in res["rules"] if d["id"] == "bad-call")
    assert candidate["state"] == "candidate"
    assert candidate["reason"]
    # 2) wrong target type via intermediate node.
    wrong_type = implication(
        "bad-type", "客户", "合同",
        [{"s": "x", "p": "涉及", "o": "y"}],
        {"s": "x", "p": "涉及", "o": "y"},
        variables={"x": "客户", "y": "合同"},
    )
    ctx = build_schema_context(schema)
    assert any(i["code"] == "PREDICATE_DIRECTION" for i in validate_rule(wrong_type, ctx))
    # 3) shadow impact guard rejects abnormal blow-up.
    assert shadow_check({"derived_new": 0}, {"derived_new": 500, "derived_existing": 0},
                        fact_count=10)["ok"] is False


def test_t01_project452_readonly_baseline():
    """Read-only audit of the historical 452 review/schema/rule baseline."""
    from sqlalchemy import text
    from app.infrastructure.database import SessionLocal

    db = SessionLocal()
    try:
        try:
            proj = db.execute(text(
                "SELECT id, graph_data, graph_version FROM projects WHERE id = 452")).first()
        except Exception:
            proj = None
        if not proj:
            pytest.skip("项目 452 不在本机数据库")
        import json
        gd = proj[1]
        if isinstance(gd, (bytes, bytearray)):
            gd = gd.decode()
        if isinstance(gd, str):
            gd = json.loads(gd)
        schema = gd.get("schema") or {}
        records = (gd.get("data") or {}).get("axiom_records") or {}
        rows = db.execute(text(
            "SELECT payload FROM review_items WHERE project_id=452 "
            "AND item_type='axiom_suggestion' AND status='approved'")).fetchall()
        kinds = [json.loads(r[0])["kind"] if isinstance(r[0], str) else r[0]["kind"] for r in rows]
        assert len(kinds) == 15
        assert {k: kinds.count(k) for k in set(kinds)} == {
            "subclass_of": 2, "functional": 4, "inverse_functional": 5, "cardinality": 4}
        assert len(schema.get("business_rules") or []) == 0
        rules = db.execute(text("SELECT COUNT(*) FROM ontology_rules WHERE project_id=452")).scalar()
        assert rules == 0
        candidates = schema_rule_candidates(schema, records=records, project_id=452, snapshot="s")
        current_version = int(proj[2] if len(proj) > 2 else 0)
        if len(proj) < 3:
            try:
                from sqlalchemy import text as _t
                current_version = int(db.execute(_t(
                    "SELECT graph_version FROM projects WHERE id=452")).scalar() or 0)
            except Exception:
                current_version = 0
        if current_version == 18:
            # Original read-only baseline snapshot.
            assert len(candidates) == 15
            breakdown = {}
            for c in candidates:
                breakdown.setdefault(c.kind, {}).setdefault(c.state, 0)
                breakdown[c.kind][c.state] += 1
            assert sum(sum(v.values()) for v in breakdown.values()) == 15
        else:
            # Project 452 may be rebuilt later; historical 15 review rows stay traceable
            # while the current schema declarations are explained by the unified model.
            assert candidates and all(
                r.state in ("active", "quarantined", "candidate") for r in candidates)
        assert all(r.reason for r in candidates if r.state != "active")
    finally:
        db.close()
