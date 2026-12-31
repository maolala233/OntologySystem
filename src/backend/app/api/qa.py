# app/api/qa.py - 本体问答（M5，docs/design/03 §15 / 07 §4）
# POST /qa：SSE 流式（token/sources/done/error）+ 非流式聚合；[M:qa] + [Pub+]。
# GET /qa/history、GET /qa/sources/{ref_id}：历史与引用溯源详情（文档预签名链接）。
# R8：对话分组（列表/详情/删除）+ 问答模型选择（purpose∈{chat,extract} 且启用）。
# 检索后端 = adapters/retrieval（向量强制 project_id 表达式 + 行表图扩展 + 溯源引用）。
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, load_only

from app.adapters.provider import build_legacy_llm_config, resolve_provider, ModelPurpose
from app.adapters.connectivity import history_sources
from app.services.qa_paths import entity_scope, previous_scope
from app.adapters.retrieval import QAResult, RetrievalQuery, RetrievedSource, iter_answer, query_with_repair
from app.services.topology_contract import (
    CONTRACT_VERSION,
    build_topology_result,
    serialize_qa_result,
)
from app.core.config import settings
from app.core.deps import get_current_user, get_db, require_module
from app.core.exceptions import APIError, ProjectForbiddenError
from app.core.permissions import has_project_role
from app.infrastructure.database import (
    ModelConfig,
    Project,
    ProjectMember,
    QaHistory,
    UploadedDocument,
    User,
)
from app.infrastructure.llm_client import LLMClient
from app.infrastructure.minio_client import get_minio_client
from app.services.audit_service import log_action

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/projects", tags=["qa"])

# 03 §15 07 §3.3：单响应限制
MAX_QUESTION_LEN = 2000
MAX_HISTORY = 50


def _ensure_qa_access(db: Session, project_id: int, user: User) -> Project:
    """[M:qa] + [Pub+]：已发布项目对全部开通 qa 模块的用户开放；未发布需项目成员。
    R11：仅超级管理员（username='admin'）跨租户直通，普通管理员按成员规则。"""
    proj = (db.query(Project).options(load_only(Project.id, Project.owner_id, Project.status, Project.is_published))
            .filter(Project.id == project_id).first())
    if proj is None:
        raise APIError("项目不存在", code="PROJECT_NOT_FOUND", http_status=404)
    from app.core.deps import is_super_admin
    if is_super_admin(user) or proj.owner_id == user.id:
        return proj
    if proj.status == "published" or proj.is_published:
        return proj
    member = (
        db.query(ProjectMember)
        .filter(ProjectMember.project_id == project_id, ProjectMember.user_id == user.id)
        .first()
    )
    if not has_project_role(member.role if member else None, "viewer"):
        raise ProjectForbiddenError("无该项目访问权限")
    return proj


def _build_llm(db: Session, project_id: int,
               model_config_id: int | None = None) -> LLMClient | None:
    """按指定模型配置构造客户端；未指定时回落项目/全局默认。

    缺少模型配置时不抛错：确定性查询（计数/枚举/直接关系/路径）零生成也能完成，
    解释题降级为返回已核验事实与缺口。
    """
    if model_config_id is not None:
        row = db.query(ModelConfig).filter(ModelConfig.id == model_config_id).first()
        # 只允许选用：已启用 + chat/extract 用途 + 全局或本项目的配置
        if (row is None or not row.enabled
                or row.purpose not in ("chat", "extract")
                or (row.scope == "project" and row.project_id != project_id)):
            raise APIError("所选问答模型不可用", code="QA_MODEL_UNAVAILABLE", http_status=400)
        from app.core.security import decrypt_str
        api_key = decrypt_str(bytes(row.api_key_encrypted)) if row.api_key_encrypted else ""
        # 行内 params 的 disable_think 接线到客户端（抽取行已实测：方舟必须用
        # thinking 结构体方言关思考，否则长 prompt 缝合调用稳超 330s 硬闸/吐空壳响应）；
        # llm_timeout/max_retries 作客户端级缺省——QA/诊断等未显式传的调用统一受配置管
        params = row.params or {}
        base_url, model = row.base_url, row.model_name
    else:
        # Resolve the chat row first. Older installations may only have extraction models.
        try:
            provider = resolve_provider(ModelPurpose.CHAT, project_id, db=db)
            base_url, model, api_key = provider.base_url, provider.model_name, provider.api_key
            params = provider.params or {}
        except Exception as exc:
            if getattr(exc, "code", None) != "PROVIDER_UNAVAILABLE":
                raise
            try:
                params = build_legacy_llm_config(db, project_id)
            except Exception:
                return None
            base_url, model, api_key = params.get("base_url"), params.get("model"), params.get("api_key")
    if not base_url or not model:
        return None
    client = LLMClient(interactive=True, api_key=api_key, base_url=base_url, model=model,
                       think_mode="disabled" if params.get("disable_think") else None,
                       default_timeout=params.get("llm_timeout") or 45,
                       default_max_retries=params.get("max_retries"),
                       streaming_enabled=params.get("streaming_enabled"))
    client.qa_config_id = model_config_id
    client.qa_total_timeout = params.get("qa_total_timeout")
    return client


class _QaStream(StreamingResponse):
    """Keep proxies alive while a synchronous planner waits for its model."""
    async def stream_response(self, send):
        lock = asyncio.Lock()
        started = asyncio.Event()
        ended = False

        async def serialized(message):
            nonlocal ended
            async with lock:
                await send(message)
                if message["type"] == "http.response.start":
                    started.set()
                elif not message.get("more_body", False):
                    ended = True

        async def heartbeat():
            await started.wait()
            while True:
                await asyncio.sleep(15)
                async with lock:
                    if ended:
                        return
                    await send({"type": "http.response.body", "body": b": keepalive\n\n", "more_body": True})

        task = asyncio.create_task(heartbeat())
        try:
            await super().stream_response(serialized)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _sources_out(result: QAResult) -> list[dict]:
    return [s.model_dump() for s in result.sources]


class QaRequest(BaseModel):
    ops_view: bool = False
    question: str = Field(min_length=1, max_length=MAX_QUESTION_LEN)
    top_k: int = Field(default=12, ge=1, le=30)
    use_graph: bool = True
    use_inferred: bool = True  # 注入语义推理引用（来源标注区分，不与事实混排）
    include_candidates: bool = True
    # 缺省（None）由服务端 QA_DEFAULT_MODE 决定（默认 agent）；显式 qa_mode 优先。
    graph_agent: bool | None = None
    qa_mode: str | None = Field(default=None, pattern="^(grounded|agent)$")
    stream: bool = True
    knowledge_domain: str | None = None  # 可选知识域过滤（表达式内强制 project_id）
    conversation_id: str | None = None  # 对话分组（R8）：同会话多轮归属一个 uuid
    model_config_id: int | None = None  # 问答模型选择（R8）：缺省用项目/全局默认
    query_spec: dict | None = None  # 结构化查询输入（锚点 ID/谓词/方向/类型/共享条件/深度/预算）


_FOLLOWUP_REF = re.compile(
    r"(?:这些|那些|这条路径|它们|上述|刚才|上面|前面|之前|其中|这几个|这几台"
    r"|逐项|逐一|分别介绍|每一项|每个(?:系统|对象|数据库|服务|项)|逐个"
    r"|继续(?:介绍|说明|列)?|进一步(?:介绍|说明|列)?|再说(?:说)?)"
)


def _followup(question, sources, prev_question=""):
    """Carry verified graph anchors only. Never promote answer text to evidence."""
    cleaned = re.sub(r"^\s*(?:\d+[.、)）]\s*)?", "", question)
    if not _FOLLOWUP_REF.search(cleaned):
        return question
    if re.search(r"共用|共享|共同|共有|交集|重合|横向|跨系统", prev_question or ""):
        for source in sources or []:
            if not isinstance(source, dict) or source.get("predicate") != "共享资源候选":
                continue
            labels = list(source.get("context_labels") or [])
            claims = source.get("verified_claims") or {}
            if isinstance(claims, dict):
                for group in (claims.get("groups") or [])[:3]:
                    if isinstance(group, dict):
                        for add in [*(group.get("anchors") or [])[:3], *(group.get("peers") or [])[:6]]:
                            if isinstance(add, str) and add and add not in labels:
                                labels.append(add)
            labels = [x for x in labels if isinstance(x, str) and x and x != "多个起点"]
            if labels:
                cleaned2 = re.sub(r"^\s*(?:我|我们)?(?:指的|说的|问的)?(?:就)?是?\s*", "", cleaned)
                cleaned2 = re.sub(r"^(?:上面的|上述的|刚才的|前面的)\s*", "", cleaned2)
                types = "、".join(source.get("context_types") or [])
                return f"围绕「{'、'.join(labels)}」的共享候选{types}，{cleaned2}"
    for source in sources or []:
        if not isinstance(source, dict) or source.get("predicate") not in ("关联路径","共享资源候选","间接路径"):
            continue
        labels = list(source.get("context_labels") or [source.get("subject")])
        if source.get("predicate") == "共享资源候选":
            claims = source.get("verified_claims") or {}
            if isinstance(claims, dict):
                for group in (claims.get("groups") or [])[:3]:
                    if isinstance(group, dict):
                        for add in [*(group.get("anchors") or [])[:3], *(group.get("peers") or [])[:4]]:
                            if isinstance(add, str) and add and add not in labels:
                                labels.append(add)
        labels = [x for x in labels if isinstance(x, str) and x and x != "多个起点"]
        if not labels:
            continue
        # 去掉“我指的是上面的…”这类指代外壳，保留真正要问的动作。
        cleaned = re.sub(r"^\s*(?:我|我们)?(?:指的|说的|问的)?(?:就)?是?\s*", "", cleaned)
        cleaned = re.sub(r"^(?:上面的|上述的|刚才的|前面的)\s*", "", cleaned)
        scope = "共享候选" if source["predicate"]=="共享资源候选" else "关联对象"
        types = "、".join(source.get("context_types") or [])
        return f"围绕「{'、'.join(labels)}」的{scope}{types}，{cleaned}"
    return question


def _app_conversation(value, ops):
    if not value:
        return "ops-" + uuid.uuid4().hex if ops else str(uuid.uuid4())
    if ops and not value.lower().startswith("ops-"):
        # Map a client UUID into the application namespace, without changing other apps.
        try:
            return "ops-" + uuid.UUID(value).hex
        except ValueError:
            raise APIError("科运会话标识无效", code="QA_BAD_CONVERSATION", http_status=400)
    if not ops and value.lower().startswith("ops-"):
        raise APIError("对话不存在", code="QA_CONVERSATION_NOT_FOUND", http_status=404)
    return value


def _app_history(ops):
    from sqlalchemy import func, or_
    tagged = func.lower(QaHistory.conversation_id).like("ops-%")
    return tagged if ops else or_(QaHistory.conversation_id.is_(None), ~tagged)


def _prepare_qa(db: Session, project_id: int, body: QaRequest, user: User):
    """同步准备：权限、追问上下文、检索参数与模型客户端（在线程池执行，避免阻塞事件循环）。"""
    _ensure_qa_access(db, project_id, user)
    question = body.question.strip()
    if not question:
        raise APIError("问题不能为空", code="QA_EMPTY_QUESTION", http_status=400)
    conversation_id = _app_conversation(body.conversation_id, body.ops_view)
    if len(conversation_id) > 36 or not all(
            c.isalnum() or c == "-" for c in conversation_id):
        raise APIError("conversation_id 格式非法", code="QA_BAD_CONVERSATION", http_status=400)

    from app.services.topology_query import snapshot_id
    retrieval_snapshot = snapshot_id(db, project_id)
    scope = None
    previous_entities = None
    search_question = question
    if body.use_graph and body.conversation_id and _FOLLOWUP_REF.search(question):
        previous = (db.query(QaHistory.sources, QaHistory.question, QaHistory.result)
                    .filter_by(project_id=project_id, user_id=user.id, conversation_id=conversation_id)
                    .filter(QaHistory.status.in_(("ok", "repaired")))
                    .order_by(QaHistory.id.desc()).first())
        if previous and isinstance(previous[2], dict):
            prior = previous[2].get("snapshot_id")
            if prior and prior != retrieval_snapshot:
                previous = None
        prev_sources = previous[0] if previous else []
        prev_question = previous[1] if previous else ""
        search_question = _followup(question, prev_sources, prev_question)
        if previous:
            scope = previous_scope(question, prev_sources, prev_question=prev_question)
            previous_entities = entity_scope(prev_sources)

    query = RetrievalQuery(
        trace_id=uuid.uuid4().hex, project_id=project_id, retrieval_snapshot=retrieval_snapshot,
        question=search_question, previous_scope=scope, previous_entities=previous_entities,
        top_k=max(1, min(body.top_k, 30)),
        use_graph=body.use_graph,
        use_inferred=body.use_inferred, include_candidates=body.include_candidates,
        graph_agent=body.graph_agent, qa_mode=body.qa_mode, ops_view=body.ops_view,
        knowledge_domain=body.knowledge_domain, structured_spec=body.query_spec,
    )
    llm = _build_llm(db, project_id, body.model_config_id)
    return question, conversation_id, query, llm


def _answer_json(db: Session, project_id: int, user: User, question: str,
                 query: RetrievalQuery, llm: LLMClient, conversation_id: str):
    result = query_with_repair(query, db=db, llm=llm)
    payload = serialize_qa_result(result, question=question, query=query)
    hist = _save_history(db, project_id, user.id, question, result,
                         conversation_id=conversation_id)
    log_action(db, user.id, "qa.ask", resource_type="project", resource_id=str(project_id),
               detail={"latency_ms": result.latency_ms, "sources": len(result.sources),
                       "quality": payload.get("quality"),
                       "conversation_id": conversation_id})
    db.commit()  # log_action 同事务写入，请求会话 close 不 commit，须显式落盘
    return {**payload, "history_id": hist.id, "conversation_id": conversation_id}


@router.post("/{project_id}/qa", dependencies=[Depends(require_module("qa"))])
async def ask_question(
    project_id: int,
    body: QaRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """本体问答（03 §15）：stream=true → SSE（token/sources/done），否则 JSON 聚合。"""
    from starlette.concurrency import run_in_threadpool

    question, conversation_id, query, llm = await run_in_threadpool(
        _prepare_qa, db, project_id, body, user)
    if not body.stream:
        return await run_in_threadpool(
            _answer_json, db, project_id, user, question, query, llm, conversation_id)

    cancel_event = threading.Event()
    done_event = threading.Event()
    query.cancel_event = cancel_event
    if isinstance(llm, LLMClient):
        llm.qa_cancel_event = cancel_event

    async def _watch_disconnect():
        try:
            while not done_event.is_set() and not cancel_event.is_set():
                try:
                    if await request.is_disconnected():
                        cancel_event.set()
                        return
                except Exception:  # noqa: BLE001
                    return
                await asyncio.sleep(0.25)
        except asyncio.CancelledError:
            return

    asyncio.create_task(_watch_disconnect())
    return _QaStream(
        _sse_stream(db, project_id, user, question, query, llm, conversation_id,
                    done_event=done_event, cancel_event=cancel_event),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

def _history_result_contract(r, sources):
    """Return the persisted topology.v1 contract, or rebuild from stored evidence."""
    stored = getattr(r, "result", None)
    if isinstance(stored, dict) and stored.get("schema_version") == CONTRACT_VERSION:
        return stored
    try:
        valid_sources = [RetrievedSource.model_validate(s) for s in (sources or [])
                         if isinstance(s, dict)]
        replay = QAResult(
            answer=r.answer or "", sources=valid_sources,
            retrieval_trace=getattr(r, "retrieval_trace", None) or [],
            failed=getattr(r, "status", None) == "failed",
            model=getattr(r, "model", None),
            latency_ms=int(getattr(r, "latency_ms", 0) or 0),
            confidence=float(getattr(r, "confidence", 0) or 0),
        )
        return build_topology_result(replay, question=getattr(r, "question", "") or "",
                                     snapshot_id=f"history-{getattr(r, 'project_id', '')}")
    except Exception:
        return None


def _quality(trace, failed=False):
    if failed:
        return "failed"
    last = (trace or [{}])[-1]
    if last.get("quality") in ("partial", "fallback", "failed", "complete"):
        return last["quality"]
    if last.get("stage") == "按已检索证据作答":
        return "fallback"
    return "partial" if last.get("state") == "partial" else "complete"


def _save_history(db: Session, project_id: int, user_id: int | None,
                  question: str, result: QAResult,
                  conversation_id: str | None = None) -> QaHistory:
    # O3-B15/B16：status 记录 ok/repaired/failed——failed 是 B16 进化分析的数据源
    if result.failed:
        status = "failed"
    elif result.repair_rounds > 0 or _quality(result.retrieval_trace) != "complete":
        status = "repaired"
    else:
        status = "ok"
    hist = QaHistory(
        project_id=project_id,
        user_id=user_id,
        conversation_id=conversation_id,
        question=question[:2000],
        answer=result.answer,
        sources=_sources_out(result),
        retrieval_trace=result.retrieval_trace,
        model=result.model,
        latency_ms=result.latency_ms,
        confidence=result.confidence,
        status=status,
        repaired_rounds=result.repair_rounds,
        result=getattr(result, "result", None),
        error=None,
    )
    db.add(hist)
    db.commit()
    db.refresh(hist)
    return hist


def _save_failed_history(db: Session, project_id: int, user_id: int | None,
                         question: str, error: str,
                         conversation_id: str | None = None, sources=None, trace=None) -> None:
    """SSE 中断等异常路径也要落失败轨迹（B16 数据源完整性）。"""
    try:
        db.add(QaHistory(project_id=project_id, user_id=user_id,
                         conversation_id=conversation_id,
                         question=question[:2000], answer=None, sources=sources,
                         retrieval_trace=trace, status="failed", error=str(error)[:2000]))
        db.commit()
    except Exception as exc:  # noqa: BLE001 —— 记录失败不掩盖原异常
        logger.warning(f"[qa] 失败轨迹落库失败：{exc}")
        db.rollback()


def _save_stopped_history(db: Session, project_id: int, user_id: int | None,
                          question: str, partial: str,
                          conversation_id: str | None = None, sources=None, trace=None) -> None:
    """用户中途「停止生成」也要留一条会话痕迹（2026-12-11）。

    原来只有流跑完才落库：点了停止 → 这次问答在左侧历史里彻底消失，
    用户以为"新建的对话结束了也没进历史"。这里把已产出的部分答案存下来，
    status=stopped，回看时能看见问到哪一步。
    """
    try:
        db.add(QaHistory(project_id=project_id, user_id=user_id,
                         conversation_id=conversation_id,
                         question=question[:2000],
                         answer=(partial or "")[:20000] or None,
                         sources=sources, retrieval_trace=trace, status="stopped",
                         error="生成已停止或连接已断开"))
        db.commit()
    except Exception as exc:  # noqa: BLE001 —— 记录失败不掩盖原异常
        logger.warning(f"[qa] 停止痕迹落库失败：{exc}")
        db.rollback()


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _sse_stream(db: Session, project_id: int, user: User, question: str,
                query: RetrievalQuery, llm: LLMClient, conversation_id: str,
                *, done_event=None, cancel_event=None):
    """SSE 生成器（07 §4）：event: token（增量）→ event: done（sources/confidence/耗时）。"""
    answer_parts: list[str] = []
    result: QAResult | None = None
    history_finalized = False
    early_sources = []
    current_trace = []
    t0 = time.time()
    started = time.monotonic()
    first_token_ms: int | None = None

    def interrupted(status):
        # A disconnect can arrive before the first tool, or after the last trace.
        steps = [dict(step) for step in current_trace]
        if not query.trace_id:
            return steps or None
        if not steps:
            steps.append(dict(stage="问答请求", what="", count=0, refs=[], sample=""))
        steps[0]["diagnostics"] = {
            **(steps[0].get("diagnostics") or {}),
            "request_id": query.trace_id,
            "status": status,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "source_count": len(early_sources),
            "tool_ms": sum(s.get("elapsed_ms", 0) for s in steps if s.get("tool")),
        }
        for step in steps:
            if step.get("state") == "running":
                step["state"] = "partial" if status == "stopped" else "error"
        steps[-1]["quality"] = "partial" if status == "stopped" else "failed"
        return steps

    try:
        for kind, payload in iter_answer(query, db=db, llm=llm):
            if kind == "token":
                if first_token_ms is None:
                    first_token_ms = int((time.monotonic() - started) * 1000)
                answer_parts.append(payload)
                yield _sse("token", {"delta": payload})
            elif kind == "meta":
                yield _sse("meta", payload)
            elif kind == "trace":
                current_trace = payload
                yield _sse("trace", payload)
            elif kind == "sources":
                early_sources = [s.model_dump() for s in payload]
                yield _sse("sources", {"sources": early_sources})
            elif kind == "error":
                _save_failed_history(db, project_id, user.id, question, str(payload),
                                     conversation_id=conversation_id, sources=early_sources or None, trace=interrupted("failed"))
                history_finalized = True
                yield _sse("error", {"message": str(payload)})
                return
            elif kind == "done":
                result = payload
        if result is None:  # 生成器异常退出且未产生 done
            raise RuntimeError("流式生成未完成")
        result.answer = "".join(answer_parts) or result.answer
        payload = serialize_qa_result(result, question=question, query=query)
        payload["latency_ms"] = int((time.time() - t0) * 1000)
        hist = _save_history(db, project_id, user.id, question, result,
                             conversation_id=conversation_id)
        log_action(db, user.id, "qa.ask", resource_type="project", resource_id=str(project_id),
                   detail={"stream": True, "latency_ms": result.latency_ms,
                           "quality": payload.get("quality"),
                           "sources": len(result.sources),
                           "conversation_id": conversation_id})
        db.commit()  # log_action 同事务写入，SSE 生成器结束会话 close 不 commit
        history_finalized = True
        if not early_sources:
            yield _sse("sources", {"sources": _sources_out(result)})
        logger.info("[qa-timing] project=%s first_token_ms=%s total_ms=%d sources=%d quality=%s",
                    project_id, first_token_ms if first_token_ms is not None else -1,
                    int((time.monotonic() - started) * 1000), len(result.sources),
                    payload.get("quality"))
        yield _sse("done", {**payload, "history_id": hist.id,
                            "conversation_id": conversation_id})
    except GeneratorExit:
        if history_finalized:
            raise
        # 客户端断开（点了停止 / 关页面）：流式生成器被 close，走不到上面的落库。
        # 已产出的内容按 stopped 记一条，会话才不会凭空消失。
        if cancel_event is not None:
            cancel_event.set()
        _save_stopped_history(db, project_id, user.id, question,
                              "".join(answer_parts), conversation_id=conversation_id,
                              sources=early_sources or None, trace=interrupted("stopped"))
        raise
    except Exception as e:  # SSE 已发出 200，只能以 error 事件收尾
        from app.services.qa_cancel import QueryCancelled

        if isinstance(e, QueryCancelled):
            logger.info("[qa] 客户端断开，已取消问答 project=%s", project_id)
            _save_stopped_history(db, project_id, user.id, question,
                                  "".join(answer_parts), conversation_id=conversation_id,
                                  sources=early_sources or None, trace=interrupted("stopped"))
            return
        logger.error(f"[qa] SSE 流失败：{e}")
        _save_failed_history(db, project_id, user.id, question, str(e),
                             conversation_id=conversation_id, sources=early_sources or None, trace=interrupted("failed"))
        yield _sse("error", {"message": f"问答服务异常：{e}"})
    finally:
        if cancel_event is not None:
            cancel_event.set()
        if done_event is not None:
            done_event.set()


@router.get("/{project_id}/qa/inference-report")
def inference_report(project_id: int, snapshot: str = "", category: str = "", term: str = "",
                     offset: int = 0, limit: int = 10, target: int | None = None,
                     export: bool = False, direct_only: bool = False, report_id: str = "",
                     user: User = Depends(require_module("qa")), db: Session = Depends(get_db)):
    """Read only this project's current snapshot. Never accept a client-supplied cache key."""
    _ensure_qa_access(db, project_id, user)
    return _report_response(db, project_id, snapshot, category, term, offset, limit, target, export, direct_only, report_id)


def _report_response(db, project_id, snapshot, category, term, offset, limit, target, export, direct_only, report_id=""):
    from app.services.inference_report import LABELS, get_report
    from app.services.topology_query import snapshot_id
    if (category and category not in LABELS) or len(term) > 120 or not 1 <= limit <= 50 or offset < 0:
        raise APIError("推理报告筛选参数无效", http_status=400)
    current = snapshot_id(db, project_id)
    if snapshot and snapshot != current:
        raise APIError("图谱已更新，请重新获取推理报告", code="QA_SNAPSHOT_CHANGED", http_status=409)
    query = RetrievalQuery(project_id=project_id, question="项目推理分析", retrieval_snapshot=current)
    report = get_report(db, query)
    if report_id and report_id != report.summary.get("report_id"):
        raise APIError("规则版本已变化，请刷新推理报告", code="QA_SNAPSHOT_CHANGED", http_status=409)
    group = ("direct" if direct_only else "") if target is not None else category
    filters = dict(category=group, term=term.strip(), target=target)
    if not export:
        return report.page(**filters, offset=offset, limit=limit)

    def stream():
        # NDJSON keeps source locators, rule provenance and topology in each row.
        yield json.dumps({"summary": report.summary, "filters": filters}, ensure_ascii=False) + "\n"
        start = 0
        while True:
            page = report.page(**filters, after_id=start, limit=100, recount=False)
            for item in page["items"]:
                yield json.dumps(item, ensure_ascii=False) + "\n"
            if len(page["items"]) < 100:
                return
            start = page["items"][-1]["id"]
    return StreamingResponse(stream(), media_type="application/x-ndjson",
                             headers={"Content-Disposition": f'attachment; filename="inference-{project_id}.ndjson"'})


class RetrievalRequest(BaseModel):
    """对外标准检索请求（2026-11-09）：mode 区分问答/非问答两种输出结构。"""
    question: str
    mode: str = Field(default="retrieve", pattern="^(qa|retrieve)$")
    top_k: int = Field(default=12, ge=1, le=30)
    use_graph: bool = True
    use_inferred: bool = True
    include_candidates: bool = True
    graph_agent: bool | None = None
    qa_mode: str | None = Field(default=None, pattern="^(grounded|agent)$")
    knowledge_domain: str | None = None
    system_prompt: str | None = Field(default=None, max_length=8000,
                                      description="问答模式自定义提示词；retrieve 模式忽略")
    temperature: float | None = Field(default=None, ge=0, le=2)
    query_spec: dict | None = None


def _resolve_retrieval_auth(request: Request, project_id: int, db: Session) -> User:
    """双鉴权：JWT（平台用户）或 MCP 令牌（Authorization: Bearer sk-mcp-*，绑定项目）。"""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer sk-mcp-"):
        from app.api.mcp_gateway import _auth_token

        ctx = _auth_token(request, db)
        if ctx.project.id != project_id:
            from fastapi import HTTPException

            raise HTTPException(status_code=403, detail="MCP 令牌绑定的是其他项目")
        return ctx.user
    from app.core.deps import _load_user_or_raise  # 延迟导入避免循环

    # get_current_user 的 token 来自 oauth2_scheme（Depends 注入），手动鉴权时
    # 直接复用其核心 _load_user_or_raise（JWT 提取自 Authorization 头）
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    return _load_user_or_raise(token, db)


@router.post("/{project_id}/retrieval")
def standard_retrieval(project_id: int, body: RetrievalRequest, request: Request,
                       db: Session = Depends(get_db)):
    """对外标准检索能力（MCP/REST 双通道同执行体）。

    mode=retrieve（非问答，默认）：零 LLM 确定性结构化输出——
        {mode, results: [{rank, ref_type, quote, doc_file, source_document_id,
        char_start, char_end, score}], total, query, latency_ms}
    mode=qa（问答）：检索 + LLM 接地答案（可自定义 system_prompt/temperature）——
        {mode, answer, confidence, sources[], reasoning_path, latency_ms}
    鉴权：平台 JWT 或 MCP 令牌（Bearer sk-mcp-*，项目级绑定）。
    """
    user = _resolve_retrieval_auth(request, project_id, db)
    from app.core.deps import ensure_module, require_project_role

    ensure_module(user, db, "qa")  # 模块守卫手动做（MCP 令牌调用者无 JWT 上下文）
    require_project_role(project_id, "viewer", user, db)
    question = body.question.strip()
    if not question:
        raise APIError("question 不能为空", code="EMPTY_QUESTION", http_status=400)
    query = RetrievalQuery(
        project_id=project_id, question=question, top_k=body.top_k,
        use_graph=body.use_graph, use_inferred=body.use_inferred, include_candidates=body.include_candidates,
        graph_agent=body.graph_agent, qa_mode=body.qa_mode,
        knowledge_domain=(body.knowledge_domain or None), structured_spec=body.query_spec,
    )
    if body.mode == "retrieve":
        from app.adapters.retrieval import retrieve_structured

        payload = retrieve_structured(query, db=db)
        payload["mode"] = "retrieve"
        return payload
    # qa 模式
    llm = None
    try:
        cfg = build_legacy_llm_config(db, project_id)
        if cfg.get("api_key") and cfg.get("base_url"):
            from app.infrastructure.llm_client import LLMClient

            llm = LLMClient(interactive=True, api_key=cfg["api_key"], base_url=cfg["base_url"],
                            model=cfg.get("model"),
                            think_mode="disabled" if cfg.get("disable_think") else None)
    except Exception as e:  # noqa: BLE001 —— 无模型配置时确定性问答仍可用
        logger.warning(f"[qa] 标准检索未解析到模型配置，按无模型降级：{e}")
    from app.adapters.retrieval import query_with_reasoning

    result = query_with_reasoning(query, db=db, llm=llm,
                                  system_prompt=(body.system_prompt or None),
                                  temperature=body.temperature)
    payload = serialize_qa_result(result, question=question, query=query)
    return {**payload, "mode": "qa"}


@router.get("/{project_id}/qa/history")
def qa_history(
    project_id: int,
    limit: int = 20,
    conversation_id: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_module("qa")),
    ops_view: bool = False,
):
    """问答历史（03 §15）：问题/答案/引用/模型/耗时，倒序；可按对话过滤。"""
    _ensure_qa_access(db, project_id, user)
    q = db.query(QaHistory).filter(_app_history(ops_view)).filter(QaHistory.project_id == project_id, QaHistory.user_id == user.id)
    if conversation_id:
        q = q.filter(QaHistory.conversation_id == conversation_id)
    ids = [k for k, in q.with_entities(QaHistory.id).order_by(QaHistory.id.desc()).limit(max(1, min(limit, MAX_HISTORY)))]
    rows = sorted(q.filter(QaHistory.id.in_(ids)).all(), key=lambda row: -row.id) if ids else []
    from app.services.topology_query import snapshot_id as _current_snapshot

    current_snap = _current_snapshot(db, project_id)
    items = []
    for r in rows:
        sources = history_sources(r.sources)
        contract = _history_result_contract(r, sources)
        saved_snap = (contract or {}).get("snapshot_id") if isinstance(contract, dict) else None
        items.append({
            "id": r.id,
            "question": r.question,
            "answer": r.answer,
            "sources": sources,
            "retrieval_trace": getattr(r, "retrieval_trace", None),
            "model": r.model,
            "latency_ms": r.latency_ms,
            "confidence": float(r.confidence) if r.confidence is not None else None,
            "status": r.status,
            "quality": _quality(r.retrieval_trace, r.status == "failed") if r.status != "stopped" else "stopped",
            "result": contract,
            "snapshot_id": saved_snap,
            "current_snapshot_id": current_snap,
            "is_historical": bool(saved_snap and saved_snap != current_snap),
            "created_at": r.created_at.isoformat() if r.created_at else None,
        })
    return {"items": items, "snapshot_id": current_snap}


@router.get("/{project_id}/qa/models")
def qa_models(
    project_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_module("qa")),
):
    """可用问答模型（R8）：启用且 purpose=chat 的全局/本项目配置；不回落 env。"""
    _ensure_qa_access(db, project_id, user)
    rows = (
        db.query(ModelConfig)
        .filter(ModelConfig.enabled.is_(True),
                ModelConfig.purpose == "chat",
                (ModelConfig.scope == "global")
                | ((ModelConfig.scope == "project") & (ModelConfig.project_id == project_id)))
        .order_by(ModelConfig.scope, ModelConfig.is_default.desc(), ModelConfig.id)
        .all()
    )
    return {
        "items": [
            {
                "id": r.id,
                "name": r.name,
                "provider": r.provider,
                "model_name": r.model_name,
                "scope": r.scope,
                "is_default": bool(r.is_default),
            }
            for r in rows
        ]
    }


@router.get("/{project_id}/qa/conversations")
def qa_conversations(
    project_id: int,
    limit: int = 50,
    db: Session = Depends(get_db),
    user: User = Depends(require_module("qa")),
    ops_view: bool = False,
):
    """对话列表（R8）：当前用户在本项目的会话分组，标题取首问，按最近时间倒序。"""
    _ensure_qa_access(db, project_id, user)
    from sqlalchemy import func
    # Sort only lightweight previews, never the saved source paths and graph JSON.
    rows = (db.query(QaHistory.conversation_id, QaHistory.created_at,
                     func.substr(QaHistory.question, 1, 100).label("question"),
                     func.substr(QaHistory.answer, 1, 80).label("answer"))
            .filter(_app_history(ops_view), QaHistory.project_id == project_id,
                    QaHistory.user_id == user.id, QaHistory.conversation_id.isnot(None))
            .order_by(QaHistory.id.desc()).limit(2000).all())
    convs: dict[str, dict] = {}
    for r in rows:
        c = convs.get(r.conversation_id)
        if c is None:
            convs[r.conversation_id] = {
                "id": r.conversation_id,
                "title": (r.question or "").strip()[:40] or "未命名对话",
                "message_count": 1,
                "first_time": r.created_at.isoformat() if r.created_at else None,
                "last_time": r.created_at.isoformat() if r.created_at else None,
                "last_answer": (r.answer or "")[:80],
            }
        else:
            c["message_count"] += 1
            if r.created_at:
                c["last_time"] = max(c["last_time"] or "", r.created_at.isoformat())
    items = sorted(convs.values(), key=lambda c: c["last_time"] or "", reverse=True)
    return {"items": items[:max(1, min(limit, 200))]}


def _restore_visuals(db, project_id, messages, snapshot):
    """Bounded, read-only compatibility for pre-map answers in the same snapshot."""
    from app.services import graph_agent as agent

    remaining = 3
    deadline = None
    for message in reversed(messages):
        if not remaining or (deadline and time.monotonic() >= deadline):
            break
        old = message["sources"]
        if (not snapshot or snapshot != message["snapshot_id"] or not old
                or message["status"] not in ("ok", "repaired")
                or any(not isinstance(s, dict) or s.get("topology") for s in old)):
            continue
        kind = old[0].get("predicate")
        if kind not in ("记录归属字段", "关联统计范围", "项目结构统计"):
            continue
        remaining -= 1
        try:
            query = RetrievalQuery(project_id=project_id, question=message["question"])
            graph = agent.project_path_index(db, query, required=True)
            if not graph:
                break
            deadline = deadline or time.monotonic() + .8
            state = agent.SessionTools(graph, query, [], db=db)
            state.deadline = deadline
            if kind == "记录归属字段":
                prepared = agent._record_listing(state)
            elif kind == "关联统计范围":
                args = agent.rank_args(state)
                prepared = ("aggregate", "", state.execute("aggregate", args)) if args else None
            else:
                prepared = ("overview", "", agent._relationship_overview(state))
            if not prepared:
                continue
            fresh = prepared[2].sources
            if len(old) != len(fresh) or any(
                s.get("quote") != new.quote or s.get("predicate") != new.predicate
                or s.get("source_document_id") != new.source_document_id
                or s.get("chunk_index") != new.chunk_index
                or any((s.get("verified_claims") or {}).get(k) != (new.verified_claims or {}).get(k)
                       for k in ("members", "group_ids"))
                for s, new in zip(old, fresh)
            ):
                continue
            if agent.connectivity.attach_evidence_maps(state, fresh):
                message["sources"] = [
                    dict(s, topology=dict(new.topology, restored=True)) if new.topology else s
                    for s, new in zip(old, fresh)
                ]
        except Exception as exc:
            logger.warning("Skipping historical QA map: %s", type(exc).__name__)
            break


@router.get("/{project_id}/qa/conversations/{conversation_id}")
def qa_conversation_detail(
    project_id: int,
    conversation_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_module("qa")),
    ops_view: bool = False,
):
    """对话详情（R8）：该会话全部轮次正序（问题/答案/引用/模型/耗时）。"""
    _ensure_qa_access(db, project_id, user)
    rows = (
        db.query(QaHistory).filter(_app_history(ops_view))
        .filter(QaHistory.project_id == project_id,
                QaHistory.user_id == user.id,
                QaHistory.conversation_id == conversation_id)
        .all()
    )
    rows.sort(key=lambda row: row.id)
    if not rows:
        raise APIError("对话不存在", code="QA_CONVERSATION_NOT_FOUND", http_status=404)
    from app.services.topology_query import snapshot_id as _current_snapshot

    current_snap = _current_snapshot(db, project_id)
    messages = []
    for r in rows:
        sources = history_sources(r.sources)
        contract = _history_result_contract(r, sources)
        saved_snap = (contract or {}).get("snapshot_id") if isinstance(contract, dict) else None
        messages.append({
            "id": r.id,
            "question": r.question,
            "answer": r.answer,
            "sources": sources,
            "retrieval_trace": getattr(r, "retrieval_trace", None),
            "model": r.model,
            "latency_ms": r.latency_ms,
            "confidence": float(r.confidence) if r.confidence is not None else None,
            "status": r.status,
            "quality": _quality(r.retrieval_trace, r.status=="failed") if r.status!="stopped" else "stopped",
            "result": contract,
            "snapshot_id": saved_snap,
            "current_snapshot_id": current_snap,
            "is_historical": bool(saved_snap and saved_snap != current_snap),
            # 结构化问答的步骤 / SQL / 结果表：回看时按原来的答案卡渲染（R46）
            "structured": getattr(r, "structured", None),
            "created_at": r.created_at.isoformat() if r.created_at else None,
        })
    _restore_visuals(db, project_id, messages, current_snap)
    return {"id": conversation_id, "title": (rows[0].question or "").strip()[:40] or "未命名对话",
            "messages": messages, "snapshot_id": current_snap, "conversation_id": conversation_id}


class QaTurnRequest(BaseModel):
    """外部链路的问答轮次（结构化数据本体问答走这个入口落历史）。"""

    ops_view: bool = False
    question: str = Field(min_length=1, max_length=MAX_QUESTION_LEN)
    answer: str | None = None
    conversation_id: str | None = None
    sources: list[dict] = Field(default_factory=list)
    model: str | None = None
    # 前端拿到的耗时是浮点（毫秒可带小数），这里放宽再取整：原来写 int 会被 pydantic
    # 判成 422，整条轮次静默丢库（"问完了历史里没有"就是这个原因）
    latency_ms: float | None = None
    kind: str | None = None
    # ok：正常完成；stopped：用户中途停止生成（R45，会话照样留在历史里）
    status: str = Field(default="ok", pattern="^(ok|stopped)$")
    # 结构化问答的整包结果（步骤 / SQL / 结果表）：回看时答案卡原样渲染（R46）
    structured: dict | None = None


@router.post("/{project_id}/qa/turns")
def qa_record_turn(
    project_id: int,
    body: QaTurnRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_module("qa")),
):
    """记录一条由其它链路算出的问答轮次（2026-12-11）。

    结构化数据本体问答不走 /qa 的 SSE，答案本来只落 data_query_history，
    左侧「历史问答」列表读的是 QaHistory，于是问完就"消失"了（用户反馈）。
    这里给一个显式落库入口：同一 conversation_id 的多轮仍归同一个会话。
    """
    _ensure_qa_access(db, project_id, user)
    question = body.question.strip()
    if not question:
        raise APIError("问题不能为空", code="QA_EMPTY_QUESTION", http_status=400)
    conversation_id = _app_conversation(body.conversation_id, body.ops_view)
    if len(conversation_id) > 36 or not all(
            c.isalnum() or c == "-" for c in conversation_id):
        raise APIError("conversation_id 格式非法", code="QA_BAD_CONVERSATION",
                       http_status=400)
    hist = QaHistory(
        project_id=project_id,
        user_id=user.id,
        conversation_id=conversation_id,
        question=question[:2000],
        answer=(body.answer or "")[:20000] or None,
        sources=body.sources or [],
        model=(body.model or "数据本体")[:100],
        latency_ms=int(body.latency_ms) if body.latency_ms is not None else None,
        status="stopped" if body.status == "stopped" else "ok",
        error="生成已停止或连接已断开" if body.status == "stopped" else None,
        structured=body.structured,
    )
    db.add(hist)
    db.commit()
    db.refresh(hist)
    log_action(db, user.id, "qa.turn.record", resource_type="project",
               resource_id=str(project_id),
               detail={"conversation_id": conversation_id, "kind": body.kind})
    db.commit()
    return {"history_id": hist.id, "conversation_id": conversation_id}


@router.delete("/{project_id}/qa/conversations/{conversation_id}")
def qa_conversation_delete(
    project_id: int,
    conversation_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_module("qa")),
    ops_view: bool = False,
):
    """删除对话（R8）：仅删自己的会话轮次。"""
    _ensure_qa_access(db, project_id, user)
    deleted = (
        db.query(QaHistory).filter(_app_history(ops_view))
        .filter(QaHistory.project_id == project_id,
                QaHistory.user_id == user.id,
                QaHistory.conversation_id == conversation_id)
        .delete(synchronize_session=False)
    )
    db.commit()
    if not deleted:
        raise APIError("对话不存在", code="QA_CONVERSATION_NOT_FOUND", http_status=404)
    log_action(db, user.id, "qa.conversation.delete", resource_type="project",
               resource_id=str(project_id), detail={"conversation_id": conversation_id})
    db.commit()
    return {"deleted": deleted}


@router.get("/{project_id}/qa/sources/{ref_id}")
def qa_source_detail(
    project_id: int,
    ref_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_module("qa")),
):
    """引用溯源详情（03 §15）：问题/答案的引用集合 + 文档预签名链接（点击定位原文）。"""
    _ensure_qa_access(db, project_id, user)
    hist = (
        db.query(QaHistory)
        .filter(QaHistory.id == ref_id, QaHistory.project_id == project_id, QaHistory.user_id == user.id)
        .first()
    )
    if hist is None:
        raise APIError("问答记录不存在", code="QA_HISTORY_NOT_FOUND", http_status=404)

    citations = [s for s in (hist.sources or []) if isinstance(s, dict)]
    doc_ids = {s["source_document_id"] for s in citations if type(s.get("source_document_id")) is int}
    documents = (db.query(UploadedDocument).filter(
        UploadedDocument.id.in_(doc_ids), UploadedDocument.project_id == project_id,
        UploadedDocument.deleted_at.is_(None)).all() if doc_ids else [])
    names = {doc.id: doc.filename for doc in documents}
    available_ids = {doc.id for doc in documents}
    sources = []
    for source in citations:
        item = dict(source)
        # Never hand out a timeless MinIO presigned URL here: a removed member
        # could keep downloading after losing access. The UI downloads through
        # the authenticated document proxy which rechecks membership each time.
        item.pop("doc_url", None)
        did = item.get("source_document_id")
        item["available"] = bool(type(did) is int and did in available_ids)
        if type(did) is int and did in names:
            item["doc_name"] = names[did]
            item["download_requires_auth"] = True
        else:
            item["unavailable_reason"] = "文档已删除、不属于当前项目或当前权限不可见"
        sources.append(item)
    from app.services.topology_query import snapshot_id as _current_snapshot

    contract = _history_result_contract(hist, citations)
    saved_snap = (contract or {}).get("snapshot_id") if isinstance(contract, dict) else None
    current_snap = _current_snapshot(db, project_id)
    return {
        "id": hist.id,
        "question": hist.question,
        "answer": hist.answer,
        "sources": sources,
        "created_at": hist.created_at.isoformat() if hist.created_at else None,
        "snapshot_id": saved_snap,
        "current_snapshot_id": current_snap,
        "is_historical": bool(saved_snap and saved_snap != current_snap),
        "result_status": (contract or {}).get("status") if isinstance(contract, dict) else None,
    }
