# SPDX-License-Identifier: Apache-2.0
"""数据本体 REST API（前缀 /api/data-ontology，独立于文档本体接口）。"""

from __future__ import annotations

import logging
import os
import uuid

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db, require_module, require_project_role
from app.core.exceptions import NotFoundError
from app.data_ontology import config
from app.data_ontology.llm import build_project_llm
from app.data_ontology.models import DataCatalogTable, DataOntologyVersion, SemTerm
from app.data_ontology.service import DataOntologyError, DataOntologyService
from app.infrastructure.database import Project, User

router = APIRouter(prefix="/api/data-ontology", tags=["data-ontology"],
                   dependencies=[Depends(require_module("data_ontology"))])

logger = logging.getLogger(__name__)

_MAX_UPLOAD_BYTES = config.MAX_UPLOAD_MB * 1024 * 1024


def _require_enabled() -> None:
    if not config.is_enabled():
        raise HTTPException(status_code=404, detail="数据本体功能未启用")


def _proj_or_404(db: Session, project_id: int) -> Project:
    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        raise NotFoundError(f"项目不存在: {project_id}")
    return proj


def _service(db: Session, project_id: int | None = None, *, fast: bool = False) -> DataOntologyService:
    llm = build_project_llm(db, project_id, fast=fast) if project_id is not None else None
    return DataOntologyService(db, llm=llm)


def _source_project(db: Session, source_id: int) -> int:
    service = DataOntologyService(db)
    try:
        return service.get_source(source_id).project_id
    except DataOntologyError as exc:
        raise NotFoundError(str(exc)) from exc


@router.get("/projects/{project_id}/sources")
def list_sources(
    project_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    service = DataOntologyService(db)
    return [
        {
            "id": s.id,
            "name": s.name,
            "kind": s.kind,
            "dialect": s.dialect,
            "status": s.status,
            "last_scan_at": s.last_scan_at.isoformat() if s.last_scan_at else None,
            "created_at": s.created_at.isoformat() if s.created_at else None,
        }
        for s in service.list_sources(project_id)
    ]


@router.post("/projects/{project_id}/sources/upload")
async def upload_source(
    project_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """上传 CSV/XLSX，建立独立 SQLite 数据源（不写入文档管线）。"""
    _require_enabled()
    require_project_role(project_id, "editor", user, db)
    _proj_or_404(db, project_id)
    filename = os.path.basename(file.filename or "upload.csv")
    lower = filename.lower()
    if not lower.endswith((".csv", ".xlsx", ".xls", ".txt", ".sqlite", ".db", ".sqlite3")):
        raise HTTPException(status_code=400, detail="仅支持 SQLite / CSV / XLSX")

    tmp_dir = os.path.join(config.store_dir(), "_incoming")
    os.makedirs(tmp_dir, exist_ok=True)
    tmp_path = os.path.join(tmp_dir, f"{uuid.uuid4().hex}_{filename}")
    size = 0
    with open(tmp_path, "wb") as handle:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > _MAX_UPLOAD_BYTES:
                handle.close()
                os.remove(tmp_path)
                raise HTTPException(
                    status_code=413, detail=f"文件超过 {config.MAX_UPLOAD_MB}MB 上限"
                )
            handle.write(chunk)

    service = _service(db, project_id)
    try:
        if lower.endswith((".sqlite", ".db", ".sqlite3")):
            source, _table_count = service.create_sqlite_source(
                project_id, filename, tmp_path, user.id
            )
        else:
            source = service.create_file_source(project_id, filename, tmp_path, user.id)
        service.scan_source(source.id)
    except DataOntologyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
    return {
        "id": source.id,
        "name": source.name,
        "status": source.status,
        "tables": db.query(DataCatalogTable).filter_by(source_id=source.id).count(),
    }


@router.post("/projects/{project_id}/sources/db")
def create_db_source(
    project_id: int,
    payload: dict,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """接入库型只读数据源（MySQL / PostgreSQL：host/port/user/password/database[/schema]）。"""
    _require_enabled()
    require_project_role(project_id, "editor", user, db)
    _proj_or_404(db, project_id)
    service = DataOntologyService(db)
    dialect = str(payload.get("dialect") or "mysql").strip().lower()
    default_name = "PostgreSQL" if dialect.startswith("postgres") else "MySQL"
    try:
        source, table_count = service.create_db_source(
            project_id,
            str(payload.get("name") or payload.get("database") or default_name),
            payload,
            user.id,
            dialect=dialect,
        )
        service.scan_source(source.id, generate_descriptions=False)
    except DataOntologyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "id": source.id,
        "name": source.name,
        "dialect": source.dialect,
        "tables": table_count,
    }


@router.post("/sources/{source_id}/scan")
def scan_source(
    source_id: int,
    generate_descriptions: bool = True,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    project_id = _source_project(db, source_id)
    require_project_role(project_id, "editor", user, db)
    service = _service(db, project_id)
    try:
        return service.scan_source(
            source_id, generate_descriptions=generate_descriptions
        )
    except DataOntologyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/sources/{source_id}/catalog")
def get_catalog(
    source_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    project_id = _source_project(db, source_id)
    require_project_role(project_id, "viewer", user, db)
    return DataOntologyService(db).catalog_tree(source_id)


@router.delete("/sources/{source_id}")
def delete_source(
    source_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    project_id = _source_project(db, source_id)
    require_project_role(project_id, "editor", user, db)
    DataOntologyService(db).delete_source(source_id)
    return {"ok": True}


@router.post("/sources/{source_id}/reset")
def reset_source(
    source_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """清空该数据源的语义层，保留目录，用于重新编译。"""
    _require_enabled()
    project_id = _source_project(db, source_id)
    require_project_role(project_id, "editor", user, db)
    return DataOntologyService(db).reset_source_semantic(source_id)


@router.post("/sources/{source_id}/compile")
def compile_source(
    source_id: int,
    run_metrics: bool = True,
    async_mode: bool = Query(False, alias="async"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    project_id = _source_project(db, source_id)
    require_project_role(project_id, "editor", user, db)
    if async_mode:
        from app.data_ontology.tasks import compile_source_task

        run = DataOntologyService(db).create_compile_run(source_id)
        task = compile_source_task.delay(source_id, run_metrics, run.id)
        return {
            "task_id": task.id,
            "run_id": run.id,
            "status": "queued",
            "source_id": source_id,
        }
    service = _service(db, project_id)
    try:
        return service.compile_source(source_id, run_metrics=run_metrics)
    except DataOntologyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/runs/{run_id}")
def get_run(
    run_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    service = DataOntologyService(db)
    run = service.get_run(run_id)
    require_project_role(run.project_id, "viewer", user, db)
    return _run_payload(run)


@router.get("/sources/{source_id}/runs/latest")
def latest_run(
    source_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    project_id = _source_project(db, source_id)
    require_project_role(project_id, "viewer", user, db)
    run = DataOntologyService(db).latest_run(source_id)
    if run is None:
        return None
    return _run_payload(run)


def _run_payload(run) -> dict:
    return {
        "id": run.id,
        "source_id": run.source_id,
        "project_id": run.project_id,
        "status": run.status,
        "stages": run.stages or [],
        "stats": run.stats or {},
        "error": run.error,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }


@router.get("/tasks/{task_id}")
def get_task(task_id: str):
    """异步编译任务状态（Celery result backend）。"""
    _require_enabled()
    from celery.result import AsyncResult

    from app.tasks.celery_app import celery_app

    result = AsyncResult(task_id, app=celery_app)
    payload = {"task_id": task_id, "state": result.state}
    if result.ready():
        payload["result"] = result.result
    return payload


@router.get("/projects/{project_id}/terms")
def list_terms(
    project_id: int,
    source_id: int | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    return DataOntologyService(db).list_terms(project_id, source_id)


@router.get("/projects/{project_id}/status")
def structured_status(
    project_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """项目是否已经具备「结构化数据本体」，供 my-projects / 问答页判断走哪条链路。"""
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    service = DataOntologyService(db)
    sources = []
    for src in service.list_sources(project_id):
        terms = service.list_terms(project_id, src.id)
        latest = service.latest_run(src.id)
        sources.append(
            {
                "id": src.id,
                "name": src.name,
                "kind": src.kind,
                "dialect": src.dialect,
                "status": src.status,
                "tables": len(service.catalog_tree(src.id).get("tables") or []),
                "terms": len(terms),
                "relationships": len(service.list_relationships(project_id, src.id)),
                "metrics": len(service.list_metrics(project_id, src.id)),
                "compiled": bool(terms),
                "last_run": {
                    "id": latest.id,
                    "status": latest.status,
                    "finished_at": latest.finished_at.isoformat() if latest.finished_at else None,
                }
                if latest
                else None,
            }
        )
    ready = [item for item in sources if item["compiled"]]
    return {
        "project_id": project_id,
        "has_sources": bool(sources),
        "ready": bool(ready),
        "default_source_id": ready[0]["id"] if ready else (sources[0]["id"] if sources else None),
        "sources": sources,
    }


@router.get("/projects/{project_id}/graph")
def graph_view(
    project_id: int,
    source_id: int | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    return DataOntologyService(db).graph_view(project_id, source_id)


@router.get("/projects/{project_id}/families")
def list_families(
    project_id: int,
    source_id: int | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    return DataOntologyService(db).list_families(project_id, source_id)


@router.get("/projects/{project_id}/reviews")
def list_reviews(
    project_id: int,
    status: str | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    return DataOntologyService(db).list_reviews(project_id, status)


@router.post("/projects/{project_id}/reviews/{item_id}/decide")
def decide_review(
    project_id: int,
    item_id: int,
    payload: dict,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    require_project_role(project_id, "editor", user, db)
    _proj_or_404(db, project_id)
    try:
        return DataOntologyService(db).decide_review(
            project_id, item_id, str(payload.get("action") or ""), user.id
        )
    except DataOntologyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/projects/{project_id}/relationships")
def list_relationships(
    project_id: int,
    source_id: int | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    return DataOntologyService(db).list_relationships(project_id, source_id)


@router.get("/projects/{project_id}/metrics")
def list_metrics(
    project_id: int,
    source_id: int | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    return DataOntologyService(db).list_metrics(project_id, source_id)


@router.post("/projects/{project_id}/metrics")
def create_metric(
    project_id: int,
    payload: dict,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    require_project_role(project_id, "editor", user, db)
    _proj_or_404(db, project_id)
    service = DataOntologyService(db)
    try:
        metric = service.add_metric(
            project_id,
            str(payload.get("name") or ""),
            str(payload.get("expression") or ""),
            str(payload.get("description") or ""),
            payload.get("owner_term_id"),
        )
    except DataOntologyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"id": metric.id, "name": metric.name}


@router.post("/projects/{project_id}/terms/{term_id}/certify")
def certify_term(
    project_id: int,
    term_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    require_project_role(project_id, "editor", user, db)
    term = (
        db.query(SemTerm)
        .filter(SemTerm.id == term_id, SemTerm.project_id == project_id)
        .first()
    )
    if term is None:
        raise NotFoundError("Term 不存在")
    term.certified = True
    db.commit()
    return {"id": term.id, "certified": True}


@router.get("/projects/{project_id}/mapping-bundle")
def mapping_bundle(
    project_id: int,
    source_id: int | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """预留结合接缝：当前没有消费者，后续对齐只读此包。"""
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    return DataOntologyService(db).export_bundle(project_id, source_id)


@router.post("/sources/{source_id}/query-history")
def record_query_history(
    source_id: int,
    payload: dict,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    project_id = _source_project(db, source_id)
    require_project_role(project_id, "editor", user, db)
    sql_text = str(payload.get("sql_text") or "").strip()
    if not sql_text:
        raise HTTPException(status_code=400, detail="sql_text 不能为空")
    row = DataOntologyService(db).record_query_history(
        source_id, sql_text, payload.get("question")
    )
    return {"id": row.id}


@router.get("/projects/{project_id}/query-history")
def list_query_history(
    project_id: int,
    source_id: int | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    return DataOntologyService(db).list_query_history(project_id, source_id)


@router.post("/projects/{project_id}/ask")
def ask(
    project_id: int,
    payload: dict,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """结构化数据本体问答（对齐 auto-ontology：解析术语→连接路径→SQL→核对→执行→成文）。"""
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    from app.data_ontology import qa as qa_module

    question = str(payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="question 不能为空")
    source_id = payload.get("source_id")
    service = _service(db, project_id, fast=True)
    try:
        return qa_module.answer_question(
            service,
            project_id,
            question,
            source_id=int(source_id) if source_id else None,
            max_rows=int(payload.get("max_rows") or qa_module.DEFAULT_MAX_ROWS),
            # SQL 这一跳保留思考模式（关掉会丢条件/选错连接路径），其余两跳关掉换速度
            sql_llm=build_project_llm(db, project_id),
        )
    except qa_module.QAError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/projects/{project_id}/ask/jobs")
def ask_submit(
    project_id: int,
    payload: dict,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """提交一次结构化问答，立刻拿 job_id。

    问答链路里有 2–3 次 LLM 调用（选表 / 生成 SQL / 成文），单次 5–30 秒；
    同步等会让前端"转半天"。这里放后台线程跑，前端轮询 /ask/jobs/{job_id}
    就能一边看已完成步骤一边等结果。
    """
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    from app.data_ontology import qa as qa_module
    from app.data_ontology.qa_jobs import qa_jobs

    question = str(payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="question 不能为空")
    source_id = int(payload["source_id"]) if payload.get("source_id") else None
    max_rows = int(payload.get("max_rows") or qa_module.DEFAULT_MAX_ROWS)

    def run(job, on_step) -> None:
        # 线程里没有请求作用域的 Session，自己开一个用完就关；
        # LLM 也要在这里按项目重新装配（build_project_llm 依赖项目配置）
        from app.infrastructure.database import SessionLocal

        session = SessionLocal()
        try:
            service = DataOntologyService(
                session, llm=build_project_llm(session, project_id, fast=True)
            )
            result = qa_module.answer_question(
                service,
                project_id,
                question,
                source_id=source_id,
                max_rows=max_rows,
                sql_llm=build_project_llm(session, project_id),
                on_step=on_step,
            )
            qa_jobs.finish(job, result)
        finally:
            session.close()

    # 同一项目里还在跑的旧问答先停掉：用户已经换问题了，旧的那路没必要继续占模型额度。
    # 必须在 submit 之前做——submit 会把新任务立刻标成 running，之后再 cancel 会把自己也停掉。
    stale = qa_jobs.cancel_running(project_id)
    if stale:
        logger.info(f"[data-ontology] 新提问取消同项目旧任务 {stale} 个（project={project_id}）")
    job = qa_jobs.submit(project_id, question, run)
    return {"job_id": job.id, "status": job.status, "question": question}


@router.post("/projects/{project_id}/ask/jobs/{job_id}/cancel")
def ask_cancel(
    project_id: int,
    job_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """停止一次结构化问答（2026-12-11）。

    前端点「停止」后，后台线程原来会继续把 2–3 次 LLM 调用跑完，用户再提问时几路
    请求互相抢配额，看起来就是"卡住 / 反复横跳"。这里给一个显式取消入口：
    链路在下一个步骤边界抛 `QACancelled` 退出，结果不再回写。
    """
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    from app.data_ontology.qa_jobs import qa_jobs

    return {"cancelled": qa_jobs.cancel(job_id, project_id)}


@router.get("/projects/{project_id}/ask/jobs/{job_id}")
def ask_job(
    project_id: int,
    job_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """查询问答进度：running 时返回已完成的 steps，done 时带完整结果。"""
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    from app.data_ontology.qa_jobs import qa_jobs

    job = qa_jobs.get(job_id, project_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期，请重新提问")
    return job.snapshot()


@router.get("/projects/{project_id}/export/r2rml")
def export_r2rml(
    project_id: int,
    source_id: int | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    ttl = DataOntologyService(db).export_r2rml(project_id, source_id)
    return {"format": "r2rml", "content": ttl}


@router.get("/projects/{project_id}/export/model")
def export_model_document(
    project_id: int,
    source_id: int | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """导出 data-ontology-model.v1：目录 + Term/属性 + 关系 + 指标 + 家族。"""
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    from app.data_ontology import interchange

    document = interchange.build_model_document(
        DataOntologyService(db), project_id, source_id
    )
    return {"format": "model", "content": interchange.dump_yaml(document)}


@router.get("/projects/{project_id}/export/ossie")
def export_ossie_document(
    project_id: int,
    source_id: int | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """导出 Apache Ossie 风格文档（ontology + mapping 两段 YAML）。"""
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    from app.data_ontology import interchange

    document = interchange.build_model_document(
        DataOntologyService(db), project_id, source_id
    )
    ossie = interchange.to_ossie_document(document)
    return {"format": "ossie", "content": interchange.dump_yaml(ossie)}


@router.post("/projects/{project_id}/import")
def import_document(
    project_id: int,
    payload: dict,
    source_id: int | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """导入模型文档（model / ossie YAML 自动识别）或 R2RML Turtle（只补不删）。"""
    _require_enabled()
    require_project_role(project_id, "editor", user, db)
    _proj_or_404(db, project_id)
    from app.data_ontology import interchange

    fmt = str(payload.get("format") or "model").strip().lower()
    content = str(payload.get("content") or "")
    if not content.strip():
        raise HTTPException(status_code=400, detail="content 不能为空")
    service = DataOntologyService(db)
    try:
        if fmt == "r2rml":
            stats = interchange.import_r2rml(
                service, content, project_id, source_id=source_id
            )
        else:
            document = interchange.load_document(content)
            document["project_id"] = project_id
            stats = interchange.import_document(service, document, source_id=source_id)
    except interchange.InterchangeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"format": fmt, "project_id": project_id, **stats}


@router.get("/projects/{project_id}/versions")
def list_versions(
    project_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    _require_enabled()
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    rows = (
        db.query(DataOntologyVersion)
        .filter(DataOntologyVersion.project_id == project_id)
        .order_by(DataOntologyVersion.version_no.desc())
        .limit(50)
        .all()
    )
    return [
        {
            "id": v.id,
            "version_no": v.version_no,
            "kind": v.kind,
            "stats": v.stats,
            "checksum": v.checksum,
            "created_at": v.created_at.isoformat() if v.created_at else None,
        }
        for v in rows
    ]
