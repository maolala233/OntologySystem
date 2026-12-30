# app/api/pipeline.py - 一键构建管线端点（新手简化，2026-11）
# POST /run    — 发起管线（幂等：已有进行中返回其 task_id）
# GET  /status — 管线进度聚合（stages 实时计数 + 审核队列统计），?task_id= 可查历史
# POST /cancel — 取消（阶段边界生效）
# 模块权限：documents/schema_build/instance_build/resolution/review 任一即可发起
# （新手项目往往只开基础模块，管线跨多模块，任一持有即可；项目角色仍须 editor）。
from __future__ import annotations

import json
import re
import time
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db, require_project_role
from app.core.exceptions import APIError, NotFoundError
from app.infrastructure.database import Project, ReviewItem, User
from app.tasks.pipeline_tasks import (
    PIPELINE_STALE_MESSAGE,
    PIPELINE_STALE_SECONDS,
    build_stage_subs,
    build_sub_steps,
    cancel_scheduled_pipeline,
    display_sub_percent,
    force_finish_cancel_timeout,
    mark_pipeline_cancelling,
    dispatch_pipeline_run,
    pipeline_last_task_id,
    pipeline_running_task_id,
    pipeline_schedule_for,
    release_pipeline_lock,
)
from app.services.pipeline_snapshot import load_pipeline_snapshot
from app.tasks.progress import finish_task_progress, get_task_progress

router = APIRouter(prefix="/api/projects/{project_id}/pipeline", tags=["pipeline"])


def _require_any_module(db: Session, user: User, codes: tuple[str, ...]) -> None:
    if user.role == "admin":
        return
    from app.core.deps import _user_module_context
    from app.core.permissions import resolve_user_modules

    grants, default_on, all_codes = _user_module_context(db, user)
    got = resolve_user_modules("user", grants, default_on, all_codes)
    if not any(c in got for c in codes):
        raise APIError("未开通构建相关模块", code="MODULE_NOT_GRANTED", http_status=403)


def _reviews_summary(db: Session, project_id: int,
                     baseline_id: int | None = None,
                     task_id: str | None = None) -> dict:
    """审核队列统计：项目累计待办与本轮新增待办分开呈现。

    顶层字段保留项目累计口径兼容旧前端；`project` / `current` 为显式双口径。
    历史待办不会被新一轮构建自动审批或删除。
    """
    from sqlalchemy import func as sa_func

    def _scope(query_filter) -> dict:
        rows = (db.query(ReviewItem.status, ReviewItem.priority, sa_func.count())
                .filter(ReviewItem.project_id == project_id, query_filter)
                .group_by(ReviewItem.status, ReviewItem.priority).all())
        by_priority: dict[str, int] = {}
        need_human = 0
        for status, priority, cnt in rows:
            if status in ("pending", "claimed") and priority in ("critical", "high"):
                need_human += int(cnt)
            if status in ("pending", "claimed"):
                by_priority[priority] = by_priority.get(priority, 0) + int(cnt)
        auto_handled = (db.query(sa_func.count(ReviewItem.id))
                        .filter(ReviewItem.project_id == project_id, query_filter,
                                ReviewItem.status.in_(("approved", "edited", "rejected")),
                                ReviewItem.result_ref["auto_rule"].as_string() != "").scalar() or 0)
        return {"pending_by_priority": by_priority,
                "pending_total": sum(by_priority.values()),
                "need_human": need_human, "auto_handled": auto_handled}

    project_scope = _scope(True)
    current_scope = None
    if baseline_id is not None:
        current_scope = {
            **_scope(ReviewItem.id > int(baseline_id)),
            "baseline_id": int(baseline_id),
            "task_id": task_id,
        }
    return {
        **project_scope,
        "scope": "project",
        "project": project_scope,
        "current": current_scope,
        "review_baseline_id": int(baseline_id) if baseline_id is not None else None,
        "task_id": task_id,
    }


def _review_scope_from(stats: dict | None, snapshot: dict | None = None) -> tuple[int | None, str | None]:
    stats = stats if isinstance(stats, dict) else {}
    baseline = stats.get("review_baseline_id")
    if baseline is None and isinstance(snapshot, dict):
        baseline = snapshot.get("review_baseline_id")
    tid = stats.get("task_id") or (snapshot.get("task_id") if isinstance(snapshot, dict) else None)
    try:
        return (int(baseline) if baseline is not None else None, tid)
    except (TypeError, ValueError):
        return None, tid


@router.post("/run")
def run_pipeline_endpoint(
    project_id: int,
    body: dict | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """发起一键构建管线（上传→解析→抽取→消解→冲突→公理→自动裁决 一条龙）。"""
    _require_any_module(db, current_user,
                        ("documents", "schema_build", "instance_build",
                         "resolution", "review"))
    require_project_role(project_id, "editor", current_user, db)
    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        raise NotFoundError(f"项目不存在: {project_id}")
    body = body or {}
    options = body.get("options") if isinstance(body.get("options"), dict) else {}
    from app.tasks.pipeline_tasks import DEPTH_PROFILES

    depth = str(options.get("depth") or "standard")
    if depth not in DEPTH_PROFILES:
        raise APIError("depth 取值限 fast|standard|deep", code="INVALID_DEPTH",
                       http_status=400)
    if options.get("restart") is not None:
        options["restart"] = bool(options["restart"])
    if options.get("start_from") is not None:
        if options["start_from"] != "resolution" or options.get("restart"):
            raise APIError("不能同时指定重新构建与阶段重跑", code="INVALID_STAGE", http_status=400)
        from app.tasks.extract_tasks import validate_resolution_source
        try:
            validate_resolution_source(db, project_id, proj.graph_data or {})
        except ValueError as exc:
            raise APIError(str(exc), code="STALE_EXTRACTION", http_status=409) from exc
    # 0 文档直接拒绝：空管线除白烧一次 AI 调用（公理扫描等）外无任何产出，
    # 还会把项目置成「构建中」误导用户（2026-11-06 项目 3784 实测）
    from sqlalchemy import func as sa_func
    from app.infrastructure.database import UploadedDocument
    doc_count = (db.query(sa_func.count(UploadedDocument.id))
                 .filter(UploadedDocument.project_id == project_id,
                         UploadedDocument.deleted_at.is_(None)).scalar() or 0)
    if doc_count == 0:
        raise APIError("请先上传文档再开始构建", code="NO_DOCUMENTS", http_status=400)
    dispatched = dispatch_pipeline_run(project_id,
                                       trigger_user_id=current_user.id,
                                       options=options)
    return dispatched


@router.get("/status")
def pipeline_status_endpoint(
    project_id: int,
    task_id: str | None = Query(None),
    lean: bool = Query(False),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """管线进度聚合：stages 实时计数（不展示预估时间）+ 审核统计。

    task_id 缺省时读项目当前管线锁；锁过期（6h）后可显式传 task_id 查 24h 内历史。
    """
    require_project_role(project_id, "viewer", current_user, db)
    tid = task_id or pipeline_running_task_id(project_id)
    prog = get_task_progress(tid) if tid else None
    if tid and prog is None:
        # 锁残留但进度键已丢（>24h）：清锁恢复可再次发起
        if not task_id:
            release_pipeline_lock(project_id)
            tid = None
    # 心跳死亡检测：进度键还停在 running/queued 但超过 3 分钟无更新 =
    # worker 已死（重启/掉线）——落终态并清锁，否则"一键构建"被死锁假状态
    # 永久挡住、页面永远转圈（2026-11-05 项目 249 实测；2026-11-16 重启实测
    # 15 分钟阈值太长，改成 3 分钟——心跳每 60s 刷新一次，留 2 次容错）
    # 「停止中」超时兜底：worker 被 SIGKILL/卡在无检查点的调用里，收尾不会执行；
    # 超过阈值强制标已停止并释放锁，否则项目会一直卡在停止中、无法重新构建。
    if prog is not None and prog.get("status") == "cancelling":
        if force_finish_cancel_timeout(project_id, tid, prog):
            prog = None
            tid = None
    if prog is not None and prog.get("status") in ("running", "queued") \
            and int(time.time()) - int(prog.get("updated_at") or 0) > PIPELINE_STALE_SECONDS:
        # 仅当死任务正是锁持有者时才清锁（显式查询更老任务不动当前运行）
        if pipeline_running_task_id(project_id) == tid:
            # 心跳已超时也可能只是 LLM 长调用阻塞了心跳线程，任务本身还在跑：
            # 写取消键让它在下一个检查点停下，避免"锁清了、任务停不下来"
            #（2026-11-18 用户反馈：点停止提示没有进行中的管线，extract 日志仍在跑）
            try:
                from app.tasks.extract_tasks import request_cancel
                request_cancel(tid)
            except Exception:  # noqa: BLE001 —— 取消键失败不阻断清锁
                pass
            try:
                finish_task_progress(tid, "cancelled", PIPELINE_STALE_MESSAGE)
            except Exception:  # noqa: BLE001 —— 标终态失败不阻断清锁
                pass
            release_pipeline_lock(project_id)
        tid = None
        prog = None
    if prog is None and not task_id:
        # 锁不在（未构建/已释放）→ 回落最近一次构建登记（dispatch 时写，7d）：
        # 失败/完成态在页面刷新后仍可见，不再依赖前端 localStorage 猜测。
        # 心跳死亡的 running 帧不回落（视同无任务，让用户能重新发起）。
        last_tid = pipeline_last_task_id(project_id)
        last_prog = get_task_progress(last_tid) if last_tid else None
        if last_prog and int((last_prog.get("stats") or {}).get("project_id") or -1) == project_id:
            # 停止中：锁已被 worker finally 释放、但状态还停在 cancelling——这里
            # 按取消时间戳做超时兜底，超时强制收尾，避免页面永远卡在停止中。
            if last_prog.get("status") == "cancelling":
                if force_finish_cancel_timeout(project_id, last_tid, last_prog):
                    last_prog = get_task_progress(last_tid)
            stale_running = last_prog is not None and last_prog.get("status") in ("running", "queued") \
                and int(time.time()) - int(last_prog.get("updated_at") or 0) > PIPELINE_STALE_SECONDS
            if last_prog is not None and not stale_running:
                tid, prog = last_tid, last_prog
    if prog is None:
        sched = pipeline_schedule_for(project_id)
        if sched:
            # schedule 带档位/是否重头开始/触发人，前端无需再解析原始 Redis payload
            return {"status": "scheduled", "task_id": None, "stages": [],
                    "scheduled_at": sched.get("fire_at"), "schedule": sched,
                    "reviews": _reviews_summary(db, project_id)}
        # Redis 进度键 24h 过期 / 清库后：回退 MySQL 里「最近一次构建」的 8 阶段
        # 时间线（终态时写，一次构建一次）。否则页面会显示成「没有进行中的构建」，
        # 用户以为项目从没构建过。
        snap = load_pipeline_snapshot(project_id)
        if snap:
            _b, _tid = _review_scope_from(None, snap)
            return {"status": snap.get("status") or "completed",
                    "task_id": snap.get("task_id"),
                    "stage": snap.get("stage") or "",
                    "percent": snap.get("percent"),
                    "message": snap.get("message") or "",
                    "stages": snap.get("stages") or [],
                    # v2 快照带阶段小步（结果/详情入口）；v1 老快照没有，前端走兜底小步
                    "stage_subs": snap.get("stage_subs") or {},
                    "reviews": _reviews_summary(db, project_id, baseline_id=_b, task_id=_tid),
                    "from_snapshot": True}
        return {"status": "idle", "task_id": None, "stages": [],
                "reviews": _reviews_summary(db, project_id)}
    if int((prog.get("stats") or {}).get("project_id") or -1) != project_id:
        raise NotFoundError(f"任务不存在: {tid}")  # 不泄露他项目任务
    stage = prog.get("stage")
    sub = get_task_progress(f"{tid}:{stage}") if tid and stage else None
    _b, _tid = _review_scope_from(prog.get("stats"), None)
    summary = _reviews_summary(db, project_id, baseline_id=_b, task_id=tid or _tid)
    out = {"status": prog.get("status"), "task_id": tid,
           "stage": stage, "percent": prog.get("percent"),
           "message": prog.get("message"),
           "stages": (prog.get("stats") or {}).get("stages") or [],
           "stats": prog.get("stats") or {}, "reviews": summary}
    # 各阶段子步骤回放（方案 A，2026-11-17）：定时构建晚进入、刷新、换浏览器
    # 时，前端没有早期阶段的帧缓存；这里一次性下发，前端可直接渲染。
    out["stage_subs"] = build_stage_subs(tid, out["stages"])
    if sub is not None:
        # 与 SSE 帧同构（2026-11-16）：首屏直接带子阶段与子步骤，断流时详情区也不空白
        out["sub"] = {"stage": stage,
                      "percent": display_sub_percent(stage, sub),
                      "message": sub.get("message"),
                      "status": sub.get("status"),
                      "stats": sub.get("stats") or {},
                      "steps": build_sub_steps(stage, sub)}
    if lean:
        # 轻量状态（2026-11-19）：详情页只用阶段/子进度；stats 里还带着一份 stages
        # 副本（SSE 帧才需要），这里不再随包下发。实测 9.4KB → 6.2KB
        out.pop("stats", None)
    return out


def _decision_row(item: ReviewItem) -> dict:
    ref, payload = item.result_ref or {}, item.payload or {}
    cluster = payload.get("cluster") or {}
    labels = cluster.get("member_labels") or []
    subject = ("、".join(str(x) for x in labels[:12]) or payload.get("label")
               or payload.get("summary") or item.reason or f"记录 #{item.id}")
    rule = str(ref.get("auto_rule") or "")
    reason = ref.get("llm_reason") or ref.get("note") or ""
    details = []
    sources = [str(s["label"]) for s in payload.get("sources") or []
               if isinstance(s, dict) and s.get("label")]
    values = [str(v) for v in payload.get("conflicting_values") or [] if isinstance(v, (str, int, float))]
    logical = payload.get("conflict_type") == "logical" or str(subject).lower().startswith("logical 冲突")
    if logical:
        subject = "数据一致性检查"
    if sources:
        details.append(["涉及对象", "、".join(dict.fromkeys(sources[:20]))[:500]])
    if payload.get("message") and payload["message"] != subject:
        details.append(["检查说明", str(payload["message"])[:500]])
    outcome = {"approved": "通过", "edited": "调整后通过", "rejected": "未采纳"}[item.status]
    if item.item_type == "entity_merge":
        outcome = "保持独立" if item.status == "rejected" else "已合并"
    if rule == "stale_merge":
        outcome = "已跳过"
        reason = "原来的对象已更新，这次没有合并。"
    elif rule.endswith(":fast"):
        reason = "系统沿用抽取结果，未单独调用大模型复核。"
        if item.item_type.startswith("conflict_"):
            outcome = "沿用原结果"
    elif rule.startswith("auto_close:"):
        reason = "大模型没有给出明确结论，系统保留了原有数据。"
    elif rule == "axiom_auto_declare":
        reason = "这条规则通过了系统的一致性检查，已加入图谱。"
    elif rule == "entity_merge:auto":
        reason = "这些对象的相似度达到了自动合并标准。"
    elif rule == "schema_change:auto":
        reason = "支撑这项定义的文档已删除，系统同步移除了对应定义。"
    elif rule.endswith(":auto"):
        outcome = "保留原数据"
        reason = "系统将此项标为低风险，只记录问题，没有修改图谱。"
    if logical and values:
        message = values[0]
        skipped = re.search(r"数据图 (\d+) 三元组超过护栏 (\d+)", message)
        if skipped:
            subject = "数据量超过单次检查上限"
            outcome = "已跳过检查"
            details.append(["检查范围", f"图中有 {int(skipped[1]):,} 条数据，单次最多检查 {int(skipped[2]):,} 条。"])
            details.append(["对结果的影响", "此次检查未执行，不能据此判断数据是否符合要求。"])
        else:
            subject = "数据不符合校验要求"
            message = re.sub(r"^\[[^\]]+\]\s*", "", message)
            message = (message.replace("谓词", "关系").replace("声明为函数性，每个主体至多一个客体", "只允许关联一个对象")
                       .replace("客体", "关联对象").replace("（disjointWith）", ""))
            details.append(["校验要求", message[:500]])
    elif values:
        details.append(["检查内容", "；".join(values)[:500]])
    if ref.get("rolled_back"):
        outcome = "已撤回"
        reason = ref.get("rollback_reason") or "加入后与已有规则冲突，系统已撤回这项变更。"
    return {"id": item.id, "kind": item.item_type, "subject": str(subject)[:500], "details": details,
            "actor": "model" if rule.startswith("llm_review:") else "rule",
            "model": ref.get("model"), "stage": ref.get("build_stage"),
            "outcome": outcome, "at": item.decided_at.isoformat() + "Z" if item.decided_at else None,
            "reason": str(reason)[:1200]}


@router.get("/decisions")
def pipeline_decisions(project_id: int, task_id: str = Query(..., min_length=1, max_length=128),
                       actor: str = Query("all", pattern="^(all|model|rule)$"),
                       page: int = Query(1, ge=1), current_user: User = Depends(get_current_user),
                       db: Session = Depends(get_db),
                       stage: Literal["conflicts", "adjudicate"] | None = None):
    from datetime import datetime, timezone
    from sqlalchemy import func

    require_project_role(project_id, "viewer", current_user, db)
    rule = ReviewItem.result_ref["auto_rule"].as_string()
    task = ReviewItem.result_ref["build_task_id"].as_string()
    query = db.query(ReviewItem).filter(
        ReviewItem.project_id == project_id, ReviewItem.decided_by.is_(None),
        ReviewItem.status.in_(("approved", "rejected", "edited")), rule != "")
    scope = task == task_id
    # Only the persisted previous-format snapshot has a bounded legacy window.
    legacy = False
    if pipeline_running_task_id(project_id) != task_id:
        snap = load_pipeline_snapshot(project_id) or {}
        if (snap.get("task_id") == task_id and not snap.get("decision_scope")
                and snap.get("review_baseline_id") is not None and snap.get("saved_at")):
            legacy = True
            end = datetime.fromtimestamp(snap["saved_at"], timezone.utc).replace(tzinfo=None)
            scope = scope | (task.is_(None) & (ReviewItem.id > int(snap["review_baseline_id"]))
                             & (ReviewItem.decided_at <= end))
    query = query.filter(scope)
    if stage:
        recorded = ReviewItem.result_ref["build_stage"].as_string()
        # Older snapshots have no stage; show them once in the final review.
        query = query.filter((recorded == stage) | recorded.is_(None)
                             if stage == "adjudicate" else recorded == stage)
    is_model = rule.startswith("llm_review:", autoescape=True)
    total, models = query.with_entities(func.count(ReviewItem.id),
                                       func.count(func.nullif(is_model, False))).one()
    if actor != "all":
        query = query.filter(is_model if actor == "model" else ~is_model)
    rows = query.order_by(ReviewItem.decided_at.desc(), ReviewItem.id.desc()).offset((page-1)*5).limit(5)
    return {"total": total, "models": models, "legacy": legacy,
            "items": [_decision_row(item) for item in rows]}


@router.get("/events")
async def pipeline_events(
    project_id: int,
    ticket: str = Query(...),
    last_task: str | None = Query(None),
    request: Request = None,
):
    """SSE 订阅管线进度：运行锁为唯一事实源，idle→running 的跃迁也推送。

    复用 M1 一次性 ticket 鉴权（EventSource 无法携带 Authorization 头）。
    每秒读 Redis 进度键、diff 才推（帧率=变化率，不是轮询风暴）；终态推完
    流保持打开继续等下一次构建（用户坐在页面上点「一键构建」同样免轮询）；
    15s 心跳防代理断流；30min 上限后发 timeout 收流，前端重连换新 ticket。

    async 生成器 + 每秒 is_disconnected 检查（2026-11-08 事故）：客户端关页/
    断连后流必须退出，否则 uvicorn --reload 优雅关闭会被长连接拖住
    "Waiting for connections to close" 卡 9 分钟（旧 sync 生成器收不到取消）。

    会话短作用域（2026-11-10）：db 只用于流前的 ticket/用户/角色校验，流内
    只读 Redis。不走请求级 Depends(get_db)——生成器依赖的清理要等响应结束，
    而本流终态不关+30min 上限+前端换票重连，等于每个开着的项目页永久钉死
    一个池连接；30 连接池被若干标签页占满后所有接口排队 30s 超时（远程
    QueuePool 事故根因）。
    """
    import asyncio
    import json as _json

    from app.core.deps import require_project_role
    from app.infrastructure.database import SessionLocal
    from app.services.env_config_service import get_redis_client
    from app.tasks.progress import get_task_progress

    client = get_redis_client(decode_responses=True)
    raw = client.get(f"sse:ticket:{ticket}")
    if not raw:
        raise APIError("SSE ticket 无效或已过期", code="TICKET_INVALID", http_status=401)
    client.delete(f"sse:ticket:{ticket}")  # 一次性
    payload = _json.loads(raw)
    with SessionLocal() as db:
        user = db.query(User).filter(User.id == payload.get("user_id")).first()
        if user is None or not user.is_active:
            raise APIError("SSE ticket 用户无效", code="TICKET_INVALID", http_status=401)
        require_project_role(project_id, "viewer", user, db)

    async def _stream():
        started = time.time()
        last_sent = ""
        heartbeat_at = time.time()
        while time.time() - started < 1800:
            if await request.is_disconnected():
                return
            # 兜底顺序（2026-11-19 停止流程反馈）：锁在 = 当前构建；锁释放后
            # 优先取服务端「最近一次发起」的登记，最后才用前端连接时带的
            # last_task——它在建连时就固化了，新一轮构建结束后仍指着上一轮，
            # 会把旧任务的 stages/percent 继续推给前端（阶段时间线整块挪位、
            # 百分比 78% → 42% 来回跳）
            tid = (pipeline_running_task_id(project_id)
                   or pipeline_last_task_id(project_id) or last_task)
            prog = get_task_progress(tid) if tid else None
            # 跨项目防泄露：last_task 属于别的项目时按无任务处理
            if prog is not None and int((prog.get("stats") or {}).get("project_id") or -1) != project_id:
                prog = None
            if prog is None:
                idle_line = _json.dumps({"status": "idle", "task_id": None,
                                         "project_id": project_id}, ensure_ascii=False)
                if idle_line != last_sent:
                    last_sent = idle_line
                    yield f"data: {idle_line}\n\n"
            else:
                # 帧里补上任务 id（2026-11-19）：Redis 原始进度键没有这个字段，而前端
                # 要拿它判断"这一帧是不是本地正在跟踪的任务"（旧任务帧丢弃），也靠它
                # 判断终态帧是否已经补刷过——缺了它，SSE 每次重连都会多打一个 status
                prog = {**prog, "task_id": tid}
                # 注入子阶段帧（2026-11-08）：当前阶段的子任务进度键里有切片级
                # 进度（chunks_done/total、百分比、ETA）——骨架/实例抽几十个切片
                # 时主键消息不变，没有这帧用户看到的就像卡死
                stage = prog.get("stage")
                sub = get_task_progress(f"{tid}:{stage}") if tid and stage else None
                if sub is not None:
                    prog = {**prog, "sub": {"stage": stage,
                                            "percent": display_sub_percent(stage, sub),
                                            "message": sub.get("message"),
                                            "status": sub.get("status"),
                                            "stats": sub.get("stats") or {},
                                            "steps": build_sub_steps(stage, sub)}}
                line = _json.dumps(prog, ensure_ascii=False)
                if line != last_sent:
                    last_sent = line
                    yield f"data: {line}\n\n"
            if time.time() - heartbeat_at > 15:
                heartbeat_at = time.time()
                yield ": heartbeat\n\n"
            await asyncio.sleep(1.0)
        yield "event: timeout\ndata: {}\n\n"

    return StreamingResponse(_stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/cancel")
def cancel_pipeline_endpoint(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """取消管线：取消键同时写给管线与运行中的子任务（子任务在切片间隙检查自己的键，
    当前这次 LLM 调用返回后即中断；阶段产物只在末尾落库，中断不留半成品，
    重新构建会重跑被中断的阶段）。"""
    require_project_role(project_id, "editor", current_user, db)
    # 定时构建（未开跑）取消：清登记即可
    if cancel_scheduled_pipeline(project_id):
        return {"cancelled": True, "kind": "scheduled"}
    tid = pipeline_running_task_id(project_id)
    prog = None
    if not tid:
        # 锁被看门狗/启动自检清掉、但 worker 任务仍在跑（"没有进行中的管线"
        # 却停不下来）：回退最近一次构建登记（7d），同样允许取消。
        last_tid = pipeline_last_task_id(project_id)
        last_prog = get_task_progress(last_tid) if last_tid else None
        if (last_prog and last_prog.get("status") in ("running", "queued", "cancelled")
                and int((last_prog.get("stats") or {}).get("project_id") or -1) == project_id):
            tid, prog = last_tid, last_prog
    if not tid:
        raise APIError("没有进行中的管线", code="PIPELINE_NOT_RUNNING", http_status=409)
    if prog is None:
        prog = get_task_progress(tid)
    if prog is not None and prog.get("status") not in ("running", "queued", "cancelled"):
        raise APIError("管线已结束", code="TASK_FINISHED", http_status=409)
    from app.tasks.celery_app import celery_app
    from app.tasks.extract_tasks import request_cancel

    request_cancel(tid)
    # 传导：正在 running 的阶段子任务也写取消键——骨架/实例抽取按切片批次
    # 检查各自的键，不传导则要等整个阶段跑完才停。
    # 阶段子键按 _run_stage_task 的确定性规则 {主id}:{阶段key} 拼，不依赖快照
    # 里的 task_id：那个快照可能停留在子任务入场前（task_id=null），照它遍历
    # 会整段漏写（2026-11-10 项目 272 inline 实测"停止了还在跑"根因①）；
    # parse 阶段的子键 {tid}:parse:{doc_id} 结构不同，仍从快照 task_id 读。
    for s in ((prog or {}).get("stats") or {}).get("stages") or []:
        if s.get("status") != "running":
            continue
        if s.get("key") and s["key"] != "parse":
            request_cancel(f"{tid}:{s['key']}")
        if s.get("task_id"):
            request_cancel(s["task_id"])
    # 强制终结：terminate=False 靠任务在分块间隙自查取消键——但 LLM 调用挂住时
    # 永远走不到检查点（2026-11-05 实测"停止停不下来"）——terminate=True 直接
    # SIGTERM 池子子进程，任务立刻以 Terminated 异常收场（prefork 池自动补进程）
    celery_app.control.revoke(tid, terminate=True, signal="SIGTERM")
    for s in ((prog or {}).get("stats") or {}).get("stages") or []:
        if s.get("status") == "running" and s.get("task_id"):
            celery_app.control.revoke(s["task_id"], terminate=True, signal="SIGTERM")
    # 进入「停止中」：保留运行锁，等 worker 在检查点退出或被 revoke；期间
    # dispatch 看到锁/停止中会拒绝重新构建，避免老任务还在写产物时新任务并发。
    # worker 收尾或超时兜底后才落 cancelled 并释放锁。
    mark_pipeline_cancelling(tid, prog)
    return {"task_id": tid, "cancelled": True, "stopping": True}


@router.get("/report")
def get_build_report(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """构建报告（人话版 markdown）：最近一次一键构建的类树/统计/CQ 验证/
    业务规则/采集表规则层/待确认项。纯模板渲染，构建收尾自动更新。"""
    require_project_role(project_id, "viewer", current_user, db)
    from app.infrastructure.database import ProjectBuildArtifact
    row = db.query(ProjectBuildArtifact.report).filter_by(project_id=project_id).first()
    if not row or not row[0]:
        row = db.query(Project.graph_data["build_report"]).filter(Project.id == project_id).first()
    if row is None:
        raise NotFoundError(f"项目不存在: {project_id}")
    report = row[0] if isinstance(row[0], dict) else {}
    return {"markdown": (report or {}).get("markdown"),
            "generated_at": (report or {}).get("generated_at")}


@router.get("/build/summary")
def build_summary_endpoint(
    project_id: int,
    lean: bool = Query(False),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """构建结果页数据源：骨架/实例/公理/AI 自动处理四区计数与清单 + 机检结论。

    轻量聚合（全部读 graph_data 与既有行表/审核表，零 LLM 调用）。
    """
    require_project_role(project_id, "viewer", current_user, db)
    # graph_data 可能是数十 MB（项目 409 实测 34MB）：构建结果页只需要 schema
    # 与 is_published，绝不能把整行 blob 读进 Python（2026-12-14 实测 3.5s）。
    from sqlalchemy.orm import defer

    proj = (db.query(Project)
            .options(defer(Project.graph_data), defer(Project.ttl_content))
            .filter(Project.id == project_id).first())
    if proj is None:
        raise NotFoundError(f"项目不存在: {project_id}")
    from sqlalchemy import func as sa_func

    from app.adapters.schema_checks import run_schema_checks
    from app.infrastructure.database import Entity, Relation
    from app.services.axiom_store import list_axioms

    from sqlalchemy import text as sa_text

    # schema 在 MySQL 侧按路径取（只回传类/属性小 JSON），不走整列反序列化。
    schema_raw = db.execute(
        sa_text("SELECT JSON_EXTRACT(graph_data, '$.schema') FROM projects WHERE id = :pid"),
        {"pid": project_id}).scalar()
    if isinstance(schema_raw, (bytes, bytearray)):
        schema_raw = schema_raw.decode("utf-8", "ignore")
    try:
        schema = json.loads(schema_raw) if isinstance(schema_raw, str) else (schema_raw or {})
    except (TypeError, ValueError):
        schema = {}
    if not isinstance(schema, dict):
        schema = {}
    _archived_labels = {str(c.get("label")) for c in (schema.get("archived_classes") or [])
                        if isinstance(c, dict)}
    classes = [c for c in schema.get("classes") or []
               if isinstance(c, dict) and str(c.get("label")) not in _archived_labels]
    ops = [o for o in schema.get("object_properties") or [] if isinstance(o, dict)]
    # 文档抽取的属性挂在类下，导入的属性也可能同时出现在顶层。按骨架口径去重。
    from app.services.skeleton_service import schema_counts

    _, _, property_count = schema_counts({**schema, "classes": classes})

    inst_total = db.query(func_count()).filter(
        Entity.project_id == project_id,
        Entity.is_class_node.is_(False),
        Entity.status != "merged").scalar() or 0
    from sqlalchemy import and_, case

    def count_if(condition):
        return sa_func.count(case((condition, 1)))

    # 在同一快照中统计各类边，保留事实关系的审核过滤口径。
    (rel_total, fact_relation_total, type_edge_total, hierarchy_edge_total,
     tbox_relation_edge_total) = db.query(
        sa_func.count(),
        count_if(and_(Relation.status != "rejected", Relation.is_class_edge.is_(False),
                      ~Relation.predicate.in_(("instance_of", "subclass_of")))),
        count_if(Relation.predicate == "instance_of"),
        count_if(Relation.predicate == "subclass_of"),
        count_if(and_(Relation.is_class_edge.is_(True), Relation.predicate != "subclass_of")),
    ).filter(Relation.project_id == project_id).one()
    relation_stats = {
        "relation_types": len(ops),
        "fact_relations": int(fact_relation_total),
        "tbox_relation_edges": int(tbox_relation_edge_total),
        "object_property_edges": int(fact_relation_total + tbox_relation_edge_total),
        "type_edges": int(type_edge_total),
        "hierarchy_edges": int(hierarchy_edge_total),
        "total_edges": int(rel_total),
    }

    # 解析质量报告（2026-11-19）：解析阶段的体检结果进入构建结果页。
    # 新解析写入首切片 meta；旧数据没有 meta 时按切片文本即时体检，保证存量项目也能看。
    from app.infrastructure.database import DocumentChunk, UploadedDocument
    from app.services.document_pipeline import assess_parse_quality

    parse_docs: list[dict] = []
    grade_counts = {"high": 0, "medium": 0, "low": 0}
    # 只取元信息列：text_content 是全文（项目 409 约 5.8MB），仅旧数据缺
    # parse_quality 时才按需加载；切片也只先取 meta，不取 text 正文。
    docs = (db.query(UploadedDocument)
            .options(defer(UploadedDocument.text_content))
            .filter(UploadedDocument.project_id == project_id,
                    UploadedDocument.deleted_at.is_(None))
            .order_by(UploadedDocument.id).all())
    for doc in docs:
        chunk_metas = (db.query(DocumentChunk.meta, DocumentChunk.chunk_index)
                       .filter(DocumentChunk.document_id == doc.id)
                       .order_by(DocumentChunk.chunk_index).all())
        q = None
        for meta, _idx in chunk_metas:
            if isinstance(meta, dict) and isinstance(meta.get("parse_quality"), dict):
                q = meta["parse_quality"]
                break
        if q is None:
            # 旧数据没有体检结果：才加载切片正文做即时体检（一次性成本）
            texts = [t or "" for (t,) in
                     db.query(DocumentChunk.text)
                     .filter(DocumentChunk.document_id == doc.id)
                     .order_by(DocumentChunk.chunk_index).all()]
            from types import SimpleNamespace

            q = assess_parse_quality(
                doc.text_content or "\n".join(texts),
                [SimpleNamespace(text=t) for t in texts])
        grade = str(q.get("grade") or "low")
        grade_counts[grade] = grade_counts.get(grade, 0) + 1
        locations = {}
        for meta, _idx in chunk_metas:
            if not isinstance(meta, dict) or meta.get("record_format") != "incomplete":
                continue
            pos = meta.get("record_start")
            if not isinstance(pos, int) or pos in locations:
                continue
            fields = meta.get("record_fields") or {}
            context = next((f"{k}={str(v)[:64]}" for k, v in fields.items()
                            if isinstance(v, (str, int)) and str(v).strip()), "") if isinstance(fields, dict) else ""
            locations[pos] = " · ".join(filter(None, [
                str(meta.get("sheet") or "")[:80], context, str(meta.get("record_column") or "")[:80]
            ])) or f"文本位置 {pos}"
            if len(locations) >= 5:
                break
        parse_docs.append({
            "incomplete_locations": list(locations.values()),
            "document_id": doc.id, "filename": doc.filename,
            "parse_status": doc.parse_status, "backend": doc.parse_backend,
            "grade": grade,
            "incomplete_records": int(q.get("incomplete_records") or 0),
            "incomplete_offsets": sorted({m["record_start"] for m, _ in chunk_metas
                                          if isinstance(m, dict) and m.get("record_format") == "incomplete"
                                          and isinstance(m.get("record_start"), int)})[:5],
            "chars": int(q.get("chars") or 0),
            "lines": int(q.get("lines") or 0),
            "chunks": int(q.get("chunks") or len(chunk_metas)),
            "table_lines": int(q.get("table_lines") or 0),
            "heading_lines": int(q.get("heading_lines") or 0),
            "empty_chunks": int(q.get("empty_chunks") or 0),
            "cjk_ratio": q.get("cjk_ratio"),
            "avg_chunk_chars": q.get("avg_chunk_chars"),
        })
    parse_quality = {
        "total": len(parse_docs), "grades": grade_counts,
        "low_count": grade_counts.get("low", 0),
        "medium_count": grade_counts.get("medium", 0),
        "high_count": grade_counts.get("high", 0),
        "table_lines": sum(d["table_lines"] for d in parse_docs),
        "empty_chunks": sum(d["empty_chunks"] for d in parse_docs),
        "documents": parse_docs,
    }
    # 按类分组的实例计数（结果页分组预览）：多类成员按 instance_of 边去重计数
    from app.services.class_membership import class_distribution

    by_class = {} if lean else class_distribution(db, project_id)

    # list_axioms 只读 graph_data.schema（公理都挂在 object_properties 上）：
    # 传轻量 shim，避免访问 proj.graph_data 触发 34MB 懒加载（2026-12-14）。
    from types import SimpleNamespace

    axioms = list_axioms(SimpleNamespace(graph_data={"schema": schema}))
    fusion, semantic, shadow = db.query(
        Project.graph_data["narrative_stats"]["fusion"],
        Project.graph_data["reasoning_v2_discovery"]["semantic_review"],
        Project.graph_data["reasoning_v2_discovery"]["shadow"]
    ).filter(Project.id == project_id).one()
    from app.services.axiom_store import observation_query
    observation_count = observation_query(db, project_id).with_entities(ReviewItem.id).count()
    pending_axioms = db.query(ReviewItem.id).filter(
        ReviewItem.project_id == project_id, ReviewItem.item_type == "axiom_suggestion",
        ReviewItem.status.in_(("pending", "claimed"))).count()
    _review_b, _review_tid = _review_scope_from(
        (get_task_progress(pipeline_last_task_id(project_id)).get("stats") or {})
        if pipeline_last_task_id(project_id) and get_task_progress(pipeline_last_task_id(project_id)) else None,
        None,
    )
    reviews = _reviews_summary(db, project_id, baseline_id=_review_b, task_id=_review_tid)
    axiom_round = None
    if _review_tid:
        from sqlalchemy import func as sql_func
        action = ReviewItem.result_ref["auto_rule"].as_string()
        decisions = db.query(ReviewItem.status, action, sql_func.count(ReviewItem.id)).filter(
            ReviewItem.project_id == project_id, ReviewItem.item_type == "axiom_suggestion",
            ReviewItem.result_ref["build_task_id"].as_string() == _review_tid
        ).group_by(ReviewItem.status, action).all()
        if decisions:
            axiom_round = {
                "processed": sum(n for _, _, n in decisions),
                "approved": sum(n for status, _, n in decisions if status in ("approved", "edited")),
                "unconfirmed": sum(n for _, rule, n in decisions if rule == "axiom_unconfirmed"),
                "observed": sum(n for _, rule, n in decisions if rule == "axiom_observe"),
                "rejected": sum(n for _, rule, n in decisions if rule == "axiom_reject"),
            }

    # ── 结果总览明细（2026-11 交互改版）：类属性/类间关系/实例清单/实例关系 ──
    # 类属性 = schema 类目 properties + 挂类的 datatype_properties；类间关系 = ops
    inst_rows = [] if lean else (db.query(Entity)
                 .filter(Entity.project_id == project_id,
                         Entity.is_class_node.is_(False),
                         Entity.status.notin_(("rejected", "merged")))
                 .order_by(Entity.class_label, Entity.id)
                 .limit(500).all())
    rel_rows = [] if lean else (db.query(Relation.subject_id, Relation.object_id, Relation.predicate)
                .filter(Relation.project_id == project_id,
                        Relation.status.notin_(("rejected",)))
                .limit(500).all())
    # 只取这 500 条关系涉及的实体 id→label（原来整表 1.4 万行连 props 全拉）。
    _need_ids = {r.subject_id for r in rel_rows} | {r.object_id for r in rel_rows}
    ent_index = dict(
        db.query(Entity.id, Entity.label).filter(Entity.id.in_(_need_ids)).all()
    ) if _need_ids else {}
    class_names = {str(c.get("label") or "") for c in classes}
    class_relations = [
        {"predicate": str(o.get("label") or ""),
         "domain": str(o.get("domain") or "") or None,
         "range": str(o.get("range") or "") or None,
         "functional": bool(o.get("functional")),
         "transitive": bool(o.get("transitive")),
         "symmetric": bool(o.get("symmetric")),
         "inverse_of": str(o.get("inverse_of") or "") or None}
        for o in ops if (o.get("domain") in class_names and o.get("range") in class_names)
    ][:100]

    checks = run_schema_checks(schema)
    # 最近一次管线任务信息（质量自检轮次等）
    tid = pipeline_running_task_id(project_id)
    prog = get_task_progress(tid) if tid else None
    last_pipeline = None
    if prog and int((prog.get("stats") or {}).get("project_id") or -1) == project_id:
        st = prog.get("stats") or {}
        last_pipeline = {"task_id": tid, "status": prog.get("status"),
                         "message": prog.get("message"), "depth": st.get("depth"),
                         "selfcheck": st.get("selfcheck"), "stages": st.get("stages")}

    # 已发布版本号（2026-11-19）：结果卡/发布页要显示「已发布 vN」，前端原本为此
    # 额外拉一次 /versions。这里按与前端一致的判定（kind='publication' 里 version_no
    # 最大的一条）直接带上；未发布项目不查，省掉这次接口调用。
    published_version_no = None
    if proj.is_published:
        from app.infrastructure.database import OntologyVersion
        published_version_no = (db.query(sa_func.max(OntologyVersion.version_no))
                                .filter(OntologyVersion.project_id == project_id,
                                        OntologyVersion.kind == "publication")
                                .scalar())

    summary_out = {
        "schema": {
            "classes_total": len(classes),
            "archived_total": len(schema.get("archived_classes") or []),
            "quality": schema.get("quality"),
            "object_properties_total": len(ops),
            "datatype_properties_total": property_count,
            "classes": [{"label": c.get("label"),
                         "definition": (c.get("definition") or "")[:200],
                         "aliases": c.get("aliases") or [],
                         "parents": c.get("parent_classes") or [],
                         "properties": [
                             {"name": str(p.get("name") or ""),
                              "data_type": str(p.get("data_type") or "string"),
                              "description": str(p.get("description") or "")[:120]}
                             for p in (c.get("properties") or [])
                             if isinstance(p, dict) and p.get("name")][:30]}
                        for c in classes[:200]],
            "class_relations": class_relations,
        },
        "instances": {"total": int(inst_total), "by_class": by_class,
                      "items": [{"id": e.id, "label": e.label,
                                 "class_label": e.class_label,
                                 "props": e.props or {}}
                                for e in inst_rows]},
        "instance_relations": [{"subject_id": r.subject_id, "object_id": r.object_id,
                                "predicate": r.predicate,
                                "subject_label": (ent_index.get(r.subject_id) or ""),
                                "object_label": (ent_index.get(r.object_id) or "")}
                               for r in rel_rows],
        "relations_total": int(rel_total),
        "relation_stats": relation_stats,
        "parse_quality": parse_quality,
        "automation": {"fusion": fusion or {}, "semantic": semantic or {}, "shadow": shadow or {}},
        "axioms": {"round": axiom_round, "total": len(axioms), "pending": pending_axioms, "observations": observation_count, "items": axioms[:100]},
        "reviews": reviews,
        "checks": checks.summary(),
        "pipeline": last_pipeline,
        "is_published": bool(proj.is_published),
        "published_version_no": published_version_no,
    }
    # R27：抽取期 issues / 映射模板 / 列规则 / 目标覆盖（构建结果页消费）
    # issues 统一按全项目（schema+instances）统计，与质量评估卡口径一致
    try:
        from app.infrastructure.database import PipelineIssue
        from sqlalchemy import func as _sa_func

        _rows = (db.query(PipelineIssue.severity, PipelineIssue.code,
                          _sa_func.count(PipelineIssue.id))
                 .filter(PipelineIssue.project_id == project_id)
                 .group_by(PipelineIssue.severity, PipelineIssue.code).all())
        _by_sev: dict[str, int] = {}
        _by_code: dict[str, int] = {}
        for _sev, _code, _cnt in _rows:
            _by_sev[str(_sev)] = _by_sev.get(str(_sev), 0) + int(_cnt)
            _by_code[str(_code)] = _by_code.get(str(_code), 0) + int(_cnt)
        summary_out["issues_summary"] = {
            "total": sum(_by_sev.values()),
            "by_severity": _by_sev,
            "by_code": _by_code,
        } if _by_sev else (schema.get("issues_summary") or {})
    except Exception:  # noqa: BLE001
        summary_out["issues_summary"] = schema.get("issues_summary") or {}
    # R28：骨架锁定状态 + 最近一次增量演化报告
    summary_out["schema_locked"] = bool(getattr(proj, "schema_locked", False)
                                        or schema.get("locked"))
    summary_out["evolution"] = schema.get("evolution") or {}
    # R29：当前项目引用的骨架资产快照（名称/计数/是否已过期），非专家模式项目页展示
    try:
        from app.services.skeleton_service import project_skeleton_meta

        # 也只读 graph_data.schema：传 shim，别再触发 34MB 懒加载。
        summary_out["skeleton"] = project_skeleton_meta(
            db, SimpleNamespace(graph_data={"schema": schema}))
    except Exception:  # noqa: BLE001
        summary_out["skeleton"] = schema.get("skeleton") or None
    summary_out["mapping_template_hits"] = int(schema.get("mapping_template_hits") or 0)
    summary_out["mapping_templates"] = schema.get("mapping_templates") or {}
    summary_out["structure_map_calls"] = int(schema.get("structure_map_calls") or 0)
    summary_out["data_rules"] = int(schema.get("data_rules") or 0)
    try:
        from app.services import cq_coverage as _cq_coverage

        _cov = _cq_coverage.coverage_report(db, project_id, schema)
        summary_out["cq_coverage"] = {
            "total_cq": _cov.get("total_cq", 0),
            "covered_cq": _cov.get("covered_cq", 0),
            "coverage_rate": _cov.get("coverage_rate", 0.0),
            "class_linked": _cov.get("class_linked", 0),
            "class_total": _cov.get("class_total", 0),
            "uncovered_cq": len(_cov.get("uncovered_cq") or []),
        }
    except Exception:  # noqa: BLE001 —— 覆盖统计失败不影响汇总
        summary_out["cq_coverage"] = {}
    from app.infrastructure.database import CqEvaluation
    latest = (db.query(CqEvaluation.results).filter_by(project_id=project_id)
              .order_by(CqEvaluation.id.desc()).first())
    if latest:
        checks_done = [r for r in latest[0] or [] if isinstance(r, dict) and r.get("mode") == "expected_path"]
        if checks_done:
            summary_out["path_acceptance"] = {"total": len(checks_done),
                                               "passed": sum(bool(r.get("answerable")) for r in checks_done)}
    if lean:
        # 轻量汇总（2026-11-19）：详情页只消费四项计数、机检结论与发布状态；
        # 类清单 / 实例清单 / 关系明细 / 公理清单是构建结果页的数据源，
        # 这里置空保持响应形状不变（实测 5.5KB → 0.4KB）
        summary_out["schema"]["classes"] = []
        summary_out["schema"]["class_relations"] = []
        summary_out["instances"] = {"total": summary_out["instances"]["total"],
                                    "by_class": {}, "items": []}
        summary_out["instance_relations"] = []
        summary_out["axioms"]["items"] = []
    from app.services.reasoning_v2.store import load_rules
    from app.services.reasoning_v2.rules import build_schema_context, prepare_rules
    executable, _ = prepare_rules(load_rules(db, project_id), build_schema_context(schema))
    effective = []
    for rule in executable:
        meta = rule.meta or {}
        hidden = bool(meta.get("composition") or meta.get("shared_target"))
        group = ("隐性关系规则" if hidden else "数据约束" if rule.kind in
                 {"functional", "inverse_functional", "cardinality", "disjoint"} else
                 "类型继承" if rule.kind == "subclass" else "其他有效规则")
        def atom(step):
            def role(key):
                var = step.get(key, "")
                return str(rule.variables.get(var) or var) if isinstance(var, str) else str(var)
            return f"{role('s')} → {step.get('p', '')} → {role('o')}"
        basis = str(meta.get("review") or meta.get("rationale") or next(
            (ev.get("quote") or ev.get("summary") for ev in rule.evidence
             if isinstance(ev, dict) and (ev.get("quote") or ev.get("summary"))), "") or "")
        name = str(meta.get("meaning") or rule.name or rule.id).replace("快照内", "当前数据中")
        if hidden:
            from app.services.reasoning_v2.rules import composition_description
            name, _ = composition_description(rule)
            basis = ("两个不同对象关联同一目标，只能推导共同关联。" if meta.get("shared_target")
                     else "按条件中的方向逐步连接，只推导间接关联。")
        effective.append(dict(id=rule.id, name=name, group=group, basis=basis[:900],
                              premises=[atom(step) for step in rule.body if isinstance(step, dict)],
                              conclusion=atom(rule.head) if isinstance(rule.head, dict) else ""))
    summary_out["axioms"]["effective"] = effective
    return summary_out


def func_count():
    from sqlalchemy import func

    return func.count()
