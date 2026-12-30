"""Graph-only ReAct execution, evidence boundaries and incremental web events."""

import json
from types import SimpleNamespace

import pytest

from app.adapters import retrieval
from app.adapters.graph_paths import Edge, PathIndex, Vertex
from app.api.qa import QaRequest, RetrievalRequest
from app.services import graph_agent as agent


def graph():
    g = PathIndex(
        [
            Vertex(1, "北方大学", "高校", {"level": 0}, 8, 1),
            Vertex(2, "南方大学", "高校", {"level": 0}, 9, 1),
            Vertex(3, "天文中心", "实验室", {"职能": "天文"}, 8, 2),
            Vertex(4, "分站甲", "设施", {}, 8, 3),
            Vertex(5, "分站乙", "设施", {}, 9, 3),
        ],
        [Edge(1, "合作", 3, 1, 8), Edge(2, "合作", 3, 1, 9), Edge(3, "管理", 4, 2, 8), Edge(5, "支持", 3, 2, 9)],
        {8: "甲表", 9: "乙表"},
    )
    g.freeze()
    return g


def query(text="北方大学的合作关系能推出什么？", **kw):
    return retrieval.RetrievalQuery(project_id=901, question=text, graph_agent=True, **kw)


def rule(**kw):
    return SimpleNamespace(
        **dict(
            dict(
                id=10,
                enabled=True,
                project_id=901,
                name="合作授权",
                if_subject_class="高校",
                if_predicate="合作",
                if_object_class="实验室",
                then_predicate="授权访问",
            ),
            **kw,
        )
    )


class DB:
    def query(self, *args):
        return self

    def filter_by(self, **kw):
        assert kw == {"project_id": 901, "enabled": True}
        return self

    def order_by(self, *args):
        return self

    def all(self):
        return [
            rule(),
            rule(id=11, enabled=False),
            rule(id=12, project_id=902),
            rule(id=13, if_subject_class="实验室", if_object_class="高校"),
        ]


class Model:
    model = "offline-agent"

    def __init__(self, *actions):
        self.actions = iter(actions)
        self.prompts = []

    def call_llm_text(self, **params):
        self.prompts.append(json.loads(params["user_prompt"]))
        return {"content": json.dumps(next(self.actions), ensure_ascii=False)}


def call(tool, **kwargs):
    return dict(action="call", tool=tool, args=kwargs)


def final(answer):
    return dict(action="final", final_answer=answer)


@pytest.fixture(autouse=True)
def scoped_index(monkeypatch):
    g = graph()
    monkeypatch.setattr(agent, "project_path_index", lambda db, q, **kw: g)

    def unexpected(*args, **kw):
        raise AssertionError("agent must not fall through to keyword, vector or legacy tools")

    monkeypatch.setattr(retrieval, "retrieve", unexpected)
    monkeypatch.setattr(retrieval, "_augment_with_qa_tools", unexpected)


def test_react_observations_drive_actions_and_stream_before_answer():
    model = Model(
        call("neighbors", source=1),
        call("apply_rules"),
        final("依据合作授权规则，北方大学可授权访问天文中心 [1][2]。"),
    )
    events = list(retrieval.iter_answer(query(), DB(), model))
    assert events[-1][0] == "done"
    result = events[-1][1]
    assert not result.failed
    assert [s.ref_type for s in result.sources] == ["graph_edge", "inference"]
    assert result.sources[-1].verified_claims["rule_id"] == 10
    assert model.prompts[1]["observations"][0]["rows"] == ["#3 天文中心（实验室）"]
    assert "授权访问" in model.prompts[2]["evidence"]["2"]
    emitted = [e for e, _ in events if e != "trace"]
    # 工具结果与生成后证据拓扑挂接都可能追加 sources；token/done 的流式契约不变。
    assert [e for e in emitted if e != "sources"] == ["token", "done"]
    assert emitted.count("sources") >= 2 and emitted[-1] == "done"
    assert [s["tool"] for s in result.retrieval_trace if s["tool"]] == ["neighbors", "apply_rules"]
    assert all(s["state"] == "done" for s in result.retrieval_trace)


def test_agent_can_change_tool_and_query_newly_observed_nodes():
    m = Model(
        call("inspect", source=5),
        call("find", term="天文中心"),
        call("inspect", source=3),
        final("天文中心的职能是天文 [2]。"),
    )
    result = retrieval.query_with_repair(query("实验室是做什么的？"), DB(), m)
    assert not result.failed and any(s["state"] == "retry" for s in result.retrieval_trace)
    assert [x.predicate for x in result.sources] == ["对象检索", "节点属性"]
    assert list(m.prompts[-1]["evidence"]) == ["1","2"]


def test_first_answer_is_streamed_without_audit_or_rewrite():
    text = "南方大学与北方大学通过天文中心关联 [1]。"
    model = Model(call("paths",source=1,target=2), final(text))
    events = list(retrieval.iter_answer(query("北方大学和南方大学的连接拓扑？"), DB(), model))
    result = events[-1][1]
    assert len(model.prompts)==2 and result.answer==text
    assert [v for e,v in events if e=="token"] == [text]
    assert result.sources[0].topology and result.retrieval_trace[-1]["stage"]=="生成答案"


def test_unknown_tool_foreign_ids_and_disabled_rules_fail_closed():
    s = agent.SessionTools(graph(), query(use_inferred=False), [])
    for name, args in [
        ("write", {}),
        ("neighbors", {"source": 1, "project_id": 902}),
        ("inspect", {"source": True}),
        ("inspect", {"source": 4}),
        ("apply_rules", {}),
        ("paths", {"source": 1, "target": 2, "hops": 999}),
    ]:
        with pytest.raises(ValueError):
            s.execute(name, args)
    with pytest.raises(ValueError):
        s.execute("related", {"source": 1, "kind": "不存在的类"})
    assert not s.sources


def test_direct_must_include_pair_and_cite_exact_direction():
    m = Model(
        call("direct", source=1, target=2, direction="out", predicate="委托"),
        final("本体中未记录北方大学直接委托南方大学 [1]。"),
    )
    result = retrieval.query_with_reasoning(query("北方大学直接委托南方大学吗？"), DB(), m)
    assert not result.failed and not result.sources[0].topology
    assert "出边" in result.sources[0].quote and "委托" in result.sources[0].quote


def test_agent_defaults_and_structured_tools():
    # 默认策略由服务端 QA_DEFAULT_MODE 决定，缺省 agent；显式 grounded 可切回
    assert QaRequest(question="问").graph_agent is None
    assert retrieval.resolve_qa_mode(retrieval.RetrievalQuery(project_id=1, question="问")) == "agent"
    assert RetrievalRequest(question="问", mode="qa").graph_agent is None
    assert QaRequest(question="问", qa_mode="agent").qa_mode == "agent"
    assert RetrievalRequest(question="问", mode="qa", qa_mode="grounded").qa_mode == "grounded"
    s = agent.SessionTools(graph(), query("北方大学与南方大学的关系"), [])
    assert s.execute("related", {"source": 1}).count == 1
    assert (
        s.execute("common", {"source": 1, "target": 2, "meeting": "实验室"}).sources[0].topology["routes"][0]["via"]
        == 3
    )
    # 重复调用不再报错重试，直接复用上一次结果（避免“无效或重复操作”空转）
    again = s.execute("related", {"source": 1})
    assert again.cached and again.count == 1


def test_no_graph_no_model_and_loop_limit(monkeypatch):
    model = Model(*[call("bad") for i in range(10)])
    res = agent.run_agent(query(), DB(), model)
    assert res.failed and len(model.prompts) <= agent.MAX_CALLS + 2
    monkeypatch.setattr(agent, "project_path_index", lambda *a, **kw: None)
    res = agent.run_agent(query(), DB(), None)
    assert res.failed and not res.sources and "图谱节点" in res.answer


def test_scoped_title_range_excludes_other_subjects_and_stops_at_gap():
    from app.services.entity_evidence import _section

    title = "## 条款二：科研交流"
    blocks = [
        (2, "## 条款一：学费减免\n减免五千元\n" + title + "\n## 事项1：报名\n由指导教师提交"),
        (3, title + "\n| 材料 | 数量 |\n| --- | --- |\n| 申请书 | 1 |"),
        (4, "审核周期十天\n## 条款三：实验管理\n需实验员批准"),
        (5, "危险品登记"),
    ]
    fragments, partial = _section("科研交流", title, 2, blocks)
    assert not partial
    assert [i for i, _, _ in fragments] == [2, 3, 4]
    body = "".join(t for _, _, t in fragments)
    assert all(k in body for k in ("指导教师", "申请书", "十天"))
    assert not any(k in body for k in ("减免", "实验员", "危险品"))
    previous, gap = _section("科研交流", title, 2, blocks[:1] + blocks[2:])
    assert gap and previous == fragments[:1]
    assert not _section("科研交流", "## 不相符的标题", 2, blocks)[0]
    assert not _section("学费减免", title, 2, blocks)[0]


def test_search_tool_uses_graph_anchor_to_scope_vector_retrieval(monkeypatch):
    """图谱锚点指导向量检索：限定锚点所在文档，并把节点名带进查询语义。"""
    seen = {}
    hits = []

    def fake_vector(q, *, source_file=None, timeout=None):
        seen["query"] = q.question
        seen["file"] = source_file
        seen["timeout"] = timeout
        return list(hits)

    def fake_keyword(q, db, *, source_file=None):
        seen["keyword_file"] = source_file
        return [retrieval.RetrievedSource(
            doc_file="甲表", quote="原文：岗位与系统", ref_type="keyword_chunk", score=.6,
            source_document_id=8, chunk_index=3, evidence_kind="document",
        )]

    monkeypatch.setattr(agent, "_vector_sources", fake_vector)
    monkeypatch.setattr(agent, "_keyword_sources", fake_keyword)
    s = agent.SessionTools(graph(), query("北方大学涉及哪些岗位和系统？"), [], db=SimpleNamespace())
    hits.append(retrieval.RetrievedSource(
        doc_file="甲表", quote="向量命中：岗位与系统", ref_type="vector_chunk", score=.82,
        source_document_id=8, chunk_index=2, evidence_kind="document",
    ))
    obs = s.execute("search", {"source": 1, "query": "岗位和系统"})
    assert obs.count == 2 and seen["file"] == "甲表" and seen["keyword_file"] == "甲表"
    assert "北方大学" in seen["query"] and "岗位和系统" in seen["query"]

    # 省略 source 时不做文档限域，走全项目检索
    s.execute("search", {"query": "其他主题"})
    assert seen["file"] is None and seen["keyword_file"] is None


def test_bold_heading_expands_whole_section():
    """PDF 常见 `## **预案五：…**`：加粗不是标题内容，不能因此退化成单行出处。"""
    from app.services.entity_evidence import _section

    title = "## **预案五：惠通和马坡职场切换预案**"
    blocks = [
        (3, title + "\n|涉及岗位|交接项|\n|值班经理|建立当日交接群|"),
        (4, "|一线值班|应急信息发布测试|\n|二线值班|完成高权验证|"),
        (5, "6.由惠通职场的值班经理安排一线启动应急模块，并通知二线。"),
    ]
    fragments, partial = _section(
        "惠通和马坡职场切换预案", "**预案五：惠通和马坡职场切换预案**", 3, blocks
    )
    assert not partial
    assert [i for i, _, _ in fragments] == [3, 4, 5]
    body = "".join(text for _, _, text in fragments)
    assert all(name in body for name in ("值班经理", "一线值班", "二线值班", "应急模块"))
    assert fragments[0][1] == "预案五：惠通和马坡职场切换预案"


def test_ordinary_mentions_do_not_expand_to_adjacent_text():
    from app.services.entity_evidence import _section

    text = "上一项另行审批。青竹基金用于教学。其他项目不设限制。\n## 青竹基金管理者\n无关条款"
    assert _section("青竹基金", "青竹基金用于教学。", 0, [(0, text)]) == ([(0, "", "青竹基金用于教学。")], False)
    assert not _section("青竹基金", "青竹基金", 0, [(0, text)])[0]
    assert _section("青竹基金", "青竹基金", 0, [(0, text.splitlines()[0])])[0][0][-1] == "青竹基金用于教学。"
    title = "## 公开课"
    content = title + "\n### 参与资格\n学生\n## 闭门课\n讲师"
    assert _section("公开课", title, 0, [(0, content)])[0] == [(0, "公开课", "### 参与资格\n学生")]
    oversized, clipped = _section("公开课", title, 0, [(0, title + "\n" + "甲" * 17000)])
    assert clipped and all(len(body) <= 1000 for _, _, body in oversized)


def test_evidence_bound_to_live_project_entity_and_source(db, project):
    import datetime

    from app.infrastructure.database import DocumentChunk, Entity, ProvenanceRecord, UploadedDocument
    from app.services.entity_evidence import load_evidence

    entity = Entity(
        project_id=project.id,
        uri="urn:science:grant",
        label="青年课题",
        label_normalized="青年课题",
        class_label="课题",
    )
    doc = UploadedDocument(project_id=project.id, filename="科研资助.docx", file_path="test", parse_status="parsed")
    db.add_all([entity, doc])
    db.flush()
    anchor = "## 青年课题"
    record = ProvenanceRecord(
        project_id=project.id,
        target_type="entity",
        target_id=entity.id,
        source_document_id=doc.id,
        chunk_index=0,
        extraction_method="llm_ner",
        checksum="a" * 64,
        evidence_text=anchor,
    )
    db.add_all(
        [
            record,
            DocumentChunk(document_id=doc.id, chunk_index=0, text=anchor + "\n经费仅用于实验"),
            DocumentChunk(document_id=doc.id, chunk_index=1, text="申请期为春季\n## 其他课题\n秋季申请"),
        ]
    )
    db.flush()
    node = Vertex(entity.id, entity.label, entity.class_label, {}, doc.id, 0)
    refs = load_evidence(db, project.id, node, 10)
    assert [r.quote for r in refs] == ["经费仅用于实验", "申请期为春季"]
    assert all(r.evidence_kind == "document" and not r.topology for r in refs)
    assert load_evidence(db, project.id, node, 1)[0].verified_claims["partial"]
    assert not load_evidence(db, project.id + 1, node, 10)
    for obj, key, value in [
        (doc, "deleted_at", datetime.datetime.now()),
        (entity, "status", "merged"),
        (entity, "status", "rejected"),
        (record, "project_id", project.id + 1),
        (record, "target_type", "relation"),
        (record, "evidence_text", "不存在的引文"),
    ]:
        old = getattr(obj, key)
        setattr(obj, key, value)
        db.flush()
        assert not load_evidence(db, project.id, node, 10)
        setattr(obj, key, old)
        db.flush()


def _references(*unused):
    return [
        retrieval.RetrievedSource(
            ref_type="entity_evidence",
            evidence_kind="document",
            predicate="节点出处",
            subject="天文中心",
            quote=text,
            chunk_index=i,
            source_document_id=8,
            doc_file="科研规范.pdf",
            verified_claims={"operation": "entity_evidence", "heading": "天文中心", "entity_id": 3, "partial": False},
        )
        for i, text in enumerate(["观测员负责记录。", "使用星图系统。"])
    ]


def test_negative_final_does_not_trigger_extra_model_calls():
    model = Model(call("neighbors",source=3,direction="out"),final("未找到岗位和系统 [1]。"))
    result = agent.run_agent(query("天文中心涉及哪些岗位和系统？"),DB(),model)
    assert result.answer=="未找到岗位和系统 [1]。" and len(model.prompts)==2


def test_content_is_not_a_path_or_rule_premise_and_limits_are_visible(monkeypatch):
    monkeypatch.setattr(agent, "load_evidence", _references)
    state = agent.SessionTools(graph(), query("天文中心涉及哪些系统？"), [rule()])
    with pytest.raises(ValueError):
        state.execute("evidence", {"source": 1})
    with pytest.raises(ValueError):
        state.execute("evidence", {"source": 3, "document_id": 9})
    state.sources.extend(state.execute("evidence", {"source": 3}).sources)
    with pytest.raises(ValueError):
        state.execute("apply_rules", {})
    assert not agent._check(state, "根据《科研规范》，使用星图系统 [2]。")
    assert agent._check(state, "图谱中天文中心直接连接星图系统 [2]。")
    state.query = query("天文中心的拓扑图")
    assert agent._check(state, "使用星图系统 [2]。")
    model = Model(
        call("evidence", source=3),
        final("已核对的原文未说明观测时间 [1][2]。"),
    )
    response = agent.run_agent(query("天文中心何时观测？"), DB(), model)
    # R5：生成状态只反映真实执行结果，不再按答案中的“未说明”等词判定 partial。
    assert not response.failed and response.retrieval_trace[-1]["state"] == "done"


def test_reverse_walk_does_not_multiply_the_same_evidence():
    state = agent.SessionTools(graph(), query("天文中心的参与方"), [])
    first = state.execute("neighbors", {"source": 3})
    second = state.execute("neighbors", {"source": 1})
    assert first.count and not second.count and not second.sources
    assert state.execute("direct", {"source": 1, "target": 3}).count == 1


def test_explicit_graph_only_and_required_inference(monkeypatch):
    def unexpected(*args):
        pytest.fail("graph only must not open a source document")

    monkeypatch.setattr(agent, "load_evidence", unexpected)
    state = agent.SessionTools(graph(), query("只根据图谱，北方大学的合作关系按规则能推导什么？"), [rule()])
    with pytest.raises(ValueError):
        state.execute("evidence", {"source": 1})
    state.sources.extend(state.execute("neighbors", {"source": 1}).sources)
    assert "apply_rules" in agent._check(state, "北方大学与天文中心合作 [1]。")
    state.sources.extend(state.execute("apply_rules", {}).sources)
    assert not agent._check(state, "按合作授权规则可推导北方大学授权访问天文中心 [1][2]。")


def test_disclosed_gap_is_marked_partial_without_auditing(monkeypatch):
    monkeypatch.setattr(agent, "load_evidence", _references)
    model = Model(
        call("evidence", source=3),
        final("《科研规范》的天文中心章节未列出开放时段 [1][2]。"),
    )
    result = agent.run_agent(query("天文中心的开放时段？"), DB(), model)
    # R5：正常生成即显示完成，缺损/范围说明由报告与证据承载，不再靠文本关键词判状态。
    assert not result.failed and result.retrieval_trace[-1]["state"] == "done"


def test_ask_recovers_json_action_from_surrounding_prose(monkeypatch):
    """网关模型偶发在 JSON 前后加解释/思考文本时，不应白烧一轮规划。"""
    import time

    class _LLM:
        def call_llm_text(self, **kwargs):
            return {"content": '先查 related。\n{"action":"call","tool":"related","args":{"source":3}}\n完毕'}

    action = agent._ask(_LLM(), "planner", {"question": "x"}, time.monotonic() + 10)
    assert action["action"] == "call" and action["tool"] == "related"


def test_small_model_missing_citations_are_repaired():
    src = retrieval.RetrievedSource(
        doc_file="预案.pdf", quote="预案五涉及值班经理、一线值班、二线值班与堡垒机",
        ref_type="vector_chunk", score=.9, source_document_id=1, chunk_index=3,
        evidence_kind="document",
    )
    draft = "《预案.pdf》预案五涉及值班经理、一线值班、二线值班和堡垒机。"
    repaired = agent._repair_citations(draft, [src])
    assert "[1]" in repaired


def test_fallback_answer_summarizes_verified_evidence_without_model():
    src = retrieval.RetrievedSource(
        doc_file="预案.pdf", quote="预案五涉及值班经理、一线值班、二线值班与堡垒机",
        ref_type="vector_chunk", score=.9, source_document_id=1, chunk_index=3,
        evidence_kind="document",
    )
    answer = agent._fallback_answer([src], "涉及哪些岗位和系统？")
    assert "预案.pdf" in answer and "值班经理" in answer and "[1]" in answer


def test_native_tool_retry_and_grouped_citation_normalization():
    class Client:
        count = 0

        def call_llm_text(self, **params):
            self.count += 1
            if self.count == 1:
                return {"content": "invalid"}
            if self.count == 2:
                assert {t["function"]["name"] for t in params["tools"]} == set(agent.TOOLS)
                return {"tool_calls": [{"function": {"name": "inspect", "arguments": '{"source":"#3"}'}}]}
            if self.count == 3:
                return final("天文中心的职能是天文【证据1】。")
            return {"supported": True}

    result = agent.run_agent(query("天文中心的职能是什么？"), DB(), Client())
    assert not result.failed and result.answer == "天文中心的职能是天文[1]。"


def test_cached_tool_stops_loop_and_never_duplicates_sources():
    model = Model(call("inspect", source=3), call("inspect", source=3),
                  final("天文中心职能是天文 [1]。"))
    result = agent.run_agent(query("天文中心职能是什么？"), DB(), model)
    assert not result.failed and len(result.sources) == 1
    assert model.prompts[2]["remaining_calls"] == 0


def test_no_citation_repair_or_extra_call_after_model_final():
    model = Model(call("inspect",source=3), final("天文中心的职能是天文。"))
    result = agent.run_agent(query("天文中心的职能是什么？"),DB(),model)
    assert result.answer=="天文中心的职能是天文。" and len(model.prompts)==2
    assert not result.failed and result.sources


def test_endpoint_names_and_candidate_basis_remain_bound_to_routes():
    data = dict(mode="peers", anchor=1, targets_total=2, candidate_only=2,
                nodes=[dict(id=1,name="研究院"),dict(id=2,name="X-研究所"),dict(id=3,name="第三研究所")],
                routes=[dict(target=2,basis="分类一致"),dict(target=3,basis="编号一致")])
    src = retrieval.RetrievedSource(doc_file="机构",quote="研究院",topology=data)
    answer=agent._complete_targets("匹配结果 {matches} [1]",[src])
    assert "分类一致：X-研究所 [1]" in answer and "编号一致：第三研究所 [1]" in answer
    assert agent._complete_targets("X - 研究所、第三研究所 [1]",[src])=="X-研究所、第三研究所 [1]"
    assert "{matches}" in agent._complete_targets("{matches} [9]",[src])


def test_timeout_before_first_operation_recovers_only_resolved_topology():
    class Slow:
        def call_llm_text(self, **params):
            raise TimeoutError

    result = agent.run_agent(query("北方大学和南方大学的连接拓扑？"), DB(), Slow())
    assert not result.failed and result.sources[0].topology
    assert "南方大学" in result.answer and result.retrieval_trace[-1]["state"] == "partial"
    missing = agent.run_agent(query("未知机构和哪些系统相关？"), DB(), Slow())
    assert missing.failed and not missing.sources


def test_per_item_followup_gets_path_details_from_topology():
    src = retrieval.RetrievedSource(
        doc_file="拓扑.xlsx", quote="关联对象", ref_type="graph_edge", predicate="关联路径",
        topology={
            "mode": "peers", "anchor": 1, "targets_total": 1, "candidate_only": 1,
            "nodes": [
                {"id": 1, "name": "起点", "kind": "微服务"},
                {"id": 2, "name": "虚拟机甲", "kind": "虚拟机"},
                {"id": 3, "name": "交换机", "kind": "SAN交换机"},
                {"id": 4, "name": "目标", "kind": "微服务"},
            ],
            "routes": [{"target": 4, "kind": "candidate", "basis": "名称和IP一致",
                        "nodes": [1, 2, 3, 4]}],
        },
    )
    answer = agent._augment_per_item_answer("摘要 [1]", [src], "能具体每一项介绍一下吗")
    assert "逐项说明" in answer and "目标（微服务）" in answer
    assert "起点 → 虚拟机甲 → 交换机 → 目标" in answer


def test_graph_evidence_uses_natural_channel_language():
    assert agent._naturalize_answer("根据《端到端拓扑》，A 与 B 直接相连 [1]。") == (
        "图谱显示，A 与 B 直接相连 [1]。")
    assert "《端到端拓扑》" not in agent._naturalize_answer("《端到端拓扑》显示 A 关联 B [1]")


def test_answer_does_not_start_with_conclusion_label():
    assert agent._strip_conclusion_label("**结论：A 连接 B [1]。**\n\n推理依据：...") == (
        "**A 连接 B [1]。**\n\n推理依据：...")
    assert agent._strip_conclusion_label("**结论：** A 连接 B [1]。") == "A 连接 B [1]。"
    assert agent._strip_conclusion_label("结论：A 连接 B [1]。") == "A 连接 B [1]。"
    assert agent._strip_conclusion_label("### 结论\nA 连接 B [1]。") == "A 连接 B [1]。"
    # Keep "结论" when it is part of a real sentence rather than a leading label.
    assert agent._strip_conclusion_label("结论表明 A 连接 B [1]。") == "结论表明 A 连接 B [1]。"


def test_candidate_terms_extracts_subject_from_content_question():
    terms = agent._candidate_terms("职场切换预案涉及哪些岗位和系统？")
    assert terms and terms[0] == "职场切换预案"


def _followup_query():
    from app.api.qa import _followup
    from app.services.qa_paths import previous_scope

    s = agent.SessionTools(graph(), query("北方大学与哪些高校相关"), [])
    refs = [r.model_dump() for r in s.execute("related", {"source": 1}).sources]
    question = "这些关联路径目录能整体介绍一下没"
    return query(_followup(question, refs), previous_scope=previous_scope(question, refs))


def test_followup_revalidates_paths_without_document_prefetch(monkeypatch):
    from app.api.qa import _quality

    q = _followup_query()
    assert q.previous_scope["targets"] == [2]
    model = Model(final("两个高校分别与天文中心合作 [1]。{paths}"))
    result = agent.run_agent(q, DB(), model)
    assert not result.failed and _quality(result.retrieval_trace) == "complete"
    assert len(model.prompts) == 1 and list(model.prompts[0]["evidence"]) == ["1"]
    assert result.retrieval_trace[1]["tool"] == "recheck"
    assert "北方大学 —合作→ 天文中心 ←合作— 南方大学" in result.answer
    assert result.sources[0].topology["routes"][0]["target"] == 2


@pytest.mark.parametrize("draft", [""])
def test_invalid_followup_does_not_fall_through_to_a_new_summary(draft):
    from app.api.qa import _quality

    m = Model(final(draft))
    result = agent.run_agent(_followup_query().model_copy(update={"trace_id": "fallback-test"}), DB(), m)
    assert result.retrieval_trace[0]["diagnostics"]["reason"]
    assert _quality(result.retrieval_trace) == "fallback"
    assert "未找到" not in result.answer and "南方大学" in result.answer
    assert len(m.prompts) == 1 and result.confidence == 0


def test_scope_rejects_deleted_targets_and_does_not_copy_untrusted_labels():
    from app.services.qa_paths import previous_scope, recheck

    q = _followup_query()
    q.previous_scope["targets"] = [99999]
    assert recheck(agent.SessionTools(graph(), q, [])) is None
    assert previous_scope("逐项介绍", [{"topology": {"mode": "peers", "nodes": [], "routes": [None]}}]) is None


def test_mixed_fallback_keeps_path_and_excludes_noise():
    s = agent.SessionTools(graph(), query("北方大学和南方大学的连接拓扑"), [])
    refs = s.execute("paths", {"source": 1, "target": 2}).sources
    noise = retrieval.RetrievedSource(
        doc_file="甲表", quote="无关人员", ref_type="vector_chunk", source_document_id=8, chunk_index=10
    )
    assert not agent._rank_scoped([noise], [s.graph.nodes[1]])
    answer = agent._fallback_answer([noise, *refs], "这些关联路径的目录")
    assert "无关人员" not in answer and "天文中心" in answer and "[2]" in answer


def test_history_partial_and_fallback_are_distinguishable(db, project, user):
    from app.api.qa import _quality, _save_history

    for stage, quality in [("核验结论与引用", "partial"), ("按已检索证据作答", "fallback")]:
        result = retrieval.QAResult(answer="资料范围有限", retrieval_trace=[{"stage": stage, "state": "partial"}])
        row = _save_history(db, project.id, user.id, "问题", result)
        assert row.status == "repaired" and _quality(row.retrieval_trace) == quality


def test_final_answer_call_uses_full_timeout_and_8192_tokens():
    import time

    seen = {}

    class LLM:
        model = "glm-5"

        def call_llm_text(self, **kwargs):
            seen.update(kwargs)
            return {"content": '{"action":"final","final_answer":"完成 [1]"}'}

    action = agent._ask(
        LLM(),
        "最终整理",
        {"path_summary": True, "evidence": {"1": "路径"}},
        time.monotonic() + 100,
    )
    assert action["action"] == "final"
    assert seen["timeout"] > 30
    assert seen["max_tokens"] == 8192


def test_request_diagnostics_keep_final_status_and_do_not_echo_question():
    model = Model(call("neighbors", source=1), final("北方大学与天文中心合作 [1]。"))
    result = list(retrieval.iter_answer(query(trace_id="req-test"), DB(), model))[-1][1]
    d = result.retrieval_trace[0]["diagnostics"]
    assert d["request_id"] == "req-test"
    assert d["inference_enabled"] and d["rules_loaded"] >= d["rules_usable"] >= 0
    assert d["status"] == result.retrieval_trace[-1]["quality"]
    assert d["source_count"] == len(result.sources)
    assert d["elapsed_ms"] >= d["tool_ms"] >= 0
    assert "大学" not in str(d)


@pytest.mark.parametrize("stop", [True, False])
def test_stream_interruption_retains_diagnostic_snapshot(monkeypatch, stop):
    from types import SimpleNamespace
    from app.api import qa

    saved = {}
    def events(*args, **kwargs):
        yield "trace", [{"stage": "工具", "state": "running", "tool": "search",
                         "elapsed_ms": 3, "diagnostics": {"graph_generation": "v1"}}]
        yield "error", "service failure"

    def capture(*args, **kwargs):
        saved.update(kwargs)

    monkeypatch.setattr(qa, "iter_answer", events)
    monkeypatch.setattr(qa, "_save_stopped_history" if stop else "_save_failed_history", capture)
    stream = qa._sse_stream(DB(), 1, SimpleNamespace(id=1), "question", query(trace_id="abc"), None, "conv")
    assert "event: trace" in next(stream)
    if stop:
        stream.close()
    else:
        assert "event: error" in next(stream)
    d = saved["trace"][0]["diagnostics"]
    assert d["status"] == ("stopped" if stop else "failed")
    assert d["graph_generation"] == "v1" and d["request_id"] == "abc" and d["tool_ms"] == 3


def test_failed_agent_preserves_diagnostics_without_switching_rule_scope(monkeypatch):
    failed = retrieval.QAResult(answer="服务不可用", failed=True,
                                retrieval_trace=[{"diagnostics": {"request_id": "id"}}])
    monkeypatch.setattr(agent, "run_agent", lambda *a, **kw: failed)
    monkeypatch.setattr(retrieval, "_grounded_fallback", lambda *a, **kw: pytest.fail("changed policy"))
    assert retrieval.query_with_repair(query(trace_id="id", qa_mode="agent"), DB(), None) is failed


def test_rules_can_be_first_tool_and_read_project_templates():
    index = graph()
    index.path_templates = [[("学校", "合作", "研究机构")]]
    state = agent.SessionTools(index, query("可用的规则有哪些？"), [rule()])
    obs = state.execute("rules", {"term": "有向连接模板"})
    assert obs.count == 1 and "学校 —合作→ 研究机构" in obs.rows[0]
    disabled = agent.SessionTools(index, query("可用的规则有哪些？", use_inferred=False), [])
    assert disabled.execute("rules", {}).count == 0


def test_listing_inference_rules_does_not_require_applying_them():
    model = Model(call("rules"), final("可用规则包括合作授权 [1]。"))
    result = agent.run_agent(query("列出当前项目的推理规则定义"), DB(), model)
    assert result.answer == "可用规则包括合作授权 [1]。"
    assert len(model.prompts) == 2


def test_rules_definition_separates_enabled_from_usable_without_other_projects():
    state = agent.SessionTools(graph(), query("规则定义"), [rule(), rule(project_id=902), rule(enabled=False)])
    assert state.enabled_rule_count == 1
    obs = state.execute("rules", {"term": "不匹配"})
    assert obs.count == 0 and "项目已启用 1 条规则" in obs.sources[0].quote
    assert state.schema()["rule_scope"] in obs.sources[0].quote


@pytest.mark.parametrize("status", ["rejected", "pending_review", "candidate", "disabled", "merged"])
def test_unverified_topology_cannot_supply_rule_premise(status):
    state = agent.SessionTools(graph(), query(use_inferred=True), [rule()])
    state.sources.extend(state.execute("neighbors", {"source": 1}).sources)
    for ref in state.sources:
        for edge in ref.topology["edges"]:
            edge["status"] = status
    with pytest.raises(ValueError, match="尚无原始关系"):
        state.execute("apply_rules", {})


@pytest.mark.parametrize("change", [
    {"then_predicate": "合作"}, {"if_predicate": "授权"},
    {"if_subject_class": "实验室"}, {"if_object_class": "高校"},
    {"then_predicate": "部署于设施"}, {"enabled": False}, {"project_id": 902},
])
def test_rule_scope_requires_real_typed_premise(change):
    state = agent.SessionTools(graph(), query(use_inferred=True), [rule(**change)])
    state.sources.extend(state.execute("neighbors", {"source": 1}).sources)
    assert state.execute("apply_rules", {}).count == 0


@pytest.mark.parametrize("first,mid,last,p,q", [
    ("院校","实验室","设备","设立","购入"),
    ("订单","物料","供应商","包含","采购自"),
    ("应用","计算实例","宿主机","运行于","部署于"),
    ("流程","步骤","岗位","包含","由其执行"),
])
def test_typed_path_requires_same_middle_and_direction(first, mid, last, p, q):
    from app.services.identity_discovery import path_conclusions
    g = SimpleNamespace(nodes={i: Vertex(i, str(i), kind, {}, 1, 1)
                               for i,kind in enumerate([first,mid,mid,last])})
    templates = [[[first,p,mid],[mid,q,last]]]
    for invalid in [[(0,p,1),(2,q,3)], [(0,p,1),(3,q,1)], [(0,p,1),(1,q,0)]]:
        assert not list(path_conclusions(g, invalid, templates))
    facts = [(0,p,1),(1,q,3)]
    assert list(path_conclusions(g, facts, templates)) == [(0,"经多步关系连接至",3,facts)]


def test_explicit_definition_excludes_scope_and_parallel_names():
    from app.services.identity_evidence import definition_matches
    assert definition_matches("项目A", "项目A蓝海计划", "声明：项目A即蓝海计划，区域为东区")
    assert not definition_matches("项目A", "项目A蓝海计划", "项目A与蓝海计划同时立项")
    assert not definition_matches("项目A", "项目A第二版", "项目A为第二版")
    assert not definition_matches("项目A", "项目A蓝海计划", "子项目A为蓝海计划")


def test_native_batch_executes_distinct_validated_tools_without_extra_rounds():
    class BatchModel:
        model = "batch"
        calls = 0

        def call_llm_text(self, **kw):
            self.calls += 1
            if self.calls == 1:
                return {"tool_calls": [{"function": {"name": "inspect",
                        "arguments": json.dumps({"source": i})}} for i in (1, 1, 2)]}
            return {"content": "两所高校均有记录 [1][2]。"}

    model = BatchModel()
    result = agent.run_agent(query("北方大学和南方大学的属性"), DB(), model)
    assert not result.failed
    assert model.calls == 2
    assert [s["tool"] for s in result.retrieval_trace if s["tool"]] == ["inspect", "inspect"]
