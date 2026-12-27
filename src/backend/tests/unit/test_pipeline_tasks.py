# tests/unit/test_pipeline_tasks.py - 一键管线编排单测（mock 子任务与进度，不触 LLM/Redis）
import threading

import pytest


@pytest.fixture(autouse=True)
def _isolate_task_sessions(monkeypatch, db):
    # Tasks open their own sessions. Bind to the fixture transaction, never to the dev DB.
    from sqlalchemy.orm import sessionmaker
    monkeypatch.setattr("app.infrastructure.database.SessionLocal",
                        sessionmaker(bind=db.get_bind(), autoflush=False, expire_on_commit=False,
                                     join_transaction_mode="create_savepoint"))


class _FakeRedis:
    """dict 后端 redis 桩（pipeline 幂等锁与进度键共用）。"""

    def __init__(self, store):
        self.store = store

    def get(self, k):
        return self.store.get(k)

    def set(self, k, v, nx=False, ex=None):
        if nx and k in self.store:
            return False
        self.store[k] = v
        return True

    def delete(self, k):
        self.store.pop(k, None)


class _FakeTask:
    """run_pipeline 的任务对象桩（dispatch 只用 apply_async / apply）。

    gate 可选阻塞 inline 线程的 apply——锁在线程 finally 里删除，不阻塞会与
    断言竞态（生产里管线一跑几十分钟，测试里瞬时返回会提前放锁）。
    """

    def __init__(self, gate: threading.Event | None = None):
        self.calls = []
        self._gate = gate

    def apply_async(self, kwargs=None, task_id=None):
        self.calls.append(("celery", task_id))

    def apply(self, kwargs=None, task_id=None):
        self.calls.append(("inline", task_id))
        if self._gate is not None:
            self._gate.wait(5)


@pytest.fixture()
def fake_redis(monkeypatch):
    store = {}
    fr = _FakeRedis(store)
    import app.tasks.pipeline_tasks as pt
    import app.tasks.progress as prog

    monkeypatch.setattr(pt, "_redis", lambda: fr)
    monkeypatch.setattr(prog, "_redis", lambda: fr)
    return store


@pytest.fixture()
def no_worker(monkeypatch):
    import app.tasks.pipeline_tasks as pt

    monkeypatch.setattr(pt, "_worker_alive", lambda: False)


def test_dispatch_pre_writes_progress_and_idempotent(fake_redis, no_worker, monkeypatch):
    """双发幂等：第二次 run 返回同一 task_id；进度键在派发时即可查。"""
    import app.tasks.pipeline_tasks as pt

    gate = threading.Event()
    stub = _FakeTask(gate)
    monkeypatch.setattr(pt, "run_pipeline", stub)
    try:
        d1 = pt.dispatch_pipeline_run(1, trigger_user_id=9)
        assert d1["already_running"] is False
        assert d1["task_id"]
        prog = pt.get_task_progress(d1["task_id"])
        assert prog is not None and prog["status"] == "running"  # 派发时预写
        d2 = pt.dispatch_pipeline_run(1, trigger_user_id=9)
        assert d2["already_running"] is True
        assert d2["task_id"] == d1["task_id"]
        assert stub.calls == [("inline", d1["task_id"])]  # 只派发过一次
    finally:
        gate.set()


def test_dispatch_new_after_finish(fake_redis, no_worker, monkeypatch):
    import app.tasks.pipeline_tasks as pt

    stub = _FakeTask()
    monkeypatch.setattr(pt, "run_pipeline", stub)
    d1 = pt.dispatch_pipeline_run(1)
    pt.set_task_progress(d1["task_id"], "done", 100, "ok",
                         {"project_id": 1}, status="completed")
    d2 = pt.dispatch_pipeline_run(1)
    assert d2["already_running"] is False
    assert d2["task_id"] != d1["task_id"]


def test_running_task_id_and_release(fake_redis, no_worker, monkeypatch):
    import app.tasks.pipeline_tasks as pt

    gate = threading.Event()
    stub = _FakeTask(gate)
    monkeypatch.setattr(pt, "run_pipeline", stub)
    try:
        d1 = pt.dispatch_pipeline_run(7)
        assert pt.pipeline_running_task_id(7) == d1["task_id"]
        pt.release_pipeline_lock(7)
        assert pt.pipeline_running_task_id(7) is None
    finally:
        gate.set()


def test_default_guidance_from_domain_and_description():
    from app.tasks.pipeline_tasks import _default_guidance

    class _P:
        domains = "IT 架构"
        description = "企业架构治理"

    g = _default_guidance(_P())
    assert "IT 架构" in g and "企业架构治理" in g
    assert "业务术语" in g

    class _Empty:
        domains = ""
        description = None

    assert _default_guidance(_Empty()) is None


def test_run_pipeline_no_project(db, fake_redis, monkeypatch):
    """项目不存在 → failed（SQLite 测试库，真实执行路径）。"""
    import app.tasks.pipeline_tasks as pt

    res = pt.run_pipeline.apply(kwargs={"project_id": 987654},
                                task_id="pipeline-test-noproj").get()
    assert res["status"] == "failed"
    assert res["reason"] == "project_not_found"
    pt.release_pipeline_lock(987654)


def test_run_pipeline_fail_fast_without_model(db, project, fake_redis, monkeypatch):
    """无待解析文档且抽取模型未配置 → 解析跳过、模型检查人话失败。"""
    import app.tasks.pipeline_tasks as pt

    class _Boom:
        def __init__(self, *a, **k):
            raise RuntimeError("no provider")

    import app.adapters.provider as provider

    monkeypatch.setattr(provider, "resolve_provider", _Boom)
    res = pt.run_pipeline.apply(kwargs={"project_id": project.id},
                                task_id="pipeline-test-nomodel").get()
    assert res["status"] == "failed"
    assert res["reason"] == "no_extract_model"
    prog = pt.get_task_progress("pipeline-test-nomodel")
    stages = {s["key"]: s for s in prog["stats"]["stages"]}
    assert stages["parse"]["status"] == "skipped"
    assert "模型" in prog["message"]
    pt.release_pipeline_lock(project.id)


# ── 取消传导与续跑/重头语义 ──

class _FakeEagerResult:
    def __init__(self, result):
        self.result = result

    def failed(self):
        return False


class _StubStageTask:
    def __init__(self, name, calls, result=None):
        self._name = name
        self._calls = calls
        self._result = result or {"status": "completed"}

    def apply(self, kwargs=None, task_id=None):
        self._calls.append(self._name)
        return _FakeEagerResult(self._result)


def _patch_llm_ok(monkeypatch):
    import app.adapters.provider as provider
    import app.tasks.extract_tasks as et

    class _OK:
        model_name = "m"
        base_url = "http://x"

    monkeypatch.setattr(provider, "resolve_provider", lambda *a, **k: _OK())
    # 阶段边界取消检查走真实 redis，测试环境统一桩掉（未取消）
    monkeypatch.setattr(et, "is_cancelled", lambda task_id: False)


def test_cancel_interrupts_current_stage_and_marks_pending(db, project, fake_redis, monkeypatch):
    """子任务返回 cancelled → 管线立即以 cancelled 终止，被中断阶段标记待重跑。"""
    import app.tasks.pipeline_tasks as pt

    _patch_llm_ok(monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(pt, "_task_index",
                        lambda: {"schema": _StubStageTask("schema", calls,
                                                          result={"status": "cancelled"}),
                                 "instances": _StubStageTask("instances", calls),
                                 "resolution": _StubStageTask("resolution", calls),
                                 "conflicts": _StubStageTask("conflicts", calls),
                                 "axioms": _StubStageTask("axioms", calls)})
    res = pt.run_pipeline.apply(kwargs={"project_id": project.id},
                                task_id="pipeline-cancel-mid").get()
    assert res["status"] == "cancelled"
    assert calls == ["schema"]  # 后续阶段没有继续跑
    prog = pt.get_task_progress("pipeline-cancel-mid")
    st = {x["key"]: x for x in prog["stats"]["stages"]}
    assert st["schema"]["status"] == "pending"
    assert "已取消" in st["schema"]["detail"]
    pt.release_pipeline_lock(project.id)


def test_resume_skips_done_stages_restart_redoes_all(db, project, user, fake_redis, monkeypatch):
    """续跑：已解析文档不重解析、已有骨架跳过重抽；restart：两者全部重来。"""
    import app.services.document_pipeline as dp
    import app.tasks.pipeline_tasks as pt
    from app.infrastructure.database import UploadedDocument

    # 已有一份解析完的文档 + 已有骨架
    doc = UploadedDocument(project_id=project.id, filename="a.pdf",
                           file_path="a.pdf", storage_key="k", parse_status="parsed")
    db.add(doc)
    db.commit()
    from app.infrastructure.database import Project, DocumentChunk
    _patch_llm_ok(monkeypatch)
    # A bare parsed flag cannot prove the original file is unchanged.
    doc.sha256 = "a" * 64
    monkeypatch.setattr(dp, "_new_vector_manager", lambda: None)
    monkeypatch.setattr(dp, "build_vector_fingerprint", lambda: "vector-fp")
    monkeypatch.setattr(dp, "effective_chunk_params", lambda *args: dp.ChunkParams())
    db.add(DocumentChunk(document_id=doc.id, chunk_index=0, text="样本",
                         meta={"fingerprint": {"parse": dp.build_parse_fingerprint(doc, dp.ChunkParams()),
                                               "vector": "vector-fp"}}))
    db.commit()
    assert dp.decide_parse_action(doc, db) == "reuse"

    db.query(Project).filter(Project.id == project.id).update(
        {"graph_data": {"nodes": [], "edges": [],
                        "schema": {"classes": [{"label": "已有类"}],
                                   "object_properties": []}}})
    db.commit()

    stage_calls: list[str] = []
    parse_calls: list[int] = []

    monkeypatch.setattr(dp, "run_parse",
                        lambda document_id, **k: parse_calls.append(document_id) or {"chunks": 1})
    monkeypatch.setattr(pt, "_task_index", lambda: {
        "schema": _StubStageTask("schema", stage_calls),
        "instances": _StubStageTask("instances", stage_calls),
        "resolution": _StubStageTask("resolution", stage_calls),
        "conflicts": _StubStageTask("conflicts", stage_calls),
        "axioms": _StubStageTask("axioms", stage_calls)})

    res = pt.run_pipeline.apply(kwargs={"project_id": project.id},
                                task_id="pipeline-resume").get()
    assert res["status"] == "completed"
    assert parse_calls == []       # 已解析文档不重解析
    assert "schema" not in stage_calls  # 已有骨架跳过

    res2 = pt.run_pipeline.apply(kwargs={"project_id": project.id,
                                         "options": {"restart": True}},
                                 task_id="pipeline-restart").get()
    assert res2["status"] == "completed"
    assert doc.id in parse_calls        # 已解析文档也重解析
    assert "schema" in stage_calls      # 已有骨架强制重抽
    pt.release_pipeline_lock(project.id)


# ── 深度档位（fast 跳过公理扫描）──

def test_depth_fast_skips_axiom_scan(db, project, fake_redis, monkeypatch):
    import app.services.document_pipeline as dp
    import app.tasks.pipeline_tasks as pt
    from app.infrastructure.database import Project
    db.query(Project).filter(Project.id == project.id).update(
        {"graph_data": {"nodes": [], "edges": [],
                        "schema": {"classes": [{"label": "A"}],
                                   "object_properties": []}}})
    db.commit()
    _patch_llm_ok(monkeypatch)
    stage_calls: list[str] = []
    monkeypatch.setattr(dp, "run_parse", lambda document_id, **k: {"chunks": 0})
    monkeypatch.setattr(pt, "_task_index", lambda: {
        "schema": _StubStageTask("schema", stage_calls),
        "instances": _StubStageTask("instances", stage_calls),
        "resolution": _StubStageTask("resolution", stage_calls),
        "conflicts": _StubStageTask("conflicts", stage_calls),
        "axioms": _StubStageTask("axioms", stage_calls)})

    res = pt.run_pipeline.apply(kwargs={"project_id": project.id,
                                        "options": {"depth": "fast"}},
                                task_id="pipeline-depth-fast").get()
    assert res["status"] == "completed"
    assert "axioms" not in stage_calls  # 快速档跳过
    prog = pt.get_task_progress("pipeline-depth-fast")
    st = {x["key"]: x for x in prog["stats"]["stages"]}
    assert st["axioms"]["status"] == "skipped"
    assert st["selfcheck"]["status"] in ("done", "failed")
    assert prog["stats"]["depth"] == "fast"
    pt.release_pipeline_lock(project.id)

    stage_calls.clear()
    res2 = pt.run_pipeline.apply(kwargs={"project_id": project.id,
                                         "options": {"depth": "deep"}},
                                 task_id="pipeline-depth-deep").get()
    assert res2["status"] == "completed"
    assert "axioms" in stage_calls      # 深度档跑公理扫描
    pt.release_pipeline_lock(project.id)


# ── 定时构建（redis 桩：登记/取消/到点起跑）──

def test_schedule_register_and_cancel(fake_redis, no_worker, monkeypatch):
    import app.tasks.pipeline_tasks as pt

    stub = _FakeTask()
    monkeypatch.setattr(pt, "run_scheduled_pipeline", stub)
    monkeypatch.setattr(pt, "run_pipeline", _FakeTask())

    future = "2030-01-01T08:00:00"
    d1 = pt.dispatch_pipeline_run(11, options={"schedule_at": future, "depth": "deep"})
    assert d1["mode"] == "scheduled" and d1["already_scheduled"] is False
    assert pt.pipeline_scheduled_at(11) == "2030-01-01T00:00:00+00:00"  # 北京时间转 UTC
    # 重复登记 → already_scheduled
    d2 = pt.dispatch_pipeline_run(11, options={"schedule_at": "2030-01-02T08:00:00"})
    assert d2["already_scheduled"] is True
    # 过去时间 → invalid
    d3 = pt.dispatch_pipeline_run(11, options={"schedule_at": "2000-01-01T08:00:00"})
    assert d3["mode"] == "invalid"
    # 取消定时
    assert pt.cancel_scheduled_pipeline(11) is True
    assert pt.pipeline_scheduled_at(11) is None
    assert pt.cancel_scheduled_pipeline(11) is False


def test_scheduled_carrier_fires_dispatch(fake_redis, no_worker, monkeypatch):
    """到点载体任务：清登记 + 走正常派发（inline 模式真实路径）。"""
    import app.tasks.pipeline_tasks as pt

    run_stub = _FakeTask()
    monkeypatch.setattr(pt, "run_pipeline", run_stub)
    # 载体真实调用（run_scheduled_pipeline 未桩）→ dispatch → inline 起线程
    res = pt.run_scheduled_pipeline.apply(kwargs={"project_id": 22},
                                          task_id="sched-test").get()
    assert res["mode"] == "inline"
    assert pt.pipeline_scheduled_at(22) is None  # 到点清登记
    pt.release_pipeline_lock(22)
