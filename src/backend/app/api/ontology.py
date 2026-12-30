import json
import os
import re
import tempfile
from datetime import datetime
from typing import Any, Literal, Optional
from urllib.parse import quote

import pandas as pd
import requests as req
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, Field
from rdflib import OWL, RDF, RDFS, Graph
from sqlalchemy.orm import Session
from sse_starlette.sse import EventSourceResponse

from app.api.auth import get_current_user
from app.core.config import ensure_dirs, settings
from app.core.deps import is_super_admin, require_module
from app.core.logging import logger
from app.infrastructure.database import KnowledgeDomain, OntologyVersion, Project, ProjectMember, Publication, ReviewItem, UploadedDocument, User, get_db
from app.infrastructure.neo4j_client import neo4j_client
from app.schemas.extraction import (
    SaveGraphRequest,
)
from app.schemas.ontology import ProjectBrief, ProjectCreate, ProjectListItem, ProjectResponse, ProjectUpdate

router = APIRouter(prefix="/api/projects", tags=["projects"])

# ─────────────────────────────────────────────
#  CRUD 基础接口（保持不变）
# ─────────────────────────────────────────────

def _build_project_list_items(db: Session, rows: list[Project], *,
                              running_ids: Optional[set] = None,
                              scheduled_ids: Optional[set] = None,
                              scheduled_info: Optional[dict] = None) -> list[ProjectBrief]:
    """把 Project 行补齐为列表项（状态/类数/实例数），/my 与分页接口共用。

    类数/节点数走 SQL JSON_LENGTH，不把 graph_data 读进 Python；构建中/定时状态
    一次 SCAN Redis 批量取，避免逐项目两次 GET。
    """
    from sqlalchemy import func as sa_func

    from app.infrastructure.database import Entity
    from app.tasks.pipeline_tasks import (
        pipeline_active_project_ids,
        pipeline_scheduled_info,
    )

    if not rows:
        return []

    ids = [p.id for p in rows if p.id is not None]
    if running_ids is None or scheduled_ids is None:
        running_ids, scheduled_ids = pipeline_active_project_ids()
    # 定时时间只在有已定时项目时才多扫一次 Redis（多数列表为空，零开销）
    if scheduled_info is None and scheduled_ids:
        scheduled_info = pipeline_scheduled_info()

    inst_counts: dict = dict(
        db.query(Entity.project_id, sa_func.count())
        .filter(Entity.project_id.in_(ids),
                Entity.is_class_node.is_(False),
                # 与构建结果页同口径：合并/驳回的实例都不算（列表此前只排 merged，
                # 会比重检后的真实实例数偏大）
                Entity.status.notin_(("merged", "rejected")))
        .group_by(Entity.project_id).all())

    # 比发布版本新的构建版本存在 → 「已发布但内容已更新」（重新构建过、可重新发布）
    pub_ver = dict(db.query(Publication.project_id, sa_func.max(Publication.version_id))
                   .filter(Publication.project_id.in_(ids),
                           Publication.status == "published")
                   .group_by(Publication.project_id).all())
    latest_ver = dict(db.query(OntologyVersion.project_id, sa_func.max(OntologyVersion.id))
                      .filter(OntologyVersion.project_id.in_(ids))
                      .group_by(OntologyVersion.project_id).all())

    # 列表统计：只取两个 JSON 数组长度，不传输整列 graph_data
    cls_expr = _project_class_count_expr(db)
    if cls_expr is None:
        cls_expr = sa_func.literal(0)
    node_expr = _project_node_count_expr(db)
    if node_expr is None:
        node_expr = sa_func.literal(0)
    arch_expr = _project_archived_count_expr(db)
    if arch_expr is None:
        arch_expr = sa_func.literal(0)
    counts: dict = {
        pid: (int(cls_n or 0), int(node_n or 0), int(arch_n or 0))
        for pid, cls_n, node_n, arch_n in db.query(
            Project.id, cls_expr.label("cls_total"), node_expr.label("nodes_total"),
            arch_expr.label("archived_total"))
        .filter(Project.id.in_(ids)).all()
    }

    out: list[ProjectBrief] = []
    for p in rows:
        classes_total, nodes_total, archived_total = counts.get(p.id, (0, 0, 0))
        # 归档类仍留在 schema.classes 里（读取时过滤），列表此前直接把数组长度当类数，
        # 会出现「列表 218 类 / 详情 113 类」。这里扣掉归档，与构建结果页同口径。
        classes_total = max(0, classes_total - archived_total)
        item = ProjectBrief.model_validate(p)
        # 判定顺序（2026-11-09 测试4）：构建中/待构建 > 已发布 > 已构建 > 草稿——
        # 发布后重新构建必须显示「构建中」，不能被 is_published 吞掉
        if p.id is not None and p.id in running_ids:
            item.status = "building"
        elif p.id is not None and p.id in scheduled_ids:
            item.status = "scheduled"
        elif p.is_published:
            item.status = "published"
            item.stale_published = bool(
                latest_ver.get(p.id) and pub_ver.get(p.id)
                and latest_ver[p.id] > pub_ver[p.id])
        elif classes_total > 0:
            item.status = "ready"
        else:
            item.status = "draft"
        item.classes_total = classes_total
        item.nodes_total = nodes_total
        item.instances_total = int(inst_counts.get(p.id, 0))
        _sched = (scheduled_info or {}).get(p.id) if scheduled_info else None
        if _sched:
            item.scheduled_at = _sched.get("fire_at")
            item.schedule = {k: _sched.get(k)
                             for k in ("depth", "restart", "trigger_user_id")}
        out.append(item)
    return out


class ProjectPage(BaseModel):
    """分页项目列表响应。"""
    items: list[ProjectBrief]
    total: int
    page: int
    page_size: int
    pages: int
    has_next: bool
    has_prev: bool
    structured_enabled: bool = False
    structured_counts: dict[int, int]


# 获取我的项目列表（兼容旧接口：不分页）
@router.get("/my", response_model=list[ProjectBrief])
def get_my_projects(scope: str = "mine", current_user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    """我的项目列表；scope=all 仅超级管理员可用，返回全部项目（含归属人）。

    每行附生命周期状态（2026-11 列表视图改版）：building > scheduled > published >
    ready > draft；类数/实例数/节点数在 SQL 侧统计。列表不返回 graph_data——
    图谱由单个项目详情接口按需加载。
    """
    from sqlalchemy.orm import joinedload, load_only

    q = db.query(Project).options(
        joinedload(Project.owner),
        joinedload(Project.domain),
        load_only(Project.id, Project.name, Project.description, Project.owner_id,
                  Project.domain_id, Project.is_published, Project.schema_locked,
                  Project.created_at, Project.updated_at))
    if scope == "all":
        if not is_super_admin(current_user):
            raise HTTPException(status_code=403, detail="仅超级管理员可查看全部项目")
        rows = q.order_by(Project.id).all()
    else:
        rows = q.filter(Project.owner_id == current_user.id).order_by(Project.id).all()
    return _build_project_list_items(db, rows)


def _structured_available(user: User, db: Session) -> bool:
    from app.core.deps import ensure_module
    from app.core.exceptions import ForbiddenError
    from app.data_ontology.config import is_enabled
    if not is_enabled():
        return False
    try:
        ensure_module(user, db, "data_ontology")
    except ForbiddenError:
        return False
    return True


@router.get("/structured-enabled")
def structured_enabled(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return {"enabled": _structured_available(current_user, db)}


@router.get("/accessible/options")
def accessible_options(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    # Selection needs neither graph counts nor publication or pipeline state.
    member = db.query(ProjectMember.project_id).filter(ProjectMember.user_id == current_user.id)
    rows = db.query(Project.id, Project.name).filter(
        (Project.owner_id == current_user.id) | Project.id.in_(member)
    ).order_by(Project.id.desc())
    return [{"id": pid, "name": name} for pid, name in rows]


@router.get("/accessible", response_model=list[ProjectBrief])
def get_accessible_projects(current_user: User = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    """当前用户可访问的项目（自己拥有的 + 被授权成员的项目），供问答等页面按当前权限选择。

    与 /my 不同：/my 仅返回 owner 项目；普通成员此前无法在问答页选择被授权的项目。
    已发布项目的公共只读访问不混入个人列表，避免把全站公共资产塞进下拉。
    """
    from sqlalchemy.orm import load_only

    owned_ids = {int(x[0]) for x in db.query(Project.id).filter(
        Project.owner_id == current_user.id).all()}
    member_ids = {int(x[0]) for x in db.query(ProjectMember.project_id).filter(
        ProjectMember.user_id == current_user.id).all()}
    ids = sorted(owned_ids | member_ids)
    if not ids:
        return []
    rows = (db.query(Project).options(load_only(
                Project.id, Project.name, Project.description, Project.owner_id,
                Project.domain_id, Project.is_published, Project.schema_locked, Project.created_at, Project.updated_at))
            .filter(Project.id.in_(ids)).order_by(Project.id).all())
    return _build_project_list_items(db, rows)


@router.get("/my/counts")
def my_project_counts(scope: str = "mine", current_user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    from app.tasks.pipeline_tasks import pipeline_active_project_ids
    if scope == "all" and not is_super_admin(current_user):
        raise HTTPException(status_code=403, detail="仅超级管理员可查看全部项目")
    running, scheduled = pipeline_active_project_ids()
    query = db.query(Project.id, Project.is_published, _project_class_count_expr(db),
                     _project_archived_count_expr(db))
    if scope != "all":
        query = query.filter(Project.owner_id == current_user.id)
    counts = dict.fromkeys(_PROJECT_STATUS_VALUES, 0)
    for pid, published, classes, archived in query:
        status = ("building" if pid in running else "scheduled" if pid in scheduled else
                  "published" if published else "ready" if (classes or 0) > (archived or 0) else "draft")
        counts[status] += 1
    return dict(counts, total=sum(counts.values()))


# 获取我的项目列表（分页）
# 排序字段白名单：只允许数据库真实列，避免把前端参数拼进 SQL
_PROJECT_SORT_COLUMNS = {
    "id": Project.id,
    "name": Project.name,
    "created_at": Project.created_at,
    "updated_at": Project.updated_at,
}


def _escape_like(value: str) -> str:
    """转义 LIKE 通配符，搜索词里的 % / _ 按字面量匹配。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# 列表展示状态（与 _build_project_list_items 的判定顺序一致）
_PROJECT_STATUS_VALUES = ("draft", "scheduled", "building", "ready", "published")


def _project_class_count_expr(db: Session):
    """SQL 侧类数量：schema.classes 数组长度（列表统计与 draft/ready 过滤共用）。

    与 /my 展示口径基本一致；唯一差异是 SQL 不校验 label 是否为空，极端脏数据下
    ready/draft 边界可能与展示相差一条。
    """
    from sqlalchemy import func

    dialect = db.get_bind().dialect.name
    if dialect == "mysql":
        return func.coalesce(
            func.json_length(Project.graph_data, "$.schema.classes"), 0)
    if dialect == "sqlite":
        return func.coalesce(
            func.json_array_length(func.json_extract(Project.graph_data, "$.schema.classes")), 0)
    return None


def _project_node_count_expr(db: Session):
    """SQL 侧画布节点数：graph_data.nodes 数组长度（首页总节点统计用）。"""
    from sqlalchemy import func

    dialect = db.get_bind().dialect.name
    if dialect == "mysql":
        return func.coalesce(
            func.json_length(Project.graph_data, "$.nodes"), 0)
    if dialect == "sqlite":
        return func.coalesce(
            func.json_array_length(func.json_extract(Project.graph_data, "$.nodes")), 0)
    return None


def _project_archived_count_expr(db: Session):
    """SQL 侧归档类数量：schema.archived_classes 数组长度。

    schema.classes 里保留归档类（读取时按 archived_labels 过滤），列表统计必须扣掉，
    否则会出现「列表 218 类 / 进入项目 113 类」的口径差。
    """
    from sqlalchemy import func

    dialect = db.get_bind().dialect.name
    if dialect == "mysql":
        return func.coalesce(
            func.json_length(Project.graph_data, "$.schema.archived_classes"), 0)
    if dialect == "sqlite":
        return func.coalesce(
            func.json_array_length(func.json_extract(
                Project.graph_data, "$.schema.archived_classes")), 0)
    return None


@router.get("/my/paged", response_model=ProjectPage)
def get_my_projects_paged(
    scope: str = "mine",
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    keyword: Optional[str] = Query(None, max_length=100,
                                   description="按项目名称/描述/知识域搜索；超级管理员 scope=all 时也匹配归属人用户名；纯数字额外按项目 ID 精确匹配"),
    status: Optional[list[str]] = Query(
        None, description="状态筛选，可重复传或逗号分隔：draft/scheduled/building/ready/published"),
    sort_by: Literal["id", "name", "created_at", "updated_at"] = Query(
        "id", description="排序字段"),
    order: Literal["asc", "desc"] = Query("asc", description="排序方向"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """分页版 /my；scope=all 仅超级管理员可用。

    page 从 1 开始；page_size 最大 100。返回 total/pages/has_next/has_prev，
    便于前端直接做分页器，不需要再额外请求总数。

    keyword 只做一次 LIKE 过滤（name/description/domains，scope=all 时加
    owner.username）；status 支持多选（重复参数或逗号分隔），取值与列表展示
    的状态一致；分页与排序都在数据库侧完成，total 是过滤后的总数。
    """
    from sqlalchemy import and_, false, func, or_, true
    from sqlalchemy import func as sa_func
    from sqlalchemy.orm import joinedload, load_only

    if scope == "all" and not is_super_admin(current_user):
        raise HTTPException(status_code=403, detail="仅超级管理员可查看全部项目")

    count_q = db.query(sa_func.count(Project.id))
    rows_q = db.query(Project)
    if scope != "all":
        count_q = count_q.filter(Project.owner_id == current_user.id)
        rows_q = rows_q.filter(Project.owner_id == current_user.id)

    kw = (keyword or "").strip()
    if kw:
        like = f"%{_escape_like(kw)}%"
        cond = or_(
            Project.name.ilike(like, escape="\\"),
            Project.description.ilike(like, escape="\\"),
            Project.domains.ilike(like, escape="\\"),
        )
        if kw.isdigit():
            cond = or_(cond, Project.id == int(kw))
        if scope == "all":
            # outerjoin：owner 为空的老数据也要能按名称/描述命中
            rows_q = rows_q.outerjoin(Project.owner)
            count_q = count_q.outerjoin(Project.owner)
            cond = or_(cond, User.username.ilike(like, escape="\\"))
        rows_q = rows_q.filter(cond)
        count_q = count_q.filter(cond)

    # 状态筛选：building/scheduled 存在 Redis，其余可由数据库列 + graph_data 推出；
    # 判定顺序必须与 _build_project_list_items 一致（构建中 > 待构建 > 已发布 > 已构建 > 草稿）
    wanted = {s.strip() for item in (status or []) for s in str(item).split(",") if s.strip()}
    running_ids: Optional[set] = None
    sched_ids: Optional[set] = None
    unknown = sorted(wanted - set(_PROJECT_STATUS_VALUES))
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"未知的项目状态：{', '.join(unknown)}；可选：{', '.join(_PROJECT_STATUS_VALUES)}")
    if wanted:
        from app.tasks.pipeline_tasks import pipeline_active_project_ids

        running_ids, sched_ids = pipeline_active_project_ids()
        running_cond = Project.id.in_(running_ids) if running_ids else false()
        sched_cond = Project.id.in_(sched_ids) if sched_ids else false()
        if running_ids:  # 构建中优先于待构建
            sched_cond = and_(sched_cond, ~Project.id.in_(running_ids))
        idle_parts = []
        if running_ids:
            idle_parts.append(~Project.id.in_(running_ids))
        if sched_ids:
            idle_parts.append(~Project.id.in_(sched_ids))
        idle_cond = and_(*idle_parts) if idle_parts else true()
        not_published = func.coalesce(Project.is_published, false()).is_(False)

        preds = []
        if "building" in wanted:
            preds.append(running_cond)
        if "scheduled" in wanted:
            preds.append(sched_cond)
        if "published" in wanted:
            preds.append(and_(idle_cond, Project.is_published.is_(True)))
        if wanted & {"draft", "ready"}:
            cls_expr = _project_class_count_expr(db)
            if cls_expr is None:
                raise HTTPException(
                    status_code=400,
                    detail="当前数据库不支持按 draft/ready 状态筛选")
            arch_expr = _project_archived_count_expr(db)
            if arch_expr is None:  # 表达式不能走 `or`（SQLAlchemy 禁止子句真值判断）
                arch_expr = func.literal(0)
            active_cls = cls_expr - arch_expr
            if "ready" in wanted:
                preds.append(and_(idle_cond, not_published, active_cls > 0))
            if "draft" in wanted:
                preds.append(and_(idle_cond, not_published, active_cls == 0))
        status_cond = or_(*preds)
        count_q = count_q.filter(status_cond)
        # draft/ready 的判定要读 graph_data（json_length），把它留在排序查询的
        # WHERE 里会让 filesort 把宽行带进排序缓冲区，MySQL 报 1038
        # "Out of sort memory"（2026-12-14 项目筛选实测：ready 103 行 + 按时间
        # 排序必现，draft 30 行不触发）。把谓词收进 ID 子查询，外层只排轻量行。
        from sqlalchemy import select as sa_select

        id_sub = sa_select(Project.id).where(status_cond)
        if scope != "all":
            id_sub = id_sub.where(Project.owner_id == current_user.id)
        rows_q = rows_q.filter(Project.id.in_(id_sub.scalar_subquery()))

    sort_col = _PROJECT_SORT_COLUMNS[sort_by]
    order_by = [sort_col.asc() if order == "asc" else sort_col.desc()]
    if sort_by != "id":
        order_by.append(Project.id.asc())  # 稳定分页：同值再按 id 兜底

    total = int(count_q.scalar() or 0)
    rows = (rows_q.options(
                joinedload(Project.owner),
                joinedload(Project.domain),
                load_only(Project.id, Project.name, Project.description, Project.owner_id,
                          Project.domain_id, Project.is_published, Project.schema_locked,
                          Project.created_at, Project.updated_at))
            .order_by(*order_by)
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all())
    items = _build_project_list_items(db, rows,
                                      running_ids=running_ids, scheduled_ids=sched_ids)
    pages = (total + page_size - 1) // page_size
    available = _structured_available(current_user, db)
    structured_counts = {}
    if available and rows:
        from app.data_ontology.models import DataSource, SemTerm
        # Same default as the status endpoint: newest compiled source per project.
        counts_by_source = (db.query(DataSource.project_id, DataSource.id, func.count(SemTerm.id))
            .join(SemTerm, and_(SemTerm.source_id == DataSource.id, SemTerm.project_id == DataSource.project_id))
            .filter(DataSource.project_id.in_([row.id for row in rows]))
            .group_by(DataSource.project_id, DataSource.id).order_by(DataSource.id.desc()))
        for pid, _, count in counts_by_source:
            structured_counts.setdefault(pid, count)
    return ProjectPage(
        structured_counts=structured_counts,
        structured_enabled=available,
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
        has_next=page < pages,
        has_prev=page > 1,
    )


# 获取公共已发布项目
@router.get("/public", response_model=list[ProjectResponse])
def get_public_projects(db: Session = Depends(get_db)):
    projects = db.query(Project).filter(Project.is_published == True).all()
    return projects

# 获取单个项目详情
@router.get("/{project_id}", response_model=ProjectListItem)
def get_project(project_id: int, lean: bool = Query(False),
                current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from sqlalchemy.orm import defer, joinedload

    # 先做存在性与权限校验（仅取窄列），避免未授权请求把超大 graph_data
    # 整行读进 Python（项目 411 的 34MB JSON 曾被未授权请求加载耗时 39s）。
    exists = db.query(Project.id).filter(Project.id == project_id).first()
    if not exists:
        raise HTTPException(status_code=404, detail="Project not found")
    from app.core.deps import require_project_role
    require_project_role(project_id, "viewer", current_user, db)  # R11：超管直通/成员/owner/已发布公开
    # 使用 joinedload 预加载 domain 和 owner 信息
    q = db.query(Project).options(
        joinedload(Project.domain),
        joinedload(Project.owner)
    )
    if lean:
        # 轻量详情只给身份与状态：绝不能把整行 graph_data 读进 Python
        # （单项目可达数十 MB，2026-12-14 项目 409 实测 lean 也要 1.9s）。
        q = q.options(defer(Project.graph_data), defer(Project.ttl_content))
    project = q.filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    # 状态机与列表同口径（DB 的 status 列是旧字段常驻 draft——详情页头部
    # 状态标签必须按发布/管线/骨架实况计算，2026-11-05）
    from app.schemas.ontology import ProjectListItem

    if lean:
        # 类数在库里算（JSON_LENGTH），不把 graph_data 传到应用侧；
        # 口径与列表页一致：活动类 = 全部类 - 归档类。
        cls_expr = _project_class_count_expr(db)
        arch_expr = _project_archived_count_expr(db)
        cls_n = int(db.query(cls_expr).filter(Project.id == project_id).scalar() or 0) \
            if cls_expr is not None else 0
        arch_n = int(db.query(arch_expr).filter(Project.id == project_id).scalar() or 0) \
            if arch_expr is not None else 0
        classes_total = max(0, cls_n - arch_n)
        item = ProjectListItem.model_validate({
            "id": project.id, "name": project.name, "description": project.description,
            "owner_id": project.owner_id, "owner": project.owner,
            "domain_id": project.domain_id, "domain": project.domain,
            "graph_data": None, "ttl_content": None,
            "is_published": bool(project.is_published),
            "created_at": project.created_at, "updated_at": project.updated_at,
            "schema_locked": bool(project.schema_locked),
        })
    else:
        item = ProjectListItem.model_validate(project)
        gd = project.graph_data if isinstance(project.graph_data, dict) else {}
        schema = gd.get("schema") if isinstance(gd.get("schema"), dict) else {}
        # 与列表/构建结果同口径：归档类不算活动类
        _archived_labels = {str(c.get("label")) for c in (schema.get("archived_classes") or [])
                            if isinstance(c, dict)}
        classes_total = len([c for c in (schema.get("classes") or [])
                             if isinstance(c, dict) and c.get("label")
                             and str(c.get("label")) not in _archived_labels])
    from sqlalchemy import func as sa_func

    from app.tasks.pipeline_tasks import pipeline_build_active, pipeline_schedule_for
    # 判定顺序与 /my 同口径（2026-11-09）：构建中/待构建 > 已发布 > 已构建 > 草稿
    sched_info = pipeline_schedule_for(project.id) if project.id is not None else None
    if project.id is not None and pipeline_build_active(project.id):
        item.status = "building"
    elif sched_info:
        item.status = "scheduled"
        item.scheduled_at = sched_info.get("fire_at")
        item.schedule = {k: sched_info.get(k)
                         for k in ("depth", "restart", "trigger_user_id")}
    elif project.is_published:
        item.status = "published"
        pub_vid = (db.query(sa_func.max(Publication.version_id))
                   .filter(Publication.project_id == project.id,
                           Publication.status == "published").scalar())
        latest_vid = (db.query(sa_func.max(OntologyVersion.id))
                      .filter(OntologyVersion.project_id == project.id).scalar())
        item.stale_published = bool(pub_vid and latest_vid and latest_vid > pub_vid)
    elif classes_total > 0:
        item.status = "ready"
    else:
        item.status = "draft"
    item.classes_total = classes_total
    if lean:
        # 轻量详情（2026-11-19）：详情页头部只要身份与状态；graph_data 是整份图谱
        # （动辄十几 KB），由工作台各 Tab 需要时再单独取。实测 15KB → ~0.4KB。
        item.graph_data = None
        item.ttl_content = None
    return item


def _light_graph_payload(gd: dict) -> dict:
    """Versioned lightweight projection: IDs/labels/types/edges only.

    Node properties, evidence quotes, locators and axiom details stay on the
    full endpoint / detail APIs and are loaded on demand.
    """
    nodes = []
    for n in gd.get("nodes") or []:
        if not isinstance(n, dict):
            continue
        d = n.get("data") if isinstance(n.get("data"), dict) else {}
        nodes.append({
            "id": n.get("id"),
            "type": n.get("type") or "default",
            "position": n.get("position") or {"x": 0, "y": 0},
            "data": {
                "label": str(d.get("label") or ""),
                "type": d.get("type") or ("Class" if d.get("class_label") is None else "owl:NamedIndividual"),
                "class_label": d.get("class_label"),
            },
        })
    edges = []
    for e in gd.get("edges") or []:
        if not isinstance(e, dict):
            continue
        d = e.get("data") if isinstance(e.get("data"), dict) else {}
        rel = d.get("relation") or d.get("label") or e.get("label") or ""
        edges.append({
            "id": e.get("id"),
            "source": e.get("source"),
            "target": e.get("target"),
            "type": e.get("type") or "smoothstep",
            "label": e.get("label") or rel,
            "data": {"relation": rel, "label": d.get("label") or rel,
                     **{k: d[k] for k in ("inferred", "confidence", "archived") if d.get(k) is not None}},
        })
    out = {
        "projection": "light",
        "schema_version": "graph.v2",
        "nodes": nodes,
        "edges": edges,
        "schema": {"classes_total": len((gd.get("schema") or {}).get("classes") or [])},
        "counts": {"nodes": len(nodes), "edges": len(edges)},
    }
    for key in ("fact_audit", "identity_discovery", "build_report", "identity_map"):
        if key in gd:
            out[key] = gd.get(key)
    if isinstance(gd.get("identity_candidates"), dict):
        groups = gd["identity_candidates"].get("groups") or []
        out["identity_candidates"] = {"groups": groups[:50], "total_groups": len(groups)}
    return out


def _light_graph_from_sql(db: Session, project_id: int) -> dict | None:
    """MySQL JSON_TABLE projection: extract only ID/label/type/edge columns in DB."""
    from sqlalchemy import text as sa_text

    try:
        nodes_rows = db.execute(sa_text("""
            SELECT jt.id, jt.type, jt.position, jt.data_type, jt.label, jt.class_label
            FROM projects p,
            JSON_TABLE(p.graph_data, '$.nodes[*]' COLUMNS (
                id VARCHAR(1024) PATH '$.id',
                type VARCHAR(128) PATH '$.type',
                position JSON PATH '$.position',
                data_type VARCHAR(128) PATH '$.data.type',
                label VARCHAR(1024) PATH '$.data.label',
                class_label VARCHAR(512) PATH '$.data.class_label'
            )) AS jt
            WHERE p.id = :pid
        """), {"pid": project_id}).all()
        edge_rows = db.execute(sa_text("""
            SELECT jt.id, jt.source, jt.target, jt.type, jt.label, jt.relation, jt.data_label, jt.inferred, jt.confidence, jt.archived
            FROM projects p,
            JSON_TABLE(p.graph_data, '$.edges[*]' COLUMNS (
                id VARCHAR(1024) PATH '$.id',
                source VARCHAR(2048) PATH '$.source',
                target VARCHAR(2048) PATH '$.target',
                type VARCHAR(128) PATH '$.type',
                label VARCHAR(1024) PATH '$.label',
                relation VARCHAR(1024) PATH '$.data.relation',
                data_label VARCHAR(1024) PATH '$.data.label',
                inferred INT PATH '$.data.inferred',
                confidence DOUBLE PATH '$.data.confidence',
                archived INT PATH '$.data.archived'
            )) AS jt
            WHERE p.id = :pid
        """), {"pid": project_id}).all()
        meta = db.execute(sa_text("""
            SELECT
                JSON_EXTRACT(graph_data, '$.fact_audit'),
                JSON_REMOVE(JSON_EXTRACT(graph_data, '$.identity_discovery'), '$.cache', '$.protected'),
                JSON_EXTRACT(graph_data, '$.build_report'),
                JSON_EXTRACT(graph_data, '$.identity_map'),
                JSON_LENGTH(graph_data, '$.schema.classes'),
                JSON_LENGTH(graph_data, '$.identity_candidates.groups')
            FROM projects WHERE id = :pid
        """), {"pid": project_id}).first()
    except Exception:  # noqa: BLE001 —— 方言不支持 JSON_TABLE 时回退 Python 投影
        return None

    def _loads(v):
        if isinstance(v, (bytes, bytearray)):
            v = v.decode()
        if isinstance(v, str) and v:
            try:
                return json.loads(v)
            except Exception:  # noqa: BLE001
                return None
        return v

    nodes = []
    for nid, ntype, pos, dtype, label, cls in nodes_rows:
        pobj = _loads(pos)
        if not isinstance(pobj, dict):
            pobj = {"x": 0, "y": 0}
        nodes.append({
            "id": nid, "type": ntype or "default", "position": pobj,
            "data": {
                "label": str(label or ""),
                "type": dtype or ("Class" if cls is None else "owl:NamedIndividual"),
                "class_label": cls,
            },
        })
    edges = []
    for eid, source, target, etype, label, relation, dlabel, inferred, confidence, archived in edge_rows:
        rel = relation or dlabel or label or ""
        edges.append({
            "id": eid, "source": source, "target": target,
            "type": etype or "smoothstep",
            "label": label or rel,
            "data": {"relation": rel, "label": dlabel or rel,
                     **({"inferred": bool(inferred)} if inferred is not None else {}),
                     **({"archived": bool(archived)} if archived is not None else {}),
                     **({"confidence": confidence} if confidence is not None else {})},
        })
    out = {
        "projection": "light", "schema_version": "graph.v2",
        "nodes": nodes, "edges": edges,
        "schema": {"classes_total": int(meta[4] or 0) if meta else 0},
        "counts": {"nodes": len(nodes), "edges": len(edges)},
    }
    if meta:
        for key, val in (("fact_audit", meta[0]), ("identity_discovery", meta[1]),
                         ("build_report", meta[2]), ("identity_map", meta[3])):
            parsed = _loads(val)
            if parsed is not None:
                out[key] = parsed
        groups_count = int(meta[5] or 0) if meta[5] is not None else 0
        out["identity_candidates"] = {"groups": [], "total_groups": groups_count}
    return out


def _graph_meta_payload(db: Session, project_id: int) -> dict | None:
    from sqlalchemy import text as sa_text

    row = db.execute(sa_text("""
        SELECT graph_version, JSON_LENGTH(graph_data, '$.nodes'),
               JSON_LENGTH(graph_data, '$.edges'),
               JSON_LENGTH(graph_data, '$.schema.classes'),
               JSON_EXTRACT(graph_data, '$.schema.classes'),
               JSON_EXTRACT(graph_data, '$.fact_audit'),
               JSON_REMOVE(JSON_EXTRACT(graph_data, '$.identity_discovery'), '$.cache', '$.protected'),
               JSON_EXTRACT(graph_data, '$.build_report'),
               JSON_EXTRACT(graph_data, '$.identity_map'),
               JSON_LENGTH(graph_data, '$.identity_candidates.groups')
        FROM projects WHERE id = :pid
    """), {"pid": project_id}).first()
    if row is None:
        return None

    def loads(v):
        if isinstance(v, (bytes, bytearray)):
            v = v.decode()
        if isinstance(v, str) and v:
            try:
                return json.loads(v)
            except Exception:  # noqa: BLE001
                return None
        return v

    classes = loads(row[4]) or []
    if not isinstance(classes, list):
        classes = []
    out = {
        "graph_version": int(row[0] or 1),
        "counts": {"nodes": int(row[1] or 0), "edges": int(row[2] or 0),
                   "classes": int(row[3] or 0)},
        "schema": {"classes_total": len(classes),
                   "classes": [c for c in classes if isinstance(c, dict)][:500]},
    }
    for key, val in (("fact_audit", row[5]), ("identity_discovery", row[6]),
                     ("build_report", row[7]), ("identity_map", row[8])):
        parsed = loads(val)
        if parsed is not None:
            out[key] = parsed
    out["identity_candidates"] = {"groups": [], "total_groups": int(row[9] or 0)}
    out["snapshot_id"] = f"graph-{project_id}-v{out['graph_version']}"
    return out


_GRAPH_PROJECTION_CACHE: dict = {}
_GRAPH_PROJECTION_LOCK = None
_GRAPH_PROJECTION_MAX = 2


def _graph_projection_lock():
    global _GRAPH_PROJECTION_LOCK
    if _GRAPH_PROJECTION_LOCK is None:
        import threading
        _GRAPH_PROJECTION_LOCK = threading.Lock()
    return _GRAPH_PROJECTION_LOCK


def _compact_graph_node(n: dict) -> dict | None:
    if not isinstance(n, dict) or n.get("id") is None:
        return None
    d = n.get("data") if isinstance(n.get("data"), dict) else {}
    ntype = d.get("type") or ("Class" if d.get("class_label") is None and not d.get("label") is None and n.get("type") == "custom" else None)
    dtype = d.get("type") or ("owl:NamedIndividual" if d.get("class_label") is not None else "Class")
    pos = n.get("position") if isinstance(n.get("position"), dict) else {"x": 0, "y": 0}
    return {
        "id": n.get("id"), "type": n.get("type") or "default", "position": pos,
        "data": {"label": str(d.get("label") or ""), "type": dtype, "class_label": d.get("class_label")},
    }


def _compact_graph_edge(e: dict) -> dict | None:
    if not isinstance(e, dict) or e.get("source") is None or e.get("target") is None:
        return None
    d = e.get("data") if isinstance(e.get("data"), dict) else {}
    rel = d.get("relation") or d.get("label") or e.get("label") or ""
    return {
        "id": e.get("id") if e.get("id") is not None else f"edge:{e.get('source')}:{rel}:{e.get('target')}",
        "source": e.get("source"), "target": e.get("target"),
        "type": e.get("type") or "smoothstep", "label": e.get("label") or rel,
        "data": {"relation": rel, "label": d.get("label") or rel,
                 **({k: d[k] for k in ("inferred", "confidence", "archived") if d.get(k) is not None})},
    }


def _graph_projection(db: Session, project_id: int) -> dict | None:
    """Bounded per-version lightweight projection (authoritative graph_data, all IDs/flags kept)."""
    from sqlalchemy import text as sa_text
    version_row = db.execute(sa_text(
        "SELECT graph_version, status, is_published FROM projects WHERE id = :pid"
    ), {"pid": project_id}).first()
    if version_row is None:
        return None
    version = int(version_row[0] or 1)
    from app.services.graph_revision import can_share_graph_cache
    shared = can_share_graph_cache(db)
    key = (int(project_id), version, db.get_bind().engine)
    with _graph_projection_lock():
        hit = _GRAPH_PROJECTION_CACHE.get(key) if shared else None
    if hit is not None:
        return hit
    raw = db.execute(sa_text("SELECT graph_data FROM projects WHERE id = :pid"),
                     {"pid": project_id}).scalar()
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode()
    if isinstance(raw, str) and raw:
        try:
            gd = json.loads(raw)
        except Exception:  # noqa: BLE001
            gd = {}
    elif isinstance(raw, dict):
        gd = raw
    else:
        gd = {}
    if not isinstance(gd, dict):
        gd = {}
    class_types = {"owl:Class", "Class"}
    nodes, edges = [], []
    class_nodes, class_edges, instances = [], [], []
    class_counts: dict[str, int] = {}
    class_ids = set()
    for n in gd.get("nodes") or []:
        c = _compact_graph_node(n)
        if c is None:
            continue
        nodes.append(c)
        if (c["data"].get("type") in class_types):
            class_ids.add(str(c["id"]))
            class_nodes.append(c)
        else:
            instances.append(c)
            label = str(c["data"].get("class_label") or "")
            if label:
                class_counts[label] = class_counts.get(label, 0) + 1
    adjacency: dict[str, list[dict]] = {}
    for e in gd.get("edges") or []:
        c = _compact_graph_edge(e)
        if c is None:
            continue
        edges.append(c)
        if str(c["source"]) in class_ids and str(c["target"]) in class_ids:
            class_edges.append(c)
        adjacency.setdefault(str(c["source"]), []).append(c)
        if str(c["target"]) != str(c["source"]):
            adjacency.setdefault(str(c["target"]), []).append(c)
    instances.sort(key=lambda x: str(x["id"]))
    class_positions: dict[str, list[int]] = {}
    for pos, node in enumerate(instances):
        class_positions.setdefault(str(node["data"].get("class_label") or ""), []).append(pos)
    schema = gd.get("schema") or {}
    classes = schema.get("classes") or [] if isinstance(schema, dict) else []
    meta = {
        "schema": {"classes_total": len(classes),
                   "classes": [c for c in classes if isinstance(c, dict)][:500]},
    }
    for key_name in ("fact_audit", "identity_discovery", "build_report", "identity_map"):
        if key_name in gd:
            meta[key_name] = gd.get(key_name)
    if isinstance(gd.get("identity_candidates"), dict):
        groups = gd["identity_candidates"].get("groups") or []
        meta["identity_candidates"] = {"groups": groups[:20], "total_groups": len(groups)}
    proj = {
        "project_id": int(project_id), "graph_version": version,
        "snapshot_id": f"graph-{project_id}-v{version}",
        "class_nodes": class_nodes, "class_edges": class_edges,
        "class_counts": class_counts, "instances": instances, "class_positions": class_positions,
        "edges": edges, "adjacency": adjacency, "counts": {
            "nodes": len(nodes), "edges": len(edges), "classes": len(classes),
            "instances": len(instances), "class_nodes": len(class_nodes),
            "class_edges": len(class_edges),
        },
        "meta": meta,
    }
    if not shared:
        return proj
    with _graph_projection_lock():
        if len(_GRAPH_PROJECTION_CACHE) >= _GRAPH_PROJECTION_MAX:
            stale = [k for k in _GRAPH_PROJECTION_CACHE if k[0] == int(project_id)]
            for k in stale:
                _GRAPH_PROJECTION_CACHE.pop(k, None)
            while len(_GRAPH_PROJECTION_CACHE) >= _GRAPH_PROJECTION_MAX:
                _GRAPH_PROJECTION_CACHE.pop(next(iter(_GRAPH_PROJECTION_CACHE)), None)
        _GRAPH_PROJECTION_CACHE[key] = proj
    return proj


def _supports_bundle(proj: dict) -> bool:
    counts = proj["counts"]
    return (0 < counts["instances"] <= 25000 and counts["edges"] <= 75000
            and sum(proj["class_counts"].values()) == counts["instances"])


def _instance_bundle(proj: dict) -> bytes:
    """One wire row per object/edge. Cache only inside the bounded versioned projection."""
    if not _supports_bundle(proj):
        raise HTTPException(status_code=413, detail="请按类分页加载实例")
    if "bundle" in proj:
        return proj["bundle"]
    rows = {
        "schema_version": "graph.bundle.v1", "snapshot_id": proj["snapshot_id"],
        "nodes": [[n["id"], n["type"], n["position"], n["data"]["label"],
                   n["data"]["type"], n["data"]["class_label"]] for n in proj["instances"]],
        "edges": [[e["id"], e["source"], e["target"], e["type"], e["label"],
                   e["data"]["relation"], e["data"]["label"],
                   {k: v for k, v in e["data"].items() if k not in ("relation", "label")}]
                  for e in proj["edges"]],
    }
    try:
        import orjson
        payload = orjson.dumps(rows)
    except (ImportError, TypeError):
        payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
    if len(payload) > 16 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="实例数据较大，请按类分页加载")
    return proj.setdefault("bundle", payload)


def _graph_index_from_sql(db: Session, project_id: int) -> dict | None:
    proj = _graph_projection(db, project_id)
    if proj is None:
        return None
    out = {
        "projection": "index", "schema_version": "graph.index.v1",
        "instance_bundle": _supports_bundle(proj),
        "nodes": proj["class_nodes"], "edges": proj["class_edges"],
        "class_counts": proj["class_counts"],
        "counts": {**proj["counts"]},
        "snapshot_id": proj["snapshot_id"], "graph_version": proj["graph_version"],
    }
    out.update(proj["meta"])
    return out


def _graph_index_payload(gd: dict, project_id: int = 0) -> dict:
    """Compatibility Python projection for callers that already loaded graph_data."""
    class_types = {"owl:Class", "Class"}
    nodes, edges, class_nodes, class_edges, counts = [], [], [], [], {}
    class_ids = set()
    for n in gd.get("nodes") or []:
        c = _compact_graph_node(n)
        if c is None:
            continue
        nodes.append(c)
        if c["data"].get("type") in class_types:
            class_ids.add(str(c["id"]))
            class_nodes.append(c)
        else:
            label = str(c["data"].get("class_label") or "")
            if label:
                counts[label] = counts.get(label, 0) + 1
    for e in gd.get("edges") or []:
        c = _compact_graph_edge(e)
        if c is None:
            continue
        edges.append(c)
        if str(c["source"]) in class_ids and str(c["target"]) in class_ids:
            class_edges.append(c)
    schema = gd.get("schema") or {}
    classes = schema.get("classes") or []
    out = {"projection": "index", "schema_version": "graph.index.v1",
           "nodes": class_nodes, "edges": class_edges, "class_counts": counts,
           "counts": {"nodes": len(nodes), "edges": len(edges), "classes": len(classes),
                      "instances": max(0, len(nodes) - len(class_nodes)),
                      "class_nodes": len(class_nodes), "class_edges": len(class_edges)},
           "schema": {"classes_total": len(classes),
                      "classes": [c for c in classes if isinstance(c, dict)][:500]}}
    for key in ("fact_audit", "identity_discovery", "build_report", "identity_map"):
        if key in gd:
            out[key] = gd[key]
    if isinstance(gd.get("identity_candidates"), dict):
        groups = gd["identity_candidates"].get("groups") or []
        out["identity_candidates"] = {"groups": groups[:20], "total_groups": len(groups)}
    out["snapshot_id"] = f"graph-{project_id}-py"
    return out


def _graph_instances_from_sql(db: Session, project_id: int, class_labels: list[str],
                              cursor: str | None, limit: int) -> dict | None:
    import bisect
    proj = _graph_projection(db, project_id)
    if proj is None:
        return None
    wanted = set(class_labels)
    inst = proj["instances"]
    from heapq import merge
    from itertools import islice

    # Each class shares the global ID order. Seek directly to the next page.
    positions = [proj["class_positions"].get(label, []) for label in wanted]
    total = sum(map(len, positions))
    def after_cursor(indices):
        start = bisect.bisect_right(indices, cursor, key=lambda i: str(inst[i]["id"])) if cursor else 0
        return indices[start:start + limit + 1]

    page = [inst[i] for i in islice(merge(*(after_cursor(idx) for idx in positions)), limit + 1)]
    has_more = len(page) > limit
    page = page[:limit]
    edges, seen = [], set()
    for n in page:
        for e in proj["adjacency"].get(str(n["id"]), ()):
            eid = str(e["id"])
            if eid in seen:
                continue
            seen.add(eid)
            # Include incident edges; the canvas filters to visible endpoints and
            # later instance pages reuse the same edge ids without duplicates.
            edges.append(e)
    return {
        "projection": "instances", "schema_version": "graph.instances.v1",
        "class_labels": class_labels, "nodes": page, "edges": edges,
        "returned": len(page), "total": total, "has_more": has_more,
        "next_cursor": str(page[-1]["id"]) if has_more and page else None,
        "complete": not has_more,
        "snapshot_id": proj["snapshot_id"],
    }


def _graph_instances_payload(gd: dict, project_id: int, class_labels: list[str],
                             cursor: str | None, limit: int) -> dict:
    proj = _graph_index_payload(gd, project_id)
    # Lightweight in-memory compat for callers/tests not going through cache.
    class_types = {"owl:Class", "Class"}
    wanted = set(class_labels)
    inst = [c for c in (_compact_graph_node(n) for n in gd.get("nodes") or [])
            if c is not None and c["data"].get("type") not in class_types
            and str(c["data"].get("class_label") or "") in wanted]
    inst.sort(key=lambda x: str(x["id"]))
    if cursor:
        inst = [n for n in inst if str(n["id"]) > str(cursor)]
    total = len(inst)
    page = inst[:limit + 1]
    has_more = len(page) > limit
    page = page[:limit]
    class_ids = {str(n.get("id")) for n in gd.get("nodes") or []
                 if (n.get("data") or {}).get("type") in class_types}
    allowed = {str(n["id"]) for n in page}
    edges = []
    for e in gd.get("edges") or []:
        c = _compact_graph_edge(e)
        if c is None:
            continue
        if str(c["source"]) in allowed or str(c["target"]) in allowed:
            edges.append(c)
    return {"projection": "instances", "schema_version": "graph.instances.v1",
            "class_labels": class_labels, "nodes": page, "edges": edges,
            "returned": len(page), "total": total, "has_more": has_more,
            "next_cursor": str(page[-1]["id"]) if has_more and page else None,
            "complete": not has_more, "snapshot_id": f"graph-{project_id}-py"}


@router.get("/{project_id}/graph-data")
def get_project_graph_data(project_id: int,
                           projection: str | None = Query(None, description="index=首屏类与索引；instances=实例分批；light=轻量投影（ID/标签/类型/边）"),
                           classes: str | None = Query(None, description="instances 投影的类名，逗号分隔"),
                           cursor: str | None = Query(None, description="instances 投影稳定 ID 游标"),
                           limit: int = Query(1000, ge=1, le=2000),
                           current_user: User = Depends(get_current_user),
                           db: Session = Depends(get_db)):
    """原始 graph_data（画布 Tab 专用）：库里取字符串直接回传，不反序列化。

    2026-12-14 性能优化：项目 409（14.7k 实例/41k 边）的 graph_data 约 34MB，
    走 ORM + Pydantic 序列化要 3s+；这里用 text 查询拿 JSON 文本原样回传，
    服务端只做 IO，浏览器拿到的仍是同一份 JSON（gzip 后约 3MB）。
    `projection=light` 返回版本化轻量投影，仅保留 ID/标签/类型和边；原接口保持回退兼容。
    """
    from app.core.deps import require_project_role

    require_project_role(project_id, "viewer", current_user, db)
    from sqlalchemy import text as sa_text

    proj_mode = str(projection or "").strip().lower()
    if proj_mode == "bundle":
        proj = _graph_projection(db, project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="未找到图谱")
        return Response(content=_instance_bundle(proj), media_type="application/json",
                        headers={"X-Graph-Projection": "bundle"})
    if proj_mode == "index":
        index_payload = _graph_index_from_sql(db, project_id)
        if index_payload is None:
            raw = db.execute(sa_text("SELECT graph_data FROM projects WHERE id = :pid"),
                             {"pid": project_id}).scalar()
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode()
            try:
                gd = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except Exception:  # noqa: BLE001
                gd = {}
            index_payload = _graph_index_payload(gd if isinstance(gd, dict) else {}, project_id)
        return Response(content=json.dumps(index_payload, ensure_ascii=False),
                        media_type="application/json",
                        headers={"X-Graph-Projection": "index"})
    if proj_mode == "instances":
        wanted = [x.strip() for x in (classes or "").split(",") if x.strip()]
        if not wanted:
            from fastapi import HTTPException as _HTTPException
            raise _HTTPException(status_code=400, detail="instances 投影需要 classes 参数")
        paged = _graph_instances_from_sql(db, project_id, wanted, cursor, limit)
        if paged is None:
            raw = db.execute(sa_text("SELECT graph_data FROM projects WHERE id = :pid"),
                             {"pid": project_id}).scalar()
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode()
            try:
                gd = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except Exception:  # noqa: BLE001
                gd = {}
            paged = _graph_instances_payload(gd if isinstance(gd, dict) else {}, project_id, wanted, cursor, limit)
        try:
            import orjson
            payload = orjson.dumps(paged)
        except (ImportError, TypeError):
            payload = json.dumps(paged, ensure_ascii=False, separators=(",", ":"))
        return Response(content=payload,
                        media_type="application/json",
                        headers={"X-Graph-Projection": "instances"})
    if proj_mode in ("light", "v2"):
        light = _light_graph_from_sql(db, project_id)
        if light is None:
            raw = db.execute(
                sa_text("SELECT graph_data FROM projects WHERE id = :pid"),
                {"pid": project_id}).scalar()
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode()
            try:
                gd = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except Exception:  # noqa: BLE001
                gd = {}
            light = _light_graph_payload(gd if isinstance(gd, dict) else {})
        return Response(content=json.dumps(light, ensure_ascii=False),
                        media_type="application/json",
                        headers={"X-Graph-Projection": "light"})
    raw = db.execute(
        sa_text("SELECT graph_data FROM projects WHERE id = :pid"),
        {"pid": project_id}).scalar()
    if raw is None:
        return Response(content='{"nodes": [], "edges": []}', media_type="application/json")
    if not isinstance(raw, str):
        raw = json.dumps(raw, ensure_ascii=False)
    return Response(content=raw, media_type="application/json")


# 创建新项目
@router.post("", response_model=ProjectResponse)
def create_project(
    project_data: ProjectCreate,
    domain_id: Optional[int] = None,
    domain_name: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    # 处理知识域关联
    resolved_domain_id = domain_id
    # R29：骨架资产先校验归属，避免建完项目才发现骨架不可用
    skeleton_tpl = None
    if project_data.skeleton_id:
        from app.services.skeleton_service import owned_template

        skeleton_tpl = owned_template(db, int(project_data.skeleton_id), current_user.id)

    # 如果提供了 domain_name，查找或创建知识域
    if domain_name:
        domain = db.query(KnowledgeDomain).filter(
            KnowledgeDomain.name == domain_name
        ).first()
        if not domain:
            # 创建新知识域
            new_domain = KnowledgeDomain(name=domain_name)
            db.add(new_domain)
            db.commit()
            db.refresh(new_domain)
            resolved_domain_id = new_domain.id
        else:
            resolved_domain_id = domain.id

    new_project = Project(
        name=project_data.name,
        description=project_data.description,
        owner_id=current_user.id,
        domain_id=resolved_domain_id,
        graph_data={"nodes": [], "edges": []},
        is_published=False
    )
    db.add(new_project)
    db.flush()
    # M3-7 收口（02 §3.3）：owner 与 members 冗余同步——建项目即写 members 行，
    # 免除 require_project_role 的 owner_id 兜底查询（M1 遗留债务）
    db.add(ProjectMember(project_id=new_project.id, user_id=current_user.id,
                         role="owner", created_by=current_user.id))
    db.commit()
    db.refresh(new_project)
    # R29：应用骨架资产（复制 TBox、锁定、记快照）——构建时 schema 阶段会跳过
    if skeleton_tpl is not None:
        from app.services.skeleton_service import apply_template_to_project

        apply_template_to_project(db, new_project, skeleton_tpl,
                                  user_id=current_user.id,
                                  rebuild_instances=True, lock=True)
        db.refresh(new_project)
    return new_project

# 更新项目（保存草稿）
@router.put("/{project_id}", response_model=ProjectResponse)
def update_project(
    project_id: int,
    project_update: ProjectUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    db_project = db.query(Project).filter(Project.id == project_id).first()
    if not db_project:
        raise HTTPException(status_code=404, detail="Project not found")
    if db_project.owner_id != current_user.id and not is_super_admin(current_user):
        raise HTTPException(status_code=403, detail="No permission to modify this project")

    # ★ 已发布状态下禁止修改知识域
    if project_update.domain_id is not None and db_project.is_published:
        raise HTTPException(
            status_code=400,
            detail="项目已发布，无法修改知识域。请先取消发布状态，然后再修改知识域配置。"
        )

    if project_update.name is not None:
        db_project.name = project_update.name
    if project_update.description is not None:
        db_project.description = project_update.description
    if project_update.graph_data is not None:
        existing_graph_data = db_project.graph_data or {}
        new_graph_data = project_update.graph_data
        if isinstance(existing_graph_data, dict) and "schema" in existing_graph_data:
            if "schema" not in new_graph_data:
                new_graph_data["schema"] = existing_graph_data["schema"]
        for field in ("identity_discovery", "narrative_stats"):
            if field in existing_graph_data:
                new_graph_data[field] = existing_graph_data[field]
        db_project.graph_data = new_graph_data
    if project_update.domain_id is not None:
        db_project.domain_id = project_update.domain_id

    db.commit()
    db.refresh(db_project)
    return db_project


@router.get("/{project_id}/schema-checks")
def schema_checks_report(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """TBox 机检报告（O1-B2）：对当前画布 schema 实时跑五类规则检查。

    error（类层次环/悬空父类/自父）会阻断发布；warning 是启发式建议。
    返回 {passed, error_count, warning_count, issues[]}。
    """
    from app.adapters.schema_checks import run_schema_checks
    from app.core.deps import require_project_role
    from app.core.exceptions import NotFoundError

    require_project_role(project_id, "viewer", current_user, db)
    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        raise NotFoundError(f"项目不存在: {project_id}")
    gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
    report = run_schema_checks(gd.get("schema"))
    return report.summary()


@router.get("/{project_id}/scorecard", dependencies=[Depends(require_module("quality"))])
def project_scorecard(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """本体健康记分卡（O2-F7）：实时聚合 B2/B6/B9 与审核工作流指标。

    口径见 docs/design/09 §3；前端每个指标有悬停解释。
    """
    from app.core.deps import require_project_role
    from app.core.exceptions import NotFoundError
    from app.services.scorecard_service import compute_scorecard

    require_project_role(project_id, "viewer", current_user, db)
    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        raise NotFoundError(f"项目不存在: {project_id}")
    gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
    return compute_scorecard(db, project_id, gd)


@router.post("/{project_id}/schema/import-from", dependencies=[Depends(require_module("schema_build"))])
def import_schema_from_project(
    project_id: int,
    body: dict | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """跨项目框架复用：把源项目（可指定其框架版本快照）的 TBox 复制为本项目的框架层。

    body: {source_project_id: int, version_no?: int, persist?: bool}
    （version_no 缺省 = 源项目当前画布框架；persist 缺省 true）。
    语义：替换本项目框架层（类节点 + 类间关系 + schema 键），保留本项目已有实例节点/边。
    persist=false 时只计算合并结果并返回（graph 字段），不写库——由前端把结果放到画布，
    用户点「保存」后经常规保存链路落库并同步 Neo4j。
    """
    from sqlalchemy.orm.attributes import flag_modified

    from app.adapters.versioning import create_version, load_graph_for
    from app.core.deps import require_module, require_project_role
    from app.core.exceptions import APIError, NotFoundError
    from app.services.audit_service import log_action
    from app.services.graph_rows import CLASS_TYPES

    require_project_role(project_id, "editor", current_user, db)
    target = db.query(Project).filter(Project.id == project_id).first()
    if target is None:
        raise NotFoundError(f"项目不存在: {project_id}")

    body = body or {}
    src_id = body.get("source_project_id")
    version_no = body.get("version_no")
    if not isinstance(src_id, int):
        raise APIError("source_project_id 必须为整数", code="INVALID_SOURCE_PROJECT", http_status=400)
    if src_id == project_id:
        raise APIError("源项目不能是当前项目", code="INVALID_SOURCE_PROJECT", http_status=400)
    source = db.query(Project).filter(Project.id == src_id).first()
    if source is None:
        raise NotFoundError(f"源项目不存在: {src_id}")
    require_project_role(src_id, "viewer", current_user, db)  # 源项目需对用户可见

    if version_no is not None:
        if not isinstance(version_no, int):
            raise APIError("version_no 必须为整数", code="INVALID_SCHEMA_VERSION", http_status=400)
        from app.infrastructure.database import OntologyVersion
        ver = (db.query(OntologyVersion)
               .filter(OntologyVersion.project_id == src_id,
                       OntologyVersion.version_no == version_no)
               .first())
        if ver is None:
            raise NotFoundError(f"源项目框架版本不存在: v{version_no}")
        gd = load_graph_for(db, source, ver) or {}
        source_label = f"v{version_no}"
    else:
        gd = source.graph_data if isinstance(source.graph_data, dict) else {}
        source_label = "当前框架"

    # 提取源框架（TBox）：类节点 + 类间关系 + schema 键
    class_nodes = [n for n in (gd.get("nodes") or [])
                   if (n.get("data") or {}).get("type") in CLASS_TYPES]
    if not class_nodes:
        raise APIError(f"源项目{source_label}没有可用框架", code="NO_SCHEMA_IN_SOURCE", http_status=400)
    class_ids = {str(n.get("id")) for n in class_nodes}
    class_edges = [e for e in (gd.get("edges") or [])
                   if str(e.get("source")) in class_ids and str(e.get("target")) in class_ids]
    schema = gd.get("schema") if isinstance(gd.get("schema"), dict) and gd["schema"].get("classes") else None
    if schema is None:
        label_by_id = {str(n.get("id")): str((n.get("data") or {}).get("label") or "") for n in class_nodes}
        schema = {
            "classes": [
                {"label": (n.get("data") or {}).get("label"),
                 "aliases": (n.get("data") or {}).get("aliases") or [],
                 "definition": (n.get("data") or {}).get("definition") or ""}
                for n in class_nodes
            ],
            "object_properties": [
                {"label": (e.get("data") or {}).get("label") or (e.get("data") or {}).get("relation"),
                 "domain": label_by_id.get(str(e.get("source"))),
                 "range": label_by_id.get(str(e.get("target")))}
                for e in class_edges
                if (e.get("data") or {}).get("label") or (e.get("data") or {}).get("relation")
            ],
        }

    # 合并进目标：替换框架层，保留目标已有实例节点/边；导入类 id 与实例 id 冲突时跳过
    tgd = dict(target.graph_data) if isinstance(target.graph_data, dict) else {}
    old_nodes = tgd.get("nodes") or []
    inst_nodes = [n for n in old_nodes if (n.get("data") or {}).get("type") not in CLASS_TYPES]
    inst_ids = {str(n.get("id")) for n in inst_nodes}
    imported_nodes = [n for n in class_nodes if str(n.get("id")) not in inst_ids]
    old_edges = tgd.get("edges") or []
    inst_edges = [e for e in old_edges
                  if str(e.get("source")) in inst_ids or str(e.get("target")) in inst_ids]
    tgd["nodes"] = imported_nodes + inst_nodes
    tgd["edges"] = class_edges + inst_edges
    tgd["schema"] = schema

    if body.get("persist") is False:
        return {"persisted": False,
                "imported_classes": len(imported_nodes), "imported_relations": len(class_edges),
                "graph": {"nodes": tgd["nodes"], "edges": tgd["edges"], "schema": schema}}

    _ensure_schema_unlocked(target, force=bool(body.get("force")))
    target.graph_data = tgd
    flag_modified(target, "graph_data")
    _set_schema_lock(target, bool(body.get("lock", True)), current_user.id, "import_from")
    db.commit()  # 触发 graph-rows 监听器 → entities/relations 双写

    # 留痕：自动打一版框架快照（失败不影响导入结果）
    new_version_no = None
    try:
        ver = create_version(db, target, "schema", current_user.id,
                             label=f"导入框架（{source.name} {source_label}）")
        db.commit()
        new_version_no = ver.version_no
    except Exception:  # noqa: BLE001
        db.rollback()

    log_action(db, current_user.id, "schema.import", "project", project_id,
               {"source_project_id": src_id, "source_version_no": version_no,
                "classes": len(imported_nodes), "relations": len(class_edges)})
    db.commit()
    return {"imported_classes": len(imported_nodes), "imported_relations": len(class_edges),
            "version_no": new_version_no}


class ProjectBatchDeleteIn(BaseModel):
    project_ids: list[int] = Field(..., min_length=1, max_length=200)


BUILDING_DELETE_MESSAGE = "构建进行中，暂不能删除项目。请等待本次构建结束，或先停止构建再操作"


def _ensure_not_building(project_id: int) -> None:
    """构建中禁止删除项目（与文档上传/删除的互斥口径一致）。

    删除项目会级联清掉行表、审核项与图谱；构建仍持有该项目的旧文档/切片快照，
    继续跑会写入孤儿 Entity/Relation/ReviewItem，甚至覆盖已删除项目的数据。
    这里直接 409 拒绝，等构建结束（或先停止）再删。
    """
    from app.tasks.pipeline_tasks import pipeline_build_active

    if pipeline_build_active(project_id):
        raise HTTPException(status_code=409, detail=BUILDING_DELETE_MESSAGE)


# 批量删除项目（单事务逐项目提交；部分失败不影响其他项目）
@router.post("/batch-delete")
def batch_delete_projects(
    body: ProjectBatchDeleteIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """批量删除项目，权限与单项目删除一致：超管可删任意项目，普通用户仅可删自己名下。

    返回逐项目结果，便于前端展示“部分成功”：
      {"requested": 3, "deleted": [3, 4], "failed": [{"project_id": 5, "reason": "..."}]}
    """
    # 去重并保持请求顺序，避免同一项目被重复删除
    project_ids = list(dict.fromkeys(body.project_ids))
    deleted: list[int] = []
    failed: list[dict[str, Any]] = []

    for project_id in project_ids:
        db_project = db.query(Project).filter(Project.id == project_id).first()
        if not db_project:
            failed.append({"project_id": project_id, "reason": "project not found"})
            continue
        if db_project.owner_id != current_user.id and not is_super_admin(current_user):
            failed.append({"project_id": project_id, "reason": "no permission"})
            continue
        try:
            _ensure_not_building(project_id)
        except HTTPException as exc:
            failed.append({"project_id": project_id, "reason": str(exc.detail)})
            continue

        try:
            # 与单项目删除保持同一清理顺序：成员行、审核项、项目主表。
            # 每个项目独立提交，避免一个外键/约束错误回滚掉整批。
            db.query(ProjectMember).filter(ProjectMember.project_id == project_id).delete()
            db.query(ReviewItem).filter(ReviewItem.project_id == project_id).delete()
            db.delete(db_project)
            db.commit()
            deleted.append(project_id)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            logger.warning(f"[project] 批量删除失败 project_id={project_id}: {exc}")
            failed.append({"project_id": project_id, "reason": str(exc)[:200]})

    return {
        "requested": len(project_ids),
        "deleted": deleted,
        "failed": failed,
        "neo4j_sync": "async",
    }


# 删除项目
@router.delete("/{project_id}")
def delete_project(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    db_project = db.query(Project).filter(Project.id == project_id).first()
    if not db_project:
        raise HTTPException(status_code=404, detail="Project not found")
    # 超管（username='admin'）可删除任何项目；普通管理员仅限自己名下
    if db_project.owner_id != current_user.id and not is_super_admin(current_user):
        raise HTTPException(status_code=403, detail="No permission to delete this project")

    # 构建中禁止删除：权限校验之后再判，避免向无权限用户泄露构建状态
    _ensure_not_building(project_id)

    # M4：Neo4j 清理改走 outbox（删除 → 监听器发 project.deleted → worker-graph
    # 消费 DETACH DELETE；Oxigraph 命名图由 worker-rdf 清理），API 进程不直写图存储
    # 成员行先清理（M1 起建项目同步建 owner 成员行，外键约束先于项目行删除）
    from app.infrastructure.database import ProjectMember

    db.query(ProjectMember).filter(ProjectMember.project_id == project_id).delete()
    # 审核项随项目清理：否则审核工作台会出现“已删除项目”的孤立条目
    db.query(ReviewItem).filter(ReviewItem.project_id == project_id).delete()
    db.delete(db_project)
    db.commit()

    return {"message": "Project deleted successfully", "neo4j_sync": "async"}


# ─────────────────────────────────────────────
#  发布 / 取消发布 —— M3-6 收编至 app/api/publications.py
#  （门禁链 + 版本快照 + publications + 审计；is_published 兼容写保留）
# ─────────────────────────────────────────────


# ─────────────────────────────────────────────
#  ★ 模块一 API 1：骨架提取 (Schema Extraction)
#
#  POST /api/projects/{project_id}/extract-schema
#  输入：文件 + 可选 user_intent
#  输出：仅含 Class 和 ObjectProperty 的骨架图
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
#  ★ 基于已上传文档 ID 进行骨架提取（新增）
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
#  ★ 基于已上传文档 ID 进行实例提取（新增）
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
#  ★ 模块一 API 2：实例提取 (Instance Extraction)
#
#  POST /api/projects/{project_id}/extract-instances
#  输入：文件 + 用户审核后的 schema_graph JSON
#  输出：完整图（Schema + 实例）
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
#  旧版上传接口（兼容，内部已改为两阶段）
# ─────────────────────────────────────────────

@router.post("/{project_id}/parse-ttl-schema")
async def parse_ttl_schema(
    project_id: int,
    files: list[UploadFile] = File(..., description="TTL 或 JSON 文件列表"),
    lock: bool = Query(True, description="导入后锁定骨架（默认 true）"),
    force: bool = Query(False, description="骨架已锁定时强制覆盖"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    解析 TTL/JSON 文件提取骨架 Schema（仅包含类和 ObjectProperty）。
    用于 Step 1 构建类结构，之后可进行 Step 2 实例提取。
    支持 TTL 文件和平台导出的 JSON 格式。
    """
    from app.core.logging import logger

    db_project = db.query(Project).filter(Project.id == project_id).first()
    if not db_project:
        raise HTTPException(status_code=404, detail="Project not found")
    if db_project.owner_id != current_user.id and not is_super_admin(current_user):
        raise HTTPException(status_code=403, detail="No permission to upload to this project")

    os.makedirs(settings.TEMP_DIR, exist_ok=True)
    temp_paths = []
    try:
        for uploaded_file in files:
            fname = uploaded_file.filename.lower()
            if not (fname.endswith('.json') or fname.endswith(RDF_IMPORT_EXTS)):
                raise HTTPException(status_code=400, detail=f"只支持 RDF（ttl/nt/rdf/owl/xml/jsonld/trig）或平台 JSON 文件：{uploaded_file.filename}")
            temp_path = os.path.join(settings.TEMP_DIR, uploaded_file.filename)
            with open(temp_path, "wb") as buf:
                buf.write(await uploaded_file.read())
            temp_paths.append(temp_path)

        logger.info(f"[parse-ttl-schema] 已保存 {len(temp_paths)} 个文件")

        all_nodes = []
        all_edges = []
        combined_ttl_content = ""
        has_json = any(p.lower().endswith('.json') for p in temp_paths)
        has_ttl = any(p.lower().endswith(RDF_IMPORT_EXTS) for p in temp_paths)

        for temp_path in temp_paths:
            if temp_path.lower().endswith('.json'):
                with open(temp_path, encoding='utf-8') as f:
                    json_data = json.load(f)
                nodes, edges = _convert_json_schema_to_graph(json_data)
                all_nodes.extend(nodes)
                all_edges.extend(edges)
            else:
                with open(temp_path, encoding='utf-8') as ttl_file:
                    raw_content = ttl_file.read()
                # 非 turtle 的 RDF 序列化（nt/rdfxml/jsonld/trig/owl）先归一化为 turtle
                ttl_content = _normalize_rdf_to_turtle(raw_content, None, os.path.basename(temp_path))
                combined_ttl_content += ttl_content + "\n\n"
                nodes, edges = convert_ttl_to_graph_data(ttl_content)
                all_nodes.extend(nodes)
                all_edges.extend(edges)

        seen_node_ids = set()
        unique_nodes = []
        for node in all_nodes:
            if node['id'] not in seen_node_ids:
                seen_node_ids.add(node['id'])
                unique_nodes.append(node)

        seen_edge_ids = set()
        unique_edges = []
        for edge in all_edges:
            edge_data = edge.get('data', {})
            edge_key = f"{edge['source']}_{edge['target']}_{edge_data.get('relation', '')}_{edge_data.get('label', '')}"
            if edge_key not in seen_edge_ids:
                seen_edge_ids.add(edge_key)
                unique_edges.append(edge)

        if has_ttl:
            schema_dict = extract_schema_from_ttl(combined_ttl_content)
        else:
            schema_dict = _build_schema_from_json_data(unique_nodes, unique_edges)

        _ensure_schema_unlocked(db_project, force=force)
        graph_data = {
            "nodes": unique_nodes,
            "edges": unique_edges,
        }

        db_project.graph_data = {
            "schema": schema_dict,
            **graph_data,
        }
        if combined_ttl_content:
            db_project.ttl_content = combined_ttl_content
        _set_schema_lock(db_project, lock, current_user.id, "import_ttl")
        db.commit()

        class_count = len([n for n in unique_nodes if is_owl_class_type(n['data'].get('type'))])

        return {
            "schema_graph": schema_dict,
            "graph_data": graph_data,
            "message": f"骨架解析成功：{class_count} 个类",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[parse-ttl-schema] 错误：{e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"骨架解析失败：{str(e)}")
    finally:
        for temp_path in temp_paths:
            if os.path.exists(temp_path):
                os.remove(temp_path)


@router.post("/{project_id}/upload-ttl")
async def upload_ttl_file(
    project_id: int,
    file: UploadFile = File(...),
    lock: bool = Query(True, description="导入后锁定骨架（默认 true）"),
    force: bool = Query(False, description="骨架已锁定时强制覆盖"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """专门用于上传 TTL 文件的端点（完整解析，包含实例）。"""
    db_project = db.query(Project).filter(Project.id == project_id).first()
    if not db_project:
        raise HTTPException(status_code=404, detail="Project not found")
    if db_project.owner_id != current_user.id and not is_super_admin(current_user):
        raise HTTPException(status_code=403, detail="No permission to upload to this project")
    fname_lower = file.filename.lower()
    is_json = fname_lower.endswith('.json')
    if not is_json and not fname_lower.endswith(RDF_IMPORT_EXTS):
        raise HTTPException(status_code=400, detail="Only RDF (ttl/nt/rdf/owl/xml/jsonld/trig) and platform JSON files are accepted")

    os.makedirs(settings.TEMP_DIR, exist_ok=True)
    temp_path = os.path.join(settings.TEMP_DIR, file.filename)
    with open(temp_path, "wb") as buf:
        buf.write(await file.read())

    try:
        if is_json:
            with open(temp_path, encoding='utf-8') as json_file:
                json_data = json.load(json_file)
            # 骨架契约 JSON（classes / schema 包装）与「实体+关系」导出 JSON 是两种格式：
            # 前者按类/关系直接建画布，后者沿用实体转换，避免上传 classes JSON 得到 0 个节点。
            _is_schema_json = (
                isinstance(json_data, list)
                or (isinstance(json_data, dict) and "classes" in json_data)
                or (isinstance(json_data, dict) and "schema" in json_data))
            if _is_schema_json:
                from app.tasks.extract_tasks import _build_edges, _build_nodes

                classes, ops, dts = _normalize_import_schema(json_data)
                nodes, id_by_class = _build_nodes(classes)
                edges = _build_edges(ops, id_by_class, classes)
                schema_dict = {"classes": classes, "object_properties": ops,
                               "datatype_properties": dts}
            else:
                nodes, edges = _convert_json_schema_to_graph(json_data)
                # 构建 schema 并保存 graph_data，确保前端能展示实例框架
                schema_dict = _build_schema_from_json_data(nodes, edges)
            db_project.graph_data = {
                "schema": schema_dict,
                "nodes": nodes,
                "edges": edges,
            }

            # 从 nodes+edges 生成 TTL，保持 ttl_content 一致
            try:
                ttl_content = generate_ttl_from_graph_data(nodes, edges)
                db_project.ttl_content = ttl_content
            except Exception as ttl_err:
                from app.core.logging import logger
                logger.warning(f"JSON导入后生成TTL失败: {ttl_err}")
                db_project.ttl_content = ""

            _ensure_schema_unlocked(db_project, force=force)
            _set_schema_lock(db_project, lock, current_user.id, "import_ttl")
            db.commit()

            return {
                "nodes": nodes,
                "edges": edges,
                "ttl_filename": file.filename,
                "message": f"成功解析 JSON 文件，包含 {len(nodes)} 个实体和 {len(edges)} 个关系",
            }
        else:
            with open(temp_path, encoding='utf-8') as ttl_file:
                raw_content = ttl_file.read()
            # 非 turtle 的 RDF 序列化（nt/rdfxml/jsonld/trig/owl）先归一化为 turtle
            ttl_content = _normalize_rdf_to_turtle(raw_content, None, file.filename)

            nodes, edges = convert_ttl_to_graph_data(ttl_content)
            db_project.ttl_content = ttl_content

            # 同时保存 graph_data，确保前端能展示实例框架
            schema_dict = build_schema_from_graph_data(nodes, edges)
            _ensure_schema_unlocked(db_project, force=force)
            db_project.graph_data = {
                "schema": schema_dict,
                "nodes": nodes,
                "edges": edges,
            }
            _set_schema_lock(db_project, lock, current_user.id, "import_ttl")

            db.commit()

            return {
                "nodes": nodes,
                "edges": edges,
                "ttl_filename": file.filename,
                "message": f"成功解析 TTL 文件，包含 {len(nodes)} 个实体和 {len(edges)} 个关系",
            }
    except Exception as e:
        from app.core.logging import logger
        logger.error(f"TTL parsing error: {str(e)}")
        raise HTTPException(
            status_code=400,
            detail=f"骨架文件解析失败：{str(e)}。请确认 JSON 含 classes（或 entities+relationships），"
                   "TTL/OWL 含 owl:Class 与 owl:ObjectProperty；也可改用页面提供的模板")
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


# ─────────────────────────────────────────────
#  保存草稿（含 TTL 全生命周期同步）
# ─────────────────────────────────────────────

@router.post("/{project_id}/update-ontology")
async def update_ontology(
    project_id: int,
    request: SaveGraphRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    保存画布当前状态（草稿）。
    全生命周期 TTL 同步：将前端最新 nodes+edges 反向序列化为 TTL，
    保证下载的 TTL 永远是最新快照。
    """
    from app.core.logging import logger

    db_project = db.query(Project).filter(Project.id == project_id).first()
    if not db_project:
        raise HTTPException(status_code=404, detail="Project not found")
    if db_project.owner_id != current_user.id and not is_super_admin(current_user):
        raise HTTPException(status_code=403, detail="No permission to update this project")

    try:
        nodes = request.nodes
        edges = request.edges

        # 锁定骨架：只允许实例/实例关系变化，类与类间关系必须保持不变
        if _schema_is_locked(db_project):
            from app.services.graph_rows import CLASS_TYPES

            def _cls_sig(ns: list[dict], es: list[dict]):
                cls = {str(n.get("id")) for n in ns
                       if (n.get("data") or {}).get("type") in CLASS_TYPES}
                pairs = {(str(e.get("source")), str(e.get("target")), str(e.get("label")))
                         for e in es
                         if str(e.get("source")) in cls and str(e.get("target")) in cls}
                return cls, pairs

            old_gd = db_project.graph_data or {}
            if _cls_sig(old_gd.get("nodes") or [], old_gd.get("edges") or []) != \
                    _cls_sig(nodes, edges):
                raise HTTPException(
                    status_code=409,
                    detail="骨架已锁定：不允许通过保存画布修改类/类间关系；请先解锁骨架")

        # 更新图数据
        existing_schema = (db_project.graph_data or {}).get("schema", {})
        db_project.graph_data = {
            "schema": existing_schema,
            "nodes": nodes,
            "edges": edges,
        }

        # M4：Neo4j 同步改走 outbox（graph_data 变更 → 监听器发 project.graph_rebuilt
        # → worker-graph 消费），API 进程不再直写图数据库（02 §5 单写者模式）
        # ★ 全生命周期 TTL 同步：重新序列化覆盖物理 TTL
        ttl_content = generate_ttl_from_graph_data(nodes, edges)
        db_project.ttl_content = ttl_content
        db.commit()

        return {
            "nodes": nodes,
            "edges": edges,
            "message": f"草稿已保存并同步 TTL，包含 {len(nodes)} 个实体和 {len(edges)} 个关系",
            "ttl_updated": True,
            "neo4j_synced": True,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Update ontology error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"更新本体失败: {str(e)}")


# ─────────────────────────────────────────────
#  下载 TTL
# ─────────────────────────────────────────────

def _schema_is_locked(proj: Project) -> bool:
    gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
    schema = gd.get("schema") if isinstance(gd.get("schema"), dict) else {}
    return bool(getattr(proj, "schema_locked", False) or schema.get("locked"))


def _ensure_schema_unlocked(proj: Project, force: bool = False) -> None:
    if _schema_is_locked(proj) and not force:
        raise HTTPException(
            status_code=409,
            detail="骨架已锁定（用户自定义/导入）。如需修改请先解锁骨架，或携带 force=true 覆盖导入。")


def _set_schema_lock(proj: Project, locked: bool, user_id: int | None,
                     source: str | None = None) -> None:
    from sqlalchemy.orm.attributes import flag_modified

    proj.schema_locked = bool(locked)
    proj.schema_locked_at = datetime.utcnow() if locked else None
    proj.schema_locked_by = int(user_id) if (locked and user_id) else None
    proj.schema_lock_source = (str(source)[:32] if (locked and source) else None)
    gd = dict(proj.graph_data) if isinstance(proj.graph_data, dict) else {}
    schema = dict(gd.get("schema") or {})
    schema["locked"] = bool(locked)
    gd["schema"] = schema
    proj.graph_data = gd
    flag_modified(proj, "graph_data")


def _normalize_import_schema(raw: Any) -> tuple[list[dict], list[dict], list[dict]]:
    """校验并规范化外部骨架（JSON 契约 / TTL 解析结果 / 平台导出包装）。

    - 兼容包装：{"schema": {...}}、{"graph_data": {"schema": {...}}}、classes 数组直传；
    - 类引用（父类 / domain / range）按 label、id、URI 短名、别名解析——
      TTL 解析出来的 domain/range 是英文 id 或完整 URI，不能用中文 label 硬比；
    - 无法解析的父类/关系端点跳过并记日志，不让一个外部引用拖垮整份骨架导入。
    """
    if isinstance(raw, list):
        raw = {"classes": raw}
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="骨架必须是一个 JSON 对象")
    for wrapper in ("schema", "graph_data"):
        inner = raw.get(wrapper)
        if isinstance(inner, dict) and "classes" not in raw:
            raw = inner
            break
    if "classes" not in raw and isinstance(raw.get("schema"), dict):
        raw = raw["schema"]
    classes_raw = raw.get("classes")
    if not isinstance(classes_raw, list) or not classes_raw:
        raise HTTPException(
            status_code=400,
            detail="没有找到 classes 数组：请上传带 classes 的骨架 JSON，"
                   "或使用页面提供的 JSON/Excel 模板（也支持平台导出的 schema / graph_data 包装）")

    def _local_name(value: Any) -> str:
        s = str(value or "").strip().strip("<>").strip()
        if not s:
            return ""
        for sep in ("#", "/"):
            if sep in s:
                s = s.rsplit(sep, 1)[-1]
        return s.strip()

    # TTL 解析结果把数据类型属性放在 datatype_properties（label/domains），
    # 类自身只有 data_properties/direct_properties 名字列表；先把属性元数据建好，
    # 下面按所属类挂回类的 properties，否则导入后类都是“有类无属性”。
    dt_meta: dict[str, dict] = {}
    dt_owner: list[tuple[str, str]] = []  # (属性名, 原始 domain 引用)
    for d in raw.get("datatype_properties") or []:
        if not isinstance(d, dict):
            continue
        name = str(d.get("name") or d.get("label") or d.get("id") or "").strip()
        if not name:
            continue
        dt_meta.setdefault(name, {
            "name": name,
            "data_type": str(d.get("data_type") or "string"),
            "description": str(d.get("description") or ""),
            **({"enum_values": [str(x) for x in d["enum_values"] if str(x).strip()]}
               if d.get("enum_values") else {}),
            **({"required": True} if d.get("required") else {}),
        })
        domains = d.get("domains")
        if domains is None:
            domains = [d.get("domain")] if d.get("domain") else []
        if isinstance(domains, str):
            domains = [domains]
        for dom in domains:
            if dom:
                dt_owner.append((name, str(dom)))
    classes: list[dict] = []
    class_keys: list[list[str]] = []
    seen: set[str] = set()
    for c in classes_raw:
        if not isinstance(c, dict):
            continue
        label = str(c.get("label") or c.get("name") or c.get("id") or "").strip()
        if not label:
            raise HTTPException(status_code=400, detail="classes 中存在空 label")
        if label in seen:
            continue
        seen.add(label)
        parents = c.get("parent_classes")
        if parents is None:
            parents = [c.get("parent")] if c.get("parent") else []
        if isinstance(parents, str):
            parents = [parents]
        props = []
        for p in c.get("properties") or []:
            if isinstance(p, dict) and str(p.get("name") or "").strip():
                props.append({**p, "name": str(p["name"]).strip(),
                              "data_type": str(p.get("data_type") or "string")})
        # TTL / 简单 JSON 只给了属性名清单：补成 {name, data_type} 结构
        prop_names = [str(x).strip() for x in
                      (c.get("direct_properties") or c.get("data_properties") or [])
                      if str(x).strip()]
        have = {p["name"] for p in props}
        for nm in prop_names:
            if nm not in have:
                props.append(dict(dt_meta.get(nm) or {"name": nm, "data_type": "string"}))
                have.add(nm)
        classes.append({
            "label": label,
            "definition": str(c.get("definition") or c.get("description") or ""),
            "parent_classes": [str(x) for x in parents if x],
            "aliases": [str(x) for x in (c.get("aliases") or []) if str(x).strip()],
            "properties": props,
        })
        keys = [label]
        for k in ("id", "uri", "iri", "qname"):
            v = c.get(k)
            if v:
                keys.extend([str(v), _local_name(v)])
        keys.extend(str(x) for x in (c.get("aliases") or []) if str(x).strip())
        class_keys.append(keys)
    labels = {c["label"] for c in classes}
    # 引用解析表：label / id / URI 短名 / 别名 → 规范 label（TTL 用英文 id、外部 JSON 用别名）
    ref_map: dict[str, str] = {}
    for c, keys in zip(classes, class_keys):
        for k in keys:
            ref_map.setdefault(str(k).strip().casefold(), c["label"])
            local = _local_name(k)
            if local:
                ref_map.setdefault(local.casefold(), c["label"])

    def _resolve_class(value: Any) -> str:
        s = str(value or "").strip().strip("<>").strip()
        if not s:
            return ""
        for k in (s, _local_name(s)):
            hit = ref_map.get(k.casefold()) if k else None
            if hit:
                return hit
        return ""

    by_label = {c["label"]: c for c in classes}
    for prop_name, dom in dt_owner:
        owner = _resolve_class(dom)
        cls = by_label.get(owner)
        if cls is None:
            continue
        if all(p.get("name") != prop_name for p in cls["properties"]):
            cls["properties"].append(dict(dt_meta.get(prop_name)
                                          or {"name": prop_name, "data_type": "string"}))

    for c in classes:
        resolved_parents: list[str] = []
        for p in c["parent_classes"]:
            hit = _resolve_class(p)
            if not hit:
                logger.warning(f"[import-schema] 类「{c['label']}」的父类「{p}」无法解析，已跳过")
                continue
            if hit == c["label"] or hit in resolved_parents:
                continue
            resolved_parents.append(hit)
        c["parent_classes"] = resolved_parents
    ops: list[dict] = []
    for o in raw.get("object_properties") or []:
        if not isinstance(o, dict):
            continue
        label = str(o.get("label") or o.get("name") or o.get("id") or "").strip()
        if not label:
            continue
        domain_raw = o.get("domain")
        range_raw = o.get("range")
        if isinstance(domain_raw, (list, tuple)):
            domain_raw = domain_raw[0] if domain_raw else ""
        if isinstance(range_raw, (list, tuple)):
            range_raw = range_raw[0] if range_raw else ""
        domain = _resolve_class(domain_raw)
        range_ = _resolve_class(range_raw)
        if not domain or not range_:
            logger.warning(
                f"[import-schema] 关系「{label}」的端点无法解析"
                f"（domain={domain_raw!r}, range={range_raw!r}），已跳过")
            continue
        ops.append({"label": label, "domain": domain, "range": range_,
                    "confidence": o.get("confidence"),
                    "description": str(o.get("description") or "")})
    dts: list[dict] = []
    for d in raw.get("datatype_properties") or []:
        if not isinstance(d, dict):
            continue
        name = str(d.get("name") or d.get("label") or d.get("id") or "").strip()
        if name:
            dts.append({"name": name,
                        "data_type": str(d.get("data_type") or "string")})
    return classes, ops, dts


def _apply_imported_schema(proj: Project, classes: list[dict], ops: list[dict],
                           dts: list[dict], *, mode: str, lock: bool, force: bool,
                           dry_run: bool, user_id: int, db: Session,
                           source: str, keep_aux: bool = False) -> dict:
    """导入骨架落库内核（JSON 粘贴 / 文件 / 表格编辑器共用）。

    替换 TBox 但保留 ABox 实例节点与边；merge 模式只做稳定合并（旧元素保留，
    冲突不覆盖）。锁定时同步写 project.schema_locked 与 schema.locked。
    keep_aux：replace 时也保留 business_rules/structure_maps（在线编辑器改类名时
    不应顺带清掉结构化抽取的映射与规则）。
    """
    from sqlalchemy.orm.attributes import flag_modified

    from app.adapters.schema_checks import run_schema_checks
    from app.services.audit_service import log_action
    from app.services.schema_evolution import merge_schema
    from app.tasks.extract_tasks import _auto_version, _build_edges, _build_nodes

    existing = (proj.graph_data or {}).get("schema") if isinstance(proj.graph_data, dict) else {}
    existing = existing if isinstance(existing, dict) else {}
    diff = None
    if mode == "merge" and existing.get("classes"):
        merged, diff = merge_schema(existing, {
            "classes": classes, "object_properties": ops,
            "datatype_properties": dts, "business_rules": [], "structure_maps": []})
        classes = merged.get("classes") or []
        ops = merged.get("object_properties") or []
        dts = merged.get("datatype_properties") or []

    nodes, id_by_class = _build_nodes(classes, [], None)
    edges = _build_edges(ops, id_by_class, classes)
    checks = run_schema_checks({"classes": classes,
                                "object_properties": ops}).summary()
    if dry_run:
        return {"dry_run": True, "classes": len(classes), "relations": len(ops),
                "datatype_properties": len(dts), "checks": checks,
                "nodes": nodes, "edges": edges}

    # 替换 TBox、保留 ABox 实例节点/边
    gd = dict(proj.graph_data) if isinstance(proj.graph_data, dict) else {}
    class_ids = {str(n.get("id")) for n in nodes}
    old_nodes = list(gd.get("nodes") or [])
    old_edges = list(gd.get("edges") or [])
    inst_nodes = [n for n in old_nodes
                  if str((n.get("data") or {}).get("type")) not in ("owl:Class", "Class")]
    inst_edges = [e for e in old_edges
                  if str(e.get("source")) not in class_ids and str(e.get("target")) not in class_ids]
    gd["nodes"] = nodes + inst_nodes
    gd["edges"] = edges + inst_edges
    now = int(datetime.utcnow().timestamp())
    _keep = mode == "merge" or keep_aux
    gd["schema"] = {
        "classes": classes,
        "object_properties": ops,
        "datatype_properties": dts,
        "business_rules": (existing.get("business_rules") or []) if _keep else [],
        "structure_maps": (existing.get("structure_maps") or []) if _keep else [],
        "imported": True,
        "imported_at": now,
        "imported_by": user_id,
        "source_document_ids": existing.get("source_document_ids") or [],
        "evolution": diff,
        "task_id": None,
        "extracted_at": now,
    }
    proj.graph_data = gd
    flag_modified(proj, "graph_data")
    try:
        proj.ttl_content = generate_ttl_from_graph_data(gd["nodes"], gd["edges"])
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[schema.{source}] TTL 生成失败：{exc}")
    _set_schema_lock(proj, lock, user_id, source)
    db.commit()
    try:
        _auto_version(db, project_id=proj.id, kind="schema", label="外部骨架导入")
    except Exception:  # noqa: BLE001
        pass
    log_action(db, user_id, f"schema.{source}", "project", str(proj.id),
               {"classes": len(classes), "relations": len(ops), "locked": lock,
                "mode": mode})
    db.commit()
    return {"classes": len(classes), "relations": len(ops),
            "datatype_properties": len(dts), "locked": lock, "mode": mode,
            "checks": checks}


@router.patch("/{project_id}/schema/lock", dependencies=[Depends(require_module("schema_build"))])
def set_schema_lock_endpoint(project_id: int, body: dict | None = None,
                             current_user: User = Depends(get_current_user),
                             db: Session = Depends(get_db)):
    """锁定/解锁骨架（锁定后构建不重抽/不合并，实例严格按骨架生成）。"""
    from app.core.deps import require_project_role
    from app.services.audit_service import log_action

    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_role(project_id, "editor", current_user, db)
    body = body or {}
    locked = bool(body.get("locked"))
    _set_schema_lock(proj, locked, current_user.id, str(body.get("source") or "manual"))
    db.commit()
    log_action(db, current_user.id, "schema.lock" if locked else "schema.unlock",
               "project", str(project_id), {"locked": locked})
    db.commit()
    return {"locked": locked}


@router.post("/{project_id}/schema/import-json", dependencies=[Depends(require_module("schema_build"))])
def import_schema_json_endpoint(project_id: int, body: dict | None = None,
                                current_user: User = Depends(get_current_user),
                                db: Session = Depends(get_db)):
    """导入外部（LLM/手工）骨架 JSON，默认锁定。

    body: {schema?: object, content?: string, mode?: "replace"|"merge",
           lock?: bool (默认 true), force?: bool, dry_run?: bool}
    """
    from app.core.deps import require_project_role

    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_role(project_id, "editor", current_user, db)
    body = body or {}
    raw = body.get("schema")
    if raw is None and isinstance(body.get("content"), str):
        try:
            raw = json.loads(body["content"])
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"JSON 解析失败：{exc}")
    classes, ops, dts = _normalize_import_schema(raw)

    mode = str(body.get("mode") or "replace")
    if mode not in ("replace", "merge"):
        raise HTTPException(status_code=400, detail="mode 取值限 replace|merge")
    if mode == "replace" and not body.get("dry_run"):
        _ensure_schema_unlocked(proj, force=bool(body.get("force")))
    return _apply_imported_schema(
        proj, classes, ops, dts, mode=mode, lock=bool(body.get("lock", True)),
        force=bool(body.get("force")), dry_run=bool(body.get("dry_run")),
        user_id=current_user.id, db=db, source="import_json",
        keep_aux=bool(body.get("keep_aux")))


_TABLE_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "kind": ("元素类型", "类型", "kind", "type"),
    "name": ("名称", "类名", "关系名", "属性名", "name", "label"),
    "parent": ("父类", "父类/所属类", "父类名", "所属类", "parent", "parent_classes"),
    "target": ("目标类", "range", "终点类", "宾语类"),
    "domain": ("domain", "起点类", "主体类", "定义域"),
    "definition": ("定义", "描述", "definition", "description"),
    "aliases": ("别名", "aliases"),
    "data_type": ("数据类型", "datatype", "data_type"),
    "enum": ("枚举值", "枚举", "enum", "enum_values"),
    "required": ("必填", "required"),
}


def _norm_table_header(value: Any) -> str:
    return str(value or "").strip().lower().replace(" ", "").replace("_", "")


def _split_multi(value: Any) -> list[str]:
    s = str(value or "").strip()
    if not s:
        return []
    for ch in ("、", ",", "，", ";", "；", "/", "|", "\n"):
        s = s.replace(ch, "\n")
    return [x.strip() for x in s.split("\n") if x.strip()]


def _schema_from_table_rows(rows: list[dict], source_name: str = "表格") -> dict:
    """单表模板 → 导入骨架契约（类/关系/属性三类行，列名中英文别名都认）。"""
    kind_alias: dict[str, str] = {}
    for field, names in _TABLE_HEADER_ALIASES.items():
        for n in names:
            kind_alias[_norm_table_header(n)] = field
    classes: dict[str, dict] = {}
    props_by_class: dict[str, list[dict]] = {}
    relations: list[dict] = []
    bad_rows: list[str] = []
    for idx, raw in enumerate(rows, start=2):  # 第 1 行是表头
        row = {kind_alias.get(_norm_table_header(k), _norm_table_header(k)): v
               for k, v in raw.items()}
        kind = _norm_table_header(row.get("kind"))
        name = str(row.get("name") or "").strip()
        if not kind and not name:
            continue  # 空行
        if kind in ("类", "class", "classes", "概念", "实体类"):
            if not name:
                bad_rows.append(f"第{idx}行：类缺少名称")
                continue
            classes.setdefault(name, {
                "label": name,
                "definition": str(row.get("definition") or "").strip(),
                "parent_classes": _split_multi(row.get("parent")),
                "aliases": _split_multi(row.get("aliases")),
                "properties": [],
            })
        elif kind in ("关系", "relation", "relations", "object_property", "对象属性"):
            domain = str(row.get("domain") or row.get("parent") or "").strip()
            target = str(row.get("target") or "").strip()
            if not (name and domain and target):
                bad_rows.append(f"第{idx}行：关系需要 名称+起点类(domain)+目标类(range)")
                continue
            relations.append({"label": name, "domain": domain, "range": target})
        elif kind in ("属性", "property", "properties", "datatype_property", "数据类型属性"):
            owner = str(row.get("parent") or row.get("domain") or "").strip()
            if not (name and owner):
                bad_rows.append(f"第{idx}行：属性需要 名称+所属类")
                continue
            required_raw = _norm_table_header(row.get("required"))
            props_by_class.setdefault(owner, []).append({
                "name": name,
                "data_type": str(row.get("data_type") or "string").strip() or "string",
                "enum_values": _split_multi(row.get("enum")) or None,
                "required": required_raw in ("是", "true", "1", "y", "yes", "必填"),
            })
        else:
            bad_rows.append(f"第{idx}行：元素类型「{row.get('kind') or ''}」无法识别"
                            f"（可用：类/关系/属性）")
    if bad_rows:
        raise HTTPException(status_code=400,
                            detail=f"{source_name}有 {len(bad_rows)} 处无法解析：" + "；".join(bad_rows[:5]))
    for owner, props in props_by_class.items():
        if owner not in classes:
            raise HTTPException(status_code=400,
                                detail=f"属性所属类「{owner}」不在类清单中（请先补充类行）")
        classes[owner]["properties"] = props
    if not classes:
        raise HTTPException(status_code=400, detail=f"{source_name}未解析到任何类，请检查模板列与内容")
    return {"classes": list(classes.values()),
            "object_properties": relations,
            "datatype_properties": []}


def _read_table_records(data: bytes, ext: str) -> list[dict]:
    import io as _io

    if ext in (".csv", ".tsv"):
        text = None
        for enc in ("utf-8-sig", "gb18030"):
            try:
                text = data.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise HTTPException(status_code=400, detail="CSV 编码无法识别（请存为 UTF-8）")
        df = pd.read_csv(_io.StringIO(text), sep="\t" if ext == ".tsv" else ",", dtype=str)
    elif ext in (".xlsx", ".xlsm"):
        df = pd.read_excel(_io.BytesIO(data), sheet_name=0, dtype=str)
    elif ext == ".xls":
        raise HTTPException(status_code=400,
                            detail="暂不支持旧版 .xls，请另存为 .xlsx 或 CSV 后再导入")
    else:
        raise HTTPException(status_code=400, detail=f"不支持的表格格式：{ext}")
    return df.fillna("").to_dict(orient="records")


@router.post("/{project_id}/schema/import-file",
             dependencies=[Depends(require_module("schema_build"))])
async def import_schema_file_endpoint(project_id: int,
                                      file: UploadFile = File(...),
                                      mode: str = Form("replace"),
                                      lock: bool = Form(True),
                                      force: bool = Form(False),
                                      dry_run: bool = Form(False),
                                      keep_aux: bool = Form(False),
                                      current_user: User = Depends(get_current_user),
                                      db: Session = Depends(get_db)):
    """导入骨架文件：JSON（LLM 契约）或 Excel/CSV 模板（类/关系/属性三行式）。

    TTL/OWL 请走 upload-ttl；这里只处理 JSON 与表格。默认锁定。
    """
    from app.core.deps import require_project_role

    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_role(project_id, "editor", current_user, db)
    if mode not in ("replace", "merge"):
        raise HTTPException(status_code=400, detail="mode 取值限 replace|merge")
    ext = os.path.splitext(file.filename or "")[1].lower()
    data = await file.read()
    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="骨架文件超过 8MB，请精简后重试")
    if ext in (".json",):
        try:
            raw = json.loads(data.decode("utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"JSON 解析失败：{exc}")
    elif ext in (".csv", ".tsv", ".xlsx", ".xlsm", ".xls"):
        rows = _read_table_records(data, ext)
        raw = _schema_from_table_rows(rows, source_name=os.path.basename(file.filename or "表格"))
    elif ext in (".ttl", ".owl", ".rdf", ".n3", ".nt", ".jsonld"):
        raise HTTPException(status_code=400,
                            detail="TTL/OWL 骨架请使用「上传 TTL/OWL」入口（按三元组解析）")
    else:
        raise HTTPException(status_code=400,
                            detail=f"不支持的文件类型 {ext or '（无扩展名）'}："
                                   "可用 .json / .csv / .xlsx")
    classes, ops, dts = _normalize_import_schema(raw)
    if mode == "replace" and not dry_run:
        _ensure_schema_unlocked(proj, force=force)
    return _apply_imported_schema(
        proj, classes, ops, dts, mode=mode, lock=lock, force=force,
        dry_run=dry_run, user_id=current_user.id, db=db, source="import_file",
        keep_aux=keep_aux)


@router.get("/{project_id}/schema/import-template")
def schema_import_template(project_id: int, format: str = Query("xlsx"),
                           current_user: User = Depends(get_current_user),
                           db: Session = Depends(get_db)):
    """下载骨架导入模板（Excel/CSV 单表：元素类型/名称/父类/目标类/定义/…）。"""
    from app.core.deps import require_project_role

    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_role(project_id, "viewer", current_user, db)
    columns = ["元素类型", "名称", "父类/所属类", "目标类", "定义", "别名",
               "数据类型", "枚举值", "必填"]
    sample = [
        ["类", "合同", "", "", "法律合同", "协议", "", "", ""],
        ["类", "客户", "", "", "签约客户", "客户方", "", "", ""],
        ["关系", "签订", "客户", "合同", "", "", "", "", ""],
        ["属性", "合同金额", "合同", "", "合同总金额", "", "float", "", "是"],
        ["属性", "合同状态", "合同", "", "生效/终止状态", "", "enum", "生效、终止", "否"],
    ]
    df = pd.DataFrame(sample, columns=columns)
    fmt = str(format or "xlsx").lower()
    if fmt == "csv":
        content = df.to_csv(index=False).encode("utf-8-sig")
        media, filename = "text/csv; charset=utf-8", "骨架导入模板.csv"
    else:
        import io as _io

        buf = _io.BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="骨架")
            pd.DataFrame([
                ["填写说明", ""],
                ["元素类型", "类 / 关系 / 属性 三选一，每行一条"],
                ["类", "填 名称；父类可留空，多个父类用顿号分隔"],
                ["关系", "填 名称 + 父类/所属类(=起点 domain) + 目标类(=range)"],
                ["属性", "填 名称 + 父类/所属类(=所属类)；数据类型 string/integer/float/boolean/date/enum"],
                ["别名/枚举值", "多个值用顿号分隔"],
                ["必填", "填 是/否（仅属性行）"],
                ["注意", "类名、domain、range 必须能在「类」行中找到，否则导入会报错"],
            ], columns=["项目", "说明"]).to_excel(writer, index=False, sheet_name="填写说明")
        content = buf.getvalue()
        media, filename = ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                           "骨架导入模板.xlsx")
    return Response(content=content, media_type=media, headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})


@router.get("/{project_id}/download-ttl")
def download_ttl(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """下载 TTL（Turtle 序列化）。与 GET /{project_id}/export?format=turtle 等价，旧路径保留兼容。"""
    from app.adapters.exporting import ExportFormat

    db_project = db.query(Project).filter(Project.id == project_id).first()
    if not db_project:
        raise HTTPException(status_code=404, detail="Project not found")
    _check_export_permission(db_project, current_user)
    return _build_export_response(db_project, ExportFormat.TURTLE)


def _convert_json_schema_to_graph(json_data: dict) -> tuple:
    """
    将平台导出的 JSON 格式（entities + relationships）转换为 graph nodes + edges。
    JSON 格式与 download-json 导出的格式一致。

    ★ 实例处理：实例（owl:NamedIndividual）创建为独立节点，
    通过 relationships 中的 type 关系找到所属类。
    前端通过 expandedNodeIds 控制实例的显示/隐藏。
    """
    import hashlib
    import math

    entities = json_data.get("entities", [])
    relationships = json_data.get("relationships", [])

    # 先处理 schema 实体（类），再处理实例
    schema_entities = []
    instance_entities = []

    for ent in entities:
        entity_type = ent.get("entity_type", "")
        node_type = ent.get("type", "")
        if entity_type == "实例" or node_type == "owl:NamedIndividual":
            instance_entities.append(ent)
        else:
            schema_entities.append(ent)

    node_id_map = {}  # name -> node_id (仅 schema 实体)
    nodes = []
    edges = []

    cols = max(1, int(math.ceil(math.sqrt(len(schema_entities)))))

    # 1. 创建 schema 节点（类）
    for idx, ent in enumerate(schema_entities):
        name = ent.get("name", "")
        if not name:
            continue
        node_type = ent.get("type", "owl:Class")
        props = ent.get("properties", {})
        desc = ent.get("description", "")

        raw_id = ""
        node_id = f"node_{hashlib.md5(name.encode()).hexdigest()[:12]}"

        col = idx % cols
        row = idx // cols
        pos_x = col * 280 + 100
        pos_y = row * 160 + 100

        node_data = {
            "label": name,
            "type": node_type,
            "properties": props,
        }
        if desc:
            node_data["description"] = desc

        node = {
            "id": node_id,
            "type": "custom",
            "position": {"x": pos_x, "y": pos_y},
            "data": node_data,
        }
        nodes.append(node)
        node_id_map[name] = node_id

    # 2. 创建实例节点（owl:NamedIndividual）
    # 通过 relationships 中的 type 关系找到实例所属的类
    instance_name_to_id = {}  # 实例 name -> instance node_id
    instance_counter = 0

    for ent in instance_entities:
        name = ent.get("name", "")
        if not name:
            continue

        instance_counter += 1
        instance_id = f"inst_{hashlib.md5(name.encode()).hexdigest()[:12]}_{instance_counter}"
        props = ent.get("properties", {})
        desc = ent.get("description", "")

        node_data = {
            "label": name,
            "type": "owl:NamedIndividual",
            "properties": props,
        }
        if desc:
            node_data["description"] = desc

        node = {
            "id": instance_id,
            "type": "custom",
            "position": {"x": 0, "y": 0},  # 实例位置由前端布局
            "data": node_data,
        }
        nodes.append(node)
        instance_name_to_id[name] = instance_id

    # 3. 处理 relationships 中的边
    # 处理所有 relationships
    # ★ 关键：当实例名和类名相同时，需要根据 relation 类型判断 source/target 是实例还是类
    # - type 关系：source 一定是实例，target 一定是类
    # - 其他关系：source/target 优先查类，如果不存在则查实例
    for rel in relationships:
        source_name = rel.get("source_name", "")
        target_name = rel.get("target_name", "")
        relation = rel.get("relation", "")
        label = rel.get("label", relation or "相关")

        if relation == "type":
            # type 关系：source 是实例，target 是类
            source_id = instance_name_to_id.get(source_name)
            target_id = node_id_map.get(target_name)
        else:
            # 其他关系：优先查类，不存在则查实例
            source_id = node_id_map.get(source_name) or instance_name_to_id.get(source_name)
            target_id = node_id_map.get(target_name) or instance_name_to_id.get(target_name)

        if not source_id or not target_id:
            continue

        # type 关系：实例 -> 类，转为 instance_of 边
        if relation == "type":
            edge = {
                "id": f"e_{source_id}_{target_id}_instance_of_rdf:type",
                "source": source_id,
                "target": target_id,
                "type": "smoothstep",
                "data": {
                    "label": "rdf:type",
                    "relation": "instance_of",
                    "properties": rel.get("properties", {}),
                },
            }
            edges.append(edge)
        else:
            edge = {
                "id": f"e_{source_id}_{target_id}_{relation}_{label}",
                "source": source_id,
                "target": target_id,
                "type": "smoothstep",
                "data": {
                    "label": label,
                    "relation": relation,
                    "properties": rel.get("properties", {}),
                },
            }
            edges.append(edge)

    return nodes, edges


def _build_schema_from_json_data(nodes: list[dict], edges: list[dict]) -> dict:
    """
    从 graph nodes 和 edges 构建 schema 字典（兼容 TTL 导入场景）。
    用于纯 JSON 上传时生成 schema_graph 数据结构。
    """
    classes = []
    object_properties = []

    # 先构建 node_id -> label 映射
    node_id_to_label = {}
    for node in nodes:
        data = node.get("data", {})
        label = data.get("label", "")
        node_id_to_label[node.get("id", "")] = label

    class_info = {}
    for node in nodes:
        data = node.get("data", {})
        label = data.get("label", "")
        node_type = data.get("type", "owl:Class")
        class_info[node["id"]] = {
            "id": node["id"],
            "label": label,
            "type": node_type,
            "description": data.get("description", ""),
            "properties": data.get("properties", {}),
        }

    for node_id, info in class_info.items():
        # 从 properties dict 提取属性列表
        prop_defs = []
        for prop_name, prop_type in info.get("properties", {}).items():
            prop_defs.append({
                "name": prop_name,
                "data_type": prop_type if isinstance(prop_type, str) else "string",
                "description": "",
            })

        classes.append({
            "id": info["id"],
            "label": info["label"],
            "type": info["type"],
            "description": info.get("description", ""),
            "parent_classes": [],
            "properties": list(info.get("properties", {}).keys()),
            "data_properties": list(info.get("properties", {}).keys()),
            "direct_properties": list(info.get("properties", {}).keys()),
            "property_definitions": prop_defs,
        })

    for edge in edges:
        data = edge.get("data", {})
        relation = data.get("relation", "")

        # 跳过内部边
        if relation in ("rdf:type", "type", "subClassOf", "subclass_of"):
            continue

        source_info = class_info.get(edge.get("source", ""))
        target_info = class_info.get(edge.get("target", ""))
        if not source_info or not target_info:
            continue
        object_properties.append({
            "id": edge["id"],
            "label": data.get("label", relation),
            "domain": source_info["label"],
            "range": target_info["label"],
        })

    return {
        "classes": classes,
        "object_properties": object_properties,
    }


@router.get("/{project_id}/download-json")
def download_json(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """下载平台 JSON（entities+relationships+meta）。

    与 GET /{project_id}/export?format=json 等价，旧路径保留兼容。
    """
    from app.adapters.exporting import ExportFormat

    db_project = db.query(Project).filter(Project.id == project_id).first()
    if not db_project:
        raise HTTPException(status_code=404, detail="Project not found")
    _check_export_permission(db_project, current_user)
    return _build_export_response(db_project, ExportFormat.JSON)


# 导入侧接受的 RDF 扩展名（.json 走平台 JSON 分流，不在此列）
RDF_IMPORT_EXTS = ('.ttl', '.nt', '.ntriples', '.n3', '.rdf', '.owl', '.xml', '.jsonld', '.trig')


def _normalize_rdf_to_turtle(content: str, parse_format: str | None, filename: str = "") -> str:
    """任意 RDF 序列化归一化为 turtle——内部管线统一以 turtle 流转。

    parse_format 来自 sniff_rdf_format（None 视为 turtle）；解析失败直接抛 400。
    """
    from app.adapters.exporting import sniff_rdf_format

    fmt = parse_format if parse_format is not None else sniff_rdf_format(filename, content) or "turtle"
    if fmt == "turtle":
        return content
    try:
        from rdflib import ConjunctiveGraph, Graph
        g = ConjunctiveGraph() if fmt == "trig" else Graph()
        g.parse(data=content, format=fmt)
        return g.serialize(format="turtle")
    except Exception as first_err:
        # 扩展名/嗅探猜错格式（.owl 常见是 Turtle 语法）：按候选格式重试，
        # 全失败才报错，避免"turtle 内容按 xml 解析"这种可自愈的失败冒给用户
        tried = [fmt]
        head = (content or "").lstrip()[:512]
        if head.startswith("@prefix") or head.startswith("@base") or "@prefix" in head:
            candidates = ["turtle", "xml", "json-ld", "nt", "n3"]
        else:
            candidates = ["xml", "json-ld", "turtle", "nt"]
        for alt in candidates:
            if alt in tried:
                continue
            tried.append(alt)
            try:
                g2 = Graph()
                g2.parse(data=content, format=alt)
                return g2.serialize(format="turtle")
            except Exception:  # noqa: BLE001 —— 换下一个格式
                continue
        logger.error(f"[rdf-import] 解析失败 format={fmt} file={filename}: {first_err}（已尝试 {tried}）")
        raise HTTPException(status_code=400, detail=f"RDF 文件解析失败（已尝试格式：{', '.join(tried)}）：{first_err}")


def _build_export_response(db_project: Project, fmt) -> Response:
    """统一导出：JSON=平台格式（含 meta）；其余=semantica 适配层 RDF 序列化。"""
    from app.adapters.exporting import ExportFormat, export_rdf

    nodes, edges = [], []
    if isinstance(db_project.graph_data, dict):
        nodes = db_project.graph_data.get("nodes") or []
        edges = db_project.graph_data.get("edges") or []

    if fmt == ExportFormat.JSON:
        if not nodes and not edges:
            raise HTTPException(status_code=404, detail="No graph data found for this project")
        json_data = _build_export_json_data(db_project, nodes, edges)
        json_content = json.dumps(json_data, ensure_ascii=False, indent=2)
        media_type = "application/json; charset=utf-8"
        ext = "json"
    else:
        # 始终基于最新 graph_data 重新生成 turtle，保证下载内容是最新快照；
        # graph_data 为空时回退历史 ttl_content
        turtle = ""
        if nodes or edges:
            try:
                turtle = generate_ttl_from_graph_data(nodes, edges)
            except Exception as e:
                logger.error(f"[export] generate_ttl_from_graph_data 失败：{e}")
        if not turtle:
            turtle = db_project.ttl_content or ""
        if not turtle:
            raise HTTPException(status_code=404, detail="TTL file not found for this project")
        try:
            content, media_type, ext = export_rdf(turtle, fmt)
        except Exception as e:
            logger.error(f"[export] RDF 序列化失败 format={fmt}: {e}")
            raise HTTPException(status_code=500, detail=f"RDF serialization failed: {e}")
        json_content = content

    project_name = db_project.name
    filename = f"ontology_{project_name}.{ext}"
    encoded_filename = quote(filename, safe='')
    ascii_filename = f"ontology_project_{db_project.id}.{ext}"
    return Response(
        content=json_content,
        media_type=media_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}; filename=\"{ascii_filename}\"",
            "Content-Type": media_type,
            "Access-Control-Expose-Headers": "Content-Disposition",
        },
    )


def _check_export_permission(db_project: Project, current_user: User) -> None:
    """Exports follow current project readability (never owner-only stale checks).

    A removed member loses access immediately; published projects remain readable
    under the same public-read rule as graph-data/QA. Never trust a cached role.
    """
    from sqlalchemy.orm import object_session

    from app.core.deps import require_project_role

    db = object_session(db_project)
    if db is not None:
        require_project_role(db_project.id, "viewer", current_user, db)
        return
    if db_project.is_published or db_project.owner_id == current_user.id or is_super_admin(current_user):
        return
    raise HTTPException(status_code=403, detail="No permission to export this project")


@router.get("/{project_id}/export")
def export_project(
    project_id: int,
    format: str = Query("turtle", description="导出格式：turtle/ntriples/rdfxml/jsonld/trig/owl/json"),
    include_inferred: bool = Query(False, description="仅 turtle：附加语义推理分节（横幅分隔，非原始事实）"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """统一导出端点（semantica 适配层）：6 种 RDF 序列化 + 平台 JSON（含 meta，可导回）。"""
    from app.adapters.exporting import ExportFormat

    try:
        fmt = ExportFormat(format)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"不支持的导出格式: {format}，"
                            f"可选: {[f.value for f in ExportFormat if f.value in ('turtle', 'ntriples', 'rdfxml', 'jsonld', 'trig', 'owl', 'json')]}")
    if fmt not in ("turtle", "ntriples", "rdfxml", "jsonld", "trig", "owl", "json"):
        raise HTTPException(status_code=400, detail=f"格式 {format} 的导出待后续分期")
    db_project = db.query(Project).filter(Project.id == project_id).first()
    if not db_project:
        raise HTTPException(status_code=404, detail="Project not found")
    _check_export_permission(db_project, current_user)
    # 推理期 R2（S12 扩展）：RDF 6 格式均可附推理——turtle 保留"事实|推理"横幅分节原文；
    # 其余 RDF 格式由含推理 TTL 转序列化（横幅注释不带入，推理三元组并入数据）；
    # 平台 JSON 为事实格式不含推理，include_inferred 对其忽略。
    if include_inferred and fmt != ExportFormat.JSON:
        from app.adapters.exporting import export_rdf
        from app.services.reasoning_service import export_ttl_with_inference

        ttl_content = export_ttl_with_inference(db, db_project, profile="owlrl")
        if fmt is ExportFormat.TURTLE:
            from urllib.parse import quote as _q

            encoded_filename = _q(f"ontology_{db_project.name}_inferred.ttl", safe='')
            ascii_filename = f"ontology_project_{db_project.id}_inferred.ttl"
            return Response(
                content=ttl_content,
                media_type="text/turtle; charset=utf-8",
                headers={
                    "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}; filename=\"{ascii_filename}\"",
                },
            )
        try:
            content, media_type, ext = export_rdf(ttl_content, fmt)
        except Exception as e:
            logger.error(f"[export] 含推理 RDF 序列化失败 format={fmt}: {e}")
            raise HTTPException(status_code=500, detail=f"RDF serialization failed: {e}")
        encoded_filename = quote(f"ontology_{db_project.name}_inferred.{ext}", safe='')
        ascii_filename = f"ontology_project_{db_project.id}_inferred.{ext}"
        return Response(
            content=content,
            media_type=media_type,
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}; filename=\"{ascii_filename}\"",
            },
        )
    return _build_export_response(db_project, fmt)


def _build_export_json_data(db_project: Project, nodes: list, edges: list) -> dict:
    """平台 JSON 导出格式：entities + relationships + meta（meta 不影响导入解析）。"""
    from app.services.inject_service import (
        _build_entity_description,
        _build_relation_description,
        _friendly_type,
    )

    entities = []
    relationships = []
    node_id_to_label: dict[str, str] = {}

    # 先构建完整的 node_id -> label 映射
    for node in nodes:
        data = node.get("data", {})
        label = data.get("label", node.get("id", ""))
        node_id_to_label[node.get("id", "")] = label

    for node in nodes:
        data = node.get("data", {})
        label = data.get("label", node.get("id", ""))
        node_type = data.get("type", "Class")
        props = data.get("properties", {})
        # 过滤内部元数据字段，不导出给用户
        _internal_keys = {"_source_file", "_source_quote", "_source_chunk_index", "_domain"}
        props = {k: v for k, v in props.items() if k not in _internal_keys}
        # description 单独存储在 data.description，不在 properties 中
        desc = data.get("description", "")
        # 清理 properties 中可能混入的 description
        props = {k: v for k, v in props.items() if k != "description"}

        # 优先使用原始 description，仅在无 description 时才用自动生成的
        ent_desc = desc
        if not ent_desc:
            ent_desc = _build_entity_description(label, node_type, props)

        entity_data = {
            "name": label,
            "type": node_type,
            "entity_type": _friendly_type(node_type),
            "properties": props,
            "description": ent_desc,
        }
        conf = data.get("confidence")
        if isinstance(conf, (int, float)):
            entity_data["confidence"] = round(float(conf), 2)
        entities.append(entity_data)

    for edge in edges:
        data = edge.get("data", {})
        source_id = edge.get("source", "")
        target_id = edge.get("target", "")
        relation = data.get("relation", "")
        rel_label = data.get("label", relation or "相关")
        source_name = node_id_to_label.get(source_id, source_id)
        target_name = node_id_to_label.get(target_id, target_id)

        # instance_of 边导出为 type 关系（与原始 JSON 格式一致）
        export_relation = "type" if relation == "instance_of" else relation
        export_label = "type" if relation == "instance_of" else rel_label

        rel_desc = _build_relation_description(source_name, export_label, target_name)

        rel_item = {
            "source_name": source_name,
            "target_name": target_name,
            "relation": export_relation,
            "label": export_label,
            "description": rel_desc,
            "properties": data.get("properties", {}),
        }
        conf = data.get("confidence")
        if isinstance(conf, (int, float)):
            rel_item["confidence"] = round(float(conf), 2)
        relationships.append(rel_item)

    return {
        "meta": {
            "format": "ontology-platform/1.0",
            "project_id": db_project.id,
            "project_name": db_project.name,
            "exported_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            "entity_count": len(entities),
            "relationship_count": len(relationships),
            "hint": "平台 JSON 导出格式，可用于 parse-ttl-schema / upload-ttl 导入回平台；"
                    "RDF 格式请使用 /export 端点的 turtle/ntriples/rdfxml/jsonld/trig/owl",
        },
        "entities": entities,
        "relationships": relationships,
    }


# ─────────────────────────────────────────────
#  内部辅助函数
# ─────────────────────────────────────────────

def is_owl_class_type(t: str | None) -> bool:
    """类节点判定：'owl:Class' 为标准值，'Class' 为历史画布遗留值（前端 CLASS_TYPE_VALUES 同步接受两者）。"""
    return t in ('owl:Class', 'Class')


def build_schema_from_graph_data(nodes: list[dict], edges: list[dict]) -> dict:
    """
    从 nodes 和 edges 动态构建 schema（兼容 TTL 导入场景）。
    当 TTL 文件导入骨架时，graph_data 中可能没有 schema 字段，
    但有 nodes 和 edges，本函数从这些数据中提取 schema。
    
    ★ 属性继承：子类自动继承父类的所有属性，无需重复定义。
    """
    from app.core.logging import logger

    classes = []
    object_properties = []

    logger.info(f"[build_schema_from_graph_data] 开始从 {len(nodes)} 个节点和 {len(edges)} 个边构建 schema")

    class_info = {}
    node_id_to_label = {}
    nodes_by_id = {str(n['id']): n for n in nodes}

    for node in nodes:
        node_type = node.get('data', {}).get('type', '')
        if is_owl_class_type(node_type):
            node_id = str(node['id'])
            node_label = node.get('data', {}).get('label', node_id)
            raw_id = node.get('data', {}).get('raw_id', '')
            node_id_to_label[node_id] = node_label
            if raw_id:
                node_id_to_label[raw_id] = node_label

    for node in nodes:
        node_type = node.get('data', {}).get('type', '')
        if is_owl_class_type(node_type):
            node_id = str(node['id'])
            node_label = node.get('data', {}).get('label', node_id)

            parent_classes = []
            for edge in edges:
                edge_data = edge.get('data', {})
                edge_relation = edge_data.get('relation', '')
                edge_label = edge.get('label', '')
                if edge_relation == 'subclass_of' or edge_label in ('subClassOf', 'subclass_of'):
                    if edge.get('source') == node_id:
                        parent_classes.append(edge.get('target'))

            direct_properties = []
            node_data = node.get('data', {})
            properties = node_data.get('properties', {})
            if isinstance(properties, dict):
                direct_properties = list(properties.keys())

            class_info[node_id] = {
                'label': node_label,
                'parent_classes': parent_classes,
                'direct_properties': direct_properties,
            }

    def get_inherited_properties(class_id: str, visited: set = None) -> list:
        if visited is None:
            visited = set()
        if class_id in visited or class_id not in class_info:
            return []
        visited.add(class_id)
        inherited_props = []
        info = class_info[class_id]
        for parent_id in info['parent_classes']:
            if parent_id in class_info:
                parent_direct_props = class_info[parent_id]['direct_properties']
                inherited_props.extend(parent_direct_props)
                parent_inherited_props = get_inherited_properties(parent_id, visited)
                inherited_props.extend(parent_inherited_props)
        return inherited_props

    for node_id, info in class_info.items():
        direct_props = info['direct_properties']
        inherited_props = get_inherited_properties(node_id)
        all_properties = list(set(direct_props + inherited_props))
        inherited_props_set = set(inherited_props)
        direct_props_set = set(direct_props)

        properties_with_source = []
        for prop in all_properties:
            if prop in direct_props_set:
                properties_with_source.append({'name': prop, 'source': 'direct'})
            else:
                source_class = None
                for parent_id in info['parent_classes']:
                    if parent_id in class_info and prop in class_info[parent_id]['direct_properties']:
                        source_class = class_info[parent_id]['label']
                        break
                properties_with_source.append({'name': prop, 'source': 'inherited', 'from': source_class})

        logger.info(f"[build_schema_from_graph_data] 添加类：{node_id}, label={info['label']}, parent_classes={info['parent_classes']}, direct_properties={direct_props}, inherited_properties={inherited_props}")

        classes.append({
            "id": node_id,
            "label": info['label'],
            "parent_classes": info['parent_classes'],
            "disjoint_with": (nodes_by_id.get(node_id, {}).get('data', {}).get('axioms') or {}).get('disjoint_with') or [],
            "data_properties": all_properties,
            "direct_properties": direct_props,
            "inherited_properties": inherited_props,
            "properties_with_source": properties_with_source,
        })

    for node in nodes:
        node_type = node.get('data', {}).get('type', '')
        if is_owl_class_type(node_type):
            node_id = str(node['id'])
            for cls in classes:
                if cls['id'] == node_id:
                    all_properties = cls['data_properties']
                    prop_defs = node.get('data', {}).get('property_definitions')
                    if not prop_defs:
                        prop_defs = [{"name": p, "description": "", "data_type": "string"} for p in all_properties]
                    cls["property_definitions"] = prop_defs
                    # 前端类详情/画布读的是 properties；只写 property_definitions
                    # 会出现“TTL 导入成功但类没有属性”（ai_studio_code.ttl 实测）。
                    cls["properties"] = prop_defs
                    break

    for edge in edges:
        edge_data = edge.get('data', {})
        relation = edge_data.get('relation', '')
        label = edge.get('label', '') or edge_data.get('label', '')

        if relation and relation not in ('rdf:type', 'type', 'subClassOf', 'subclass_of'):
            if label in ('subClassOf', 'subclass_of'):
                continue

            prop_id = edge_data.get('prop_id', '')
            if not prop_id or prop_id in ('', '_', '__', '___'):
                prop_id = label if label else relation

            src_node_id = edge.get('source', '')
            tgt_node_id = edge.get('target', '')
            src_label = node_id_to_label.get(src_node_id, src_node_id)
            tgt_label = node_id_to_label.get(tgt_node_id, tgt_node_id)

            logger.info(f"[build_schema_from_graph_data] 添加 ObjectProperty: {prop_id}, label={label}, domain={src_label}({src_node_id}), range={tgt_label}({tgt_node_id})")

            object_properties.append({
                "id": prop_id,
                "label": label,
                "domain": src_label,
                "range": tgt_label,
            })
            if edge_data.get('cardinality'):
                object_properties[-1]["cardinality"] = edge_data['cardinality']
            if edge_data.get('description'):
                object_properties[-1]["description"] = edge_data['description']
            # ★ 公理：关系特征 + 互逆 + 基数随 schema 带出（校验/MCP 下游消费）
            axioms = edge_data.get('axioms') or {}
            for flag in ('functional', 'transitive', 'symmetric'):
                if axioms.get(flag):
                    object_properties[-1][flag] = True
            if axioms.get('inverse_of'):
                object_properties[-1]["inverse_of"] = axioms['inverse_of']
            min_card = edge_data.get('min_cardinality')
            max_card = edge_data.get('max_cardinality')
            if min_card is not None or max_card is not None:
                object_properties[-1]["cardinality_restrictions"] = [{
                    "class": src_label,
                    "min": min_card,
                    "max": max_card,
                }]

    # 顶层数据类型属性清单：从类属性去重汇总（TTL 导入后构建结果/图谱页的「属性」
    # 指标读 schema.datatype_properties，不补这份会显示 0 个属性）。
    _dt_seen: dict[str, dict] = {}
    for cls in classes:
        for p in cls.get("properties") or []:
            name = str(p.get("name") or "").strip()
            if name and name not in _dt_seen:
                _dt_seen[name] = {"name": name,
                                  "data_type": str(p.get("data_type") or "string")}
    logger.info(f"[build_schema_from_graph_data] 构建完成：{len(classes)} 个类，"
                f"{len(object_properties)} 个 ObjectProperty，{len(_dt_seen)} 个属性")

    return {
        "classes": classes,
        "object_properties": object_properties,
        "datatype_properties": list(_dt_seen.values()),
    }


def generate_ttl_from_graph_data(nodes: list[dict], edges: list[dict]) -> str:
    """
    全生命周期 TTL 同步：将前端 nodes+edges 反向序列化为标准 OWL TTL。
    使用 rdflib 保证 RDF 语义正确性。
    """
    import hashlib

    from rdflib import XSD, Literal, Namespace, URIRef

    g = Graph()
    ex = Namespace("http://www.example.org/auto_ontology#")
    g.bind("ex", ex)
    g.bind("owl", OWL)
    g.bind("rdfs", RDFS)
    g.bind("rdf", RDF)
    g.bind("xsd", Namespace("http://www.w3.org/2001/XMLSchema#"))

    onto_uri = ex["Ontology"]
    g.add((onto_uri, RDF.type, OWL.Ontology))
    g.add((onto_uri, OWL.versionInfo, Literal("2.0")))

    import re
    def make_uri(node_id: str) -> URIRef:
        """
        将节点 ID 转换为安全的 URI。
        
        ★ 修复：确保即使 ID 包含特殊字符也不会生成多余下划线
        """
        if '#' in node_id or node_id.startswith('http'):
            return URIRef(node_id)

        # 首先去除首尾空白
        node_id = node_id.strip()

        # 检查是否是有效的 ID 格式（如 C_xxx, I_xxx, OP_xxx）
        if re.match(r'^[a-zA-Z][a-zA-Z0-9_]*$', node_id):
            return ex[node_id]

        # 对于包含特殊字符的 ID，使用 MD5 哈希生成安全 URI
        md5_hash = hashlib.md5(node_id.encode('utf-8')).hexdigest()[:8]
        # 根据 ID 前缀确定类型
        prefix = "Node"
        if node_id.startswith('C_'):
            prefix = "C"
        elif node_id.startswith('I_'):
            prefix = "I"
        elif node_id.startswith('OP_'):
            prefix = "OP"
        elif node_id.startswith('DP_'):
            prefix = "DP"

        return ex[f"{prefix}_{md5_hash}"]

    def generate_safe_prop_id(original_name: str) -> str:
        """
        生成一个安全的属性 ID，使用 MD5 哈希保证唯一性（可区分同音词如"使用"和"实用"）。
        
        参数:
        - original_name: 原始名称（可能是中文）
        
        返回:
        - 安全的 ASCII ID，格式：prop_{8 位 MD5 哈希}
        """
        if not original_name:
            return "prop_empty"

        # 始终使用 MD5 哈希保证唯一性（区分同音词如"使用"和"实用"）
        md5_hash = hashlib.md5(original_name.encode('utf-8')).hexdigest()
        return f"prop_{md5_hash[:8]}"

    # 预扫描：统计每个数据属性被多少个类节点共用。
    # rdfs:domain 在 RDF 语义中是合取——同一属性被两个类共用时若都写 domain，
    # OWL-RL 会把任意主体的类型扩张成「同时属于所有 domain 类」，
    # 与 disjointWith 组合会产生假冲突（如 大额/小额支付系统 互斥误报）。
    # 故仅单主体属性才落 domain；多主体属性跳过（弱化表达，换取语义正确）。
    dataprop_owner_count: dict[str, int] = {}
    for node in nodes:
        if not is_owl_class_type(node['data'].get('type', 'owl:Class')):
            continue
        for prop_name in (node['data'].get('properties') or {}):
            if prop_name.startswith('_source_'):
                continue
            pid = generate_safe_prop_id(prop_name)
            dataprop_owner_count[pid] = dataprop_owner_count.get(pid, 0) + 1

    node_uris: dict[str, URIRef] = {}
    for node in nodes:
        node_id = str(node['id'])
        node_label = node['data'].get('label', node_id)
        node_type = node['data'].get('type', 'owl:Class')
        uri = make_uri(node_id)
        node_uris[node_id] = uri

        if is_owl_class_type(node_type):
            g.add((uri, RDF.type, OWL.Class))
            desc = node['data'].get('description', '')
            if desc:
                g.add((uri, RDFS.comment, Literal(desc, lang="zh")))
        elif node_type == 'owl:NamedIndividual':
            g.add((uri, RDF.type, OWL.NamedIndividual))
        else:
            class_uri = make_uri(node_type)
            g.add((uri, RDF.type, class_uri))
            g.add((class_uri, RDF.type, OWL.Class))

        g.add((uri, RDFS.label, Literal(node_label, lang="zh")))

        for prop_name, prop_value in node['data'].get('properties', {}).items():
            if prop_name.startswith('_source_'):
                continue
            dataprop_id = generate_safe_prop_id(prop_name)
            if not dataprop_id:
                continue

            dataprop_uri = ex[dataprop_id]
            g.add((dataprop_uri, RDF.type, OWL.DatatypeProperty))
            g.add((dataprop_uri, RDFS.label, Literal(prop_name, lang="zh")))

            if is_owl_class_type(node_type) and dataprop_owner_count.get(dataprop_id, 0) == 1:
                g.add((dataprop_uri, RDFS.domain, uri))

            if prop_value:
                g.add((uri, dataprop_uri, Literal(str(prop_value), lang="zh") if isinstance(prop_value, str) else Literal(prop_value)))

    # 首先收集所有已定义的 ObjectProperty（从 schema 中）
    # 这样可以避免重复创建 ObjectProperty，也能保持正确的标签
    existing_obj_properties = {}  # relation -> (prop_id, label)

    # 定义无效的 prop_id 集合
    INVALID_PROP_IDS = {'', '_', '__', '___', '____', '_____', '______', '_______', '________'}

    # 遍历边，先收集所有 ObjectProperty 关系及其 prop_id
    for edge in edges:
        edge_data = edge.get('data', {})
        relation = edge_data.get('relation', '')
        prop_id = edge_data.get('prop_id', '')
        label = edge_data.get('label', relation)

        # 只收集 ObjectProperty 关系（排除 subClassOf/type/instance_of）
        if relation and relation not in ('rdf:type', 'type', 'subClassOf', 'subclass_of', 'instance_of'):
            # 检查 prop_id 是否有效
            if prop_id and prop_id not in INVALID_PROP_IDS:
                existing_obj_properties[relation] = (prop_id, label)
            else:
                # 如果没有有效的 prop_id，使用 label 生成有意义的 prop_id
                generated_id = generate_safe_prop_id(label)
                if not generated_id:
                    # Fallback：md5 确定性（hash() 跨进程加盐随机，破坏导出可复现）
                    generated_id = f"prop_{hashlib.md5(str(label).encode('utf-8')).hexdigest()[:8]}"
                existing_obj_properties[relation] = (generated_id, label)

    # ---- 公理导出 ①：类间互斥（owl:disjointWith，按 label 引用目标类）----
    label_to_uri = {}
    for node in nodes:
        node_data = node.get('data', {})
        if is_owl_class_type(node_data.get('type', 'owl:Class')):
            label_to_uri[node_data.get('label', '')] = node_uris[str(node['id'])]

    for node in nodes:
        node_data = node.get('data', {})
        disjoint = (node_data.get('axioms') or {}).get('disjoint_with') or []
        src_uri = node_uris.get(str(node['id']))
        if not src_uri:
            continue
        for peer_label in disjoint:
            peer_uri = label_to_uri.get(peer_label)
            if peer_uri is not None and peer_uri != src_uri:
                g.add((src_uri, OWL.disjointWith, peer_uri))

    # ---- 公理导出 ①b：等价类（owl:equivalentClass，O4-B18）----
    for node in nodes:
        node_data = node.get('data', {})
        equiv = (node_data.get('axioms') or {}).get('equivalent_to') or []
        src_uri = node_uris.get(str(node['id']))
        if not src_uri:
            continue
        for peer_label in equiv:
            peer_uri = label_to_uri.get(peer_label)
            if peer_uri is not None and peer_uri != src_uri:
                g.add((src_uri, OWL.equivalentClass, peer_uri))

    # ---- 公理导出 ②：关系特征 + 互逆 + 基数 Restriction ----
    prop_uri_by_label = {}  # 关系 label -> objprop URI（inverseOf 解析用，先收集）
    edge_axioms_by_label = {}  # 关系 label -> (edge_data, source_id)
    for edge in edges:
        edge_data = edge.get('data', {})
        relation_label = edge.get('label') or edge_data.get('label') or 'relatedTo'
        relation = edge_data.get('relation', relation_label)
        if relation in ('rdf:type', 'type', 'subClassOf', 'subclass_of'):
            continue
        if relation_label not in edge_axioms_by_label:
            edge_axioms_by_label[relation_label] = edge_data

    for edge in edges:
        source_id = str(edge['source'])
        target_id = str(edge['target'])
        edge_data = edge.get('data', {})

        relation_label = (
            edge.get('label')
            or edge_data.get('label')
            or 'relatedTo'
        )
        relation = edge_data.get('relation', relation_label)

        if source_id in node_uris and target_id in node_uris:
            source_uri = node_uris[source_id]
            target_uri = node_uris[target_id]

            if relation_label in ('rdf:type', 'type', 'instance_of'):
                # instance_of（第二类型边）也是 rdf:type——当 ObjectProperty 导出会
                # 破坏 owl 语义（双类型实例消失，disjoint 检测失效）
                g.add((source_uri, RDF.type, target_uri))
            elif relation_label in ('subClassOf', 'subclass_of') or relation == 'subclass_of':
                g.add((source_uri, RDFS.subClassOf, target_uri))
            else:
                prop_info = existing_obj_properties.get(relation)
                if prop_info:
                    prop_id, label = prop_info
                else:
                    prop_id = generate_safe_prop_id(relation_label)
                    if not prop_id:
                        prop_id = f"prop_{hashlib.md5(str(relation_label).encode('utf-8')).hexdigest()[:8]}"

                objprop_uri = ex[prop_id]
                g.add((objprop_uri, RDF.type, OWL.ObjectProperty))
                g.add((objprop_uri, RDFS.label, Literal(relation_label, lang="zh")))
                g.add((source_uri, objprop_uri, target_uri))
                prop_uri_by_label[relation_label] = objprop_uri

    # 关系特征公理（functional/transitive/symmetric/inverseOf）与基数 Restriction
    for relation_label, edge_data in edge_axioms_by_label.items():
        objprop_uri = prop_uri_by_label.get(relation_label)
        if objprop_uri is None:
            continue
        axioms = edge_data.get('axioms') or {}
        if axioms.get('functional'):
            g.add((objprop_uri, RDF.type, OWL.FunctionalProperty))
        if axioms.get('transitive'):
            g.add((objprop_uri, RDF.type, OWL.TransitiveProperty))
        if axioms.get('symmetric'):
            g.add((objprop_uri, RDF.type, OWL.SymmetricProperty))
        inverse_label = str(axioms.get('inverse_of') or '').strip()
        inverse_uri = prop_uri_by_label.get(inverse_label)
        if inverse_uri is not None and inverse_uri != objprop_uri:
            g.add((objprop_uri, OWL.inverseOf, inverse_uri))

        src_uri = None
        for edge in edges:
            lbl = edge.get('label') or edge.get('data', {}).get('label') or 'relatedTo'
            if lbl == relation_label and str(edge['source']) in node_uris:
                src_uri = node_uris[str(edge['source'])]
                break
        if src_uri is None:
            continue
        min_card = edge_data.get('min_cardinality')
        max_card = edge_data.get('max_cardinality')
        if min_card is None and max_card is None:
            continue
        # 确定性 URI：md5（hash() 每进程加盐随机——同一本体两次导出必须是同一张图）
        restr_key = f"{relation_label}_{src_uri}"
        restriction = ex[f"restr_{hashlib.md5(restr_key.encode('utf-8')).hexdigest()[:12]}"]
        g.add((src_uri, RDFS.subClassOf, restriction))
        g.add((restriction, RDF.type, OWL.Restriction))
        g.add((restriction, OWL.onProperty, objprop_uri))
        if min_card is not None:
            g.add((restriction, OWL.minCardinality, Literal(int(min_card))))
        if max_card is not None:
            g.add((restriction, OWL.maxCardinality, Literal(int(max_card))))

    return g.serialize(format="turtle")


# 为向后兼容保留旧函数名
generate_ttl_from_react_flow = generate_ttl_from_graph_data


def extract_schema_from_ttl(ttl_content: str) -> dict:
    """
    从 TTL 内容中提取骨架 Schema（包含类、ObjectProperty 和 DatatypeProperty）。
    用于支持上传 TTL 文件构建类结构。
    
    重要：TTL 文件中子类可能没有显式声明 a owl:Class，而是通过 rdfs:subClassOf 关系隐式成为类。
    本函数会同时处理显式和隐式声明的类。
    
    ★ 属性继承：子类自动继承父类的所有属性，无需重复定义。
    """
    from rdflib import Literal, URIRef
    from rdflib.namespace import Namespace

    from app.core.logging import logger

    g = Graph()
    g.parse(data=ttl_content, format="turtle")

    classes = []
    object_properties = []
    datatype_properties = []

    # ── 语义注解提取辅助（2026-12-09）：TTL/OWL 骨架普遍带 skos:definition、
    # skos:altLabel、xsd range、owl:oneOf 枚举、minCardinality 必填——此前全部
    # 丢弃（定义空、数据类型全变 string）。这里统一还原。
    SKOS = Namespace("http://www.w3.org/2004/02/skos/core#")
    DCTERMS = Namespace("http://purl.org/dc/terms/")
    xsd_namespace = "http://www.w3.org/2001/XMLSchema#"

    def _lit_text(objs) -> str:
        """多语言字面量选值：zh 优先，其次第一个。"""
        objs = list(objs or [])
        if not objs:
            return ""
        zh = [o for o in objs if getattr(o, "language", None) == "zh"]
        return str(zh[0] if zh else objs[0]).strip()

    def _rdf_list_items(node) -> list:
        """owl:oneOf 的 RDF List → 值列表（兼容直接给字面量的非标准写法）。"""
        out: list = []
        seen: set = set()
        cur = node
        while cur is not None and str(cur) != str(RDF.nil):
            if str(cur) in seen:
                break
            seen.add(str(cur))
            firsts = list(g.objects(cur, RDF.first))
            if not firsts:
                if getattr(cur, "language", None) is not None or isinstance(cur, Literal):
                    out.append(cur)
                break
            out.append(firsts[0])
            rests = list(g.objects(cur, RDF.rest))
            cur = rests[0] if rests else None
        return out

    def _xsd_platform_type(local: str) -> str:
        """XSD 数据类型 → 前端编辑器支持的类型（string/integer/float/boolean/date）。"""
        local = (local or "").split("#")[-1].strip().lower()
        if local in {"integer", "int", "long", "short", "byte",
                     "unsignedlong", "unsignedint", "unsignedshort", "unsignedbyte",
                     "nonnegativeinteger", "positiveinteger",
                     "negativeinteger", "nonpositiveinteger"}:
            return "integer"
        if local in {"decimal", "float", "double"}:
            return "float"
        if local == "boolean":
            return "boolean"
        if local in {"date", "datetime"}:
            return "date"
        return "string"

    def _dt_range_meta(prop) -> tuple[str, list]:
        """数据属性 rdfs:range → (平台 data_type, 枚举值列表)。"""
        for rng in g.objects(prop, RDFS.range):
            if isinstance(rng, URIRef) and str(rng).startswith(xsd_namespace):
                return _xsd_platform_type(str(rng)), []
            if (rng, RDF.type, RDFS.Datatype) in g or (rng, OWL.oneOf, None) in g:
                vals: list = []
                for lst in g.objects(rng, OWL.oneOf):
                    vals.extend(_rdf_list_items(lst))
                cleaned = [str(v).strip() for v in vals if str(v).strip()]
                if cleaned:
                    return "enum", cleaned
                return "string", []
        return "string", []

    def _prop_description(prop) -> str:
        return (_lit_text(g.objects(prop, SKOS.definition))
                or _lit_text(g.objects(prop, DCTERMS.description))
                or _lit_text(g.objects(prop, RDFS.comment)))

    def _enum_hint(desc: str) -> list:
        """注释枚举约定：「枚举: A, B, C」（rdfs:comment 开头）→ 枚举值。

        与 owl:oneOf 相比这是弱约定，所以只在注释以「枚举:」开头时生效，
        不会把普通描述误判成枚举；末尾的「等」剥掉（枚举列表被省略的写法）。
        """
        m = re.match(r"^枚举[:：]\s*(.+?)\s*$", desc or "")
        if not m:
            return []
        parts = re.split(r"[,，、;；]", m.group(1))
        vals = [p.strip() for p in parts if p.strip()]
        if vals and vals[-1].endswith("等") and len(vals[-1]) > 1:
            vals[-1] = vals[-1][:-1]
        return vals

    # 首先收集所有 DatatypeProperty 及其 domain 信息
    datatype_prop_domains = {}  # prop_uri -> [domain_classes]
    for prop in g.subjects(RDF.type, OWL.DatatypeProperty):
        prop_id = str(prop).split('#')[-1] if '#' in str(prop) else str(prop).split('/')[-1]
        label = prop_id
        for obj in g.objects(prop, RDFS.label):
            label = str(obj)
            if hasattr(obj, 'language') and obj.language == 'zh':
                break

        # 获取 domain（可能是一个类或多个类）
        domains = []
        for domain in g.objects(prop, RDFS.domain):
            domain_id = str(domain).split('#')[-1] if '#' in str(domain) else str(domain).split('/')[-1]
            domains.append(domain_id)

        # 数据类型/枚举/描述（skos:definition → dcterms:description → rdfs:comment；
        # 注释里「枚举: A, B, C」的弱约定也识别为枚举）
        data_type, enum_values = _dt_range_meta(prop)
        description = _prop_description(prop)
        hint = _enum_hint(description)
        if hint and data_type != "enum":
            data_type, enum_values = "enum", hint
        entry = {'id': prop_id, 'label': label, 'domains': domains,
                 'data_type': data_type, 'description': description}
        if enum_values:
            entry['enum_values'] = enum_values
        datatype_prop_domains[str(prop)] = entry

    # ★ 新增：收集 rdf:Property（根据 rdfs:range 判断是数据属性还是对象属性）
    xsd_namespace = "http://www.w3.org/2001/XMLSchema#"
    xsd_datatypes = ['string', 'integer', 'decimal', 'float', 'double', 'boolean',
                     'date', 'dateTime', 'time', 'duration', 'anyURI', 'byte',
                     'short', 'long', 'unsignedByte', 'unsignedShort', 'unsignedLong']

    for prop in g.subjects(RDF.type, RDF.Property):
        prop_uri = str(prop)
        # 跳过已经作为 owl:DatatypeProperty 处理的属性
        if prop_uri in datatype_prop_domains:
            continue

        prop_id = str(prop).split('#')[-1] if '#' in str(prop) else str(prop).split('/')[-1]
        label = prop_id
        for obj in g.objects(prop, RDFS.label):
            label = str(obj)
            if hasattr(obj, 'language') and obj.language == 'zh':
                break

        # 获取 domain
        domains = []
        for domain in g.objects(prop, RDFS.domain):
            domain_id = str(domain).split('#')[-1] if '#' in str(domain) else str(domain).split('/')[-1]
            domains.append(domain_id)

        # 获取 range
        ranges = list(g.objects(prop, RDFS.range))
        range_uri = str(ranges[0]) if ranges else None

        # 判断是否是数据属性：range 是 XSD 数据类型
        is_datatype = False
        if range_uri:
            if range_uri.startswith(xsd_namespace):
                range_type = range_uri.split('#')[-1] if '#' in range_uri else range_uri.split('/')[-1]
                if range_type in xsd_datatypes:
                    is_datatype = True
            if range_uri == str(RDFS.Literal):
                is_datatype = True

        if is_datatype:
            data_type, enum_values = _dt_range_meta(prop)
            description = _prop_description(prop)
            hint = _enum_hint(description)
            if hint and data_type != "enum":
                data_type, enum_values = "enum", hint
            entry = {'id': prop_id, 'label': label, 'domains': domains,
                     'data_type': data_type, 'description': description}
            if enum_values:
                entry['enum_values'] = enum_values
            datatype_prop_domains[prop_uri] = entry
            logger.info(f"[extract_schema_from_ttl] rdf:Property '{prop_id}' 被识别为数据属性（range={range_uri}, type={data_type}）")

    # 必填还原：owl:Restriction（minCardinality/cardinality ≥ 1）→ 数据属性 required。
    # TTL 骨架普遍用 rdfs:subClassOf [ a owl:Restriction ] 表达必填约束，此前只对
    # ObjectProperty 保留基数、对数据属性直接丢弃。
    for _cls_uri, restriction in g.subject_objects(RDFS.subClassOf):
        if (restriction, RDF.type, OWL.Restriction) not in g:
            continue
        mins = list(g.objects(restriction, OWL.minCardinality)) + \
            list(g.objects(restriction, OWL.cardinality))
        if not mins:
            continue
        try:
            need = int(mins[0]) >= 1
        except (TypeError, ValueError):
            continue
        if not need:
            continue
        for on_prop in g.objects(restriction, OWL.onProperty):
            entry = datatype_prop_domains.get(str(on_prop))
            if entry is not None:
                entry['required'] = True

    logger.info(f"[extract_schema_from_ttl] 找到 {len(datatype_prop_domains)} 个数据属性")

    # 收集所有类 URI（包括显式和隐式声明的类）
    class_uris = set()

    # 1. 显式声明为 owl:Class 的节点
    for subj in g.subjects(RDF.type, OWL.Class):
        class_uris.add(subj)

    # 2. 通过 rdfs:subClassOf 关系隐式成为类的节点（作为子类或父类）
    for subj, obj in g.subject_objects(RDFS.subClassOf):
        class_uris.add(subj)  # 子类
        class_uris.add(obj)   # 父类

    # 3. 作为 ObjectProperty 的 domain 或 range 的节点（也是类）
    for prop in g.subjects(RDF.type, OWL.ObjectProperty):
        for domain in g.objects(prop, RDFS.domain):
            class_uris.add(domain)
        for range_ in g.objects(prop, RDFS.range):
            class_uris.add(range_)

    # ★ 公理：基数 Restriction 节点不是类，排除出类集合
    class_uris = {u for u in class_uris if (u, RDF.type, OWL.Restriction) not in g}

    # ★ 第一步：先收集所有类的直接属性和父类关系
    class_info = {}  # cls_id -> {'label': str, 'parent_classes': list, 'direct_properties': list}

    for cls in class_uris:
        cls_uri = str(cls)
        cls_id = str(cls).split('#')[-1] if '#' in str(cls) else str(cls).split('/')[-1]
        label = cls_id
        for obj in g.objects(cls, RDFS.label):
            label = str(obj)
            if hasattr(obj, 'language') and obj.language == 'zh':
                break

        # 定义（skos:definition → dcterms:description → rdfs:comment）与别名（skos:altLabel）
        definition = (_lit_text(g.objects(cls, SKOS.definition))
                      or _lit_text(g.objects(cls, DCTERMS.description))
                      or _lit_text(g.objects(cls, RDFS.comment)))
        aliases = [a for a in (_lit_text([o]) for o in g.objects(cls, SKOS.altLabel)) if a]

        # 获取父类（基数 Restriction 不是类，跳过）
        parent_classes = []
        for parent in g.objects(cls, RDFS.subClassOf):
            if (parent, RDF.type, OWL.Restriction) in g:
                continue
            parent_id = str(parent).split('#')[-1] if '#' in str(parent) else str(parent).split('/')[-1]
            parent_classes.append(parent_id)

        # ★ 公理：类间互斥（owl:disjointWith）——记为对端的 label
        disjoint_with = []
        for peer in g.objects(cls, OWL.disjointWith):
            peer_label = None
            for obj in g.objects(peer, RDFS.label):
                peer_label = str(obj)
                if hasattr(obj, 'language') and obj.language == 'zh':
                    break
            disjoint_with.append(peer_label or (str(peer).split('#')[-1] if '#' in str(peer) else str(peer).split('/')[-1]))

        # 获取数据属性 - 通过 rdfs:domain 关联
        direct_properties = []
        for prop_uri, prop_info in datatype_prop_domains.items():
            if cls_id in prop_info['domains']:
                direct_properties.append(prop_info['label'])

        class_info[cls_id] = {
            'label': label,
            'definition': definition,
            'aliases': aliases,
            'parent_classes': parent_classes,
            'direct_properties': list(set(direct_properties)),
            'disjoint_with': disjoint_with,
        }

    # ★ 第二步：递归计算每个类的继承属性
    def get_inherited_properties(class_id: str, visited: set = None) -> list:
        """
        递归获取类的所有继承属性（从父类链向上追溯）。
        """
        if visited is None:
            visited = set()

        if class_id in visited or class_id not in class_info:
            return []

        visited.add(class_id)

        inherited_props = []
        info = class_info[class_id]

        # 遍历所有父类
        for parent_id in info['parent_classes']:
            if parent_id in class_info:
                # 获取父类的直接属性
                parent_direct_props = class_info[parent_id]['direct_properties']
                inherited_props.extend(parent_direct_props)

                # 递归获取父类的继承属性
                parent_inherited_props = get_inherited_properties(parent_id, visited)
                inherited_props.extend(parent_inherited_props)

        return inherited_props

    # ★ 第三步：构建最终的类列表（合并直接属性和继承属性）
    for cls_id, info in class_info.items():
        direct_props = info['direct_properties']
        inherited_props = get_inherited_properties(cls_id)

        # 合并属性（去重）
        all_properties = list(set(direct_props + inherited_props))

        # 区分直接属性和继承属性
        inherited_props_set = set(inherited_props)
        direct_props_set = set(direct_props)

        # 标记属性来源
        properties_with_source = []
        for prop in all_properties:
            if prop in direct_props_set:
                properties_with_source.append({'name': prop, 'source': 'direct'})
            else:
                # 找出继承来源（哪个父类）
                source_class = None
                for parent_id in info['parent_classes']:
                    if parent_id in class_info and prop in class_info[parent_id]['direct_properties']:
                        source_class = class_info[parent_id]['label']
                        break
                properties_with_source.append({'name': prop, 'source': 'inherited', 'from': source_class})

        logger.info(f"[extract_schema_from_ttl] 添加类：{cls_id}, label={info['label']}, parent_classes={info['parent_classes']}, direct_properties={direct_props}, inherited_properties={inherited_props}")

        classes.append({
            "id": cls_id,
            "label": info['label'],
            "definition": info.get('definition') or "",
            "aliases": info.get('aliases') or [],
            "parent_classes": info['parent_classes'],
            "disjoint_with": info.get('disjoint_with') or [],
            "data_properties": all_properties,  # 所有属性（用于实例提取）
            "direct_properties": direct_props,  # 直接定义的属性
            "inherited_properties": inherited_props,  # 继承的属性
            "properties_with_source": properties_with_source,  # 带来源标记的属性
        })

    # 提取所有 ObjectProperty 定义
    object_property_defs = {}  # prop_id -> {'id': str, 'label': str, 'domain': str, 'range': str}
    for prop in g.subjects(RDF.type, OWL.ObjectProperty):
        prop_id = str(prop).split('#')[-1] if '#' in str(prop) else str(prop).split('/')[-1]
        label = prop_id
        for obj in g.objects(prop, RDFS.label):
            label = str(obj)
            if hasattr(obj, 'language') and obj.language == 'zh':
                break

        # 获取 domain 和 range
        domains = []
        ranges = []
        for domain in g.objects(prop, RDFS.domain):
            domain_id = str(domain).split('#')[-1] if '#' in str(domain) else str(domain).split('/')[-1]
            domains.append(domain_id)
        for range_ in g.objects(prop, RDFS.range):
            range_id = str(range_).split('#')[-1] if '#' in str(range_) else str(range_).split('/')[-1]
            ranges.append(range_id)

        prop_def = {
            "id": prop_id,
            "label": label,
            "domain": domains[0] if domains else "",
            "range": ranges[0] if ranges else "",
            "description": _prop_description(prop),
        }
        # ★ 公理：关系特征（函数性/传递/对称）与互逆
        if (prop, RDF.type, OWL.FunctionalProperty) in g:
            prop_def["functional"] = True
        if (prop, RDF.type, OWL.TransitiveProperty) in g:
            prop_def["transitive"] = True
        if (prop, RDF.type, OWL.SymmetricProperty) in g:
            prop_def["symmetric"] = True
        for inv in g.objects(prop, OWL.inverseOf):
            inv_label = None
            for obj in g.objects(inv, RDFS.label):
                inv_label = str(obj)
                if hasattr(obj, 'language') and obj.language == 'zh':
                    break
            prop_def["inverse_of"] = inv_label or (str(inv).split('#')[-1] if '#' in str(inv) else str(inv).split('/')[-1])
        object_properties.append(prop_def)
        object_property_defs[prop_id] = prop_def

        # 同时通过 label 建立索引，方便后续查找
        object_property_defs[label] = prop_def

    # ★ 公理：基数 Restriction（挂在 rdfs:subClassOf 链上的 owl:Restriction）
    # 形如 <类> rdfs:subClassOf [ a owl:Restriction; owl:onProperty <谓词>;
    #                              owl:minCardinality/maxCardinality N ].
    # 还原为 prop_def["cardinality_restrictions"]: [{class, min, max}]
    prop_uri_to_label = {}
    for prop in g.subjects(RDF.type, OWL.ObjectProperty):
        label_objs = list(g.objects(prop, RDFS.label))
        zh = [o for o in label_objs if hasattr(o, 'language') and o.language == 'zh']
        prop_uri_to_label[str(prop)] = str(zh[0]) if zh else (str(label_objs[0]) if label_objs else
            (str(prop).split('#')[-1] if '#' in str(prop) else str(prop).split('/')[-1]))
    for cls_uri, restriction in g.subject_objects(RDFS.subClassOf):
        if (restriction, RDF.type, OWL.Restriction) not in g:
            continue
        on_props = list(g.objects(restriction, OWL.onProperty))
        if not on_props:
            continue
        prop_label = prop_uri_to_label.get(str(on_props[0]))
        if prop_label is None:
            continue
        mins = list(g.objects(restriction, OWL.minCardinality))
        maxs = list(g.objects(restriction, OWL.maxCardinality))
        if not mins and not maxs:
            continue
        cls_id = str(cls_uri).split('#')[-1] if '#' in str(cls_uri) else str(cls_uri).split('/')[-1]
        on_prop_id = str(on_props[0]).split('#')[-1] if '#' in str(on_props[0]) else str(on_props[0]).split('/')[-1]
        prop_def = object_property_defs.get(prop_label) or object_property_defs.get(on_prop_id)
        if prop_def is None:
            continue
        # 类名优先用 label（前端/校验/导出均以 label 为主键）
        cls_label = None
        for obj in g.objects(cls_uri, RDFS.label):
            cls_label = str(obj)
            if hasattr(obj, 'language') and obj.language == 'zh':
                break
        restr = prop_def.setdefault("cardinality_restrictions", [])
        restr.append({
            "class": cls_label or cls_id,
            "min": int(mins[0]) if mins else None,
            "max": int(maxs[0]) if maxs else None,
        })

    # ★ 新增：提取类之间的实际关系边（类节点通过 ObjectProperty 连接到其他类节点）
    # 这些关系边在 TTL 中表现为：类节点以某个 ObjectProperty 作为谓词，指向另一个类节点
    class_relations = []  # 存储类之间的关系边

    # 收集所有已知的 ObjectProperty URI
    object_property_uris = set()
    for prop in g.subjects(RDF.type, OWL.ObjectProperty):
        object_property_uris.add(str(prop))

    # 遍历所有类节点，查找它们通过 ObjectProperty 连接到其他类节点的关系
    for cls_uri in class_uris:
        cls_id = str(cls_uri).split('#')[-1] if '#' in str(cls_uri) else str(cls_uri).split('/')[-1]

        # 遍历该类的所有谓词-对象对
        for pred, obj in g.predicate_objects(cls_uri):
            pred_uri = str(pred)
            pred_id = pred_uri.split('#')[-1] if '#' in pred_uri else pred_uri.split('/')[-1]

            # 跳过元属性
            if pred_uri in [str(RDF.type), str(RDFS.label), str(RDFS.subClassOf),
                            str(RDFS.domain), str(RDFS.range)]:
                continue

            # 检查谓词是否是 ObjectProperty（通过 URI 或定义检查）
            if pred_uri in object_property_uris or pred_id in object_property_defs:
                # 检查对象是否是一个类（URI 形式，且在 class_uris 中）
                if isinstance(obj, URIRef) and obj in class_uris:
                    obj_id = str(obj).split('#')[-1] if '#' in str(obj) else str(obj).split('/')[-1]

                    # 获取关系的 label
                    prop_def = object_property_defs.get(pred_id) or object_property_defs.get(pred_uri)
                    rel_label = prop_def['label'] if prop_def else pred_id

                    # 添加类关系边
                    class_relations.append({
                        "source_class": cls_id,
                        "target_class": obj_id,
                        "property_id": pred_id,
                        "property_label": rel_label,
                    })

                    logger.info(f"[extract_schema_from_ttl] 发现类关系边：{cls_id} -> {obj_id} (通过 {rel_label})")

    logger.info(f"[extract_schema_from_ttl] 共提取 {len(class_relations)} 条类关系边")

    return {
        "classes": classes,
        "object_properties": object_properties,
        "datatype_properties": list(datatype_prop_domains.values()),
        "class_relations": class_relations,  # ★ 新增：类之间的实际关系边
    }


def _restriction_for(g, prop, domain_list) -> tuple:
    """取谓词的基数 Restriction：(min, max)。优先 domain 类上的声明，否则取全局第一条。"""
    fallback = None
    for restr in g.subjects(OWL.onProperty, prop):
        if (restr, RDF.type, OWL.Restriction) not in g:
            continue
        mins = list(g.objects(restr, OWL.minCardinality))
        maxs = list(g.objects(restr, OWL.maxCardinality))
        pair = (int(mins[0]) if mins else None, int(maxs[0]) if maxs else None)
        if pair == (None, None):
            continue
        for dom in domain_list:
            if (dom, RDFS.subClassOf, restr) in g:
                return pair
        if fallback is None:
            fallback = pair
    return fallback or (None, None)


def _edge_axiom_data(g, prop, domain_list) -> dict:
    """收集一条 ObjectProperty 的公理（特征/互逆/基数），供画布边 data 回写。"""
    out: dict = {}
    axioms = {}
    if (prop, RDF.type, OWL.FunctionalProperty) in g:
        axioms["functional"] = True
    if (prop, RDF.type, OWL.TransitiveProperty) in g:
        axioms["transitive"] = True
    if (prop, RDF.type, OWL.SymmetricProperty) in g:
        axioms["symmetric"] = True
    for inv in g.objects(prop, OWL.inverseOf):
        inv_label_objs = list(g.objects(inv, RDFS.label))
        axioms["inverse_of"] = str(inv_label_objs[0]) if inv_label_objs else (
            str(inv).split('#')[-1] if '#' in str(inv) else str(inv).split('/')[-1])
    if axioms:
        out["axioms"] = axioms
    min_card, max_card = _restriction_for(g, prop, domain_list)
    if min_card is not None:
        out["min_cardinality"] = min_card
    if max_card is not None:
        out["max_cardinality"] = max_card
    return out


def convert_ttl_to_graph_data(ttl_content: str):
    """
    将 TTL 转换为前端可渲染的 (nodes, edges) 二元组。
    支持解析多种属性类型作为节点的自定义属性。
    
    支持的属性类型：
    - owl:DatatypeProperty - OWL 数据属性
    - owl:ObjectProperty - OWL 对象属性
    - rdf:Property - 基础 RDF 属性（根据 rdfs:range 判断是数据属性还是对象属性）
    
    支持的类类型：
    - owl:Class - OWL 类
    - rdfs:Class - RDFS 类
    - 通过 rdfs:subClassOf 隐式声明的类
    
    注意：TTL 中的属性定义只是声明了属性的存在，而不是具体的属性值。
    只有当 TTL 中有实际的属性值时，才会被解析为节点的 properties。
    
    本函数会将 schema 中定义的 data_properties 添加到对应类节点的 properties 中，
    以便前端在编辑节点时显示这些预定义的属性。
    """
    from rdflib import Literal, Namespace, URIRef

    from app.core.logging import logger

    g = Graph()
    g.parse(data=ttl_content, format="turtle")
    ex = Namespace("http://www.example.org/auto_ontology#")

    nodes = []
    edges = []
    processed_nodes: set = set()

    # ★ 改进：收集所有数据属性（支持 owl:DatatypeProperty 和 rdf:Property）
    datatype_props = {}  # prop_uri -> {'id': str, 'label': str, 'domain': str}

    # 1. 收集 owl:DatatypeProperty
    for prop in g.subjects(RDF.type, OWL.DatatypeProperty):
        prop_uri = str(prop)
        prop_id = str(prop).split('#')[-1] if '#' in str(prop) else str(prop).split('/')[-1]
        label = prop_id
        for obj in g.objects(prop, RDFS.label):
            label = str(obj)
            if hasattr(obj, 'language') and obj.language == 'zh':
                break

        # 获取 domain
        domains = list(g.objects(prop, RDFS.domain))
        domain_id = str(domains[0]).split('#')[-1] if domains else None

        datatype_props[prop_uri] = {
            'id': prop_id,
            'label': label,
            'domain': domain_id,
        }

    # ★ 新增：2. 收集 rdf:Property（根据 rdfs:range 判断是数据属性还是对象属性）
    # XSD 数据类型范围（如 xsd:string, xsd:integer, xsd:decimal, xsd:date 等）
    xsd_namespace = "http://www.w3.org/2001/XMLSchema#"
    xsd_datatypes = ['string', 'integer', 'decimal', 'float', 'double', 'boolean',
                     'date', 'dateTime', 'time', 'duration', 'anyURI', 'byte',
                     'short', 'long', 'unsignedByte', 'unsignedShort', 'unsignedLong']

    for prop in g.subjects(RDF.type, RDF.Property):
        prop_uri = str(prop)
        # 跳过已经作为 owl:DatatypeProperty 或 owl:ObjectProperty 处理的属性
        if prop_uri in datatype_props:
            continue

        prop_id = str(prop).split('#')[-1] if '#' in str(prop) else str(prop).split('/')[-1]
        label = prop_id
        for obj in g.objects(prop, RDFS.label):
            label = str(obj)
            if hasattr(obj, 'language') and obj.language == 'zh':
                break

        # 获取 domain
        domains = list(g.objects(prop, RDFS.domain))
        domain_id = str(domains[0]).split('#')[-1] if domains else None

        # 获取 range
        ranges = list(g.objects(prop, RDFS.range))
        range_uri = str(ranges[0]) if ranges else None

        # 判断是否是数据属性：range 是 XSD 数据类型
        is_datatype = False
        if range_uri:
            # 检查是否是 XSD 数据类型
            if range_uri.startswith(xsd_namespace):
                range_type = range_uri.split('#')[-1] if '#' in range_uri else range_uri.split('/')[-1]
                if range_type in xsd_datatypes:
                    is_datatype = True
            # rdfs:Literal 也是数据类型
            if range_uri == str(RDFS.Literal):
                is_datatype = True

        if is_datatype:
            datatype_props[prop_uri] = {
                'id': prop_id,
                'label': label,
                'domain': domain_id,
            }
            logger.info(f"[convert_ttl_to_graph_data] rdf:Property '{prop_id}' 被识别为数据属性（range={range_uri}）")

    # 调试日志：打印收集到的数据属性
    logger.info(f"[convert_ttl_to_graph_data] 找到 {len(datatype_props)} 个数据属性（含 owl:DatatypeProperty 和 rdf:Property）: {list(datatype_props.values())}")

    def add_node(uri, node_type_category: str) -> str:
        node_uri = str(uri)
        node_id = str(uri).split('#')[-1] if '#' in str(uri) else str(uri).split('/')[-1]
        if node_id in processed_nodes:
            return node_id

        label = node_id
        for obj in g.objects(uri, RDFS.label):
            label = str(obj)
            if hasattr(obj, 'language') and obj.language == 'zh':
                break

        props = {}
        description = ''

        for obj in g.objects(uri, RDFS.comment):
            desc_val = str(obj)
            if desc_val and not desc_val.startswith('参数类型:'):
                description = desc_val
            break

        for pred, obj in g.predicate_objects(uri):
            pred_uri = str(pred)

            if pred_uri in [str(RDF.type), str(RDFS.label), str(RDFS.subClassOf),
                            str(RDFS.domain), str(RDFS.range),
                            str(ex["isActionType"]), str(ex["isActionInstance"]),
                            str(ex["isActionParameter"])]:
                continue

            if pred_uri in datatype_props:
                prop_info = datatype_props[pred_uri]
                prop_label = prop_info['label']
                if isinstance(obj, Literal) or not str(obj).startswith('http'):
                    props[prop_label] = str(obj)
            else:
                p_name = str(pred).split('#')[-1]
                if isinstance(obj, Literal) or not str(obj).startswith('http'):
                    props[p_name] = str(obj)

        if node_type_category == "owl:Class":
            for prop_uri, prop_info in datatype_props.items():
                domain_id = prop_info['domain']
                if domain_id == node_id and prop_info['label'] not in props:
                    props[prop_info['label']] = ""

        node_data = {
            "label": label,
            "type": node_type_category,
            "properties": props,
        }
        if description:
            node_data["description"] = description

        # ★ 公理：类间互斥（owl:disjointWith）回写节点 data，前端可编辑
        if node_type_category == "owl:Class":
            disjoint = []
            for peer in g.objects(uri, OWL.disjointWith):
                peer_label = None
                for obj in g.objects(peer, RDFS.label):
                    peer_label = str(obj)
                    if hasattr(obj, 'language') and obj.language == 'zh':
                        break
                disjoint.append(peer_label or (str(peer).split('#')[-1] if '#' in str(peer) else str(peer).split('/')[-1]))
            if disjoint:
                node_data["axioms"] = {"disjoint_with": disjoint}

        nodes.append({
            "id": node_id,
            "type": "custom",
            "position": {"x": 0, "y": 0},
            "data": node_data,
        })
        processed_nodes.add(node_id)
        return node_id

    # ★ 改进：收集所有类 URI（支持 owl:Class, rdfs:Class 和隐式声明的类）
    class_uris = set()

    # 1. 显式声明为 owl:Class 的节点
    for subj in g.subjects(RDF.type, OWL.Class):
        class_uris.add(subj)

    # 2. 显式声明为 rdfs:Class 的节点（新增支持）
    for subj in g.subjects(RDF.type, RDFS.Class):
        class_uris.add(subj)

    # 3. 通过 rdfs:subClassOf 关系隐式成为类的节点（作为子类或父类）
    for subj, obj in g.subject_objects(RDFS.subClassOf):
        class_uris.add(subj)  # 子类
        class_uris.add(obj)   # 父类

    # 4. 作为 ObjectProperty 的 domain 或 range 的节点（也是类）
    for prop in g.subjects(RDF.type, OWL.ObjectProperty):
        for domain in g.objects(prop, RDFS.domain):
            class_uris.add(domain)
        for range_ in g.objects(prop, RDFS.range):
            class_uris.add(range_)

    # 5. 作为 rdf:Property（对象属性）的 domain 或 range 的节点（新增支持）
    for prop in g.subjects(RDF.type, RDF.Property):
        prop_uri = str(prop)
        # 跳过已作为数据属性处理的
        if prop_uri in datatype_props:
            continue
        for domain in g.objects(prop, RDFS.domain):
            class_uris.add(domain)
        for range_ in g.objects(prop, RDFS.range):
            # 只有当 range 不是 XSD 数据类型时，才作为类
            range_uri = str(range_)
            if not range_uri.startswith(xsd_namespace) and range_uri != str(RDFS.Literal):
                class_uris.add(range_)

    # ★ 公理：基数 Restriction 节点不是类，排除出类集合（避免画布出现 restr_xxx 伪类）
    class_uris = {u for u in class_uris if (u, RDF.type, OWL.Restriction) not in g}

    logger.info(f"[convert_ttl_to_graph_data] 收集到 {len(class_uris)} 个类（含 owl:Class, rdfs:Class 和隐式类）")

    # 添加所有类节点
    for uri in class_uris:
        add_node(uri, "owl:Class")

    # 添加所有实例节点
    for subj in g.subjects(RDF.type, OWL.NamedIndividual):
        add_node(subj, "owl:NamedIndividual")

    # rdfs:subClassOf 边（子类关系）
    for subj, obj in g.subject_objects(RDFS.subClassOf):
        subj_id = str(subj).split('#')[-1] if '#' in str(subj) else str(subj).split('/')[-1]
        obj_id = str(obj).split('#')[-1] if '#' in str(obj) else str(obj).split('/')[-1]
        if subj_id in processed_nodes and obj_id in processed_nodes:
            edges.append({
                "id": f"e_subclass_{subj_id}_{obj_id}",
                "source": subj_id,
                "target": obj_id,
                "label": "rdfs:subClassOf",
                "type": "custom",
                "data": {"label": "subClassOf", "relation": "subclass_of"},
            })
            logger.info(f"[convert_ttl_to_graph_data] 添加子类关系边：{subj_id} -> {obj_id}")

    # ObjectProperty domain → range 边
    for prop in g.subjects(RDF.type, OWL.ObjectProperty):
        domain = list(g.objects(prop, RDFS.domain))
        range_ = list(g.objects(prop, RDFS.range))
        label_objs = list(g.objects(prop, RDFS.label))
        prop_label = str(label_objs[0]) if label_objs else str(prop).split('#')[-1]

        prop_uri_str = str(prop)
        prop_id = prop_uri_str.split('#')[-1] if '#' in prop_uri_str else prop_uri_str.split('/')[-1]

        if domain and range_:
            source_id = add_node(domain[0], "owl:Class")
            target_id = add_node(range_[0], "owl:Class")
            edge_data = {
                "label": prop_label,
                "relation": prop_label,
                "prop_id": prop_id,
            }
            edge_data.update(_edge_axiom_data(g, prop, domain))
            edges.append({
                "id": f"e_{source_id}_{target_id}_{prop_label}",
                "source": source_id,
                "target": target_id,
                "label": prop_label,
                "type": "custom",
                "data": edge_data,
            })

    # ★ 新增：rdf:Property（对象属性）domain → range 边
    for prop in g.subjects(RDF.type, RDF.Property):
        prop_uri = str(prop)
        # 跳过已作为数据属性处理的
        if prop_uri in datatype_props:
            continue

        # 获取 domain 和 range
        domain = list(g.objects(prop, RDFS.domain))
        range_ = list(g.objects(prop, RDFS.range))
        label_objs = list(g.objects(prop, RDFS.label))
        prop_label = str(label_objs[0]) if label_objs else str(prop).split('#')[-1]

        # 获取 prop_id（从 URI 中提取）
        prop_id = prop_uri.split('#')[-1] if '#' in prop_uri else prop_uri.split('/')[-1]

        # 检查 range 是否是 XSD 数据类型（如果是，则跳过，因为已作为数据属性处理）
        if range_:
            range_uri = str(range_[0])
            if range_uri.startswith(xsd_namespace) or range_uri == str(RDFS.Literal):
                continue  # 这是数据属性，已处理

        if domain and range_:
            source_id = add_node(domain[0], "owl:Class")
            target_id = add_node(range_[0], "owl:Class")
            edges.append({
                "id": f"e_{source_id}_{target_id}_{prop_label}",
                "source": source_id,
                "target": target_id,
                "label": prop_label,
                "type": "custom",
                "data": {
                    "label": prop_label,
                    "relation": prop_label,
                    "prop_id": prop_id,
                },
            })
            logger.info(f"[convert_ttl_to_graph_data] 添加 rdf:Property 对象属性边：{source_id} -> {target_id} ({prop_label})")

    # rdf:type 虚线边
    for subj, obj in g.subject_objects(RDF.type):
        if str(obj) in [str(OWL.Class), str(OWL.NamedIndividual)]:
            continue
        subj_id = str(subj).split('#')[-1]
        obj_id = str(obj).split('#')[-1]
        if subj_id in processed_nodes and obj_id in processed_nodes:
            edges.append({
                "id": f"e_{subj_id}_type_{obj_id}",
                "source": subj_id,
                "target": obj_id,
                "label": "rdf:type",
                "type": "custom",
                "style": {"strokeDasharray": "5,5"},
                "data": {"label": "type"},
            })

    # ★ 新增：类节点之间的 ObjectProperty 关系边
    # 处理 TTL 中类节点直接使用 ObjectProperty 作为谓词连接到其他类节点的情况
    # 例如：ex:Node_051bc9b3 ex:投资产生费用 ex:Node_a50b211b .
    # 收集所有 ObjectProperty URI 和 label
    objprop_uri_to_label = {}  # prop_uri -> prop_label
    for prop in g.subjects(RDF.type, OWL.ObjectProperty):
        prop_uri = str(prop)
        prop_id = prop_uri.split('#')[-1] if '#' in prop_uri else prop_uri.split('/')[-1]
        label_objs = list(g.objects(prop, RDFS.label))
        prop_label = str(label_objs[0]) if label_objs else prop_id
        objprop_uri_to_label[prop_uri] = prop_label

    # 遍历所有类节点，查找它们通过 ObjectProperty 连接到其他类节点的关系
    for cls_uri in class_uris:
        cls_id = str(cls_uri).split('#')[-1] if '#' in str(cls_uri) else str(cls_uri).split('/')[-1]

        # 遍历该类的所有谓词-对象对
        for pred, obj in g.predicate_objects(cls_uri):
            pred_uri = str(pred)
            pred_id = pred_uri.split('#')[-1] if '#' in pred_uri else pred_uri.split('/')[-1]

            # 跳过元属性
            if pred_uri in [str(RDF.type), str(RDFS.label), str(RDFS.subClassOf),
                            str(RDFS.domain), str(RDFS.range)]:
                continue

            # 跳过 DatatypeProperty（已作为属性处理）
            if pred_uri in datatype_props:
                continue

            # 检查谓词是否是 ObjectProperty（通过 URI 检查）
            if pred_uri in objprop_uri_to_label:
                # 检查对象是否是一个类（URI 形式，且在 class_uris 中）
                if isinstance(obj, URIRef) and obj in class_uris:
                    obj_id = str(obj).split('#')[-1] if '#' in str(obj) else str(obj).split('/')[-1]

                    # 获取关系的 label
                    rel_label = objprop_uri_to_label.get(pred_uri, pred_id)

                    # 添加类关系边（如果节点已处理）
                    if cls_id in processed_nodes and obj_id in processed_nodes:
                        edge_id = f"e_{cls_id}_{obj_id}_{pred_id}"
                        # 检查是否已存在相同的边（避免重复）
                        existing_edge_ids = {e['id'] for e in edges}
                        if edge_id not in existing_edge_ids:
                            edge_data = {
                                "label": rel_label,
                                "relation": rel_label,
                                "prop_id": pred_id,
                            }
                            edge_data.update(_edge_axiom_data(g, URIRef(pred_uri), [cls_uri]))
                            edges.append({
                                "id": edge_id,
                                "source": cls_id,
                                "target": obj_id,
                                "label": rel_label,
                                "type": "custom",
                                "data": edge_data,
                            })
                            logger.info(f"[convert_ttl_to_graph_data] 添加类间 ObjectProperty 边：{cls_id} -> {obj_id} ({rel_label})")

    # 实例间普通关系边（ObjectProperty 或其他关系）
    for subj, pred, obj in g.triples((None, None, None)):
        if str(pred) in [str(RDF.type), str(RDFS.label), str(RDFS.subClassOf),
                         str(RDFS.domain), str(RDFS.range)]:
            continue
        # 跳过 DatatypeProperty（已作为属性处理）
        if str(pred) in datatype_props:
            continue
        subj_str = str(subj).split('#')[-1]
        if subj_str in processed_nodes and str(obj).startswith('http'):
            obj_str = str(obj).split('#')[-1]
            if obj_str in processed_nodes:
                pred_label = str(pred).split('#')[-1]
                # 检查是否已存在相同的边（避免重复添加类间关系边）
                edge_id = f"e_{subj_str}_{obj_str}_{pred_label}"
                existing_edge_ids = {e['id'] for e in edges}
                if edge_id not in existing_edge_ids:
                    edges.append({
                        "id": edge_id,
                        "source": subj_str,
                        "target": obj_str,
                        "label": pred_label,
                        "type": "custom",
                        "data": {"label": pred_label},
                    })

    logger.info(f"[convert_ttl_to_graph_data] 返回 {len(nodes)} 个节点，{len(edges)} 个边")
    return nodes, edges


# 向后兼容（旧函数名）
convert_ttl_to_react_flow = convert_ttl_to_graph_data


# ─────────────────────────────────────────────
#  ★ 任务进度和取消 API
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
#  文档管理 API 已收编至 app/api/documents.py（M3-1，03 §18）：
#  GET/DELETE /api/projects/{id}/documents[...] 走新路由（模块码+项目角色守卫、软删、MinIO）。
# ─────────────────────────────────────────────


# ─────────────────────────────────────────────
#  ★ GraphRAG 问答已收编至 app/api/qa.py（M5，03 §15 / 07 §4）：
#  POST /api/projects/{id}/qa（SSE 流式）+ history + sources/{ref_id}，
#  检索后端 adapters/retrieval（权限过滤强制 project_id）。
# ─────────────────────────────────────────────


# ─────────────────────────────────────────────
#  ★ RAGFlow 图谱注入接口
# ─────────────────────────────────────────────

@router.get("/{project_id}/inject-config")
async def get_inject_config(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    if project.owner_id != current_user.id and not is_super_admin(current_user):
        raise HTTPException(status_code=403, detail="无权限访问此项目")

    config = project.inject_config or {}
    masked_config = {}
    for k, v in config.items():
        if k == "es_password" and v:
            masked_config[k] = "******"
        elif k == "ragflow_api_key" and v:
            masked_config[k] = v[:4] + "****" + v[-4:] if len(v) > 8 else "****"
        elif k == "embedding_api_key" and v:
            masked_config[k] = v[:4] + "****" + v[-4:] if len(v) > 8 else "****"
        else:
            masked_config[k] = v

    # M2：嵌入模型信息改读 model_configs（adapters/provider 解析，失败回落 env）
    sys_embedding = {}
    try:
        from app.adapters.provider import resolve_embedding
        emb = resolve_embedding(project_id, db=db)
        sys_embedding = {
            "embedding_base_url": emb.base_url,
            "embedding_model": emb.model_name,
            "embedding_api_key": emb.api_key or "",
            "embedding_dim": emb.dims or (emb.params or {}).get("embedding_dim"),
        }
        sys_embedding = {k: v for k, v in sys_embedding.items() if v}
    except Exception as emb_err:
        logger.warning(f"[inject-config] 嵌入配置解析失败，返回空: {emb_err}")

    is_admin = current_user.role == "admin"

    return {
        "status": "success",
        "data": masked_config,
        "system_embedding": sys_embedding,
        "is_admin": is_admin,
    }


@router.post("/{project_id}/inject-config")
async def save_inject_config(
    project_id: int,
    config: dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    if project.owner_id != current_user.id and not is_super_admin(current_user):
        raise HTTPException(status_code=403, detail="无权限访问此项目")

    existing_config = project.inject_config or {}

    for key in ["es_host", "es_port", "es_user", "es_password", "es_use_ssl",
                "ragflow_api_key", "ragflow_host", "user_id", "kb_id",
                "embedding_base_url", "embedding_model", "embedding_api_key", "embedding_dim"]:
        if key in config:
            if key == "es_password" and config[key] == "******":
                pass
            elif key == "ragflow_api_key" and "****" in str(config[key]):
                pass
            elif key == "embedding_api_key" and "****" in str(config[key]):
                pass
            else:
                existing_config[key] = config[key]

    project.inject_config = existing_config
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(project, "inject_config")
    db.commit()

    return {"status": "success", "message": "注入配置已保存"}


@router.post("/{project_id}/test-inject-connection")
async def test_inject_connection(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    if project.owner_id != current_user.id and not is_super_admin(current_user):
        raise HTTPException(status_code=403, detail="无权限访问此项目")

    config = project.inject_config
    if not config:
        return {"status": "error", "message": "请先配置注入参数"}

    es_host = config.get("es_host", "localhost")
    es_port = int(config.get("es_port", 9200))
    es_user = config.get("es_user", "elastic")
    es_password = config.get("es_password", "")
    es_use_ssl = config.get("es_use_ssl", False)

    from app.infrastructure.es_client import ESClient
    es = ESClient(host=es_host, port=es_port, user=es_user, password=es_password, use_ssl=es_use_ssl)
    result = es.test_connection()
    es.close()

    if result.get("status") == "ok":
        return {"status": "success", "message": f"ES连接成功 (版本: {result.get('version', 'unknown')})"}
    else:
        return {"status": "error", "message": f"ES连接失败: {result.get('message', '未知错误')}"}


@router.post("/{project_id}/ragflow-fetch-info")
async def ragflow_fetch_info(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    body: dict = None
):
    """通过 RAGFlow API Key 自动获取用户ID和知识库列表"""
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    if project.owner_id != current_user.id and not is_super_admin(current_user):
        raise HTTPException(status_code=403, detail="无权限访问此项目")

    # 优先使用请求体中的参数，其次使用已保存的配置
    body = body or {}
    ragflow_api_key = body.get("ragflow_api_key", "") or (project.inject_config or {}).get("ragflow_api_key", "")
    ragflow_host = body.get("ragflow_host", "") or (project.inject_config or {}).get("ragflow_host", "")

    if not ragflow_api_key or not ragflow_host:
        return {"status": "error", "message": "请先配置 RAGFlow API Key 和 Host"}

    # 去除末尾斜杠
    ragflow_host = ragflow_host.rstrip("/")

    try:
        headers = {"Authorization": f"Bearer {ragflow_api_key}"}

        # 获取知识库列表（RAGFlow v0.17+ 无 user/info 接口，tenant_id 从 datasets 中提取）
        kb_resp = req.get(f"{ragflow_host}/api/v1/datasets", headers=headers, timeout=10)
        if kb_resp.status_code != 200:
            return {"status": "error", "message": f"RAGFlow API 返回错误: HTTP {kb_resp.status_code}"}

        kb_json = kb_resp.json()
        if kb_json.get("code") != 0:
            return {"status": "error", "message": f"RAGFlow API 返回错误: {kb_json.get('message', '未知错误')}"}

        kb_list = kb_json.get("data", [])

        # 从第一个 dataset 的 tenant_id 提取 user_id
        user_id = ""
        if kb_list:
            user_id = kb_list[0].get("tenant_id", "")

        return {
            "status": "success",
            "user_id": user_id,
            "datasets": [{"id": ds.get("id", ""), "name": ds.get("name", "")} for ds in kb_list]
        }
    except Exception as e:
        logger.error(f"获取RAGFlow信息失败: {e}")
        return {"status": "error", "message": f"获取RAGFlow信息失败: {str(e)}"}


@router.post("/{project_id}/inject-to-ragflow")
async def inject_to_ragflow(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    if project.owner_id != current_user.id and not is_super_admin(current_user):
        raise HTTPException(status_code=403, detail="无权限访问此项目")

    config = project.inject_config
    if not config:
        raise HTTPException(status_code=400, detail="请先配置注入参数")

    graph_data = project.graph_data
    if not graph_data or not isinstance(graph_data, dict):
        raise HTTPException(status_code=400, detail="项目没有图谱数据，请先构建本体")

    nodes = graph_data.get("nodes", [])
    edges = graph_data.get("edges", [])
    if not nodes:
        raise HTTPException(status_code=400, detail="图谱中没有节点，请先构建本体")

    kb_id = config.get("kb_id", "")
    if not kb_id:
        raise HTTPException(status_code=400, detail="请配置知识库(kb_id)")

    ragflow_host = config.get("ragflow_host", "http://localhost:9380").rstrip("/")
    ragflow_api_key = config.get("ragflow_api_key", "")
    if not ragflow_api_key:
        raise HTTPException(status_code=400, detail="请配置 RAGFlow API Key")

    import httpx

    # 调用 RAGFlow 图谱注入 API
    inject_url = f"{ragflow_host}/api/v1/datasets/{kb_id}/knowledge_graph/inject/ontology"
    payload = {
        "nodes": nodes,
        "edges": edges,
        "merge_mode": "replace",
    }

    try:
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(
                inject_url,
                json=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {ragflow_api_key}",
                },
            )

        if resp.status_code != 200:
            raise Exception(f"RAGFlow API 返回 HTTP {resp.status_code}: {resp.text}")

        result = resp.json()
        if result.get("code") != 0:
            raise Exception(f"RAGFlow API 错误: {result.get('message', '未知错误')}")

        data = result.get("data", {})
        return {
            "status": "success",
            "data": {
                "success": True,
                "entities_created": data.get("entities_created", 0),
                "relations_created": data.get("relations_created", 0),
                "graph_updated": data.get("graph_updated", False),
                "ty2ents_updated": data.get("ty2ents_updated", False),
                "has_vectors": data.get("has_vectors", False),
            },
        }
    except httpx.HTTPError as e:
        from app.core.logging import logger
        logger.error(f"调用RAGFlow图谱注入API失败: {e}")
        raise HTTPException(status_code=500, detail=f"注入失败: 网络错误 - {str(e)}")
    except Exception as e:
        from app.core.logging import logger
        logger.error(f"注入RAGFlow失败: {e}")
        raise HTTPException(status_code=500, detail=f"注入失败: {str(e)}")
