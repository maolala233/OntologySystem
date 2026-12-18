from app.adapters.extraction import extract_instances
from app.adapters.narrative import anchor, prose, select, window

ROWS = [
    dict(index=0, chunk_no=0, document_id=1, text="青云处理订单。"),
    dict(index=1, chunk_no=1, document_id=1, text="该服务调用晨光。"),
]
QUESTION = {"question": "青云调用哪个服务？", "missing": "晨光", "failed": True}
TBOX = {"classes": {"服务": []}, "object_properties": {"调用": {"domain": "服务", "range": "服务"}}}


def test_joint_pass():
    def ask(system, user, schema):
        if "请补抽" not in user:
            return {"entities": [], "relations": []}
        assert QUESTION["question"] in user
        return {
            "entities": [
                dict(label=x, class_label="服务", confidence=0.93, evidence=x) for x in ["青云", "晨光", "幻觉"]
            ],
            "relations": [
                dict(subject_label="青云", predicate="调用", object_label="晨光", confidence=0.95, evidence=x)
                for x in ["青云处理订单。 该服务调用晨光。", "青云调用晨光。", QUESTION["question"]]
            ],
        }

    result = extract_instances(ROWS, TBOX, "urn:test", llm_call=ask, use_cache=False, questions=[QUESTION])
    assert len(result.entities) == 2
    assert len(result.relations) == 1
    assert result.narrative_stats["rejected"] == 3
    hits = result.relations[0].locator["parts"]
    assert [p["quote"] for p in hits] == [c["text"] for c in ROWS]
    assert [p["chunk_no"] for p in hits] == [0, 1]


def test_no_join_across_documents_records_or_gaps():
    for change in [dict(document_id=2), dict(chunk_no=3), dict(meta={"record_format": "csv"})]:
        rows = prose([ROWS[0], {**ROWS[1], **change}])
        assert 1 not in rows or len(window(rows, 1)) == 1


def test_overlap_and_bounded_windows():
    chunks = [dict(ROWS[0], char_end=7), dict(ROWS[1], text="订单。该服务调用晨光。", char_start=4)]
    parts = window(prose(chunks), 1)
    hits = anchor(parts, "青云处理订单。该服务调用晨光。")
    assert len(hits) == 2
    assert not anchor(parts, "青云处理订单。订单。该服务调用晨光。")
    assert not anchor(parts, " ")
    assert not select(prose([ROWS[0]]), [dict(question="无关问题")], [])


def test_stitch_source_requires_visible_quote():
    from app.adapters.narrative import stitch_source

    rows = prose(ROWS)
    texts = {i: c["text"] for i, c in rows.items()}
    seg = "[切片 0] 青云处理订单。\n[切片 1] 该服务调用晨光。"
    assert len(stitch_source(seg, texts[0] + texts[1], texts, rows)) == 2
    assert not stitch_source(seg, "调用晨光。伪造", texts, rows)
    assert not stitch_source("[切片 0] 青云", texts[1], texts, rows)
    assert not stitch_source(seg, "", texts, rows)


def test_report_and_cache_patch_share_write_and_preserve_graph():
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.orm import Session

    from app.infrastructure.database import Project
    from app.services.graph_metadata import patch_metadata

    engine = create_engine("sqlite://")
    with Session(engine) as db:
        db.execute(text("CREATE TABLE projects (id INTEGER PRIMARY KEY, graph_data JSON, updated_at DATETIME)"))
        db.execute(text("""INSERT INTO projects(id,graph_data) VALUES(1,'{"nodes":[1],"edges":[],"other": true}')"""))
        statements = []
        event.listen(engine, "before_cursor_execute", lambda conn, cursor, stmt, *args: statements.append(stmt))
        patch_metadata(db, 1, build_report={"markdown": "报告"}, cq_eval_cache={"evaluation_id": 7})
        assert len(statements) == 1 and statements[0].startswith("UPDATE projects")
        assert db.query(Project.graph_data).filter_by(id=1).scalar() == {
            "nodes": [1],
            "edges": [],
            "other": True,
            "build_report": {"markdown": "报告"},
            "cq_eval_cache": {"evaluation_id": 7},
        }


def test_judge_rejects_false_string_and_missing_source():
    from types import SimpleNamespace

    from app.services.cq_service import _judge_cq_answers

    class Judge:
        calls = 0

        def call_llm(self, **kwargs):
            self.calls += 1
            return {"answerable": "false"}

    judge = Judge()
    cqs = [SimpleNamespace(id=i, question="青云调用谁？", answer_criteria=None) for i in [1, 2]]
    verdicts = _judge_cq_answers(judge, cqs, {1: "青云处理订单。"})
    assert judge.calls == 1
    assert verdicts[1]["answerable"] is False
    assert verdicts[2]["answerable"] is False and verdicts[2]["coverage"] == 0


def test_generated_documents_have_independent_windows_and_no_negated_edge():
    from app.adapters.narrative import enrich

    docs = [
        dict(index=2 * i + j, document_id=i + 1, chunk_no=j, text=t)
        for i in range(4)
        for j, t in enumerate([f"服务{i}处理请求。", f"该服务不调用缓存{i}。"])
    ]

    def ask(text, qs):
        i = text[2]
        return {
            "entities": [
                dict(label=x, class_label="服务", confidence=0.95, evidence=x) for x in (f"服务{i}", f"缓存{i}")
            ],
            "relations": [
                dict(
                    subject_label=f"服务{i}", object_label=f"缓存{i}", predicate="调用", confidence=0.95, evidence=text
                )
            ],
        }

    entities, relations = [], []
    stats = enrich(prose(docs), [], entities, relations, ask, None)
    assert stats["windows"] == 4 and len(entities) == 8
    assert not relations and stats["rejected"] == 4


def test_candidate_snapshot_does_not_merge_local_ids():
    from app.adapters.shared_paths import identity_snapshot

    nodes = [
        dict(
            id=str(i),
            data=dict(
                source_document_id=i,
                class_label="设备",
                properties=dict(name="共享节点", ip="10.1.2.3", env=env, id="local"),
            ),
        )
        for i, env in enumerate(["生产", "测试", "生产"], 1)
    ]
    assert identity_snapshot(nodes)["groups"][0]["members"] == ["1", "3"]


def test_same_name_conflicting_environment_isolated_before_dedup():
    from app.adapters.extraction import ExtractedEntity, ExtractedRelation
    from app.adapters.shared_paths import separate_conflicts

    entities = [
        ExtractedEntity(label="订单库", class_label="数据库", chunk_index=i, props={"env": env})
        for i, env in enumerate(("生产", "测试"))
    ]
    relations = [
        ExtractedRelation(subject_label="订单服务", predicate="访问", object_label="订单库", chunk_index=i)
        for i in range(3)
    ]
    assert separate_conflicts(entities, relations, {0: 1, 1: 2, 2: 3}) == (1, 1)
    assert entities[0].label != entities[1].label
    assert [r.object_label for r in relations] == [e.label for e in entities]
