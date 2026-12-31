from types import SimpleNamespace as Obj


def test_stable_judge_invalidates_changes_and_retries_failures(monkeypatch):
    from unittest.mock import MagicMock
    from app.services import cq_service as svc
    db = MagicMock()
    last = db.query.return_value.filter_by.return_value.order_by.return_value.limit.return_value.scalar
    last.return_value = []
    llm = Obj(model='local', base_url='test')
    q = Obj(id=1, question='列出全部产品', answer_criteria='完整清单')
    calls = []

    def judge(model, questions, evidence):
        calls.extend(questions)
        return {c.id: dict(answerable=True, coverage=1, set_complete=True,
                           scope_quote='共两项') for c in questions}

    monkeypatch.setattr(svc, '_judge_cq_answers', judge)
    def run(text='共两项', trigger='auto_post_extract'):
        rows = [dict(cq_id=1, judged=True)]
        assert svc._stable_judge(db, 1, trigger, llm, [q], {1: text}, rows)[1]['set_complete']
        return rows

    last.return_value = run()
    assert run()[0]['judge_reused']
    assert len(calls) == 1
    run('共三项')
    run(trigger='manual')
    llm.model = 'other'
    run()
    llm.model = 'local'
    last.return_value[0]['judged'] = False
    run()
    assert len(calls) == 5


def test_nested_json_judgment_uses_one_request():
    from app.services.cq_service import _judge_cq_answers
    from unittest.mock import Mock
    model = Obj(call_llm=Mock(return_value={'content': '{"answerable":true,"coverage":1}'}))
    assert _judge_cq_answers(model, [Obj(id=1, question='产品是什么', answer_criteria=None)],
                             {1: '产品甲'})[1]['answerable']
    model.call_llm.assert_called_once()
