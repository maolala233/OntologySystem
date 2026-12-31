# app/tasks/extract_tasks.py - extract 队列任务（docs/design/03 §7/§8，M3-4）
# Schema 抽取：读 document_chunks → extraction.extract_schema（并行+缓存）→
# 产物写 graph_data（nodes/edges 画布兼容 + "schema" 键权威 TBox）→ commit 触发
# M3-3 双写监听器自动同步行表。进度键 progress:{task_id}，取消键 cancel:extract:{task_id}。

from __future__ import annotations

import math
from contextvars import ContextVar
import time
from typing import Any, Optional

from app.tasks.celery_app import celery_app
from app.tasks.progress import finish_task_progress, set_task_progress

_CANCEL_KEY = "cancel:extract:{task_id}"


def _batch_plan(chunk_count: int, batch_size: int) -> dict:
    """批次规划（O1-B1 纯函数，便于单测）。

    chunk_limit 的语义是进度/预估粒度（一批多少切片），不再是截断上限：
    全量切片都会被处理，SSE 按 batch_no/batches_total 汇报批次进度。
    """
    size = max(1, int(batch_size or 0))
    batches = max(1, math.ceil(chunk_count / size)) if chunk_count > 0 else 0
    return {"chunks_total": chunk_count, "batch_size": size, "batches_total": batches}


def _batch_no(done: int, batch_size: int, batches_total: int) -> int:
    """done（已完成切片数）→ 当前批次号（1-based，封顶 batches_total）。"""
    if done <= 0 or batches_total <= 0:
        return 1
    return min(batches_total, (done - 1) // max(1, batch_size) + 1)


def _eta_seconds(done: int, total: int, elapsed: float) -> Optional[int]:
    """按已完成比例线性外推剩余秒数；done=0 或已全部完成时返回 None。"""
    if done <= 0 or total <= done or elapsed < 0:
        return None
    return int(elapsed / done * (total - done))


def _humanize_seconds(s: Optional[int]) -> str:
    """剩余秒数 → 人话（"约 40 秒"/"约 3 分钟"），None 返回空串。"""
    if s is None:
        return ""
    if s < 60:
        return f"约 {max(s, 1)} 秒"
    minutes = s // 60
    if minutes < 60:
        return f"约 {minutes} 分钟"
    return f"约 {minutes // 60} 小时 {minutes % 60} 分"


def _redis():
    from app.services.env_config_service import get_redis_client
    return get_redis_client(decode_responses=True)


def request_cancel(task_id: str) -> bool:
    """API 侧取消：写取消标记（worker 在 chunk 间隙检查）+ 软 revoke。"""
    r = _redis()
    r.set(_CANCEL_KEY.format(task_id=task_id), "1", ex=24 * 3600)
    return True


def is_cancelled(task_id: str) -> bool:
    r = _redis()
    if r.get(_CANCEL_KEY.format(task_id=task_id)):
        return True
    # 子任务（{主任务id}:{阶段/子键}）兜底认主任务的取消键：cancel 端点给子
    # 任务写键依赖进度快照里的 stages[].task_id，快照可能停留在子任务入场前
    # （task_id=null），漏写子键时子任务必须能从主键感知取消——否则停止只改
    # 了记账，抽取线程继续跑（2026-11-10 项目 272 inline 实测）。
    head = task_id.split(":", 1)[0]
    return bool(head != task_id and r.get(_CANCEL_KEY.format(task_id=head)))


# ---- 派发入口：优先投 Celery extract 队列；无 worker（或 broker 不可达）时进程内后台线程执行 ----
# 与 parse_tasks.dispatch_parse 同一模式：uvicorn 单进程部署（不另起 worker）下，
# 骨架/实例抽取也能直接执行，避免任务投进队列后无人消费、永远停在"已入队"。
# inline 的 task_id 形如 inline-<hex>，作为 celery task.apply 的 task_id 传入，
# 任务体内的 self.request.id 与之对齐 → 进度键/取消键/SSE 与 Celery 模式完全一致。

# worker 存活探测缓存（2026-11-18）：
# Celery 广播 ping 在 Windows 本地要 ~2.9s、active_queues 再 ~1.2s，每次「一键构建 /
# 重新构建」都同步等这两趟往返，就是按钮 loading 3~4 秒的主因。改为只查一次
# active_queues（同时证明 worker 在线 + 消费哪个队列）并缓存：健康时 15s 内直接复用，
# 不健康只缓存 2s，worker 起来后能立刻切回 Celery 模式。
_ALIVE_CACHE_TTL_OK = 15.0
_ALIVE_CACHE_TTL_MISS = 2.0
_alive_cache: tuple[float, bool] | None = None


def _extract_worker_alive(timeout: float = 1.0) -> bool:
    """探测是否有 Celery worker 在线且消费 extract 队列。

    返回 False 表示：无任何 worker / broker 不可达 / 无消费 extract 队列的 worker——
    调用方应降级为进程内执行，避免任务投进队列后无人消费。
    """
    # 本机开发与容器共用中间件时，避免构建被旧镜像的 worker 取走。
    import os

    if os.getenv("ONTOLOGY_DEV_INLINE") == "1":
        return False
    global _alive_cache
    now = time.monotonic()
    if _alive_cache is not None:
        cached_at, cached_ok = _alive_cache
        ttl = _ALIVE_CACHE_TTL_OK if cached_ok else _ALIVE_CACHE_TTL_MISS
        if now - cached_at < ttl:
            return cached_ok

    from app.core.logging import logger

    try:
        queues = celery_app.control.inspect(timeout=timeout).active_queues() or {}
        alive = any(
            any(str(q.get("name")) == "extract" for q in worker_queues)
            for worker_queues in queues.values()
        )
    except Exception as e:  # noqa: BLE001 —— broker 不可达 / 探测异常按无 worker 处理
        logger.warning(f"[extract dispatch] worker 探测失败（broker 不可达？）: {e}")
        alive = False
    _alive_cache = (now, alive)
    return alive


def _review_baseline(project_id: int) -> int:
    from sqlalchemy import func
    from app.infrastructure.database import ReviewItem, SessionLocal

    with SessionLocal() as db:
        return int(db.query(func.max(ReviewItem.id)).filter_by(project_id=project_id).scalar() or 0)


def _review_standalone(task_id, stats, baseline, model_config_id=None):
    # Pipeline subtasks use the parent's final review instead.
    if baseline is None or is_cancelled(task_id):
        return
    from app.services.auto_adjudication import run_auto_adjudication

    set_task_progress(task_id, "extracting", 99, "模型正在复核本轮结果", stats, queue="extract")
    stats["adjudication"] = run_auto_adjudication(
        stats["project_id"], level="llm", min_review_id=baseline,
        reconfirmed_axiom_ids=stats.get("reconfirmed_axiom_ids"),
        reconfirmed_merge_ids=stats.get("reconfirmed_merge_ids"),
        build_task_id=task_id if "reconfirmed_axiom_ids" in stats else None,
        include_high=True, model_config_id=model_config_id)


def _dispatch(task, args: tuple, kwargs: dict, project_id: int) -> dict:
    """通用派发：worker 存活 → Celery 入队；否则进程内后台线程同步执行。

    返回 {"mode": "celery"|"inline", "task_id": str}。
    """
    import threading
    import uuid

    from app.core.logging import logger

    kwargs = {**kwargs, "review_baseline": _review_baseline(project_id)}
    if _extract_worker_alive():
        try:
            ar = task.apply_async(args=args, kwargs=kwargs)
            return {"mode": "celery", "task_id": ar.id}
        except Exception as e:  # noqa: BLE001 —— 派发失败降级进程内
            logger.warning(f"[extract dispatch] Celery 派发失败，降级进程内执行: {e}")
    task_id = f"inline-{uuid.uuid4().hex[:12]}"
    set_task_progress(task_id, "queued", 0, "等待进程内执行", {"project_id": project_id},
                      queue="extract")

    def _worker() -> None:
        try:
            task.apply(args=args, kwargs=kwargs, task_id=task_id)
        except Exception as e:  # noqa: BLE001 —— 任务体已置 failed，兜底记录
            logger.error(f"[extract dispatch] 进程内执行 {task.name} "
                         f"project={project_id} 失败: {e}")

    threading.Thread(target=_worker, name=f"extract-inline-{project_id}",
                     daemon=True).start()
    return {"mode": "inline", "task_id": task_id}


def dispatch_schema_extraction(project_id: int,
                               document_ids: Optional[list[int]] = None,
                               chunk_limit: int = 200,
                               guidance: Optional[str] = None,
                               model_config_id: Optional[int] = None,
                               strict_config: Optional[list[dict]] = None) -> dict:
    """派发骨架抽取（03 §8）：详见 _dispatch。返回 {"mode", "task_id"}。"""
    return _dispatch(
        run_schema_extraction,
        (project_id, document_ids),
        {"chunk_limit": chunk_limit, "guidance": guidance,
         "model_config_id": model_config_id, "strict_config": strict_config},
        project_id)


def dispatch_instance_extraction(project_id: int,
                                 document_ids: Optional[list[int]] = None,
                                 strict_gate: bool = True,
                                 promote_policy: str = "review",
                                 chunk_limit: int = 200,
                                 schema_version_no: Optional[int] = None,
                                 model_config_id: Optional[int] = None) -> dict:
    """派发实例抽取（04 §4）：详见 _dispatch。返回 {"mode", "task_id"}。"""
    return _dispatch(
        run_instance_extraction,
        (project_id, document_ids, strict_gate, promote_policy),
        {"chunk_limit": chunk_limit, "schema_version_no": schema_version_no,
         "model_config_id": model_config_id},
        project_id)


def dispatch_resolution(project_id: int, scope: str = "all",
                        thresholds: Optional[dict] = None,
                        blocking: str = "pinyin") -> dict:
    """派发三层实体消解（04 §5）：详见 _dispatch。返回 {"mode", "task_id"}。"""
    return _dispatch(
        run_resolution_task,
        (project_id, scope, thresholds, blocking),
        {},
        project_id)


def dispatch_conflict_detection(project_id: int,
                                types: Optional[list[str]] = None) -> dict:
    """派发冲突检测（04 §6）：详见 _dispatch。返回 {"mode", "task_id"}。"""
    return _dispatch(
        run_conflict_detection_task,
        (project_id,),
        {"types": types},
        project_id)


def _grid_position(i: int) -> dict:
    """确定性网格布局（04 §3.1 画布兼容；6 列）。"""
    return {"x": 80 + (i % 6) * 220, "y": 80 + (i // 6) * 150}


def _auto_version(db, project_id: int, kind: str, label: str) -> Optional[int]:
    """抽取完成自动打版（04 §9 版本时机；M3-6）：MinIO/行表故障只告警不判任务失败。"""
    try:
        from app.adapters.versioning import create_version
        from app.infrastructure.database import Project

        proj = db.query(Project).filter(Project.id == project_id).first()
        if proj is None:
            return None
        ver = create_version(db, proj, kind, proj.owner_id or 0, label=label)
        db.commit()
        return ver.version_no
    except Exception as exc:  # noqa: BLE001 — 打版容错：不影响抽取产物
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        print(f"⚠️ [auto-version] project={project_id} kind={kind} 打版失败（不影响任务）: {exc}")
        return None


@celery_app.task(name="app.tasks.extract_tasks.run_schema_extraction",
                 bind=True, max_retries=0, acks_late=True,
                 soft_time_limit=6 * 3600, time_limit=6 * 3600 + 300)
def run_schema_extraction(self, project_id: int,
                          document_ids: Optional[list[int]] = None,
                          request_interval: float = 0.0,
                          chunk_limit: int = 200,
                          guidance: Optional[str] = None,
                          model_config_id: Optional[int] = None,
                          strict_config: Optional[list[dict]] = None,
                          merge_base: Optional[dict] = None,
                          evolution_changed_docs: Optional[list[int]] = None,
                          review_baseline: Optional[int] = None) -> dict:
    """Schema 阶段抽取（TBox）。失败置 failed 并上抛（需人工诊断模型配置后重跑）。

    guidance：用户注入的抽取引导（规则表单组装的纯文本），进每次切片抽取的 prompt
    并随 prompt 哈希参与缓存键；None/空 = 默认通用模式。
    strict_config：主体配置模板行（严格白名单模式），prompt 强约束 + 归并硬过滤。
    model_config_id：发起者个人选择的 model_configs 行（API 层校验后传入）。
    """
    task_id = self.request.id
    set_task_progress(task_id, "queued", 1, "任务已入队", {"project_id": project_id},
                      queue="extract")

    from sqlalchemy.orm.attributes import flag_modified

    from app.infrastructure.database import DocumentChunk, Project, SessionLocal, UploadedDocument

    def _cancel_check():
        if is_cancelled(task_id):
            raise _TaskCancelled()

    try:
        db = SessionLocal()
        try:
            # 1) 读切片（项目未删文档；document_ids 可选过滤）——O1-B1：全量读取，不再
            #    limit(chunk_limit) 静默截断；chunk_limit 只作为批次/预估粒度
            q = (db.query(DocumentChunk, UploadedDocument.filename)
                 .join(UploadedDocument, DocumentChunk.document_id == UploadedDocument.id)
                 .filter(UploadedDocument.project_id == project_id,
                         UploadedDocument.parse_status == "parsed",
                         UploadedDocument.deleted_at.is_(None))
                 .order_by(UploadedDocument.id, DocumentChunk.chunk_index))
            if document_ids:
                q = q.filter(UploadedDocument.id.in_(document_ids))
            rows = q.all()
            if not rows:
                finish_task_progress(task_id, "failed", "项目没有可用的已解析切片",
                                     stats={"project_id": project_id})
                return {"status": "failed", "reason": "no_chunks"}
            # meta 必须随行（表格感知切片的 table_header 在 meta 里）：丢失后
            # 表头语义进不了抽取 prompt、结构展开也无签名可用（2026-11-08 实测）
            chunks = [{"index": i, "text": r.text, "doc": fname,
                       "document_id": r.document_id, "chunk_no": r.chunk_index,
                       "char_start": r.char_start, "char_end": r.char_end,
                       "meta": (r.meta or {}) if isinstance(r.meta, dict) else {}}
                      for i, (r, fname) in enumerate(rows)]
            plan = _batch_plan(len(chunks), chunk_limit)
            t0 = time.monotonic()
            # 小步统计随进度键累计下发（2026-12-07）：每个小步一完成就能显示灰色
            # 结论，不再等整个阶段收尾。set_task_progress 会整体替换 stats，所以这里
            # 维护一份累计字典，之后每次上报都带上，避免被后续写入冲掉。
            acc_stats: dict = {"project_id": project_id,
                               "chunks_processed": len(chunks)}

            def _report(stage: str, pct: int, msg: str,
                        extra: Optional[dict] = None) -> None:
                if extra:
                    acc_stats.update(extra)
                set_task_progress(task_id, stage, pct, msg, dict(acc_stats),
                                  queue="extract")

            _report("extracting", 5,
                    f"读取到 {len(chunks)} 个切片，分 {plan['batches_total']} 批开始抽取",
                    dict(plan))

            # R27：映射模板种子（表头签名 → 结构映射资产；命中零 LLM）
            from app.adapters.extraction import _chunk_iter
            from app.services import mapping_templates as mtpl_service

            proj = db.query(Project).filter(Project.id == project_id).first()
            if proj is None:
                raise RuntimeError(f"项目不存在: {project_id}")
            from app.adapters.explicit_graph import ExplicitGraphs

            graphs = ExplicitGraphs()
            # 用户指定的严格抽取模板始终优先。混合资料保留原始全局序号用于溯源。
            ordinary = chunks if strict_config else graphs.consume(chunks, cancel=_cancel_check)
            prepared_for_maps = _chunk_iter(ordinary)
            seed_maps, seed_template_ids = mtpl_service.load_seed_maps(
                db, proj, prepared_for_maps)

            # 2) LLM 并行抽取（缺陷 #5/#2/#9 在 adapters/extraction 内；全量切片单次
            #    归并+跨切片缝合，保证 200+ 批次边界的类间关系不漏缝）
            from app.adapters.extraction import extract_schema

            def _progress(done: int, total: int, cache_hits: int) -> None:
                _cancel_check()
                eta_s = _eta_seconds(done, total, time.monotonic() - t0)
                eta = _humanize_seconds(eta_s)
                _report(
                    "extracting", 5 + int(50 * done / max(total, 1)),
                    f"骨架抽取中 {done}/{total}"
                    f"（批次 {_batch_no(done, plan['batch_size'], plan['batches_total'])}"
                    f"/{plan['batches_total']}）{('，剩余' + eta) if eta else ''}",
                    {"chunks_done": done, "chunks_total": total,
                     "cache_hits": cache_hits,
                     "batch_no": _batch_no(done, plan['batch_size'], plan['batches_total']),
                     "batches_total": plan['batches_total'],
                     "eta_seconds": eta_s})

            def _phase_progress(phase: str, done: int, total: int,
                                extra: Optional[dict] = None) -> None:
                """切片抽取后的子阶段进度：55–65 装配 / 65–82 结构映射。

                以前这些阶段没有回调，界面会停在“骨架抽取中 N/N”看起来像卡死。
                """
                _cancel_check()
                if phase == "assemble":
                    pct = 55 + int(10 * done / max(total, 1))
                    label = "骨架装配"
                elif phase == "structure":
                    pct = 65 + int(17 * done / max(total, 1))
                    label = "结构映射"
                else:
                    pct = 65
                    label = "骨架整理"
                msg = f"{label}中 {done}/{total}" if total > 0 else f"{label}：正在准备…"
                _report("extracting", pct, msg,
                        {"phase": phase, "phase_done": done, "phase_total": total,
                         **(extra or {})})

            def _stitch_progress(si: int, segs: int,
                                 extra: Optional[dict] = None) -> None:
                _cancel_check()
                _report(
                    "stitching", 82 + int(10 * si / max(segs, 1)),
                    f"跨切片关系缝合 {si}/{segs}" if segs > 0 else "跨切片关系缝合：正在准备…",
                    {"phase": "stitch", "stitch_segment": si,
                     "stitch_segments": segs, **(extra or {})})

            result = extract_schema(ordinary, project_id=project_id, base_uri=f"urn:onto:{project_id}",
                                    request_interval=request_interval,
                                    progress_cb=_progress, cancel_cb=_cancel_check,
                                    guidance=guidance,
                                    strict_config=strict_config,
                                    model_config_id=model_config_id,
                                    stitch_progress_cb=_stitch_progress,
                                    phase_cb=_phase_progress,
                                    structure_maps_seed=seed_maps)
            graphs.merge_schema(result)

            # 全部切片失败（如 LLM 连接中断）：不写画布，避免用空骨架覆盖已有图谱
            # 判据只看「切片抽取失败」类警告：伪个体剔除、结构映射跳过等守卫提示
            # 不是连接故障，若它们把 warnings 数量凑满会误报 all_chunks_failed
            # （2026-12-01 项目 381 实测：1 切片仅含类名实例 → 被当连接异常整段失败）
            _fail_cnt = sum(1 for _w in result.warnings if "抽取失败" in str(_w))
            if result.chunks_processed and _fail_cnt >= result.chunks_processed \
                    and not result.classes:
                finish_task_progress(
                    task_id, "failed",
                    f"全部 {result.chunks_processed} 个切片抽取失败（多为 LLM 连接异常），"
                    f"首因：{result.warnings[0][:120] if result.warnings else '未知'}",
                    stats={"project_id": project_id,
                           "chunks_processed": result.chunks_processed})
                return {"status": "failed", "reason": "all_chunks_failed",
                        "warnings": result.warnings[:10]}

            # R27：映射模板沉淀 + 列级数据规则 + issues 汇总（全部确定性，零 LLM）
            inferred_rules: list[dict] = []
            template_stats: dict = {}
            issue_stats: dict = {"issues": 0, "reviews": 0}
            issues_summary: dict = {}
            try:
                from app.adapters import candidate_guards
                from app.services import column_rules as column_rules_service
                from app.services import issue_sink

                table_headers = [h for (_i, _t, _d, h) in prepared_for_maps if h]
                result.issues.extend(
                    candidate_guards.check_unmapped_columns(
                        result.structure_maps, table_headers))
                inferred_rules = column_rules_service.infer_rules(
                    result.structure_maps, prepared_for_maps)
                result.issues.extend(
                    column_rules_service.rule_violation_issues(inferred_rules))
                if inferred_rules:
                    column_rules_service.save_rules(db, project_id, inferred_rules)
                template_stats = mtpl_service.save_maps(
                    db, proj, result.structure_maps, prepared_for_maps)
                if seed_template_ids:
                    mtpl_service.bump_hits(db, seed_template_ids)
                issue_sink.clear_issues(db, project_id, ["schema"])
                issue_stats = issue_sink.persist_issues(
                    db, project_id, task_id, "schema", result.issues)
                issues_summary = issue_sink.summarize(result.issues)
            except Exception as _r27_err:  # noqa: BLE001 —— 增强链路失败不阻断抽取
                import logging

                logging.getLogger(__name__).warning(
                    f"[extract] R27 守卫/模板/规则失败（不阻塞）: {_r27_err}")

            # R27：为对象属性补 (document_id, chunk_no) 证据锚点（证据闭合率与发布门禁用）
            for _op in result.object_properties:
                _ci = _op.get("_source_chunk_index")
                if isinstance(_ci, int) and 0 <= _ci < len(rows):
                    _chunk_row = rows[_ci][0]
                    _op["source_document_id"] = getattr(_chunk_row, "document_id", None)
                    _op["source_chunk_no"] = getattr(_chunk_row, "chunk_index", None)
            # R28：类也补同样的文档锚点——删档后「仅由该文档支撑的元素」才能被识别为
            # 待移除候选（此前只有关系带 source_document_id，类永远进不了审核）
            for _cls in result.classes:
                if _cls.get("source_document_id") is not None:
                    continue
                _ci = _cls.get("_source_chunk_index")
                if isinstance(_ci, int) and 0 <= _ci < len(rows):
                    _chunk_row = rows[_ci][0]
                    _cls["source_document_id"] = getattr(_chunk_row, "document_id", None)
                    _cls["source_chunk_no"] = getattr(_chunk_row, "chunk_index", None)

            # R28：增量骨架演化——只对变更文档抽取，再与旧骨架稳定合并
            evolution: dict | None = None
            active_doc_hashes = {str(i): sha for i, sha in db.query(
                UploadedDocument.id, UploadedDocument.sha256).filter(
                UploadedDocument.project_id == project_id,
                UploadedDocument.deleted_at.is_(None), UploadedDocument.parse_status == "parsed").all()}
            active_doc_ids = {int(i) for i in active_doc_hashes}
            if merge_base:
                from app.services.schema_evolution import (
                    merge_schema as _merge_schema,
                    persist_evolution_reviews as _persist_evo,
                )

                # 合并前基线版本（覆盖前快照，可回滚）
                try:
                    _auto_version(db, project_id, "schema", "增量演化前")
                except Exception:  # noqa: BLE001
                    pass
                incoming = {
                    "classes": result.classes,
                    "object_properties": result.object_properties,
                    "datatype_properties": result.datatype_properties,
                    "business_rules": result.business_rules,
                    "structure_maps": result.structure_maps,
                }
                merged, evolution = _merge_schema(
                    merge_base, incoming,
                    changed_doc_ids=evolution_changed_docs,
                    active_doc_ids=active_doc_ids)
                result.classes = merged.get("classes") or []
                result.object_properties = merged.get("object_properties") or []
                result.datatype_properties = merged.get("datatype_properties") or []
                result.business_rules = merged.get("business_rules") or []
                result.structure_maps = merged.get("structure_maps") or []
                try:
                    _persist_evo(db, project_id, evolution)
                except Exception:  # noqa: BLE001 —— 审核物化失败不阻断
                    pass

            # 3) 产物写 graph_data（画布兼容节点/边 + "schema" 权威 TBox 键）
            # 用 _report 带累计统计：否则写入阶段一开始就把小步结果冲掉，
            # 「保存结果」期间前面已完成的小步会集体失去灰色结论（2026-12-07）
            # 同时把「收尾后才确定」的最终口径补进去：装配/结构映射阶段上报的
            # 是过程计数（伪类/悬空关系还没剔除），到这里统一纠正成最终数字，
            # 避免小步结论在阶段结束时从 97 种关系跳成 66 种
            _stitched_pre = sum(1 for o in result.object_properties
                                if isinstance(o, dict) and o.get("_stitched"))
            _report("writing", 92, "写入画布与行表", {
                "classes": len(result.classes),
                "object_properties": len(result.object_properties),
                "structure_maps": len(result.structure_maps),
                "stitched_relations": _stitched_pre,
            })
            nodes, id_by_class = _build_nodes(result.classes, chunks, [r[0] for r in rows])
            # R28：把节点上的文档锚点回填到 schema.classes（节点带定位、schema 键此前不带；
            # 增量合并/删档检测都以 schema 元素为准，缺锚点则类永远无法进入待移除）
            _node_anchor = {str((n.get("data") or {}).get("label")): (n.get("data") or {})
                            for n in nodes}
            for _cls in result.classes:
                if _cls.get("source_document_id") is not None:
                    continue
                _nd = _node_anchor.get(str(_cls.get("label") or ""))
                if _nd and _nd.get("source_document_id") is not None:
                    _cls["source_document_id"] = _nd.get("source_document_id")
                    if _nd.get("source_chunk_no") is not None:
                        _cls["source_chunk_no"] = _nd.get("source_chunk_no")
            edges = _build_edges(result.object_properties, id_by_class, result.classes)
            gd = dict(proj.graph_data) if isinstance(proj.graph_data, dict) else {}
            if merge_base:
                # 增量模式：保留旧类节点（锚点/位置）与全部 ABox 实例节点/边
                def _is_cls_node(node: dict) -> bool:
                    return str((node.get("data") or {}).get("type")) in ("owl:Class", "Class")

                old_nodes = list(gd.get("nodes") or [])
                old_edges = list(gd.get("edges") or [])
                old_class_by_label = {
                    str((n.get("data") or {}).get("label")): n
                    for n in old_nodes if _is_cls_node(n)}
                merged_nodes = []
                for node in nodes:
                    label = str((node.get("data") or {}).get("label"))
                    merged_nodes.append(old_class_by_label.get(label) or node)
                class_node_ids = {str(n.get("id")) for n in merged_nodes}
                inst_nodes = [n for n in old_nodes if not _is_cls_node(n)]
                inst_edges = [e for e in old_edges
                              if str(e.get("source")) not in class_node_ids
                              and str(e.get("target")) not in class_node_ids]
                nodes = merged_nodes + inst_nodes
                edges = edges + inst_edges
            gd["nodes"] = nodes
            gd["edges"] = edges
            schema_meta = {}
            if isinstance(merge_base, dict):
                for key in ("locked", "imported", "imported_at", "lock_source"):
                    if key in merge_base:
                        schema_meta[key] = merge_base[key]
            _old_schema = gd.get("schema") if isinstance(gd.get("schema"), dict) else None
            _new_schema = {
                **schema_meta,
                "classes": result.classes,
                "object_properties": result.object_properties,
                "datatype_properties": result.datatype_properties,
                # 语义采集表·规则层（29 句话方法论：规则/约束/流程的文档证据清单）
                "business_rules": result.business_rules,
                # 结构映射（表格/条款 → 行主体 + 列→关系/属性；实例阶段确定性展开用）
                "structure_maps": result.structure_maps,
                "explicit_graph": bool(graphs.records or (merge_base or {}).get("explicit_graph")),
                "layered_graph": bool(graphs.records or (merge_base or {}).get("layered_graph")),
                # R27：确定性守卫汇总 + 映射模板/数据规则计数（详细内容在 pipeline_issues/data_rules 表）
                "issues_summary": issues_summary,
                "mapping_templates": template_stats,
                "mapping_template_hits": len(seed_template_ids),
                "structure_map_calls": result.structure_map_calls,
                "data_rules": len(inferred_rules),
                # R28：增量演化报告 + 贡献文档集合（删除检测依据）
                "evolution": evolution,
                "source_document_ids": sorted(active_doc_ids),
                "source_document_hashes": active_doc_hashes,
                "task_id": task_id,
                "extracted_at": int(time.time()),
            }
            if _old_schema and not merge_base:
                # 全量重建会重写 schema；已申报公理（审核资产）按类/关系名保留，不能丢失
                try:
                    from app.core.logging import logger
                    from app.services.axiom_store import carry_over_axioms

                    _carried = carry_over_axioms(
                        _old_schema, _new_schema, records=(gd.get("data") or {}).get("axiom_records"))
                    if _carried.get("op_axioms") or _carried.get("class_axioms"):
                        logger.info(f"[extract] 重建保留公理 project={project_id}: {_carried}")
                except Exception as _carry_err:  # noqa: BLE001 —— 保留失败不阻断抽取
                    from app.core.logging import logger
                    logger.warning(f"[extract] 保留公理失败 project={project_id}: {_carry_err}")
            gd.pop("raw_extraction", None)
            gd["schema"] = _new_schema
            proj.graph_data = gd
            db.info["require_graph_rows"] = True
            flag_modified(proj, "graph_data")  # 就地改 JSON 列必须显式标记
            db.commit()  # 触发 graph-rows 监听器 → entities/relations 双写
            version_no = _auto_version(db, project_id, "schema", "Schema 抽取")
            # O1-B2：抽取完成自动出 TBox 机检报告（环/悬空 error，命名/层级 warning）
            from app.adapters.schema_checks import run_schema_checks
            checks = run_schema_checks({"classes": result.classes,
                                        "object_properties": result.object_properties})
            # 缝合条数以最终保留下来的关系为准：result.stitched_relations 是缝合调用
            # 当时新增的计数，后续守卫可能再剔除一些，直接展示会出现「步骤说 33 条、
            # 点开明细只有 12 条」的口径差。
            _stitched_final = sum(1 for o in result.object_properties
                                  if isinstance(o, dict) and o.get("_stitched"))
            stats = {"project_id": project_id,
                     "classes": len(result.classes),
                     "object_properties": len(result.object_properties),
                     "same_type_predicates": sum(bool(op.get("domain")) and op["domain"] == op.get("range")
                                                 for op in result.object_properties),
                     "datatype_properties": len(result.datatype_properties),
                     "chunks_processed": result.chunks_processed,
                     "failed_chunks": result.failed_chunks,
                     "failure_reasons": [w for w in result.warnings if "抽取失败" in str(w)][:5],
                     "cache_hits": result.cache_hits,
                     "stitched_relations": _stitched_final,
                     "stitch_segments": result.stitch_segments,
                     "consumed_parents": result.consumed_parents,
                     "pruned_classes": result.pruned_classes,
                     "assembled_parents": result.assembled_parents,
                     "business_rules": len(result.business_rules),
                     "structure_maps": len(result.structure_maps),
                     "structure_map_calls": result.structure_map_calls,
                     "mapping_template_hits": len(seed_template_ids),
                     "mapping_templates": template_stats,
                     "data_rules": len(inferred_rules),
                     "issues": issue_stats,
                     "issues_summary": issues_summary,
                     "strict_filtered": result.strict_filtered,
                     "evolution": evolution,
                     "source_document_ids": sorted(active_doc_ids),
                     "version_no": version_no,
                     "schema_checks": checks.summary(),
                     "explicit_graph": graphs.stats(),
                     "warnings": result.warnings[:10]}
            _stitch_count = _stitched_final
            stitch_note = (f"（含跨段落缝合 {_stitch_count} 条/{result.stitch_segments} 段）"
                           if _stitch_count else "")
            assemble_bits = []
            if result.consumed_parents or result.assembled_parents:
                assemble_bits.append(
                    f"层次组装 {result.consumed_parents + result.assembled_parents} 条")
            if result.pruned_classes:
                assemble_bits.append(f"清理伪类 {result.pruned_classes} 个")
            if result.business_rules:
                assemble_bits.append(f"采集业务规则 {len(result.business_rules)} 条")
            if result.structure_maps:
                assemble_bits.append(f"结构映射 {len(result.structure_maps)} 套")
            assemble_note = (f"（{'，'.join(assemble_bits)}）" if assemble_bits else "")
            check_note = ""
            if checks.error_count or checks.warning_count:
                check_note = (f"；机检发现 {checks.error_count} 个结构问题 / "
                              f"{checks.warning_count} 条建议")
            _review_standalone(task_id, stats, review_baseline, model_config_id)
            finish_task_progress(task_id, "completed",
                                 f"骨架抽取完成：{len(result.classes)} 类 / "
                                 f"{len(result.object_properties)} 关系{stitch_note}"
                                 f"{assemble_note}{check_note}",
                                 stats=stats)
            # QA 类锚定索引：骨架更新即重建（失败不阻塞抽取结果）
            try:
                from app.adapters.tbox_index import sync_tbox_index
                from app.services.pipeline_profiler import profile_metric

                _t_idx = time.perf_counter()
                try:
                    sync_tbox_index(project_id, gd)
                finally:
                    profile_metric("tbox_index_seconds",
                                   round(time.perf_counter() - _t_idx, 6))
            except Exception:  # noqa: BLE001
                pass
            # O5-B27：抽取完成回调追加首轮诊断（后台线程，不阻塞任务返回）
            try:
                from app.services.copilot_diagnosis import schedule_first_diagnosis
                schedule_first_diagnosis(project_id, trigger="schema_extract")
            except Exception:  # noqa: BLE001 —— 诊断调度失败不影响抽取结果
                pass
            return {"status": "completed", **stats}
        finally:
            db.close()
    except _TaskCancelled:
        finish_task_progress(task_id, "cancelled", "用户取消", stats={"project_id": project_id})
        return {"status": "cancelled"}
    except Exception as e:  # noqa: BLE001
        # 取消优先：LLM 调用刚超时/失败返回时可能已收到取消键——此时按取消收场，
        # 不得再以 failed 覆盖 cancel 端点已写的"已停止"终态（2026-11-06 实测覆盖）
        if is_cancelled(task_id):
            finish_task_progress(task_id, "cancelled", "用户取消",
                                 stats={"project_id": project_id})
            return {"status": "cancelled"}
        finish_task_progress(task_id, "failed", str(e)[:300], stats={"project_id": project_id})
        raise


class _TaskCancelled(Exception):
    """用户取消（cancel:extract 键触发）。"""


def _load_chunks(db, project_id: int, document_ids=None):
    """项目未删文档的全部切片（document_ids 可选过滤），按文档+序号稳定排序。

    O1-B1：废除 chunk_limit 截断——超长项目（500+ 切片）必须完整抽取。
    """
    from app.infrastructure.database import DocumentChunk, UploadedDocument

    q = (db.query(DocumentChunk, UploadedDocument.filename)
         .join(UploadedDocument, DocumentChunk.document_id == UploadedDocument.id)
         .filter(UploadedDocument.project_id == project_id,
                 UploadedDocument.parse_status == "parsed",
                 UploadedDocument.deleted_at.is_(None))
         .order_by(UploadedDocument.id, DocumentChunk.chunk_index))
    if document_ids:
        q = q.filter(UploadedDocument.id.in_(document_ids))
    return q.all()


def _tbox_from_graph(gd: dict) -> dict:
    """graph_data["schema"] → extract_instances 的 tbox_summary（04 §4.1）。"""
    schema = gd.get("schema") if isinstance(gd, dict) else None
    if not isinstance(schema, dict) or not schema.get("classes"):
        return {}
    classes = {}
    class_props = {}
    class_parents = {}
    class_definitions = {}
    # schema 级 datatype_properties 挂到类：UI 类面板属性即来源于此（domains 引用类 id），
    # 实例抽取 prompt 的【各类属性清单】必须与 UI 同源，否则模型只能自行发明属性名
    dtype_by_cls_id: dict[str, list[dict]] = {}
    for dp in schema.get("datatype_properties") or []:
        # 两套键约定：画布创建用 label，schema 抽取（M3 契约）用 name
        name = str((dp or {}).get("label") or (dp or {}).get("name") or "").strip()
        if not name:
            continue
        item = {"name": name,
                "data_type": str((dp or {}).get("data_type") or "string"),
                "description": str((dp or {}).get("description") or "")}
        for d in (dp or {}).get("domains") or []:
            dtype_by_cls_id.setdefault(str(d), []).append(item)
    for c in schema.get("classes") or []:
        label = str((c or {}).get("label") or "").strip()
        if not label:
            continue
        classes[label] = list((c or {}).get("aliases") or [])
        parents = []
        for p in ((c or {}).get("parent_classes") or []):
            if str(p or "").strip():
                parents.append(str(p).strip())
        for key in ("parent", "sub_class_of"):
            p = str((c or {}).get(key) or "").strip()
            if p and p not in parents:
                parents.append(p)
        if parents:
            class_parents[label] = parents
        definition = str((c or {}).get("definition") or "").strip()
        if definition:
            class_definitions[label] = definition[:160]
        props = []
        for p in (c or {}).get("properties") or []:
            if not str((p or {}).get("name") or "").strip():
                continue
            entry = {"name": str((p or {}).get("name") or "").strip(),
                     "data_type": str((p or {}).get("data_type") or "string"),
                     "description": str((p or {}).get("description") or "")}
            # 约束字段透传（实例 prompt 显示枚举/必填/数量）
            for k in ("enum_values", "required", "min_occurs", "max_occurs"):
                if (p or {}).get(k) not in (None, [], {}):
                    entry[k] = p[k]
            props.append(entry)
        props += dtype_by_cls_id.get(str((c or {}).get("id") or ""), [])
        # 按 name 去重（类内 properties 与 schema 级可能重复声明）
        seen_names: set[str] = set()
        uniq = []
        for p in props:
            if p["name"] not in seen_names:
                seen_names.add(p["name"])
                uniq.append(p)
        if uniq:
            class_props[label] = uniq
    # 类属性继承：子类实例可写父类声明的属性（subclass_of 语义）。
    # class_props 先收集各类自有属性，再沿 parent_classes 递归合并（子类同名覆盖）。
    _own_props = {k: list(v) for k, v in class_props.items()}

    def _effective_props(label: str, stack: set[str]) -> list[dict]:
        if label in stack:
            return []
        stack = stack | {label}
        merged: dict[str, dict] = {}
        for parent in class_parents.get(label, []):
            for prop in _effective_props(parent, stack):
                merged[str(prop.get("name"))] = prop
        for prop in _own_props.get(label, []):
            merged[str(prop.get("name"))] = prop
        return list(merged.values())

    for label in list(classes):
        effective = _effective_props(label, set())
        if effective:
            class_props[label] = effective

    ops = {}
    for op in schema.get("object_properties") or []:
        label = str((op or {}).get("label") or "").strip()
        if label:
            ops[label] = {"domain": op.get("domain"), "range": op.get("range")}
    # 未挂靠任何类的 schema 级属性 → 属性建议（类未声明属性时实例抽取可用，
    # 解决"服务细项详情抽不出"：细项声明存在但没归属，模型被键名白名单捆死）
    suggested = [str((dp or {}).get("label") or (dp or {}).get("name") or "").strip()
                 for dp in schema.get("datatype_properties") or []
                 if str((dp or {}).get("label") or (dp or {}).get("name") or "").strip()
                 and not (dp or {}).get("domains")]
    from app.adapters.object_identity import policies
    return {"identity_policies": policies(schema), "classes": classes, "object_properties": ops, "class_properties": class_props,
            "explicit_graph": bool(schema.get("explicit_graph")),
            "layered_graph": bool(schema.get("layered_graph")),
            "class_parents": class_parents, "class_definitions": class_definitions,
            "suggested_properties": suggested[:40]}


@celery_app.task(name="app.tasks.extract_tasks.run_instance_extraction",
                 bind=True, max_retries=0, acks_late=True,
                 soft_time_limit=6 * 3600, time_limit=6 * 3600 + 300)
def run_instance_extraction(self, project_id: int,
                            document_ids: Optional[list[int]] = None,
                            strict_gate: bool = True,
                            promote_policy: str = "review",
                            request_interval: float = 0.0,
                            chunk_limit: int = 200,
                            schema_version_no: Optional[int] = None,
                            model_config_id: Optional[int] = None,
                            review_baseline: Optional[int] = None) -> dict:
    """Instance 阶段抽取（ABox，04 §4）：读切片+TBox → extract_instances（严格闸门）
    → ABox 节点/边并入 graph_data → 行表双写 → 违例物化 review_items。
    schema_version_no 非空时基于该历史框架版本快照抽取（框架复用），否则用当前画布骨架。
    model_config_id：发起者个人选择的 model_configs 行（API 层校验后传入）。"""
    task_id = self.request.id
    set_task_progress(task_id, "queued", 1, "任务已入队", {"project_id": project_id},
                      queue="extract")

    from sqlalchemy.orm.attributes import flag_modified

    from app.infrastructure.database import Project, SessionLocal

    def _cancel_check():
        if is_cancelled(task_id):
            raise _TaskCancelled()

    try:
        db = SessionLocal()
        try:
            raw_sources = _source_versions(db, project_id)
            rows = _load_chunks(db, project_id, document_ids)
            if not rows:
                finish_task_progress(task_id, "failed", "项目没有可用的已解析切片",
                                     stats={"project_id": project_id})
                return {"status": "failed", "reason": "no_chunks"}
            chunks = [{"index": i, "text": r.text, "doc": fname,
                       "document_id": r.document_id, "chunk_no": r.chunk_index,
                       "char_start": r.char_start, "char_end": r.char_end,
                       "meta": (r.meta or {}) if isinstance(r.meta, dict) else {}}
                      for i, (r, fname) in enumerate(rows)]

            proj = db.query(Project).filter(Project.id == project_id).first()
            if proj is None:
                raise RuntimeError(f"项目不存在: {project_id}")
            gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
            tbox = _tbox_from_graph(gd)
            source_gd = gd  # B7：反向属性从抽取所用框架的 schema 读取（版本快照时随快照）
            schema_source = "当前画布框架"
            if schema_version_no is not None:
                from app.adapters.versioning import load_graph_for
                from app.infrastructure.database import OntologyVersion
                ver = (db.query(OntologyVersion)
                       .filter(OntologyVersion.project_id == project_id,
                               OntologyVersion.version_no == schema_version_no)
                       .first())
                if ver is None:
                    finish_task_progress(task_id, "failed",
                                         f"框架版本不存在: v{schema_version_no}",
                                         stats={"project_id": project_id})
                    return {"status": "failed", "reason": "schema_version_not_found"}
                snap_gd = load_graph_for(db, proj, ver)
                snap_tbox = _tbox_from_graph(snap_gd) if snap_gd else {}
                if not snap_tbox:
                    finish_task_progress(task_id, "failed",
                                         f"版本 v{schema_version_no} 快照中没有可用框架",
                                         stats={"project_id": project_id})
                    return {"status": "failed", "reason": "schema_snapshot_empty"}
                tbox = snap_tbox
                source_gd = snap_gd if isinstance(snap_gd, dict) else {}
                schema_source = f"版本 v{schema_version_no} 快照框架"
            if not tbox:
                finish_task_progress(task_id, "failed",
                                     "项目没有骨架（schema），请先完成骨架抽取或指定框架版本",
                                     stats={"project_id": project_id})
                return {"status": "failed", "reason": "no_schema"}
            plan = _batch_plan(len(chunks), chunk_limit)
            t0 = time.monotonic()
            # 同语义提炼：小步统计累计上报，小步完成即可展示灰色结论（2026-12-07）
            acc_stats: dict = {"project_id": project_id,
                               "chunks_processed": len(chunks),
                               "schema_version_no": schema_version_no}

            def _report(stage: str, pct: int, msg: str,
                        extra: Optional[dict] = None) -> None:
                if extra:
                    acc_stats.update(extra)
                set_task_progress(task_id, stage, pct, msg, dict(acc_stats),
                                  queue="extract")

            _report("extracting", 5,
                    f"读取到 {len(chunks)} 个切片，分 {plan['batches_total']} 批开始实例抽取（{schema_source}）",
                    dict(plan))

            from app.adapters.extraction import ExtractedEntity, ExtractedRelation, extract_instances

            def _progress(done: int, total: int, cache_hits: int) -> None:
                _cancel_check()
                eta_s = _eta_seconds(done, total, time.monotonic() - t0)
                eta = _humanize_seconds(eta_s)
                _report(
                    "extracting", 5 + int(75 * done / max(total, 1)),
                    f"实例抽取中 {done}/{total}"
                    f"（批次 {_batch_no(done, plan['batch_size'], plan['batches_total'])}"
                    f"/{plan['batches_total']}）{('，剩余' + eta) if eta else ''}",
                    {"chunks_done": done, "chunks_total": total,
                     "cache_hits": cache_hits,
                     "batch_no": _batch_no(done, plan['batch_size'], plan['batches_total']),
                     "batches_total": plan['batches_total'],
                     "eta_seconds": eta_s})

            def _phase_progress(phase: str, done: int, total: int,
                                extra: Optional[dict] = None) -> None:
                """批次抽取之后的安静期（2026-11-16）：coref 逐切片报 x/y，
                闸门/结构整理报一次——否则最后一片就显示「16/16」，看起来像卡死。"""
                _cancel_check()
                if phase == "coref":
                    pct = 80 + int(4 * done / max(total, 1))
                    msg = (f"指代消解 {done}/{total}"
                           if total else "指代消解：正在准备…")
                else:
                    pct = 84
                    msg = "整理抽取结果…"
                _report(phase, pct, msg,
                        {"phase": phase, "phase_done": done, "phase_total": total})

            from app.core.config import settings as app_settings

            # 结构映射在 LLM 调用前先取出：映射命中的切片跳过 LLM 实例抽取
            # （349 双通道根除——展开是这些切片实体的唯一来源）
            source_schema_pre = (source_gd or {}).get("schema") if isinstance(source_gd, dict) \
                else None
            _maps_pre = (source_schema_pre or {}).get("structure_maps") \
                if isinstance(source_schema_pre, dict) else None

            from app.adapters.explicit_graph import ExplicitGraphs

            graphs = ExplicitGraphs()
            ordinary = graphs.consume(chunks, tbox=tbox, cancel=_cancel_check)
            from app.adapters.narrative import prose
            from app.services.cq_service import repair_questions

            questions = repair_questions(db, project_id) if prose(ordinary) else []
            result = extract_instances(
                ordinary, tbox, project_id=project_id, base_uri=f"urn:onto:{project_id}",
                strict_gate=strict_gate, promote_policy=promote_policy,
                request_interval=request_interval,
                progress_cb=_progress, cancel_cb=_cancel_check,
                phase_cb=_phase_progress,
                model_config_id=model_config_id,
                coref_enabled=False,  # 原文指代随抽取处理，简称与身份仅在同义收敛判断
                pattern_enabled=bool(app_settings.PATTERN_LAYER_ENABLED),
                structure_maps=_maps_pre, questions=questions)

            # 结构化切片确定性展开（外部 get_* 登记表模式）：表格/条款按结构映射
            # 逐行实例化 + 登记表去重 + 引用列→关系边。零 LLM：模型故障时结构化
            # 数据仍可产出；与 LLM 结果按（规范名,类）合并，LLM 版本优先。
            expansion_stats: dict | None = None
            source_schema = (source_gd or {}).get("schema") if isinstance(source_gd, dict) \
                else None
            _maps = (source_schema or {}).get("structure_maps") \
                if isinstance(source_schema, dict) else None
            if _maps:
                try:
                    from app.adapters.extraction import normalize_label as _nl
                    from app.adapters.structure_expand import (
                        expand_all, registry_entities, registry_relations,
                    )

                    registry, exp_stats = expand_all(ordinary, _maps)
                    # 键 → 规范标签：LLM 已抽到的键以 LLM 版本为准，展开边端点改写其标签
                    canon: dict[tuple[str, str], str] = {}
                    for e in result.entities:
                        canon[(_nl(e.label), _nl(e.class_label))] = e.label
                    llm_keys = set(canon)
                    added_e = added_r = 0
                    added_labels: list[str] = []
                    for ent in registry_entities(registry):
                        k = (_nl(ent["label"]), _nl(ent["class_label"]))
                        if k in llm_keys:
                            continue
                        # 伪个体防御：structure_expand 已放行"指定主体列常量值=类名"
                        # 的规范个体（366 贷款申请），此处不再重复拦截，否则放行的
                        # 个体在这里二次被吞
                        result.entities.append(ExtractedEntity(
                            label=ent["label"], class_label=ent["class_label"],
                            props=ent["props"], confidence=ent["confidence"],
                            evidence=ent["evidence"],
                            chunk_index=int(ent.get("chunk_index") or 0),
                            locator=ent.get("_locator")))
                        canon[k] = ent["label"]
                        llm_keys.add(k)
                        added_e += 1
                        if len(added_labels) < 2000:
                            added_labels.append(str(ent["label"]))
                    rel_seen = {(_nl(r.subject_label), _nl(r.predicate),
                                 _nl(r.object_label)) for r in result.relations}
                    for rel in registry_relations(registry):
                        sk = (_nl(rel["subject_label"]), _nl(rel["class_label"] or ""))                             if False else None
                        s_lbl = canon.get((_nl(rel["subject_label"]), ""), rel["subject_label"])
                        o_lbl = canon.get((_nl(rel["object_label"]), ""), rel["object_label"])
                        key = (_nl(rel["subject_label"]), _nl(rel["predicate"]), _nl(rel["object_label"]))
                        if key in rel_seen:
                            continue
                        rel_seen.add(key)
                        result.relations.append(ExtractedRelation(
                            subject_label=s_lbl, predicate=rel["predicate"],
                            object_label=o_lbl, confidence=rel["confidence"],
                            evidence=rel["evidence"],
                            chunk_index=int(rel.get("chunk_index") or 0),
                            locator=rel.get("_locator")))
                        added_r += 1
                    expansion_stats = {**exp_stats, "entities_added": added_e,
                                       "relations_added": added_r,
                                       "entity_labels": added_labels,
                                       "maps": len(_maps)}
                except Exception as e:  # noqa: BLE001 —— 展开失败不影响 LLM 通道
                    expansion_stats = {"error": str(e)[:200]}

            # inverse_of 是推理声明，不把反向推论写作有原文依据的事实。
            inverse_added = 0

            # O3-B15 抽取定向修复：闸门违例率超阈值 → 违例最重 chunk 带反馈重抽回并
            repair_stats: dict | None = None
            try:
                from app.services.extraction_repair import targeted_repair

                _passed = len(result.entities) + len(result.relations)
                if _passed + len(result.gate_violations) > 0 and result.gate_violations:
                    def _reextract(idx: int, chunk_text: str, feedback: str) -> list[dict]:
                        _doc = chunks[idx].get("doc") if 0 <= idx < len(chunks) else ""
                        _r = extract_instances(
                            [{"index": idx, "text": chunk_text, "doc": _doc}], tbox,
                            project_id=project_id, base_uri=f"urn:onto:{project_id}", strict_gate=strict_gate,
                            promote_policy=promote_policy,
                            model_config_id=model_config_id)
                        return ([e.model_dump() for e in _r.entities]
                                + [r.model_dump() for r in _r.relations])

                    repair_stats = targeted_repair(chunks, result.gate_violations,
                                                   reextract_fn=_reextract,
                                                   passed_count=_passed)
                    for item in repair_stats.get("recovered_entities") or []:
                        if not isinstance(item, dict):
                            continue
                        item.pop("_repaired", None)
                        item.pop("_repaired_chunk", None)
                        try:
                            if "predicate" in item:
                                result.relations.append(ExtractedRelation(**item))
                            elif item.get("label"):
                                result.entities.append(ExtractedEntity(**item))
                        except Exception:  # noqa: BLE001 —— 单条修复产物不合规即丢弃
                            continue
            except Exception as _rep_err:  # noqa: BLE001 —— 修复失败不阻塞抽取
                repair_stats = {"error": str(_rep_err)[:200]}

            # 实例名质量守卫（平台级，2026-12-05）：表格「序号/行号」或被当实例名的
            # 布尔/状态取值（是/否）会在任何项目复现（386 业务系统、368/379 接口字段）。
            # 规则：有名称属性（字段名/名称…）→ 改用名称并合并；无名称、同类有命名
            # 实例且数字连续 → 判行号噪音剔除；整类都是数字（产品码/校验码）→ 保留。
            try:
                from app.services.instance_quality import (
                    clean_sequence_instances, rewrite_relations,
                )

                result.entities, _iq = clean_sequence_instances(result.entities)
                _remaining = {str(getattr(e, "label", "") or "") for e in result.entities}
                result.relations, _irq = rewrite_relations(
                    result.relations, _iq.get("renames") or {},
                    _iq.get("removed_labels") or set(), _remaining)
                if _iq.get("renamed") or _iq.get("removed") or _irq.get("dropped"):
                    result.warnings.append(
                        f"实例名质量守卫：序号/取值改名称 {_iq.get('renamed', 0)} 条、"
                        f"过滤噪音实例 {_iq.get('removed', 0)} 条、"
                        f"合并重复 {_iq.get('deduped', 0)} 条、"
                        f"清理悬空边 {_irq.get('dropped', 0)} 条")
            except Exception as _iq_err:  # noqa: BLE001 —— 守卫失败不阻塞抽取
                result.warnings.append(f"实例名质量守卫执行失败（已跳过）：{_iq_err}")

            graphs.merge_instances(result)

            # 全部切片失败（如 LLM 连接中断）：不写画布，避免用空实例覆盖已有图谱
            # 判据同 schema：只数「抽取失败」警告，守卫提示（伪个体剔除等）不算连接故障
            _inst_fail = sum(1 for _w in result.warnings if "抽取失败" in str(_w))
            if result.chunks_processed and _inst_fail >= result.chunks_processed \
                    and not result.entities:
                finish_task_progress(
                    task_id, "failed",
                    f"全部 {result.chunks_processed} 个切片抽取失败（多为 LLM 连接异常），"
                    f"首因：{result.warnings[0][:120] if result.warnings else '未知'}",
                    stats={"project_id": project_id,
                           "chunks_processed": result.chunks_processed})
                return {"status": "failed", "reason": "all_chunks_failed",
                        "warnings": result.warnings[:10]}

            # R27：实例期 issues（证据缺口/孤儿关系/属性不一致/列规则违例）落库
            from app.adapters.candidate_guards import check_orphan_relations as _check_orphan
            from app.services import issue_sink as _issue_sink

            from app.adapters.extraction import consolidate_prose_relations
            before = len(result.relations)
            result.relations = consolidate_prose_relations(result.relations, result.entities)
            result.narrative_stats["duplicate_predicates"] = before - len(result.relations)

            # 展开/修复合并后的最终关系再查一次端点完整性（issue_sink 内部去重）
            result.issues.extend(_check_orphan(result.relations,
                                               [e.label for e in result.entities]))
            _issue_sink.clear_issues(db, project_id, ["instances"])
            inst_issue_stats = _issue_sink.persist_issues(
                db, project_id, task_id, "instances", result.issues)
            inst_issue_summary = _issue_sink.summarize(result.issues)

            # R27：实例归位到最具体子类（「告警中心」不再挂在父类「运维系统」上）
            retyped_instances = 0
            try:
                retyped_instances = _retype_instances_to_specific_class(
                    result.entities, source_schema)
            except Exception:  # noqa: BLE001 —— 归位失败不影响抽取
                pass

            # ABox 节点/边并入画布（幂等：实例节点全量替换，类节点保留）
            # 落库前把最终统计补进进度键：抽取小步（80%）和整理归属小步（85%）
            # 到这里就都完成了，灰色结论可以直接展示（2026-12-07）
            _report("extracting", 85, "整理抽取结果与来源",
                    {"instances": len(result.entities),
                     "relations": len(result.relations),
                     "expansion": expansion_stats})
            inst_nodes, label_ids, by_label = _build_instance_nodes(result.entities, chunks, [r[0] for r in rows])
            edge_stats = {}
            inst_edges = _build_instance_edges(result.relations, by_label, chunks,
                                                [r[0] for r in rows], stats=edge_stats)
            _cancel_check()
            proj = db.query(Project).filter(Project.id == project_id).first()
            if proj is None:
                raise RuntimeError(f"项目不存在: {project_id}")
            gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
            from app.services.graph_rows import CLASS_TYPES

            old_nodes = gd.get("nodes") or []
            class_nodes = [n for n in old_nodes
                           if (n.get("data") or {}).get("type") in CLASS_TYPES]
            class_ids = {str(n.get("id")) for n in class_nodes}
            all_old_edges = gd.get("edges") or []
            old_edges = [e for e in all_old_edges
                         if str(e.get("source")) in class_ids
                         and str(e.get("target")) in class_ids]  # 旧实例边随重建丢弃
            # R27：单子类链收敛（父类零实例且非表格主体 → 并入唯一子类）
            collapse_stats = {"collapsed": []}
            try:
                _inst_counts: dict[str, int] = {}
                for _e in result.entities:
                    _inst_counts[_e.class_label] = _inst_counts.get(_e.class_label, 0) + 1
                _table_subjects = {str(m.get("subject_class")) for m in
                                   ((source_schema or {}).get("structure_maps") or [])
                                   if isinstance(m, dict) and m.get("subject_class")}
                if not (getattr(proj, "schema_locked", False) or (source_schema or {}).get("locked")):
                    collapse_stats = _collapse_single_child_chains(
                        source_schema, _inst_counts, _table_subjects,
                        class_nodes, old_edges)
            except Exception:  # noqa: BLE001 —— 收敛失败不阻塞
                pass
            # steward 优先：人工编辑/新增的实例与关系、已批准的合并决策不因重抽丢失
            inst_nodes, inst_edges = _preserve_human_decisions(
                db, project_id, old_nodes, all_old_edges, inst_nodes, inst_edges,
                by_label, label_ids, class_nodes, restore_merges=False)
            from uuid import uuid4
            raw_key = "原始抽取-" + uuid4().hex
            gd.pop("identity_candidates", None)
            gd.pop("identity_discovery", None)
            if isinstance(source_schema, dict):
                gd["schema"] = source_schema
            signature = None
            if strict_gate and promote_policy == "review" and schema_version_no is None:
                try:
                    signature = _extraction_signature(db, proj, gd, model_config_id)
                except Exception as exc:
                    from app.core.logging import logger
                    logger.warning("抽取复用标识未生成 project=%s reason=%s", project_id, type(exc).__name__)
            gd["raw_extraction"] = {
                "signature": signature,
                "key": raw_key, "sources": raw_sources, "partial": bool(document_ids),
                "missing": edge_stats.get("missing_endpoints", 0),
                "missing_evidence": result.missing_evidence_count,
                "failed_chunks": result.failed_chunks,
                "recovered": graphs.recovered[:50], "recovered_count": len(graphs.recovered),
                "state": "raw",
                "approved": [[*key, *target] for key, target in _prior_merge_map(db, project_id).items()],
            }
            gd["narrative_stats"] = dict(result.narrative_stats or {})
            gd["nodes"] = class_nodes + inst_nodes
            gd["edges"] = old_edges + inst_edges + _build_type_edges(
                {(n["id"], n["data"]["class_label"]): n["id"] for n in inst_nodes
                 if (n.get("data") or {}).get("class_label")}, class_nodes)
            gd.pop("fact_audit", None)
            gd.pop("retired_estimates", None)
            _compact_graph_payload(gd)
            _cancel_check()
            _report("writing", 97, "保存原始实体、关系和来源快照…", {"phase": "write"})
            proj.graph_data = gd
            db.info["require_graph_rows"] = True
            flag_modified(proj, "graph_data")

            # 违例物化 review_items（04 §4.1/03 §8：promote/低置信/缺证据，各类型限额）
            review_created = _materialize_gate_reviews(
                db, project_id, result,
                existing_classes=list((tbox.get("classes") or {}).keys()),
                existing_predicates=list((tbox.get("object_properties") or {}).keys()))
            db.commit()  # 触发 graph-rows 监听器 → entities/relations 双写
            version_no = _auto_version(db, project_id, "full", raw_key)
            if version_no is None:
                result.warnings.append("原始版本快照保存失败，融合后无法从快照重跑")

            # O3-B13/B12 收尾钩子（全部非阻塞）：漂移物化审核项 + CQ 自动评测
            drift_count = 0
            cq_eval_id = None
            try:
                import logging

                from app.infrastructure.database import CompetencyQuestion
                from app.services.cq_service import evaluate_cqs
                from app.services.impact_service import materialize_drift_reviews

                drift_count = len(materialize_drift_reviews(db, project_id, gd))
                cq_rows = db.query(CompetencyQuestion).filter(
                    CompetencyQuestion.project_id == project_id,
                    CompetencyQuestion.enabled.is_(True)).all()
                if cq_rows and not task_id.endswith(":instances"):
                    _eval = evaluate_cqs(db, project_id, trigger="auto_post_extract",
                                         created_by=None)
                    cq_eval_id = _eval.id if _eval is not None else None
                db.commit()
            except Exception as _hook_err:  # noqa: BLE001
                db.rollback()
                logging.getLogger(__name__).warning(
                    f"[extract] O3 收尾钩子失败（不阻塞）: {_hook_err}")

            stats = {"project_id": project_id,
                     "instances": len(inst_nodes),
                     "raw_snapshot_saved": version_no is not None,
                     "relations": len(inst_edges),
                     "discarded_count": result.discarded_count,
                     "promote_count": result.promote_count,
                     "missing_evidence_count": result.missing_evidence_count,
                     "low_confidence_count": result.low_confidence_count,
                     "chunks_processed": result.chunks_processed,
                     "failed_chunks": result.failed_chunks,
                     "failure_reasons": [w for w in result.warnings if "抽取失败" in str(w)][:5],
                     "cache_hits": result.cache_hits,
                     "review_items_created": review_created,
                     "issues": inst_issue_stats,
                     "issues_summary": inst_issue_summary,
                     "version_no": version_no,
                     "schema_version_no": schema_version_no,
                     "inverse_relations_added": inverse_added,
                     "retyped_instances": retyped_instances,
                     "collapsed_chains": collapse_stats.get("collapsed") or [],
                     "coref": result.coref_stats,
                     "expansion": expansion_stats,
                     "pattern_filled": result.pattern_filled_count,
                     "pattern_calibrated": result.pattern_calibrated_count,
                     "repair": repair_stats,
                     "narrative": result.narrative_stats,
                     "drift_reviews_created": drift_count,
                     "cq_evaluation_id": cq_eval_id,
                     "explicit_graph": graphs.stats(),
                     "warnings": result.warnings[:10]}
            _review_standalone(task_id, stats, review_baseline, model_config_id)
            exp_note = ""
            if expansion_stats and expansion_stats.get("entities_added"):
                exp_note = f"，其中 {expansion_stats['entities_added']} 条由表格/条款结构展开得到"
            finish_task_progress(task_id, "completed",
                                 f"角色识别完成：找到 {len(inst_nodes)} 条具体数据 / "
                                 f"{len(inst_edges)} 条关联"
                                 + exp_note
                                 + (f"（含反向补全 {inverse_added} 条）" if inverse_added else ""),
                                 stats=stats)
            # QA 类锚定索引：实例抽取可能伴随骨架演进，一并重建（失败不阻塞）
            try:
                from app.adapters.tbox_index import sync_tbox_index
                from app.services.pipeline_profiler import profile_metric

                _t_idx = time.perf_counter()
                try:
                    sync_tbox_index(project_id, gd)
                finally:
                    profile_metric("tbox_index_seconds",
                                   round(time.perf_counter() - _t_idx, 6))
            except Exception:  # noqa: BLE001
                pass
            # O5-B27：重抽/首抽完成均追加首轮诊断（后台线程，不阻塞任务返回）
            try:
                from app.services.copilot_diagnosis import schedule_first_diagnosis
                if not task_id.endswith(":instances"):
                    schedule_first_diagnosis(project_id, trigger="instance_extract")
            except Exception:  # noqa: BLE001 —— 诊断调度失败不影响抽取结果
                pass
            return {"status": "completed", **stats}
        finally:
            db.close()
    except _TaskCancelled:
        finish_task_progress(task_id, "cancelled", "用户取消", stats={"project_id": project_id})
        return {"status": "cancelled"}
    except Exception as e:  # noqa: BLE001
        # 取消优先：LLM 调用刚超时/失败返回时可能已收到取消键——此时按取消收场，
        # 不得再以 failed 覆盖 cancel 端点已写的"已停止"终态（2026-11-06 实测覆盖）
        if is_cancelled(task_id):
            finish_task_progress(task_id, "cancelled", "用户取消",
                                 stats={"project_id": project_id})
            return {"status": "cancelled"}
        finish_task_progress(task_id, "failed", str(e)[:300], stats={"project_id": project_id})
        raise


def _retype_instances_to_specific_class(entities: list, schema: dict | None) -> int:
    """实例归位（2026-11-30）：实例名与某个子类同名、且该子类属于当前标注类时，
    把 class_label 改到最具体的子类（如「告警中心」由 运维系统 → 告警中心）。

    只做"向下收窄"，不改层级不造类；用于实例覆盖率与检索的类归属精度。
    """
    from app.adapters.extraction import normalize_label as _nl

    schema = schema if isinstance(schema, dict) else {}
    classes: dict[str, str] = {}
    parents: dict[str, list[str]] = {}
    for c in schema.get("classes") or []:
        if not isinstance(c, dict):
            continue
        label = str(c.get("label") or "").strip()
        if not label:
            continue
        cn = _nl(label)
        classes[cn] = label
        ps = c.get("parent_classes")
        if not ps:
            ps = [c.get("parent")] if c.get("parent") else []
        parents[cn] = [_nl(str(p)) for p in ps if p]

    def _is_descendant(desc: str, anc: str) -> bool:
        stack, seen = [desc], set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            if cur == anc:
                return True
            stack.extend(parents.get(cur) or [])
        return False

    changed = 0
    for e in entities:
        label_n = _nl(getattr(e, "label", "") or "")
        class_n = _nl(getattr(e, "class_label", "") or "")
        target = classes.get(label_n)
        if not target:
            continue
        target_n = _nl(target)
        if target_n != class_n and _is_descendant(target_n, class_n):
            e.class_label = target
            changed += 1
    if changed:
        import logging

        logging.getLogger(__name__).info("[instances] 实例归位到最具体子类 %s 个", changed)
    return changed


def _collapse_single_child_chains(schema: dict | None, inst_counts: dict,
                                  table_subjects: set, class_nodes: list,
                                  class_edges: list) -> dict:
    """单子类链收敛（2026-11-30）：父类零实例、非表格主体、且只有一个子类 →
    把父类并入子类（子类继承父类父级、别名/属性合并，关系域值重映射到子类）。

    只做数据可证的收敛：有实例的父类不合并（如 380 监控指标→告警阈值），
    表格主体类不合并（结构映射/展开依赖）。返回 {collapsed:[{collapsed_parent,into}]}。
    """
    schema = schema if isinstance(schema, dict) else {}
    classes = [c for c in (schema.get("classes") or [])
               if isinstance(c, dict) and c.get("label")]
    if not classes:
        return {"collapsed": []}
    ops = [o for o in (schema.get("object_properties") or []) if isinstance(o, dict)]
    by_label = {str(c["label"]): c for c in classes}
    collapsed: list[dict] = []

    for _round in range(12):
        children: dict[str, list[str]] = {}
        for c in classes:
            label = str(c["label"])
            ps = c.get("parent_classes") or ([c["parent"]] if c.get("parent") else [])
            for p in ps:
                p = str(p or "")
                if p and p != label and p in by_label:
                    children.setdefault(p, []).append(label)
        candidates = [p for p, ch in children.items() if len(set(ch)) == 1]
        changed = False
        for p in candidates:
            child = sorted(set(children[p]))[0]
            if int(inst_counts.get(p, 0) or 0) > 0:
                continue  # 有实例的父类保留（真实层级）
            if p in table_subjects:
                continue  # 表格主体类不能合并（展开依赖）
            P, C = by_label.get(p), by_label.get(child)
            if not P or not C:
                continue
            ps = P.get("parent_classes") or ([P["parent"]] if P.get("parent") else [])
            cps = C.get("parent_classes") or ([C["parent"]] if C.get("parent") else [])
            merged_parents = sorted({str(x) for x in cps if str(x) != p}
                                    | {str(x) for x in ps if str(x) != child})
            C["parent_classes"] = merged_parents
            C.pop("parent", None)
            aliases = list(C.get("aliases") or [])
            for a in [p] + list(P.get("aliases") or []):
                if a and a not in aliases:
                    aliases.append(a)
            if aliases:
                C["aliases"] = aliases
            if not str(C.get("definition") or "").strip() and P.get("definition"):
                C["definition"] = P["definition"]
            cprops = list(C.get("properties") or [])
            names = {str(x.get("name")) for x in cprops if isinstance(x, dict)}
            for prop in P.get("properties") or []:
                if isinstance(prop, dict) and str(prop.get("name")) not in names:
                    cprops.append(prop)
            C["properties"] = cprops
            classes.remove(P)
            by_label.pop(p, None)
            for op in ops:
                for side in ("domain", "range"):
                    if str(op.get(side) or "") == p:
                        op[side] = child
            id_by_label = {str((n.get("data") or {}).get("label")): str(n.get("id"))
                           for n in class_nodes if isinstance(n.get("data"), dict)}
            removed_nodes = [n for n in class_nodes
                             if str((n.get("data") or {}).get("label")) == p]
            removed_ids = {str(n.get("id")) for n in removed_nodes if n.get("id") is not None}
            for node in removed_nodes:
                class_nodes.remove(node)
            class_edges[:] = [e for e in class_edges if not (
                str((e.get("data") or {}).get("relation")) in ("subclass_of", "SUBCLASS_OF")
                and (str((e.get("data") or {}).get("domain")) == p
                     or str(e.get("source")) in removed_ids))]
            cid = id_by_label.get(child)
            if cid:
                # Collapse must not leave dangling class edges: remap non-hierarchy
                # edges that referenced the removed parent node to the surviving child.
                fixed_edges = []
                for e in class_edges:
                    src = str(e.get("source"))
                    tgt = str(e.get("target"))
                    if src in removed_ids or tgt in removed_ids:
                        if src in removed_ids:
                            e["source"] = cid
                        if tgt in removed_ids:
                            e["target"] = cid
                        d = e.get("data") if isinstance(e.get("data"), dict) else {}
                        if str(d.get("domain") or "") == p:
                            d["domain"] = child
                        if str(d.get("range") or "") == p:
                            d["range"] = child
                        if str(e.get("source")) == str(e.get("target")):
                            continue
                    fixed_edges.append(e)
                class_edges[:] = fixed_edges
            if cid:
                existing = {(str((e.get("data") or {}).get("domain")),
                             str((e.get("data") or {}).get("range")))
                            for e in class_edges
                            if str((e.get("data") or {}).get("relation")) == "subclass_of"}
                for gp in merged_parents:
                    gid = id_by_label.get(gp)
                    if not gid or gid == cid or (child, gp) in existing:
                        continue
                    class_edges.append({
                        "id": f"esub_c{len(class_edges)}", "source": cid, "target": gid,
                        "type": "smoothstep", "label": "subClassOf",
                        "data": {"label": "subClassOf", "relation": "subclass_of",
                                 "type": "Hierarchy", "domain": child, "range": gp}})
                    existing.add((child, gp))
            for e in class_edges:
                d = e.get("data") or {}
                if str(d.get("relation")) in ("subclass_of", "rdf:type",
                                              "instance_of", ""):
                    continue
                if str(d.get("domain") or "") == p:
                    d["domain"] = child
                if str(d.get("range") or "") == p:
                    d["range"] = child
            collapsed.append({"collapsed_parent": p, "into": child})
            changed = True
        if not changed:
            break
    if collapsed:
        schema["collapsed_classes"] = list(schema.get("collapsed_classes") or []) + collapsed
    # classes 是过滤后的新列表：必须写回 schema（否则父类只从局部列表删除）
    schema["classes"] = classes
    return {"collapsed": collapsed}


def _quote512(value) -> str:
    text = str(value or "")
    return text if len(text) <= 512 else text[:511] + "…"


def _quote256(value) -> str:
    text = str(value or "")
    return text if len(text) <= 256 else text[:255] + "…"


def _cap_props(props, limit: int = 4096):
    if not isinstance(props, dict):
        return props
    out = {}
    for k, v in props.items():
        if isinstance(v, str) and len(v) > limit:
            out[k] = v[:limit - 1] + "…"
        elif isinstance(v, list):
            out[k] = [x[:limit - 1] + "…" if isinstance(x, str) and len(x) > limit else x for x in v]
        else:
            out[k] = v
    return out


def _compact_graph_payload(gd: dict) -> None:
    """Keep graph_data under MySQL packet limits for 15k-node long-cell projects.

    Rich JSON row locators repeat long record hashes on every node/edge; the
    table-row/prose locators used by the UI stay intact. Preserve every secondary source.
    """
    for coll in ("nodes", "edges"):
        for item in gd.get(coll) or []:
            d = item.get("data") if isinstance(item, dict) else None
            if not isinstance(d, dict):
                continue
            loc = d.get("locator")
            if isinstance(loc, dict) and loc.get("kind") == "json":
                # Rich JSON row locators repeat record/parent hashes + field lists on every
                # node/edge (~17MB in a 15k graph). Keep row identity + offsets; UI-backed
                # table_row/prose locators are untouched.
                keep = ("kind", "start", "end", "record_id", "record_fields", "original_label")
                d["locator"] = {k: loc[k] for k in keep if k in loc}


def _sanitize_locator(loc):
    """Cap locator quote snippets so long-cell rows cannot bloat graph_data past DB packet limits."""
    if not isinstance(loc, dict):
        return loc
    out = dict(loc)
    for k in ("quote", "quote_excerpt", "evidence"):
        if isinstance(out.get(k), str) and len(out[k]) > 512:
            out[k] = _quote512(out[k])
    if isinstance(out.get("parts"), list):
        parts = []
        for part in out["parts"][:8]:
            if isinstance(part, dict):
                p2 = dict(part)
                for k in ("quote", "quote_excerpt", "evidence"):
                    if isinstance(p2.get(k), str) and len(p2[k]) > 256:
                        p2[k] = _quote256(p2[k])
                parts.append(p2)
            else:
                parts.append(part)
        out["parts"] = parts
    return out


def _attach_record_locator(data, row):
    meta = getattr(row, "meta", None)
    if not isinstance(meta, dict):
        return
    source = {k: meta[k] for k in ("record_id", "parent_id", "sheet", "record_column",
                                   "record_start", "record_end", "fragment_start") if k in meta}
    if source:
        data["locator"] = {**(data.get("locator") or {}), **source}


def _build_instance_nodes(entities: list, chunks: list,
                          chunk_rows: Optional[list] = None) -> tuple[list[dict], dict, dict]:
    """实体 → ABox 画布节点（type=owl:NamedIndividual；溯源字段供 graph_rows 拆行）。

    节点 id 确定性：inst_{md5(label|class)[:16]}（04 §4.1），重跑幂等。
    返回节点、类型映射及按证据、切片、全局逐级消歧的端点索引。
    """
    import hashlib

    from app.adapters.provenance import locate_quote

    doc_by_idx = {c["index"]: c.get("doc") or "" for c in chunks}
    nodes = []
    label_ids: dict[tuple, str] = {}
    by_label = {}
    from collections import Counter
    occurrence = Counter()
    reserved = {e.label for e in entities}
    for i, e in enumerate(entities):
        key = (e.label, e.class_label)
        occurrence[key] += 1
        label = e.label
        if occurrence[key] > 1:
            seq = occurrence[key]
            label = f"{e.label[:220]} [{seq}]"
            while label in reserved:
                seq += 1
                label = f"{e.label[:220]} [{seq}]"
            occurrence[key] = seq
            reserved.add(label)
        node_id = f"inst_{hashlib.md5(f'{label}|{e.class_label}'.encode()).hexdigest()[:16]}"
        label_ids[label, e.class_label] = node_id
        for lookup in (e.label, (e.chunk_index, e.label), (e.chunk_index, e.label, e.evidence)):
            by_label[lookup] = None if lookup in by_label else node_id
        data = {"label": label, "type": "owl:NamedIndividual",
                "class_label": e.class_label, "properties": _cap_props(e.props or {}, 512),
                "confidence": e.confidence,
                "source_document": doc_by_idx.get(e.chunk_index, ""),
                "source_chunk_index": e.chunk_index}
        if e.evidence:
            data["source_quote"] = _quote512(e.evidence)
        _loc = getattr(e, "locator", None)
        if _loc:
            data["locator"] = _sanitize_locator(_loc)
            _orig = str((_loc or {}).get("original_label") or "").strip()
            if _orig and _orig != e.label:
                data["aliases"] = [_orig]
        if label != e.label:
            data.setdefault("locator", {}).setdefault("original_label", e.label)
            data["aliases"] = list(dict.fromkeys([e.label, *data.get("aliases", [])]))
        # 证据字符定位 + 库内定位键（多文档下 source_chunk_index 是全量序号，与库内 chunk_index 不同）
        _row = chunk_rows[e.chunk_index] if (chunk_rows and isinstance(e.chunk_index, int)
                                             and 0 <= e.chunk_index < len(chunk_rows)) else None
        if _row is not None:
            data["source_document_id"] = _row.document_id
            data["source_chunk_no"] = _row.chunk_index
            _attach_record_locator(data, _row)
            if e.evidence and 0 <= e.chunk_index < len(chunks):
                pos = locate_quote(str(chunks[e.chunk_index].get("text") or ""), e.evidence)
                if pos is not None:
                    data["source_char_start"], data["source_char_end"] = pos
        nodes.append({"id": node_id, "type": "default",
                      "position": _grid_position(i), "data": data,
                      "style": {"background": "#f8fafc", "border": "2px solid #10b981",
                                "borderRadius": "8px", "padding": "10px"}})
    return nodes, label_ids, by_label


def _build_instance_edges(relations: list, by_label: dict,
                          chunks: Optional[list] = None,
                          chunk_rows: Optional[list] = None, *, stats: Optional[dict] = None) -> list[dict]:
    """实例关系 → 画布边（端点缺失跳过计数；同 (s,p,o) 去重）。

    同组 (s,p,o) 保留各来源的证据与溯源；chunks/chunk_rows 用于证据字符定位。
    """
    from app.adapters.provenance import locate_quote

    edges = []
    seen = {}
    citations = set()
    skipped = 0
    doc_by_idx = {c["index"]: c.get("doc") or "" for c in (chunks or [])}
    for r in relations:
        def endpoint(label):
            chunk = getattr(r, "chunk_index", None)
            return by_label.get((chunk, label, getattr(r, "evidence", None)),
                                by_label.get((chunk, label), by_label.get(label)))
        s = endpoint(r.subject_label)
        o = endpoint(r.object_label)
        if s is None or o is None:
            skipped += 1
            continue
        key = (s, r.predicate, o)
        citation = (key, r.chunk_index, r.evidence)
        if citation in citations:
            continue
        citations.add(citation)
        data: dict[str, Any] = {"relation": r.predicate, "type": "ObjectProperty"}
        if getattr(r, "props", None):
            data["properties"] = _cap_props(r.props, 512)
        _loc = getattr(r, "locator", None)
        if _loc:
            data["locator"] = _sanitize_locator(_loc)
        if r.evidence:
            data["source_quote"] = _quote512(r.evidence)
            data["source_document"] = doc_by_idx.get(r.chunk_index, "")
            data["source_chunk_index"] = r.chunk_index
            _row = chunk_rows[r.chunk_index] if (chunk_rows and isinstance(r.chunk_index, int)
                                                 and 0 <= r.chunk_index < len(chunk_rows)) else None
            if _row is not None:
                data["source_document_id"] = _row.document_id
                data["source_chunk_no"] = _row.chunk_index
                _attach_record_locator(data, _row)
                if r.chunk_index < len(chunks or []):
                    pos = locate_quote(str((chunks or [])[r.chunk_index].get("text") or ""), r.evidence)
                    if pos is not None:
                        data["source_char_start"], data["source_char_end"] = pos
        if key in seen:
            if data.get("source_quote"):
                refs = seen[key].setdefault("additional_sources", [])
                if len(refs) < 2:
                    extra = {k: v for k, v in data.items()
                             if k in ("source_document", "source_chunk_index", "source_document_id",
                                      "source_chunk_no", "source_char_start", "source_char_end")}
                    if data.get("source_quote"):
                        extra["source_quote"] = _quote256(data["source_quote"])
                    refs.append(extra)
            continue
        seen[key] = data
        edges.append({"id": f"e_{len(edges)}_{abs(hash(key)) % 100000}",
                      "source": s, "target": o, "type": "smoothstep",
                      "label": r.predicate, "data": data})
    if stats is not None:
        stats["missing_endpoints"] = skipped
    return edges


def _build_type_edges(label_ids: dict, class_nodes: list) -> list[dict]:
    """实例 → 类的 rdf:type 边（instance_of）。

    实例探索页按类展开实例、行表溯源定位都依赖这组边；
    label_ids 的 (label, class) 元组与 class_nodes.data.label 匹配，匹配不到的跳过。
    """
    class_id_by_label: dict[str, str] = {}
    for n in class_nodes:
        data = n.get("data") or {}
        label = str(data.get("label") or "").strip()
        if label and label not in class_id_by_label:
            class_id_by_label[label] = str(n.get("id"))

    edges = []
    seen: set[tuple[str, str]] = set()
    for (label, class_label), inst_id in label_ids.items():
        class_id = class_id_by_label.get(str(class_label).strip())
        if not class_id or (inst_id, class_id) in seen:
            continue
        seen.add((inst_id, class_id))
        edges.append({"id": f"etype_{len(edges)}_{inst_id[-8:]}",
                      "source": inst_id, "target": class_id, "type": "smoothstep",
                      "label": "rdf:type",
                      "data": {"relation": "instance_of", "label": "rdf:type", "type": "Type"}})
    return edges


def _similar_candidates(label: str, existing: list[str], top_k: int = 3,
                        cutoff: float = 0.4) -> list[dict]:
    """新类/新谓词的候选归并对象（coa grounding 思想）：低置信不丢弃，
    带着最相似的已有项进审核，人可一键改判"并入已有类"。"""
    import difflib

    l = (label or "").strip()
    if not l or not existing:
        return []
    scored = sorted(
        ((ex, difflib.SequenceMatcher(None, l.lower(), str(ex).lower()).ratio())
         for ex in existing),
        key=lambda t: t[1], reverse=True)
    return [{"label": ex, "score": round(s, 2)}
            for ex, s in scored[:top_k] if s >= cutoff]


def _materialize_gate_reviews(db, project_id: int, result,
                              existing_classes: Optional[list[str]] = None,
                              existing_predicates: Optional[list[str]] = None) -> int:
    """闸门违例 → review_items（04 §4.1/03 §8）。

    - new_class：promote_candidates（review/auto 政策）
    - low_confidence_entity/relation：confidence < 0.70 的通过项（04 §7.1）
    - missing_evidence：evidence 被降级为摘要的通过项（[chunk n 摘要] 标记）
    每类型限额 50，防审核队列被单次大批次刷爆。
    """
    from app.adapters.schema_gate import LOW_CONFIDENCE_THRESHOLD
    from app.infrastructure.database import ReviewItem

    created = 0
    per_type: dict[str, int] = {}

    def _add(item_type: str, payload: dict, reason: str, priority: str = "medium"):
        nonlocal created
        if per_type.get(item_type, 0) >= 50:
            return
        per_type[item_type] = per_type.get(item_type, 0) + 1
        db.add(ReviewItem(project_id=project_id, item_type=item_type, payload=payload,
                          reason=reason[:255], priority=priority, status="pending"))
        created += 1

    # promote 候选按 (kind, label) 去重：同一新类/新关系在多个切片反复出现时
    # 只建一条审核项（chunk_indices 合并），否则队列被同名项刷屏
    deduped_cands: dict[tuple[str, str], dict] = {}
    for cand in result.promote_candidates or []:
        key = (str(cand.get("kind") or ""), str(cand.get("label") or ""))
        first = deduped_cands.get(key)
        if first is None:
            merged_cand = dict(cand)
            merged_cand["chunk_indices"] = list(cand.get("chunk_indices") or [])
            deduped_cands[key] = merged_cand
        else:
            first["chunk_indices"] += list(cand.get("chunk_indices") or [])
    for cand in deduped_cands.values():
        if cand.get("kind") == "unknown_class":
            cls_cands = _similar_candidates(cand.get("label"), existing_classes or [])
            reason = (f"从文档中发现了新类型「{cand.get('label')}」，"
                      f"当前本体中没有它，请审核是否加入")
            if cls_cands:
                reason += (f"（与已有类「{cls_cands[0]['label']}」相似度 "
                           f"{cls_cands[0]['score']:.0%}，也可并入）")
            _add("new_class",
                 {"label": cand.get("label"), "chunk_indices": cand.get("chunk_indices"),
                  "policy": cand.get("policy"), "auto_promoted": cand.get("auto_promoted"),
                  "candidates": cls_cands},
                 reason,
                 priority="high" if cand.get("auto_promoted") else "medium")
        elif cand.get("kind") == "unknown_predicate":
            # O1-B3：新谓词物化审核项（此前被静默跳过），批准后回写 TBox
            _add("new_predicate",
                 {"label": cand.get("label"), "chunk_indices": cand.get("chunk_indices"),
                  "policy": cand.get("policy"), "auto_promoted": cand.get("auto_promoted"),
                  "candidates": _similar_candidates(cand.get("label"), existing_predicates or [])},
                 f"从文档中发现了新关系「{cand.get('label')}」，当前本体中没有它，请审核是否加入",
                 priority="high" if cand.get("auto_promoted") else "medium")
    for e in result.entities:
        if (e.confidence or 0.0) < LOW_CONFIDENCE_THRESHOLD:
            _add("low_confidence_entity",
                 {"label": e.label, "class_label": e.class_label,
                  "confidence": e.confidence, "chunk_index": e.chunk_index,
                  "evidence": e.evidence[:300]},
                 f"实体「{e.label}」置信度 {e.confidence:.2f} 低于阈值")
        if (e.evidence or "").startswith("[chunk "):
            _add("missing_evidence",
                 {"label": e.label, "class_label": e.class_label,
                  "chunk_index": e.chunk_index, "downgraded_evidence": e.evidence[:300]},
                 f"实体「{e.label}」证据未定位，已降级为摘要")
    for r in result.relations:
        if (r.confidence or 0.0) < LOW_CONFIDENCE_THRESHOLD:
            _add("low_confidence_relation",
                 {"subject_label": r.subject_label, "predicate": r.predicate,
                  "object_label": r.object_label, "confidence": r.confidence,
                  "chunk_index": r.chunk_index, "evidence": r.evidence[:300]},
                 f"关系「{r.subject_label}-{r.predicate}->{r.object_label}」"
                 f"置信度 {r.confidence:.2f} 低于阈值")
    return created


def _prior_merge_map(db, project_id):
    from app.infrastructure.database import Entity
    # ── 2) 已批准合并：label → 规范实体 ──
    merged_map = {}
    try:
        merged_rows = (db.query(Entity)
                       .filter(Entity.project_id == project_id,
                               Entity.status == "merged",
                               Entity.is_class_node.is_(False))
                       .all())
        canon_ids = {r.canonical_id for r in merged_rows if r.canonical_id}
        canon_rows = {c.id: c for c in db.query(Entity)
                      .filter(Entity.id.in_(sorted(canon_ids))).all()} if canon_ids else {}
        for r in merged_rows:
            c = canon_rows.get(r.canonical_id)
            if c is not None:
                merged_map[(r.label_normalized, r.class_label)] = (c.label, c.class_label)
    except Exception:  # noqa: BLE001 —— 行表读取失败不阻断重抽
        merged_map = {}

    return merged_map


def _preserve_human_decisions(db, project_id: int, old_nodes: list, old_edges: list,
                              inst_nodes: list, inst_edges: list, by_label: dict,
                              label_ids: dict, class_nodes: list, restore_merges=True, saved_merges=None) -> tuple[list, list]:
    """steward 优先（coa 模式）：实例重抽为全量替换，人工成果在此合并回去。

    1. 人工编辑/新增的实例（data.human_edited）：与重抽结果按节点 id 或
       (归一化 label, 类) 匹配——命中则人工 label/别名/属性优先、AI 只补证据与置信；
       未命中（AI 本轮没抽到）则原样保留节点。
    2. 人工批准合并的标签（entities 行 status=merged，行尚未随本次 commit 重建）：
       重抽不再把已合并标签拆回独立实例——丢弃该节点并把 label 重映射到规范节点。
    3. 人工编辑/新增的关系边（data.human_edited）：两端节点仍在时保留，去重并入。
    返回 (最终实例节点, 最终实例边)；by_label/label_ids 就地修正。
    """
    from app.adapters.resolution import normalize_label

    merged_map = _prior_merge_map(db, project_id) if restore_merges else {}
    if saved_merges:
        merged_map.update({(label, cls): (target, target_cls)
                           for label, cls, target, target_cls in saved_merges})
    canonical = {}
    for node in inst_nodes:
        data = node.get("data") or {}
        k = (data.get("label"), data.get("class_label"))
        canonical[k] = None if k in canonical else node
    redirects = {}
    final_nodes: list[dict] = []
    dropped_label_to: dict[str, str] = {}  # 被合并丢弃的 label → 规范节点 id
    for n in inst_nodes:
        data = n.get("data") or {}
        label = str(data.get("label") or "")
        m = merged_map.get((normalize_label(label), str(data.get("class_label") or "")))
        if m is not None:
            canon_label, _cc = m
            canon_node = canonical.get((canon_label, _cc))
            if (canon_node is not None and canon_node is not n and not data.get("human_edited")
                    and (normalize_label(canon_label), _cc) not in merged_map):
                redirects[n["id"]] = canon_node["id"]
                dropped_label_to[label] = str(canon_node.get("id"))
                cd = canon_node.get("data") or {}
                aliases = list(cd.get("aliases") or [])
                if label not in aliases and label != canon_label:
                    aliases.append(label)
                cd["aliases"] = aliases
                canon_node["data"] = cd
                continue  # 丢弃：人工已裁定它是规范实体的同一事物
        final_nodes.append(n)

    if redirects:
        for edge in inst_edges:
            for endpoint in ("source", "target"):
                if edge[endpoint] in redirects:
                    edge[endpoint] = redirects[edge[endpoint]]

    # ── 1) 人工节点：命中合并（人工字段优先），未命中保留 ──
    human_nodes = [n for n in old_nodes
                   if (n.get("data") or {}).get("type") not in ("owl:Class", "Class")
                   and (n.get("data") or {}).get("human_edited")]
    final_ids = {str(n.get("id")) for n in final_nodes}
    for h in human_nodes:
        hd = h.get("data") or {}
        h_label = str(hd.get("label") or "")
        h_key = (normalize_label(h_label), str(hd.get("class_label") or ""))
        twin = next((x for x in final_nodes
                     if str(x.get("id")) == str(h.get("id"))
                     or (normalize_label(str((x.get("data") or {}).get("label") or "")),
                         str((x.get("data") or {}).get("class_label") or "")) == h_key), None)
        if twin is not None:
            td = twin.get("data") or {}
            ai_label = str(td.get("label") or "")
            # 人工字段优先；AI 的 label（可能是原文称呼）进别名，供关系重映射
            aliases = list(hd.get("aliases") or [])
            if ai_label and ai_label != h_label and ai_label not in aliases:
                aliases.append(ai_label)
            hd["aliases"] = aliases
            hd["properties"] = {**{k: v for k, v in (td.get("properties") or {}).items()
                                   if k not in (hd.get("properties") or {})},
                                **(hd.get("properties") or {})}
            for k in ("confidence", "source_quote", "source_document", "source_chunk_index",
                      "source_document_id", "source_chunk_no", "source_char_start", "source_char_end"):
                if td.get(k) is not None:
                    hd[k] = td[k]
            hd["human_edited"] = True
            twin["data"] = hd
            if h_label != ai_label:
                by_label.setdefault(ai_label, str(twin.get("id")))
        elif str(h.get("id")) not in final_ids:
            final_nodes.append(h)  # AI 本轮没抽到：人工新增/确认的实例保留
            final_ids.add(str(h.get("id")))

    # by_label/label_ids 修正：被合并丢弃的 label 重映射；保留节点注册 type 边
    by_label.update(dropped_label_to)
    for label, target in list(by_label.items()):
        if target not in final_ids:
            by_label.pop(label, None)
    label_ids.clear()
    for n in final_nodes:
        d = n.get("data") or {}
        label_ids[(str(d.get("label") or ""), str(d.get("class_label") or ""))] = str(n.get("id"))

    # ── 3) 人工关系边保留（两端仍存在，且不与重抽结果重复） ──
    new_edge_keys = {(str(e.get("source")), str((e.get("data") or {}).get("relation")
                                                or e.get("label") or ""), str(e.get("target")))
                     for e in inst_edges}
    final_node_ids = {str(n.get("id")) for n in final_nodes} \
        | {str(n.get("id")) for n in class_nodes}
    kept_edges: list[dict] = []
    for e in old_edges:
        d = e.get("data") if isinstance(e.get("data"), dict) else {}
        if not d.get("human_edited"):
            continue
        s, t = str(e.get("source")), str(e.get("target"))
        if s not in final_node_ids or t not in final_node_ids:
            continue
        key = (s, str(d.get("relation") or d.get("label") or ""), t)
        if key in new_edge_keys:
            continue
        new_edge_keys.add(key)
        kept_edges.append(e)
    return final_nodes, inst_edges + kept_edges


def _build_nodes(classes: list[dict], chunks: Optional[list] = None,
                 chunk_rows: Optional[list] = None) -> tuple[list[dict], dict[str, str]]:
    """类 → 画布节点（data.type='Class'，与 graph_rows.CLASS_TYPES 判据对齐）。

    chunks/chunk_rows 与抽取时 enumerate 顺序对齐，用于证据字符定位（locate_quote）
    和补全 source_document_id / source_chunk_no（库内 chunk_index，多文档下与全量序号不同）。
    """
    from app.adapters.provenance import locate_quote

    nodes = []
    id_by_class: dict[str, str] = {}
    _by_label = {str(c.get("label") or "").strip(): c for c in classes
                 if isinstance(c, dict) and str(c.get("label") or "").strip()}

    def _effective_props(label: str, stack: set[str]) -> dict:
        """类节点展示父类属性（subclass_of 继承）；子类同名覆盖。"""
        if label in stack:
            return {}
        stack = stack | {label}
        c = _by_label.get(label) or {}
        out: dict = {}
        for parent in (c.get("parent_classes") or []):
            parent = str(parent or "")
            if parent in _by_label:
                out.update(_effective_props(parent, stack))
        for p in (c.get("properties") or []):
            if isinstance(p, dict) and p.get("name"):
                out[p["name"]] = p.get("data_type")
        return out

    for i, c in enumerate(classes):
        label = str(c.get("label") or "").strip()
        if not label:
            continue
        node_id = f"cls_{i}_{abs(hash(label)) % 100000}"
        id_by_class[label] = node_id
        props = _effective_props(label, set())
        data: dict[str, Any] = {"label": label, "type": "Class", "class_label": label,
                                "properties": props, "aliases": c.get("aliases") or []}
        if c.get("definition"):
            data["definition"] = c["definition"]
        # 溯源字段：graph_rows 据此落 ProvenanceRecord（doc 名需与 uploaded_documents.filename 一致）
        _idx = c.get("_source_chunk_index")
        if c.get("_source_doc"):
            data["source_document"] = c["_source_doc"]
            data["source_chunk_index"] = _idx
        if c.get("locator") and c.get("evidence"):
            data["locator"] = c["locator"]
            data["source_quote"] = c["evidence"]
        elif c.get("definition"):
            data["source_quote"] = str(c["definition"])[:1024]
        # 精确定位：优先在首现切片内定位 definition（多为 LLM 改写，常失败），退而定位类名逐字出现处
        if isinstance(_idx, int) and chunks and 0 <= _idx < len(chunks):
            row = chunk_rows[_idx] if chunk_rows and _idx < len(chunk_rows) else None
            if row is not None:
                data["source_document_id"] = row.document_id
                data["source_chunk_no"] = row.chunk_index
            chunk_text = str(chunks[_idx].get("text") or "")
            pos = locate_quote(chunk_text, str(c.get("definition") or "")) \
                if c.get("definition") else None
            if pos is None:
                pos = locate_quote(chunk_text, label)
            if pos is not None:
                data["source_char_start"], data["source_char_end"] = pos
        if c.get("pending"):
            data["pending"] = True
        nodes.append({"id": node_id, "type": "default",
                      "position": _grid_position(i), "data": data,
                      "style": {"background": "#fff", "border": "2px solid #3b82f6",
                                "borderRadius": "8px", "padding": "10px"}})
    return nodes, id_by_class


def _build_edges(object_properties: list[dict], id_by_class: dict[str, str],
                 classes: Optional[list[dict]] = None) -> list[dict]:
    """对象属性 → 画布边（data.relation 供 graph_rows._edge_relation 读取）。

    classes 的 parent_classes → subClassOf 层次边（与公理申报的 e_sub 边同形；
    oxigraph_sink 按 predicate=subclass_of 落 rdfs:subClassOf，导出/SPARQL 可见）。
    """
    edges = []
    for i, op in enumerate(object_properties or []):
        s = id_by_class.get(str(op.get("domain") or ""))
        t = id_by_class.get(str(op.get("range") or ""))
        if not s or not t:
            continue  # domain/range 类抽取失败时跳过（schema 键仍保留原文）
        data = {"relation": op.get("label"), "type": "ObjectProperty",
                "domain": op.get("domain"), "range": op.get("range")}
        conf = op.get("confidence")
        if isinstance(conf, (int, float)):
            data["confidence"] = round(float(conf), 2)
        # 缝合关系的逐字证据 → 关系级溯源（graph_rows 落 ProvenanceRecord）
        evidence = str(op.get("evidence") or "").strip()
        if op.get("locator"):
            data["locator"] = op["locator"]
        if evidence:
            data["source_quote"] = evidence[:1024]
        if op.get("source_document_id") is not None and op.get("source_chunk_no") is not None:
            data["source_document_id"] = op["source_document_id"]
            data["source_chunk_no"] = op["source_chunk_no"]
        if isinstance(op.get("_source_chunk_index"), int):
            data["source_chunk_index"] = op["_source_chunk_index"]
        edges.append({"id": f"edge_{i}", "source": s, "target": t,
                      "type": "smoothstep", "label": op.get("label"),
                      "data": data})
    seen_sub: set[tuple[str, str]] = set()
    for c in classes or []:
        child = str(c.get("label") or "").strip()
        s = id_by_class.get(child)
        if not s:
            continue
        for parent in c.get("parent_classes") or []:
            t = id_by_class.get(str(parent).strip())
            if not t or t == s or (s, t) in seen_sub:
                continue
            seen_sub.add((s, t))
            edges.append({"id": f"esub_{len(edges)}", "source": s, "target": t,
                          "type": "smoothstep", "label": "subClassOf",
                          "data": {"label": "subClassOf", "relation": "subclass_of",
                                   "type": "Hierarchy",
                                   "domain": child, "range": str(parent)}})
    return edges


def _source_versions(db, project_id):
    from sqlalchemy import func
    from app.infrastructure.database import UploadedDocument as Doc, DocumentChunk as Chunk
    rows = db.query(Doc.id, Doc.sha256, Doc.parse_status, Doc.updated_at,
                    func.count(Chunk.id), func.max(Chunk.id)).outerjoin(
        Chunk, Chunk.document_id == Doc.id).filter(
        Doc.project_id == project_id, Doc.deleted_at.is_(None)).group_by(
        Doc.id, Doc.sha256, Doc.parse_status, Doc.updated_at).order_by(Doc.id)
    return [[i, sha, status, str(updated), size, last] for i, sha, status, updated, size, last in rows]


# Pipeline uses task.apply in the same context. Do not serialize large snapshots
# into Celery arguments or read the same MinIO object twice on an automatic hit.
_preloaded_raw = ContextVar("preloaded_raw", default=None)


def _extraction_signature(db, project, gd, config_id):
    from app.adapters.provider import ModelPurpose, resolve_provider
    from app.adapters.versioning import compute_checksum
    from app.adapters.extraction import INSTANCE_SYSTEM_PROMPT, SYSTEM_PROMPT
    from app.core.config import settings
    from app.infrastructure.database import CompetencyQuestion as CQ

    provider = resolve_provider(ModelPurpose.EXTRACT, project.id, db=db, config_id=config_id)
    params = {k: v for k, v in (provider.params or {}).items()
              if k not in ("parallelism", "request_interval", "llm_timeout", "max_retries")}
    questions = db.query(CQ.question, CQ.answer_criteria).filter(
        CQ.project_id == project.id, CQ.enabled.is_(True)).order_by(CQ.id)
    schema = gd.get("schema") or {}
    return compute_checksum([
        "raw-v2", SYSTEM_PROMPT, INSTANCE_SYSTEM_PROMPT, settings.PATTERN_LAYER_ENABLED,
        config_id, provider.model_name, provider.base_url, params,
        project.name, project.description, project.domains, project.skeleton_id,
        project.schema_locked, _tbox_from_graph(gd), schema.get("structure_maps"),
        [[q, criteria] for q, criteria in questions],
    ])


def _read_raw_snapshot(db, project_id, meta):
    from app.infrastructure.database import OntologyVersion
    from app.adapters.versioning import get_snapshot_json, compute_checksum
    version = db.query(OntologyVersion).filter_by(
        project_id=project_id, label=meta["key"], kind="full").first()
    storage = version.full_snapshot_key if version else None
    checksum = version.checksum if version else None
    db.commit()
    payload = get_snapshot_json(storage) if storage else None
    raw = (payload or {}).get("graph_data") or {}
    if (not payload or payload.get("project_id") != project_id
            or (raw.get("raw_extraction") or {}).get("key") != meta["key"]
            or compute_checksum(raw) != checksum):
        raise ValueError("原始抽取快照不可用或校验失败，请重新构建")
    return raw


def reusable_extraction(db, project, config_id):
    gd = project.graph_data or {}
    meta = gd.get("raw_extraction") or {}
    if not meta.get("signature") or meta.get("partial") or meta.get("failed_chunks"):
        return None
    if any(v.get("failed_chunks") for v in (meta.get("health") or {}).values()):
        return None
    validate_resolution_source(db, project.id, gd)
    if meta["signature"] != _extraction_signature(db, project, gd, config_id):
        return None
    pid, revision = project.id, project.graph_version
    raw = _read_raw_snapshot(db, pid, meta) if meta.get("state") != "raw" else None
    if raw is not None and (raw.get("raw_extraction") or {}).get("signature") != meta["signature"]:
        return None
    return {"pid": pid, "revision": revision, "meta": meta, "raw": raw}


def validate_resolution_source(db, project_id, gd):
    meta = gd.get("raw_extraction") or {}
    if not meta.get("key") or meta.get("partial"):
        raise ValueError("没有完整的原始抽取快照，请先重新构建一次")
    if meta.get("sources") != _source_versions(db, project_id):
        raise ValueError("文档或解析版本已变化，请重新构建")
    return meta


def _resolve_raw(project_id, task_id, model_config_id, report, replay=False, health=None):
    from sqlalchemy.orm.attributes import flag_modified
    from app.infrastructure.database import Project, SessionLocal
    from app.services.graph_rows import CLASS_TYPES
    from app.services.identity_discovery import discover, project_fusion
    from app.services.rule_scope import supported_paths
    from app.adapters.shared_paths import identity_snapshot
    from app.services.fact_audit import project_audit
    from app.services.axiom_store import retire_conflicting_estimates

    def cancel():
        if is_cancelled(task_id):
            raise _TaskCancelled()

    def progress(metrics):
        done, total = metrics["reviewed"], metrics["groups"]
        report(5 + min(53, int(54 * done / max(1, total))),
               f"身份核对 {done}/{total} 组，剩余 {max(0, total-done)} 组",
               {"phase": "identity", "identity_progress": metrics})

    with SessionLocal() as db:
        project = db.query(Project).filter_by(id=project_id).one()
        gd = project.graph_data or {}
        base_version = project.graph_version
        meta = validate_resolution_source(db, project_id, gd)
        # Compare complete ordered arrays including human edits, source locators,
        # secondary references and type edges. Never infer equality from counts.
        def topology_digest():
            import hashlib
            import json
            checksum = hashlib.sha256()
            for name in ("nodes", "edges"):
                checksum.update(name.encode())
                for item in gd[name]:
                    checksum.update(json.dumps(item, sort_keys=True, ensure_ascii=False,
                                               separators=(",", ":")).encode())
                    checksum.update(b"\n")
            return checksum.digest()

        large_replay = (db.get_bind().dialect.name == "mysql" and meta.get("state") != "raw"
                        and len(gd["nodes"]) + len(gd["edges"]) >= 1000)
        previous_digest = topology_digest() if large_replay else None
        previous_mapping = gd.get("identity_map") if large_replay else None
        raw = gd
        if meta.get("state") != "raw":
            if not replay:
                raise ValueError("原始抽取已处理，请从同义收敛重新执行")
            prepared = _preloaded_raw.get()
            if prepared is not None:
                if (prepared["pid"] != project_id or prepared["meta"] != meta
                        or prepared["revision"] != base_version):
                    raise ValueError("构建期间项目内容发生变化，请重新构建")
                raw = prepared.pop("raw")
            else:
                raw = _read_raw_snapshot(db, project_id, meta)
        source_schema = dict(raw.get("schema") or {})
        if raw is not gd:
            from app.adapters.object_identity import policies
            live_schema = gd.get("schema") or {}
            if (policies(source_schema) != policies(live_schema)
                    or {c.get("label") for c in source_schema.get("classes", [])}
                    - {c.get("label") for c in live_schema.get("classes", [])}):
                raise ValueError("类定义或身份键已变化，请重新构建")
        classes = [n for n in gd["nodes"] if (n.get("data") or {}).get("type") in CLASS_TYPES]
        class_ids = {n["id"] for n in classes}
        class_edges = [e for e in gd["edges"] if e["source"] in class_ids and e["target"] in class_ids]
        inst_nodes = [n for n in raw["nodes"] if (n.get("data") or {}).get("type") not in CLASS_TYPES]
        inst_ids = {n["id"] for n in inst_nodes}
        inst_edges = [e for e in raw["edges"] if e["source"] in inst_ids and e["target"] in inst_ids
                      or ((e.get("data") or {}).get("human_edited") and
                          (e["source"] in inst_ids or e["target"] in inst_ids))]
        if raw is not gd or meta.get("approved"):
            inst_nodes, inst_edges = _preserve_human_decisions(
                db, project_id, gd["nodes"] if raw is not gd else [],
                gd["edges"] if raw is not gd else [], inst_nodes, inst_edges,
                {}, {}, classes, restore_merges=False, saved_merges=meta.get("approved"))
        if raw is not gd:
            del raw
        db.commit()
        cancel()
        report(5, "核对身份标识、来源与作用域", {"phase": "identity"})
        discovery = discover(db, project_id, model_config_id, inst_nodes, inst_edges,
                             source_schema, gd.get("identity_discovery") or {},
                             cancel, telemetry=progress)
        cancel()
        total = int(discovery.get("groups") or 0)
        done = len(discovery.get("decisions") or [])
        if done != total or (total and not discovery.get("coverage_complete")):
            reason = discovery.get("stop_reason") or "未取得全部有效判断"
            return {"status": "failed", "reason": f"身份核对未完成，已核对 {done}/{total} 组。{reason}，已停止融合。",
                    "identity_fusion": dict(groups=total, reviewed=done, pending=total,
                                            stop_reason=reason, coverage_complete=False)}
        report(59, "合并已确认的对象并整理关系", {"phase": "fusion"})
        fusion_start = time.monotonic()
        inst_nodes, inst_edges = project_fusion(inst_nodes, inst_edges, discovery)
        cancel()
        report(60, "核对合并后的关系路径与来源", {"phase": "fusion"})
        discovery["paths"], discovery["path_audit"] = supported_paths(
            inst_nodes, inst_edges, discovery.get("paths") or [])
        summary = {k: discovery.get(k, 0) for k in ("groups", "screened_groups", "choice_groups", "calls", "reused", "reused_groups", "policy_groups", "merged", "duplicate_edges")}
        summary.update({key: discovery[key] for key in ("parallel_limit","parallel_peak","avg_seconds","learned","resumed_groups","rule_samples")
                        if key in discovery})
        summary.update(reviewed=done, coverage_complete=True)
        summary["pending"] = discovery["groups"] - sum(
            bool(d.get("canonical")) or d["decision"] == "DIFFERENT" for d in discovery["decisions"])
        summary["merged_groups"] = sum(bool(d.get("canonical")) for d in discovery["decisions"])
        summary["model_decisions"] = sum(bool((d.get("evidence") or {}).get("model_verdict"))
                                         for d in discovery["decisions"])
        summary["different"] = sum(d["decision"] == "DIFFERENT" for d in discovery["decisions"])
        summary["paths"] = len(discovery["paths"])
        summary["limited"] = bool(discovery.get("limited"))
        summary["stop_reason"] = discovery.get("stop_reason")
        summary["continuations"] = discovery.get("continuations", 0)
        summary.update(recovered=meta["recovered"], recovered_count=meta["recovered_count"])
        gd["identity_discovery"] = discovery
        gd["identity_candidates"] = identity_snapshot(inst_nodes)
        gd["narrative_stats"] = {**(gd.get("narrative_stats") or {}), "fusion": summary,
                                 "identity_groups": len(gd["identity_candidates"]["groups"])}
        gd["nodes"] = classes + inst_nodes
        types = {(n["id"], n["data"]["class_label"]): n["id"] for n in inst_nodes
                 if (n.get("data") or {}).get("class_label")}
        gd["edges"] = class_edges + inst_edges + _build_type_edges(types, classes)
        gd["retired_estimates"] = retire_conflicting_estimates(gd)
        report(61, "检查实体归属、关系端点与证据", {"phase": "fusion"})
        gd["fact_audit"] = project_audit(db, project_id, gd)
        gd["fact_audit"]["missing_endpoints"] += meta["missing"]
        _compact_graph_payload(gd)
        db.commit()
        cancel()
        unchanged = large_replay and topology_digest() == previous_digest
        summary["fusion_seconds"] = round(time.monotonic() - fusion_start, 2)
        write_start = time.monotonic()
        report(62, "正在核对并保存实体、关系与来源证据", {"phase": "fusion"})
        current = db.query(Project.graph_version).filter(
            Project.id == project_id).with_for_update().scalar()
        if current != base_version:
            raise ValueError("抽取结果已更新，请重新发起同义收敛")
        validate_resolution_source(db, project_id, gd)
        gd["raw_extraction"] = {**meta, "state": "resolved", "run": task_id, "health": health}
        if unchanged:
            from app.adapters.object_identity import identity_map
            mapping = identity_map(gd["nodes"], gd.get("schema"), project_id)
            if not (mapping["objects"] or mapping["conflicts"] or mapping["missing"]):
                mapping = None
            unchanged = mapping == previous_mapping
        if unchanged and not gd["retired_estimates"]:
            from app.infrastructure.database import OutboxEvent
            from app.services.graph_metadata import patch_metadata
            from app.services.graph_revision import bump_graph_version
            from app.services.graph_rows import sync_project_rows
            # Even if the arrays are identical, reconcile against the live row
            # tables in case a prior projection was interrupted.
            projection = sync_project_rows(db, project_id, gd)
            db.info["projection_delta"] = projection["delta"]
            patch_metadata(db, project_id, existing_object=True, **{
                name: gd[name] for name in ("identity_discovery", "identity_candidates",
                    "narrative_stats", "retired_estimates", "fact_audit", "raw_extraction")})
            bump_graph_version(db, project_id)
            db.add(OutboxEvent(aggregate_type="project", aggregate_id=project_id,
                               event_type="project.graph_rebuilt", payload={"project_id": project_id}))
            summary["arrays_reused"] = True
        else:
            project.graph_data = gd
            flag_modified(project, "graph_data")
            db.info["require_graph_rows"] = True
            db.flush()
        cancel()
        db.commit()
        summary["write_seconds"] = round(time.monotonic() - write_start, 2)
        summary["delta"] = db.info.get("projection_delta")
        report(64, "已保存实体、关系与溯源记录", {"phase": "fusion", "identity_fusion": summary})
        return {"identity_fusion": summary, "missing_evidence_count": meta["missing_evidence"]}


@celery_app.task(name="app.tasks.extract_tasks.run_resolution_task",
                 bind=True, max_retries=0, acks_late=True)
def run_resolution_task(self, project_id: int, scope: str = "all",
                        thresholds: Optional[dict] = None,
                        blocking: str = "pinyin", review_baseline: Optional[int] = None,
                        resolve_raw: bool = False, replay: bool = False, model_config_id=None, extraction_health=None) -> dict:
    """三层实体消解（04 §5）：自动合并 + 待审聚类物化 review_items(entity_merge)。"""
    task_id = self.request.id
    set_task_progress(task_id, "queued", 1, "消解任务已入队", {"project_id": project_id},
                      queue="extract")
    try:
        # 统计随进度键累计下发（2026-12-07）：收集/判断/合并三个小步一完成
        # 就能显示灰色结论，不用等整个阶段收尾
        _acc = {"project_id": project_id}

        def _report(pct: int, msg: str, extra: Optional[dict] = None) -> None:
            if extra:
                _acc.update(extra)
            set_task_progress(task_id, "resolving", pct, msg, dict(_acc),
                              queue="extract")

        def _phase(phase: str, payload: dict) -> None:
            if phase == "load":
                _report(70, "已收集剩余对象与属性", payload)
            elif phase == "detect":
                _report(88, "已判断相似叫法", payload)
            else:
                _report(100, "合并重复叫法完成", payload)

        _report(2, "读取原始抽取结果")
        fusion = {}
        if not resolve_raw and scope == "all":
            from app.infrastructure.database import Project, SessionLocal
            with SessionLocal() as db:
                source = db.query(Project.graph_data["raw_extraction"]).filter_by(id=project_id).scalar()
                resolve_raw = bool(isinstance(source, dict) and source.get("state") == "raw" and not source.get("partial"))
        if resolve_raw:
            fusion = _resolve_raw(project_id, task_id, model_config_id, _report, replay, extraction_health)
            if fusion.get("status") == "failed":
                _acc.update(fusion)
                finish_task_progress(task_id, "failed", fusion["reason"], stats=dict(_acc))
                return dict(_acc)
        if is_cancelled(task_id):
            raise _TaskCancelled()
        _report(65, "检查剩余对象的同义称呼", {"phase": "synonyms", **fusion})
        from app.services.resolution_service import run_resolution

        stats = run_resolution(project_id, scope=scope, thresholds=thresholds,
                               blocking=blocking, progress_cb=_phase)
        stats.update(fusion)
        if resolve_raw:
            try:
                from app.services.copilot_diagnosis import schedule_first_diagnosis
                schedule_first_diagnosis(project_id, trigger="instance_extract")
            except Exception:
                pass
        stats["project_id"] = project_id
        # "待审"字样已去掉（2026-11-08 用户反馈）：简单模式低风险项随后由 AI 自动初审，
        # 中途报"X 待审"只会让用户以为要自己一条条处理；需人工的数量由完成消息统一说
        # 这里不报合并组数：相似叫法的最终判断在「结果核检」阶段由 AI 完成，
        # 此处 auto_merged 只是确定性合并数，提前报数会和小步明细对不上。
        _review_standalone(task_id, stats, review_baseline)
        finish_task_progress(task_id, "completed", "同义收敛完成", stats=stats)
        return {"status": "completed", **stats}
    except Exception as e:  # noqa: BLE001
        # 取消优先：LLM 调用刚超时/失败返回时可能已收到取消键——此时按取消收场，
        # 不得再以 failed 覆盖 cancel 端点已写的"已停止"终态（2026-11-06 实测覆盖）
        if is_cancelled(task_id):
            finish_task_progress(task_id, "cancelled", "用户取消",
                                 stats={"project_id": project_id})
            return {"status": "cancelled"}
        finish_task_progress(task_id, "failed", str(e)[:300], stats={"project_id": project_id})
        raise


@celery_app.task(name="app.tasks.extract_tasks.run_conflict_detection_task",
                 bind=True, max_retries=0, acks_late=True)
def run_conflict_detection_task(self, project_id: int,
                                types: Optional[list[str]] = None,
                                review_baseline: Optional[int] = None) -> dict:
    """冲突检测（04 §6）：消解之后运行，检出项物化 review_items(conflict_*)。"""
    task_id = self.request.id
    set_task_progress(task_id, "queued", 1, "冲突检测已入队", {"project_id": project_id},
                      queue="extract")
    try:
        from app.services.resolution_service import run_conflict_detection

        # 统计随进度键累计下发：扫描完成即可显示「发现 N 处说法不一致」
        _c_acc = {"project_id": project_id}

        def _c_report(pct: int, msg: str, extra: Optional[dict] = None) -> None:
            if extra:
                _c_acc.update(extra)
            set_task_progress(task_id, "detecting", pct, msg, dict(_c_acc),
                              queue="extract")

        def _c_phase(phase: str, payload: dict) -> None:
            if phase == "scan":
                _c_report(55, "已检查资料间矛盾", payload)
            else:
                _c_report(100, "判定处理完成", payload)

        _c_report(5, "冲突检测中…")
        stats = run_conflict_detection(project_id, types=types,
                                       progress_cb=_c_phase)
        stats["project_id"] = project_id
        # 措辞（2026-11-08 用户反馈）：冲突是"结果之间的不一致"，去处是审核确认，
        # 不是"检出问题等着修"——和下一阶段"结构自检：通过，无需修复"区分开
        _review_standalone(task_id, stats, review_baseline)
        finish_task_progress(task_id, "completed",
                             f"分歧检测完成：发现 {stats['detected']} 处说法不一致",
                             stats=stats)
        return {"status": "completed", **stats}
    except Exception as e:  # noqa: BLE001
        # 取消优先：LLM 调用刚超时/失败返回时可能已收到取消键——此时按取消收场，
        # 不得再以 failed 覆盖 cancel 端点已写的"已停止"终态（2026-11-06 实测覆盖）
        if is_cancelled(task_id):
            finish_task_progress(task_id, "cancelled", "用户取消",
                                 stats={"project_id": project_id})
            return {"status": "cancelled"}
        finish_task_progress(task_id, "failed", str(e)[:300], stats={"project_id": project_id})
        raise


@celery_app.task(name="app.tasks.extract_tasks.run_axiom_suggestion_task",
                 bind=True, max_retries=0, acks_late=True)
def run_axiom_suggestion_task(self, project_id: int, channel: str = "all",
                               review_baseline: Optional[int] = None) -> dict:
    """AI 公理扫描（O4-B18 双通道）异步化（S12）：进度分阶段上报 + 阶段边界取消。

    LLM 单次调用本身不可中断（阻塞 HTTP），取消在阶段边界生效：
    统计后 / LLM 返回后 / 物化前——取消即不物化任何审核项（已入画布数据零影响）。
    """
    task_id = self.request.id
    queue = (getattr(self.request, "delivery_info", None) or {}).get("routing_key") or "extract"
    set_task_progress(task_id, "queued", 5, "公理扫描已入队",
                      {"project_id": project_id}, queue=queue)
    db = None
    try:
        from app.infrastructure.database import SessionLocal
        from app.services.axiom_suggestion_service import run_axiom_suggestions

        db = SessionLocal()

        _acc = {"project_id": project_id}

        def _prog(pct: int, msg: str, extra: Optional[dict] = None) -> None:
            if is_cancelled(task_id):
                return
            if extra:
                _acc.update(extra)
            set_task_progress(task_id, "extracting", pct, msg, dict(_acc),
                              queue=queue)

        stats = run_axiom_suggestions(
            db, project_id, channel=channel,
            progress_cb=_prog,
            is_cancelled_fn=lambda: is_cancelled(task_id))
        if queue == "axioms":
            import resource
            stats["worker_peak_mb"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
        stats["project_id"] = project_id  # 进度查询端点按 stats.project_id 对账，缺失即 404
        if stats.get("cancelled"):
            finish_task_progress(task_id, "cancelled", "已取消（未物化任何审核项）",
                                 stats={"project_id": project_id})
            return {"status": "cancelled", **stats}
        _review_standalone(task_id, stats, review_baseline)
        finish_task_progress(task_id, "completed",
                             f"公理扫描完成：新增公理建议 {stats.get('review_created', 0)} 条"
                             + (f"，合并双佐证 {stats['merged_both']} 条"
                                if stats.get("merged_both") else ""),
                             stats=stats)
        return {"status": "completed", **stats}
    except Exception as e:  # noqa: BLE001
        if is_cancelled(task_id):
            finish_task_progress(task_id, "cancelled", "用户取消",
                                 stats={"project_id": project_id})
            return {"status": "cancelled"}
        finish_task_progress(task_id, "failed", str(e)[:300],
                             stats={"project_id": project_id})
        raise
    finally:
        if db is not None:
            db.close()


def dispatch_axiom_suggestion(project_id: int, channel: str = "all") -> dict:
    """派发 AI 公理扫描（详见 _dispatch）。返回 {"mode", "task_id"}。"""
    import os
    if os.getenv("AXIOM_ISOLATED_WORKER") == "1":
        job = run_axiom_suggestion_task.apply_async(
            args=(project_id,), kwargs={"channel": channel, "review_baseline": _review_baseline(project_id)},
            queue="axioms", expires=900, time_limit=7200, soft_time_limit=7140)
        return {"mode": "celery", "task_id": job.id}
    return _dispatch(
        run_axiom_suggestion_task,
        (project_id,),
        {"channel": channel},
        project_id)
