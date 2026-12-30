import json
from types import SimpleNamespace

import pytest

from app.adapters import retrieval
from app.adapters.graph_paths import Edge, PathIndex, Vertex
from app.services import graph_agent as agent


def _graph():
    g = PathIndex(
        [
            Vertex(1, "系统甲", "系统", {"level": 0}, 1, 0),
            Vertex(2, "DB-A", "数据库", {}, 1, 0),
            Vertex(3, "VM-A", "虚拟机", {}, 1, 0),
            Vertex(4, "HOST-1", "宿主机", {}, 1, 0),
            Vertex(5, "GROUP-1", "主机组", {}, 1, 0),
        ],
        [Edge(1, "使用", 2, 0, 1), Edge(2, "运行在", 3, 0, 1),
         Edge(3, "托管于", 4, 0, 1), Edge(4, "属于", 5, 0, 1)],
        {1: "资源清单"},
    )
    g.freeze()
    return g


# Budget tests must exercise the open-ended planner, not a target-type lookup.
def _query(question="请分析系统甲的上下游依赖。", **kw):
    return retrieval.RetrievalQuery(project_id=901, question=question, qa_mode="agent", **kw)


class _DB:
    def query(self, *a):
        return self
    def filter_by(self, **kw):
        return self
    def order_by(self, *a):
        return self
    def all(self):
        return []


class _Model:
    model = "offline-agent"
    def __init__(self, *actions):
        self.actions = list(actions)
        self.calls = 0
        self.prompts = []
    def call_llm_text(self, **params):
        self.calls += 1
        self.prompts.append(json.loads(params["user_prompt"]))
        action = self.actions.pop(0) if self.actions else {"action": "final", "final_answer": "已核对 [1]。"}
        return {"content": json.dumps(action, ensure_ascii=False)}


def call(tool, **args):
    return {"action": "call", "tool": tool, "args": args}


def final(text):
    return {"action": "final", "final_answer": text}


@pytest.fixture(autouse=True)
def _index(monkeypatch):
    g = _graph()
    monkeypatch.setattr(agent, "project_path_index", lambda db, q, **kw: g)


def test_duplicate_canonical_args_are_reused_once_and_bounded(monkeypatch):
    model = _Model(call("neighbors", source=1), call("neighbors", source=1), call("neighbors", source=1),
                   final("系统甲经 DB-A、VM-A 连接到 HOST-1 [1]。"))
    result = agent.run_agent(_query(), _DB(), model)
    assert not result.failed
    reused = [s for s in result.retrieval_trace if "复用已有结果" in s["what"]]
    assert len(reused) == 1 and reused[0]["origin"] == "model"
    assert model.calls <= 3
    actual = [s for s in result.retrieval_trace
              if s.get("tool") == "neighbors" and "复用已有结果" not in s["what"]]
    assert len(actual) == 1
    assert result.sources and len(result.sources) == 1


def test_tool_budget_stops_model_and_forces_limited_answer(monkeypatch):
    monkeypatch.setattr(agent, "MAX_TOOL_CALLS", 2)
    model = _Model(call("neighbors", source=1), call("inspect", source=2), call("find", term="HOST-1"),
                   final("系统甲连接到 HOST-1 [1]。"))
    result = agent.run_agent(_query(), _DB(), model)
    assert not result.failed
    observed = [s for s in result.retrieval_trace if s.get("tool") and s["origin"] == "model"]
    assert len(observed) == 2
    assert result.answer
    assert "预算" in json.dumps(model.prompts[-1], ensure_ascii=False) or model.calls <= agent.MAX_TOOL_CALLS + 2


def test_empty_and_invalid_actions_terminate_within_budget():
    model = _Model(*[{"action": "call", "tool": "", "args": {}} for _ in range(10)])
    result = agent.run_agent(_query(), _DB(), model)
    assert result.failed
    assert model.calls <= agent.MAX_CALLS + 2
    assert result.result and result.result["status"] == "unavailable"
    bad = _Model(*[{"action": "call", "tool": "paths", "args": {"source": 1, "project_id": 999}} for _ in range(10)])
    res2 = agent.run_agent(_query(), _DB(), bad)
    assert res2.failed and bad.calls <= agent.MAX_CALLS + 2


def test_timeout_after_tool_returns_bounded_partial_and_contract(monkeypatch):
    class Slow:
        model = "slow"
        def __init__(self):
            self.calls = 0
        def call_llm_text(self, **params):
            self.calls += 1
            if self.calls == 1:
                return {"content": json.dumps(call("neighbors", source=1), ensure_ascii=False)}
            raise TimeoutError

    clock = {"now": 0.0}
    monkeypatch.setattr(agent.time, "monotonic", lambda: clock["now"])
    original_ask = agent._ask
    def fake_ask(*a, **kw):
        clock["now"] += 10
        return original_ask(*a, **kw)
    monkeypatch.setattr(agent, "_ask", fake_ask)
    monkeypatch.setattr(agent, "MAX_SECONDS", 15)
    m = Slow()
    result = agent.run_agent(_query(), _DB(), m)
    assert not result.failed and result.sources
    assert result.retrieval_trace[-1]["quality"] == "fallback"
    assert result.result["status"] in ("partial", "unavailable")
    assert any("超时" in (t.get("what") or "") for t in result.retrieval_trace)
    assert m.calls <= 2


def test_hops_budget_question_limit_and_extension():
    from app.services.grounded_qa import _extract_hops
    assert _extract_hops("请求最多 2 跳查系统甲到 GROUP-1") == 2
    assert _extract_hops("现在允许 4 跳查系统甲到 GROUP-1") == 4
    short = _graph().sources("最多 2 跳查系统甲到 GROUP-1", 2, explain_gap=True, use_inferred=False)
    long = _graph().sources("允许 4 跳查系统甲到 GROUP-1", 4, explain_gap=True, use_inferred=False)
    assert short and not any(s.topology for s in short) and "未找到" in short[0].quote
    assert long and long[0].path_details
    assert any(row["nodes"][-1]["id"] == 5 for row in long[0].path_details)
    from app.adapters.retrieval import QAResult
    from app.services.topology_contract import build_topology_result
    contract = build_topology_result(QAResult(answer="4 跳可达 [1]。", sources=long), question="允许 4 跳查系统甲到 GROUP-1")
    assert contract["routes"] and contract["routes"][0]["target"] == "GROUP-1"


def test_reserved_final_repairs_invalid_reference_once(monkeypatch):
    clock = [0.]
    monkeypatch.setattr(agent.time, "monotonic", lambda: clock[0])
    original = agent._ask

    def slow(*args, **kwargs):
        result = original(*args, **kwargs)
        clock[0] += 15 if not clock[0] else 1
        return result

    monkeypatch.setattr(agent, "_ask", slow)
    model = _Model(call("neighbors", source=1), final("错误 [99]。"), final("系统甲使用 DB-A [1]。"))
    result = agent.run_agent(_query("系统甲使用什么？"), _DB(), model)
    assert model.calls == 3 and "correction" in model.prompts[-1]
    assert "DB-A [1]" in result.answer and len(result.sources) == 1


def test_project_summary_counts_all_verified_signatures_without_sampling():
    model = _Model(final("系统使用数据库，数据库运行在虚拟机上 [2]。"))
    result = agent.run_agent(_query("这个项目里有哪些核心实体和关系？"), _DB(), model)
    assert model.calls == 1
    assert "4 组" in result.sources[0].quote
    assert "HOST-1 → GROUP-1" in result.sources[1].quote
    assert any(t.get("tool") == "overview" for t in result.retrieval_trace)


def test_homonym_resolution_needs_unique_directional_path():
    g = _graph()
    q = "系统甲到目标有哪些两跳连接路径？"
    parsed = ([{1}, {3, 5}], [], None)
    assert agent._path_scope(g, parsed, q)[0][1] == {3}
    assert agent._path_scope(g, parsed, "目标唯一吗？") is parsed
    conflict = PathIndex(list(g.nodes.values()), [Edge(1, "使用", 2, 0, 1),
        Edge(2, "运行在", 3, 0, 1), Edge(2, "相关", 5, 0, 1)], {1: "资源清单"})
    assert agent._path_scope(conflict, parsed, q) is parsed


def test_named_relation_rejects_different_predicate_even_with_direct_edge():
    model = _Model(final("是，两者是直接调用关系 [1]。"))
    result = agent.run_agent(_query("系统甲是否向 DB-A 发起直接业务调用？"), _DB(), model)
    assert "没有直接调用" in result.answer and "使用" in result.answer
    assert model.calls == 1 and result.sources[0].predicate == "指定关系核对"


def test_direct_predicate_keeps_positive_and_rejects_reverse():
    graph = _graph()
    graph = PathIndex(list(graph.nodes.values()), [Edge(1, "调用", 2, 0, 1)], {1: "资源清单"})
    for question, expected in [("系统甲是否直接调用 DB-A？", 1), ("DB-A 是否直接调用系统甲？", 0)]:
        state = agent.SessionTools(graph, _query(question), [])
        assert agent._predicate_check(state)[2].count == expected


def test_record_scope_requires_shared_key_and_locator():
    root = Vertex(1, "订单甲", "订单", {"order_code":"O17"}, 3, 9)
    item = Vertex(2, "条目 [O17]", "条目", {"order_code":"O17","id":"item-2"}, 3, 9)
    other = Vertex(3, "条目", "条目", {"order_code":"O17","id":"item-3"}, 3, 10)
    graph = PathIndex([root,item,other],[],{3:"订单表"})
    raw = ([{2,3},{1}], [], None)
    assert agent._record_scope(graph, raw, "O17 的条目原始编号")[1] == [item]
    assert not agent._record_scope(graph, raw, "条目的原始编号")[1]
    assert not agent._record_scope(graph, raw, "O17 的条目是不是唯一的？")[1]


def test_limited_proof_runs_real_rule_tool_before_generation():
    model = _Model(final("仅凭使用关系不能推出归属 [1][2]。"))
    result = agent.run_agent(_query("系统甲使用DB-A，仅凭此事实能否推出归属？",use_inferred=True), _DB(), model)
    assert [t["tool"] for t in result.retrieval_trace if t.get("tool")] == ["direct","apply_rules"]
    assert "规则核对" == result.sources[1].predicate and model.calls == 1


def test_typed_question_reaches_target_with_full_chain_before_answering():
    model = _Model(final("系统甲经 DB-A、VM-A、HOST-1 到达 GROUP-1 [1]。"))
    r = agent.run_agent(_query("系统甲下沉到哪个主机组？"), _DB(), model)
    assert not r.failed and model.calls == 1
    assert any(t.get("tool") == "related" and t["origin"] == "platform" for t in r.retrieval_trace)
    assert len(r.result["routes"][0]["edges"]) == 4
    assert all(name in r.answer for name in ("DB-A","VM-A","HOST-1","GROUP-1"))


def test_common_subjects_require_same_bridge_id_and_predicate():
    graph = PathIndex(
        [Vertex(i, str(i), "参与方" if i<5 else "项目", {}, 1, 0) for i in range(1,7)],
        [Edge(1,"发起项目",5,0,1), Edge(2,"发起项目",5,0,1),
         Edge(3,"审查项目",5,0,1), Edge(4,"发起项目",6,0,1)], {1:"清单"})
    state = agent.SessionTools(graph, _query("甲与哪些参与方发起了项目？"), [])
    state.anchors = [{1}]
    state.parsed = (state.anchors, [], None)
    result = agent._common_subjects(state)
    assert result[2].count == 1
    assert result[2].sources[0].topology["routes"][0]["nodes"] == (1,5,2)


def test_small_route_summary_includes_alternative_predicates():
    data = dict(anchor=1, nodes=[dict(id=1,name="甲"),dict(id=2,name="乙")],
                edges=[dict(src=1,predicate="供应"),dict(src=1,predicate="维护")],
                routes=[dict(target=2,nodes=[1,2],edges=[i]) for i in range(2)], candidate_only=0)
    digest=agent.path_digest(data,1)
    assert "供应" in digest and "维护" in digest


def test_named_outgoing_predicate_matches_only_the_requested_target_type():
    g = PathIndex([Vertex(1,"清单甲","清单",{},1,0),Vertex(2,"设备甲","设备",{},1,0),
                   Vertex(3,"部门乙","部门",{},1,0)],
                  [Edge(1,"包含",2,0,1),Edge(1,"包含",3,0,1)],{1:"清单"})
    state=agent.SessionTools(g,_query("清单甲包含哪些设备？"),[])
    tool,_,obs=agent._scope_observation(state)
    assert tool == "neighbors"
    assert [r["target"] for r in obs.sources[0].topology["routes"]] == [2]
