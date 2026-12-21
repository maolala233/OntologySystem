# app/api/qa.py - 本体问答（M5，docs/design/03 §15 / 07 §4）
# POST /qa：SSE 流式（token/sources/done/error）+ 非流式聚合；[M:qa] + [Pub+]。
# GET /qa/history、GET /qa/sources/{ref_id}：历史与引用溯源详情（文档预签名链接）。
# R8：对话分组（列表/详情/删除）+ 问答模型选择（purpose∈{chat,extract} 且启用）。
# 检索后端 = adapters/retrieval（向量强制 project_id 表达式 + 行表图扩展 + 溯源引用）。
from __future__ import annotations

import json
import logging
import re
import time
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, load_only

from app.adapters.provider import build_legacy_llm_config
from app.adapters.connectivity import history_sources
from app.services.qa_paths import entity_scope, previous_scope
from app.adapters.retrieval import QAResult, RetrievalQuery, iter_answer, query_with_repair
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
    proj = (db.query(Project).options(load_only(Project.id, Project.owner_id, Project.status))
            .filter(Project.id == project_id).first())
    if proj is None:
        raise APIError("项目不存在", code="PROJECT_NOT_FOUND", http_status=404)
    from app.core.deps import is_super_admin
    if is_super_admin(user) or proj.owner_id == user.id:
        return proj
    if proj.status == "published":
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
        return LLMClient(interactive=True, api_key=api_key, base_url=row.base_url, model=row.model_name,
                         think_mode="disabled" if params.get("disable_think") else None,
                         default_timeout=params.get("llm_timeout"),
                         default_max_retries=params.get("max_retries"),
                         streaming_enabled=params.get("streaming_enabled"))
    try:
        cfg = build_legacy_llm_config(db, project_id)
    except Exception as e:  # noqa: BLE001 —— 无模型配置时确定性问答仍须可用
        logger.warning(f"[qa] 未解析到问答模型配置，按无模型降级：{e}")
        return None
    if not cfg.get("base_url") or not cfg.get("model"):
        return None
    return LLMClient(interactive=True, api_key=cfg.get("api_key"), base_url=cfg.get("base_url"),
                     model=cfg.get("model"),
                     think_mode="disabled" if cfg.get("disable_think") else None,
                     default_timeout=cfg.get("llm_timeout"),
                     default_max_retries=cfg.get("max_retries"),
                     streaming_enabled=cfg.get("streaming_enabled"))


def _sources_out(result: QAResult) -> list[dict]:
    return [s.model_dump() for s in result.sources]


class QaRequest(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_LEN)
    top_k: int = Field(default=12, ge=1, le=30)
    use_graph: bool = True
    use_inferred: bool = True  # 注入语义推理引用（来源标注区分，不与事实混排）
    include_candidates: bool = True
    # 缺省（None）由服务端 QA_DEFAULT_MODE 决定（默认 grounded）；显式 qa_mode 优先。
    graph_agent: bool | None = None
    qa_mode: str | None = Field(default=None, pattern="^(grounded|agent)$")
    stream: bool = True
    knowledge_domain: str | None = None  # 可选知识域过滤（表达式内强制 project_id）
    conversation_id: str | None = None  # 对话分组（R8）：同会话多轮归属一个 uuid
    model_config_id: int | None = None  # 问答模型选择（R8）：缺省用项目/全局默认


_FOLLOWUP_REF = re.compile(
    r"(?:这些|那些|这条路径|它们|上述|刚才|上面|前面|之前|其中|这几个|这几台"
    r"|逐项|逐一|分别介绍|每一项|每个(?:系统|对象|数据库|服务|项)|逐个"
    r"|继续(?:介绍|说明|列)?|进一步(?:介绍|说明|列)?|再说(?:说)?)"
)


def _followup(question, sources):
    """Carry verified graph anchors only. Never promote answer text to evidence."""
    cleaned = re.sub(r"^\s*(?:\d+[.、)）]\s*)?", "", question)
    if not _FOLLOWUP_REF.search(cleaned):
        return question
    for source in sources or []:
        if not isinstance(source,dict) or source.get("predicate") not in ("关联路径","共享资源候选","间接路径"):
            continue
        labels = source.get("context_labels") or [source.get("subject")]
        if not all(isinstance(x,str) and x and x!="多个起点" for x in labels):
            continue
        # 去掉“我指的是上面的…”这类指代外壳，保留真正要问的动作。
        cleaned = re.sub(r"^\s*(?:我|我们)?(?:指的|说的|问的)?(?:就)?是?\s*", "", cleaned)
        cleaned = re.sub(r"^(?:上面的|上述的|刚才的|前面的)\s*", "", cleaned)
        scope = "共享候选" if source["predicate"]=="共享资源候选" else "关联对象"
        types = "、".join(source.get("context_types") or [])
        return f"围绕「{'、'.join(labels)}」的{scope}{types}，{cleaned}"
    return question


@router.post("/{project_id}/qa", dependencies=[Depends(require_module("qa"))])
def ask_question(
    project_id: int,
    body: QaRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """本体问答（03 §15）：stream=true → SSE（token/sources/done），否则 JSON 聚合。"""
    _ensure_qa_access(db, project_id, user)
    question = body.question.strip()
    if not question:
        raise APIError("问题不能为空", code="QA_EMPTY_QUESTION", http_status=400)
    # 对话归属（R8）：客户端传 uuid 则沿用，否则新建；格式校验防脏数据
    conversation_id = body.conversation_id or str(uuid.uuid4())
    if len(conversation_id) > 36 or not all(
            c.isalnum() or c == "-" for c in conversation_id):
        raise APIError("conversation_id 格式非法", code="QA_BAD_CONVERSATION", http_status=400)

    scope = None
    previous_entities = None
    search_question = question
    if body.use_graph and body.conversation_id and _FOLLOWUP_REF.search(question):
        # 有会话就取上一轮可核验锚点；是否真的是追问交给 _followup 判断，
        # 不再要求固定开头（“能具体每一项介绍一下吗/我指的是上面的…”此前被漏掉）。
        previous = (db.query(QaHistory.sources)
                    .filter_by(project_id=project_id, user_id=user.id, conversation_id=conversation_id)
                    .filter(QaHistory.status.in_(("ok", "repaired")))
                    .order_by(QaHistory.id.desc()).first())
        prev_sources = previous[0] if previous else []
        search_question = _followup(question, prev_sources)
        if previous:
            # Agent 用上轮路径范围复核；grounded 继承已核验对端实体集合并叠加条件
            scope = previous_scope(question, prev_sources)
            previous_entities = entity_scope(prev_sources)

    query = RetrievalQuery(
        project_id=project_id,
        question=search_question, previous_scope=scope, previous_entities=previous_entities,
        top_k=max(1, min(body.top_k, 30)),
        use_graph=body.use_graph,
        use_inferred=body.use_inferred, include_candidates=body.include_candidates,
        graph_agent=body.graph_agent, qa_mode=body.qa_mode,
        knowledge_domain=body.knowledge_domain,
    )
    llm = _build_llm(db, project_id, body.model_config_id)

    if not body.stream:
        result = query_with_repair(query, db=db, llm=llm)
        hist = _save_history(db, project_id, user.id, question, result,
                             conversation_id=conversation_id)
        log_action(db, user.id, "qa.ask", resource_type="project", resource_id=str(project_id),
                   detail={"latency_ms": result.latency_ms, "sources": len(result.sources),
                           "quality": _quality(result.retrieval_trace, result.failed),
                           "conversation_id": conversation_id})
        db.commit()  # log_action 同事务写入，请求会话 close 不 commit，须显式落盘
        return {
            "answer": result.answer,
            "sources": _sources_out(result),
            "confidence": result.confidence,
            "reasoning_path": result.reasoning_path,
            "retrieval_trace": result.retrieval_trace,
            "model": result.model,
            "latency_ms": result.latency_ms,
            "repair_rounds": result.repair_rounds,
            "failed": result.failed,
            "retrieval_log": result.retrieval_log,
            "quality": _quality(result.retrieval_trace, result.failed),
            "history_id": hist.id,
            "conversation_id": conversation_id,
        }

    return StreamingResponse(
        _sse_stream(db, project_id, user, question, query, llm, conversation_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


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
        error=None,
    )
    db.add(hist)
    db.commit()
    db.refresh(hist)
    return hist


def _save_failed_history(db: Session, project_id: int, user_id: int | None,
                         question: str, error: str,
                         conversation_id: str | None = None, sources=None) -> None:
    """SSE 中断等异常路径也要落失败轨迹（B16 数据源完整性）。"""
    try:
        db.add(QaHistory(project_id=project_id, user_id=user_id,
                         conversation_id=conversation_id,
                         question=question[:2000], answer=None, sources=sources,
                         status="failed", error=str(error)[:2000]))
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
                         error="用户已停止生成"))
        db.commit()
    except Exception as exc:  # noqa: BLE001 —— 记录失败不掩盖原异常
        logger.warning(f"[qa] 停止痕迹落库失败：{exc}")
        db.rollback()


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _sse_stream(db: Session, project_id: int, user: User, question: str,
                query: RetrievalQuery, llm: LLMClient, conversation_id: str):
    """SSE 生成器（07 §4）：event: token（增量）→ event: done（sources/confidence/耗时）。"""
    answer_parts: list[str] = []
    result: QAResult | None = None
    early_sources = []
    current_trace = []
    t0 = time.time()
    try:
        for kind, payload in iter_answer(query, db=db, llm=llm):
            if kind == "token":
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
                                     conversation_id=conversation_id, sources=early_sources or None)
                yield _sse("error", {"message": str(payload)})
                return
            elif kind == "done":
                result = payload
        if result is None:  # 生成器异常退出且未产生 done
            raise RuntimeError("流式生成未完成")
        result.answer = "".join(answer_parts) or result.answer
        hist = _save_history(db, project_id, user.id, question, result,
                             conversation_id=conversation_id)
        log_action(db, user.id, "qa.ask", resource_type="project", resource_id=str(project_id),
                   detail={"stream": True, "latency_ms": result.latency_ms,
                           "quality": _quality(result.retrieval_trace, result.failed),
                           "sources": len(result.sources),
                           "conversation_id": conversation_id})
        db.commit()  # log_action 同事务写入，SSE 生成器结束会话 close 不 commit
        if not early_sources:
            yield _sse("sources", {"sources": _sources_out(result)})
        yield _sse("done", {
            "answer": result.answer,
            "confidence": result.confidence,
            "reasoning_path": result.reasoning_path,
            "retrieval_trace": result.retrieval_trace,
            "model": result.model,
            "failed": result.failed,
            "retrieval_log": result.retrieval_log,
            "quality": _quality(result.retrieval_trace, result.failed),
            "latency_ms": int((time.time() - t0) * 1000),
            "history_id": hist.id,
            "conversation_id": conversation_id,
        })
    except GeneratorExit:
        # 客户端断开（点了停止 / 关页面）：流式生成器被 close，走不到上面的落库。
        # 已产出的内容按 stopped 记一条，会话才不会凭空消失。
        _save_stopped_history(db, project_id, user.id, question,
                              "".join(answer_parts), conversation_id=conversation_id,
                              sources=early_sources or None, trace=current_trace or None)
        raise
    except Exception as e:  # SSE 已发出 200，只能以 error 事件收尾
        logger.error(f"[qa] SSE 流失败：{e}")
        _save_failed_history(db, project_id, user.id, question, str(e),
                             conversation_id=conversation_id, sources=early_sources or None)
        yield _sse("error", {"message": f"问答服务异常：{e}"})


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
        knowledge_domain=(body.knowledge_domain or None),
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
    return {"mode": "qa", "answer": result.answer,
            "confidence": result.confidence,
            "sources": [s.model_dump() for s in result.sources],
            "reasoning_path": result.reasoning_path,
            "retrieval_trace": result.retrieval_trace,
            "retrieval_log": result.retrieval_log,
            "latency_ms": result.latency_ms}


@router.get("/{project_id}/qa/history")
def qa_history(
    project_id: int,
    limit: int = 20,
    conversation_id: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_module("qa")),
):
    """问答历史（03 §15）：问题/答案/引用/模型/耗时，倒序；可按对话过滤。"""
    _ensure_qa_access(db, project_id, user)
    q = db.query(QaHistory).filter(QaHistory.project_id == project_id)
    if conversation_id:
        q = q.filter(QaHistory.conversation_id == conversation_id)
    rows = q.order_by(QaHistory.id.desc()).limit(max(1, min(limit, MAX_HISTORY))).all()
    return {
        "items": [
            {
                "id": r.id,
                "question": r.question,
                "answer": r.answer,
                "sources": history_sources(r.sources),
                "retrieval_trace": getattr(r, "retrieval_trace", None),
                "model": r.model,
                "latency_ms": r.latency_ms,
                "confidence": float(r.confidence) if r.confidence is not None else None,
                "status": r.status,
                "quality": _quality(r.retrieval_trace, r.status == "failed") if r.status != "stopped" else "stopped",
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]
    }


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
):
    """对话列表（R8）：当前用户在本项目的会话分组，标题取首问，按最近时间倒序。"""
    _ensure_qa_access(db, project_id, user)
    rows = (
        db.query(QaHistory)
        .filter(QaHistory.project_id == project_id,
                QaHistory.user_id == user.id,
                QaHistory.conversation_id.isnot(None))
        .order_by(QaHistory.id.desc())
        .limit(2000)
        .all()
    )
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


@router.get("/{project_id}/qa/conversations/{conversation_id}")
def qa_conversation_detail(
    project_id: int,
    conversation_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_module("qa")),
):
    """对话详情（R8）：该会话全部轮次正序（问题/答案/引用/模型/耗时）。"""
    _ensure_qa_access(db, project_id, user)
    rows = (
        db.query(QaHistory)
        .filter(QaHistory.project_id == project_id,
                QaHistory.user_id == user.id,
                QaHistory.conversation_id == conversation_id)
        .order_by(QaHistory.id.asc())
        .all()
    )
    if not rows:
        raise APIError("对话不存在", code="QA_CONVERSATION_NOT_FOUND", http_status=404)
    return {
        "id": conversation_id,
        "title": (rows[0].question or "").strip()[:40] or "未命名对话",
        "messages": [
            {
                "id": r.id,
                "question": r.question,
                "answer": r.answer,
                "sources": history_sources(r.sources),
                "retrieval_trace": getattr(r, "retrieval_trace", None),
                "model": r.model,
                "latency_ms": r.latency_ms,
                "confidence": float(r.confidence) if r.confidence is not None else None,
                "status": r.status,
                "quality": _quality(r.retrieval_trace, r.status=="failed") if r.status!="stopped" else "stopped",
                # 结构化问答的步骤 / SQL / 结果表：回看时按原来的答案卡渲染（R46）
                "structured": getattr(r, "structured", None),
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


class QaTurnRequest(BaseModel):
    """外部链路的问答轮次（结构化数据本体问答走这个入口落历史）。"""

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
    conversation_id = body.conversation_id or str(uuid.uuid4())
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
        error="用户已停止生成" if body.status == "stopped" else None,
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
):
    """删除对话（R8）：仅删自己的会话轮次。"""
    _ensure_qa_access(db, project_id, user)
    deleted = (
        db.query(QaHistory)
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
        .filter(QaHistory.id == ref_id, QaHistory.project_id == project_id)
        .first()
    )
    if hist is None:
        raise APIError("问答记录不存在", code="QA_HISTORY_NOT_FOUND", http_status=404)

    doc_ids = {s.get("source_document_id") for s in (hist.sources or [])
               if s.get("source_document_id")}
    doc_urls: dict[int, str] = {}
    doc_names: dict[int, str] = {}
    for did in doc_ids:
        d = db.query(UploadedDocument).filter(UploadedDocument.id == did).first()
        if d is not None and d.deleted_at is None:
            doc_names[did] = d.filename
            try:
                doc_urls[did] = get_minio_client().get_browser_presigned_url(
                    settings.MINIO_BUCKET_UPLOADS, d.storage_key, request)
            except Exception as e:  # 预签名失败不阻断溯源内容返回
                logger.warning(f"[qa] 预签名失败 doc={did}: {e}")

    sources = []
    for s in (hist.sources or []):
        item = dict(s)
        did = s.get("source_document_id")
        if did and did in doc_names:
            item["doc_name"] = doc_names[did]
            item["doc_url"] = doc_urls.get(did)
        sources.append(item)
    return {
        "id": hist.id,
        "question": hist.question,
        "answer": hist.answer,
        "sources": sources,
        "created_at": hist.created_at.isoformat() if hist.created_at else None,
    }
