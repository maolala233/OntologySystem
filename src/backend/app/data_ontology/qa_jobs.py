# SPDX-License-Identifier: Apache-2.0
"""结构化问答的后台任务登记表。

为什么需要它：整条链路要串 2–3 次 LLM 调用（选表 / 生成 SQL / 成文），单次 5–30 秒，
一个请求挂 30 秒时前端只有一个转圈，用户会以为卡死。改成"提交 → 轮询进度"后，
前端能一边显示已完成的步骤与耗时，一边等结果。

只放在进程内存里：问答是一次性请求，没有重放需求；进程重启丢掉未完成任务即可
（前端拿到 404 会提示重问）。任务表按创建时间保留最近 200 条、10 分钟过期，
避免长期运行堆积。
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

#: 保留最近多少条任务
MAX_JOBS = 200
#: 任务过期时间（秒）
JOB_TTL = 600.0


class QACancelled(RuntimeError):
    """用户在界面上点了「停止」：链路收到这个异常就就地收手，不写结果。"""


@dataclass
class QAJob:
    id: str
    project_id: int
    question: str
    status: str = "running"  # running | done | error | cancelled
    steps: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    #: 用户点了「停止」：链路在下一个步骤边界上抛错退出，别把 CPU / 模型额度耗在一件没人看的结果上
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def snapshot(self) -> dict[str, Any]:
        elapsed = ((self.finished_at or time.time()) - self.created_at) * 1000
        return {
            "job_id": self.id,
            "status": self.status,
            "question": self.question,
            "steps": self.steps,
            "result": self.result,
            "error": self.error,
            "cancelled": self.cancelled,
            "elapsed_ms": round(elapsed, 1),
        }


class QAJobRegistry:
    def __init__(self) -> None:
        self._jobs: dict[str, QAJob] = {}
        self._lock = threading.Lock()

    # -- 内部 -----------------------------------------------------------
    def _prune(self) -> None:
        now = time.time()
        expired = [k for k, job in self._jobs.items() if now - job.created_at > JOB_TTL]
        for key in expired:
            self._jobs.pop(key, None)
        if len(self._jobs) > MAX_JOBS:
            ordered = sorted(self._jobs.items(), key=lambda item: item[1].created_at)
            for key, _ in ordered[: len(self._jobs) - MAX_JOBS]:
                self._jobs.pop(key, None)

    # -- 对外 -----------------------------------------------------------
    def submit(
        self,
        project_id: int,
        question: str,
        run: Callable[[QAJob, Callable[[dict[str, Any], list[dict[str, Any]]], None]], None],
    ) -> QAJob:
        job = QAJob(id=uuid.uuid4().hex, project_id=project_id, question=question)
        with self._lock:
            self._prune()
            self._jobs[job.id] = job

        def on_step(step: dict[str, Any], steps: list[dict[str, Any]]) -> None:
            # 每一步都检查一次取消：链路里最贵的是 LLM 调用，能在步骤边界停下就够了
            if job.cancelled:
                raise QACancelled("用户已停止这次问答")
            with self._lock:
                job.steps = steps

        def worker() -> None:
            try:
                run(job, on_step)  # 调用方负责把结果写回 job（或者自行抛错）
                with self._lock:
                    if job.status == "running":
                        # 跑完了却没写结果：宁可报错，也别让前端一直转
                        job.status = "error"
                        job.error = job.error or "问答任务结束但没有返回结果"
                        job.finished_at = time.time()
            except QACancelled:
                with self._lock:
                    job.status = "cancelled"
                    job.error = job.error or "用户已停止这次问答"
                    job.finished_at = job.finished_at or time.time()
            except Exception as exc:  # noqa: BLE001 — 失败原因要原样交给前端
                with self._lock:
                    if job.status == "cancelled":
                        return
                    job.status = "error"
                    job.error = str(exc) or exc.__class__.__name__
                    job.finished_at = time.time()

        threading.Thread(target=worker, name=f"qa-{job.id[:8]}", daemon=True).start()
        return job

    def get(self, job_id: str, project_id: int | None = None) -> QAJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if project_id is not None and job.project_id != project_id:
                return None
            return job

    def finish(self, job: QAJob, result: dict[str, Any]) -> None:
        with self._lock:
            if job.status == "cancelled":  # 已经停了就别把结果又写回来
                return
            job.result = result
            job.steps = result.get("steps") or job.steps
            job.status = "done"
            job.finished_at = time.time()

    def cancel(self, job_id: str, project_id: int | None = None) -> bool:
        """用户点了「停止」：标记取消并让链路在下一步骤边界退出。"""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            if project_id is not None and job.project_id != project_id:
                return False
            job.cancel_event.set()
            if job.status == "running":
                job.status = "cancelled"
                job.error = "用户已停止这次问答"
                job.finished_at = time.time()
            return True

    def cancel_running(self, project_id: int) -> int:
        """同一项目里还在跑的旧任务：新提问进来时顺手停掉，避免几路 LLM 互相抢配额。"""
        with self._lock:
            running = [
                job for job in self._jobs.values()
                if job.project_id == project_id and job.status == "running"
            ]
        for job in running:
            self.cancel(job.id, project_id)
        return len(running)


#: 全局登记表（进程内）
qa_jobs = QAJobRegistry()
