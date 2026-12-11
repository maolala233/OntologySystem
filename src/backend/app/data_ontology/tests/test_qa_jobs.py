# SPDX-License-Identifier: Apache-2.0
"""问答后台任务与"条件覆盖"校验的单元测试。

这两个能力都是为了让问答"看起来不卡"的同时不牺牲准确率：
- qa_jobs：把 2–3 次 LLM 调用丢到后台线程，前端轮询进度；
- _missing_filter_columns：模型自称加了某列筛选但 SQL 里没有 → 触发一次重写。
"""

from __future__ import annotations

import threading
import time

from app.data_ontology.qa import StructuredQA
from app.data_ontology.qa_jobs import QACancelled, QAJobRegistry


def wait_done(registry: QAJobRegistry, job_id: str, timeout: float = 5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = registry.get(job_id)
        assert job is not None
        if job.status != "running":
            return job
        time.sleep(0.01)
    raise AssertionError("任务没有在预期时间内结束")


def test_registry_publishes_progress_then_result() -> None:
    registry = QAJobRegistry()

    def run(job, on_step) -> None:
        on_step({"name": "选择数据源", "status": "ok", "detail": "demo"}, [{"name": "选择数据源", "status": "ok"}])
        on_step(
            {"name": "生成 SQL", "status": "ok", "ms": 1200},
            [{"name": "选择数据源", "status": "ok"}, {"name": "生成 SQL", "status": "ok", "ms": 1200}],
        )
        registry.finish(job, {"answer": "42", "steps": [{"name": "生成 SQL", "status": "ok"}]})

    job = registry.submit(7, "有多少订单？", run)
    finished = wait_done(registry, job.id)
    snapshot = finished.snapshot()
    assert snapshot["status"] == "done"
    assert snapshot["result"]["answer"] == "42"
    assert [s["name"] for s in snapshot["steps"]] == ["生成 SQL"]
    assert snapshot["elapsed_ms"] >= 0


def test_registry_records_thread_failure() -> None:
    registry = QAJobRegistry()

    def run(job, on_step) -> None:
        raise RuntimeError("LLM 超时")

    job = registry.submit(7, "问题", run)
    finished = wait_done(registry, job.id)
    assert finished.status == "error"
    assert finished.error == "LLM 超时"


def test_cancel_stops_chain_at_next_step_and_keeps_result_out() -> None:
    """停止生成：链路在下一个步骤边界退出，结果不再回写（2026-12-11）。"""
    registry = QAJobRegistry()
    seen_cancel = threading.Event()

    def run(job, on_step) -> None:
        for i in range(200):
            try:
                on_step({"name": f"步骤{i}", "status": "ok"}, [{"name": f"步骤{i}", "status": "ok"}])
            except QACancelled:
                seen_cancel.set()
                raise
            time.sleep(0.005)
        registry.finish(job, {"answer": "迟到的结果"})

    job = registry.submit(7, "有多少订单？", run)
    time.sleep(0.03)
    assert registry.cancel(job.id, 7) is True
    finished = wait_done(registry, job.id)
    assert finished.status == "cancelled"
    assert finished.error == "用户已停止这次问答"
    assert seen_cancel.wait(2.0), "链路没有在步骤边界退出"
    # finish() 在取消之后调用不应把结果又写回去
    registry.finish(job, {"answer": "迟到的结果"})
    assert registry.get(job.id, 7).status == "cancelled"
    assert registry.get(job.id, 7).result is None


def test_cancel_running_only_touches_same_project() -> None:
    registry = QAJobRegistry()
    hold = threading.Event()

    def slow(job, _on_step) -> None:
        hold.wait(2.0)
        registry.finish(job, {"answer": "ok"})

    keep = registry.submit(7, "旧问题", slow)
    other = registry.submit(8, "别的项目", slow)
    assert registry.cancel_running(7) == 1
    assert registry.get(keep.id, 7).status == "cancelled"
    assert registry.get(other.id, 8).status == "running"
    assert registry.cancel("不存在的 id") is False
    hold.set()
    registry.cancel(other.id, 8)


def test_registry_hides_other_projects_jobs() -> None:
    registry = QAJobRegistry()

    def run(job, _on_step) -> None:
        registry.finish(job, {"answer": "ok"})

    job = registry.submit(7, "问题", run)
    wait_done(registry, job.id)
    assert registry.get(job.id, 7) is not None
    assert registry.get(job.id, 8) is None
    assert registry.get("不存在的 id") is None


def test_registry_fails_job_that_returns_without_result() -> None:
    registry = QAJobRegistry()
    job = registry.submit(7, "问题", lambda _job, _on_step: None)
    finished = wait_done(registry, job.id)
    assert finished.status == "error"
    assert "没有返回结果" in (finished.error or "")


def test_missing_filter_columns_flags_dropped_condition() -> None:
    sql = 'SELECT COUNT(*) FROM "订单" t1 WHERE t1."下单日期" >= \'2015-07-01\''
    filters = [
        {"condition": "2015 年下半年", "column": "下单日期"},
        {"condition": "上海", "column": "城市"},
        {"condition": "图书品类", "column": "品类"},
    ]
    missing = StructuredQA._missing_filter_columns(sql, filters)
    assert missing == ["上海", "图书品类"]


def test_missing_filter_columns_accepts_covered_conditions() -> None:
    sql = (
        'SELECT COUNT(*) FROM "订单明细" t1 JOIN "客户" t2 ON t2."客户ID" = t1."客户ID" '
        'WHERE LOWER(t2."城市") LIKE \'%上海%\''
    )
    filters = [{"condition": "上海", "column": "城市"}]
    assert StructuredQA._missing_filter_columns(sql, filters) == []


def test_missing_filter_columns_uses_condition_when_column_absent() -> None:
    # 模型没给列名（例如只说了"时间范围"），就按 condition 文案报缺
    assert StructuredQA._missing_filter_columns("SELECT 1", []) == []
    assert StructuredQA._missing_filter_columns("SELECT 1", [{"condition": "上海"}]) == ["上海"]
