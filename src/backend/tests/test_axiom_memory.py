from app.adapters.axiom_gates import gate_owlrl_consistency
from app.adapters.axiom_scope import partitions


def test_cross_boundary_disjoint(monkeypatch):
    schema = {"classes": [{"label": "A"}, {"label": "B", "disjoint_with": ["C"]}, {"label": "C"}],
              "object_properties": [{"label": "p", "range": "A"}, {"label": "q", "domain": "C"}]}
    rows = [{"id": i, "class_label": "D"} for i in range(20)]
    edges = [{"subject_id": i, "object_id": i+1, "predicate": "p" if i < 10 else "q"}
             for i in range(19)]
    candidate = {"kind": "subclass_of", "classes": ["A", "B"]}
    for limit in ("1000", "10"):
        monkeypatch.setenv("AXIOM_MAX_FACTS", limit)
        kept, rejected, stats = gate_owlrl_consistency([candidate], schema, rows, edges)
        assert not kept and rejected and not stats.get("incomplete"), stats
        assert stats["closures"] >= (4 if limit == "10" else 2)
    kept, rejected, stats = gate_owlrl_consistency([candidate], schema, rows, edges[:10])
    assert kept == [candidate] and not rejected and stats["scope"] == "partitioned"


def test_indivisible_component(monkeypatch):
    monkeypatch.setenv("AXIOM_MAX_FACTS", "5")
    schema = {"classes": [{"label": "A"}, {"label": "B"}],
              "object_properties": [{"label": "p", "functional": True}]}
    rows = [{"id": i, "class_label": "A"} for i in range(20)]
    edges = [{"subject_id": 0, "object_id": i, "predicate": "p"} for i in range(1, 20)]
    kept, rejected, stats = gate_owlrl_consistency(
        [{"kind": "subclass_of", "classes": ["A", "B"]}], schema, rows, edges)
    assert not kept and rejected and stats["incomplete"] and stats["skipped"] == "fact_limit"


def test_full_coverage_large_graph(monkeypatch):
    monkeypatch.setenv("AXIOM_MAX_FACTS", "12000")
    rows = [{"id": i, "class_label": "D"} for i in range(29583)]
    edges = [{"subject_id": i % len(rows), "object_id": (i + 1 + i // len(rows)) % len(rows),
              "predicate": "p"} for i in range(110347)]
    seen = set()
    for group, links in partitions({}, rows, edges, None):
        assert len(group) + len(links) <= 12000
        seen.update(map(id, links))
    assert len(seen) == len(edges)


def test_inverse_functional_keeps_identity_witnesses_together(monkeypatch):
    monkeypatch.setenv("AXIOM_MAX_FACTS", "9")
    schema = {"classes": [{"label": "A"}, {"label": "B", "disjoint_with": ["C"]}, {"label": "C"}],
              "object_properties": [{"label": "p", "inverse_of": "q", "functional": True},
                                    {"label": "q"}]}
    rows = [{"id": i, "class_label": "D"} for i in range(30)]
    rows[1]["class_label"] = "A"
    rows[28]["class_label"] = "C"
    edges = [{"subject_id": 1, "object_id": 15, "predicate": "q"},
             {"subject_id": 15, "object_id": 28, "predicate": "p"}]
    kept, rejected, stats = gate_owlrl_consistency(
        [{"kind": "subclass_of", "classes": ["A", "B"]}], schema, rows, edges)
    assert rejected and not kept and not stats.get("incomplete")
    assert stats["scope"] == "partitioned"


def test_isolated_dispatch_and_no_inline_retry(monkeypatch):
    from types import SimpleNamespace
    import pytest
    from app.tasks import pipeline_tasks as p, extract_tasks
    monkeypatch.setenv("AXIOM_ISOLATED_WORKER", "1")
    monkeypatch.setattr(p, "get_task_progress", lambda *_: None)
    monkeypatch.setattr(extract_tasks, "is_cancelled", lambda *_: False)
    sends = []
    def send(**opts):
        sends.append(opts)
        return SimpleNamespace(ready=lambda: True, failed=lambda: True, result="SIGKILL")
    with pytest.raises(p._StageFailed):
        p._run_stage_task(SimpleNamespace(apply_async=send), "axioms",
                          [{"key": "axioms", "status": "running"}], "run", project_id=7)
    assert len(sends) == 1 and sends[0]["queue"] == "axioms"
    assert sends[0]["task_id"] == "run:axioms" and sends[0]["kwargs"] == {"project_id": 7}
