# tests/unit/test_pipeline_selfcheck.py - 自检修复环单测（LLM 用 Fake 桩）

from app.services.pipeline_selfcheck import (
    _apply_action,
    _repair_material,
    run_selfcheck_repair,
)


def _schema_unsat():
    """Child ⊑ Parent 且 ⊑ Peer；申报 Parent⊥Peer 即不可满足（自检应能修掉）。"""
    return {"classes": [
        {"label": "Parent"},
        {"label": "Child", "parent_classes": ["Parent", "Peer"]},
        {"label": "Peer"},
    ], "object_properties": [
        {"label": "拥有", "cardinality_restrictions": [{"class": "A", "min": 2, "max": 1}]},
    ]}


def _mk_project(db, user, schema):
    from app.infrastructure.database import Project

    p = Project(name="自检项目", owner_id=user.id,
                graph_data={"nodes": [], "edges": [], "schema": schema})
    db.add(p)
    db.commit()
    return p


# ── _apply_action 纯逻辑 ──

def test_apply_remove_class_clears_parent_refs():
    schema = _schema_unsat()
    desc = _apply_action(schema, {"action": "remove_class", "label": "Parent"})
    assert desc and "Parent" in desc
    labels = {c["label"] for c in schema["classes"]}
    assert "Parent" not in labels
    child = next(c for c in schema["classes"] if c["label"] == "Child")
    assert "Parent" not in (child.get("parent_classes") or [])  # 悬空引用已清


def test_apply_merge_alias():
    schema = _schema_unsat()
    desc = _apply_action(schema, {"action": "merge_alias", "label": "Peer", "into": "Parent"})
    assert desc and "别名" in desc
    labels = {c["label"] for c in schema["classes"]}
    assert "Peer" not in labels
    parent = next(c for c in schema["classes"] if c["label"] == "Parent")
    assert "Peer" in parent["aliases"]


def test_apply_remove_cardinality_min_gt_max_only():
    schema = _schema_unsat()
    desc = _apply_action(schema, {"action": "remove_cardinality", "predicate": "拥有"})
    assert desc
    restrs = schema["object_properties"][0]["cardinality_restrictions"]
    assert restrs == []  # 只有这一条 min>max 的约束，已撤


def test_apply_rejects_unknown_labels():
    schema = _schema_unsat()
    assert _apply_action(schema, {"action": "remove_class", "label": "不存在"}) is None
    assert _apply_action(schema, {"action": "remove_parent",
                                  "label": "Child", "parent": "没有的父类"}) is None
    assert _apply_action(schema, {"action": "hijack", "label": "Child"}) is None


def test_repair_material_budget():
    schema = {"classes": [{"label": f"C{i}"} for i in range(500)],
              "object_properties": []}
    issues = [{"rule": "x", "message": "坏", "classes": ["C1"]}]
    mat = _repair_material(schema, issues)
    assert len(mat) <= 13000  # 预算内（12000 + 清单头）
    assert "[x] 坏" in mat


# ── 自检环整链（DB 级）──

class _FakeLLM:
    def __init__(self, actions_per_call):
        self._calls = 0
        self._actions = actions_per_call

    def call_llm(self, system_prompt=None, user_prompt=None, json_schema=None, **k):
        r = self._actions[min(self._calls, len(self._actions) - 1)]
        self._calls += 1
        return {"actions": r}


def test_selfcheck_repairs_via_llm(db, user, monkeypatch):
    """LLM 给出撤销互斥的动作 → 一轮修掉，无 critical 遗留。"""
    import app.services.pipeline_selfcheck as ps
    from app.infrastructure.database import ReviewItem

    p = _mk_project(db, user, _schema_unsat())
    fake = _FakeLLM([[{"action": "remove_disjoint", "a": "Parent", "b": "Peer"},
                      {"action": "remove_cardinality", "predicate": "拥有"}]])
    monkeypatch.setattr(ps, "_build_llm", lambda db_, pid, mid=None: fake)
    res = run_selfcheck_repair(p.id, db=db, rounds=2)
    assert res["remaining"] == 0 and res["fixed"] == 1  # 只有基数一处硬伤；remove_disjoint 对无互斥声明的 schema 是无害空动作
    db.expire_all()
    schema = db.query(type(p)).filter_by(id=p.id).first().graph_data["schema"]
    parent = next(c for c in schema["classes"] if c["label"] == "Parent")
    assert "disjoint_with" not in parent  # 已撤销
    assert db.query(ReviewItem).filter_by(project_id=p.id).count() == 0


def test_selfcheck_exhausted_rounds_materializes_critical(db, user, monkeypatch):
    """无 LLM 修不动 → 轮次耗尽，剩余硬伤物化 critical 审核项（发布门禁拦截）。"""
    import app.services.pipeline_selfcheck as ps
    from app.infrastructure.database import ReviewItem

    p = _mk_project(db, user, _schema_unsat())
    monkeypatch.setattr(ps, "_build_llm", lambda db_, pid, mid=None: None)
    res = run_selfcheck_repair(p.id, db=db, rounds=1)
    assert res["remaining"] > 0
    db.expire_all()
    blockers = db.query(ReviewItem).filter_by(
        project_id=p.id, item_type="conflict_axiom", priority="critical").all()
    assert len(blockers) >= 1
    rules = {b.payload["rule"] for b in blockers}
    assert "unsatisfiable_class" in rules  # Child 不可满足被拦下


def test_selfcheck_clean_schema_noop(db, user, monkeypatch):
    """本来就无硬伤 → 零轮次零动作零 LLM。"""
    import app.services.pipeline_selfcheck as ps

    def _boom(*a, **k):
        raise AssertionError("不应构造 LLM")

    monkeypatch.setattr(ps, "_build_llm", _boom)
    p = _mk_project(db, user, {"classes": [{"label": "A"}], "object_properties": []})
    res = run_selfcheck_repair(p.id, db=db, rounds=3)
    assert res == {"rounds": 0, "fixed": 0, "remaining": 0, "initial_errors": [], "fixed_actions": []}
