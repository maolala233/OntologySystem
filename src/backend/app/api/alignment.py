# app/api/alignment.py - qOntology 对齐能力：issues / 映射模板 / 列级数据规则（R27）
# 全部项目级资源；GET 走 viewer，写操作走 editor。
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db, require_project_role
from app.core.exceptions import NotFoundError
from app.infrastructure.database import DataRule, MappingTemplate, PipelineIssue, Project, User
from app.services import mapping_templates as mtpl_service

router = APIRouter(prefix="/api/projects", tags=["qo-alignment"])


def _proj_or_404(db: Session, project_id: int) -> Project:
    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        raise NotFoundError(f"项目不存在: {project_id}")
    return proj


# ── issues ───────────────────────────────────────────────────

@router.get("/{project_id}/issues")
def list_issues(project_id: int, severity: str | None = None, stage: str | None = None,
                code: str | None = None, limit: int = 200, offset: int = 0,
                db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    q = db.query(PipelineIssue).filter(PipelineIssue.project_id == project_id)
    if severity:
        q = q.filter(PipelineIssue.severity == severity)
    if stage:
        q = q.filter(PipelineIssue.stage == stage)
    if code:
        q = q.filter(PipelineIssue.code == code)
    total = q.count()
    rows = (q.order_by(PipelineIssue.id.desc())
            .offset(max(0, offset)).limit(max(1, min(limit, 500))).all())
    items = [{
        "id": r.id, "task_id": r.task_id, "stage": r.stage, "code": r.code,
        "severity": r.severity, "target": r.target, "detail": r.detail,
        "evidence": r.evidence,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]
    return {"items": items, "total": total, "limit": limit, "offset": offset}


# ── 映射模板 ─────────────────────────────────────────────────

@router.get("/{project_id}/mapping-templates")
def list_mapping_templates(project_id: int, db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    require_project_role(project_id, "viewer", user, db)
    proj = _proj_or_404(db, project_id)
    return {"items": mtpl_service.list_templates(db, proj)}


@router.patch("/{project_id}/mapping-templates/{template_id}")
def update_mapping_template(project_id: int, template_id: int, body: dict,
                            db: Session = Depends(get_db),
                            user: User = Depends(get_current_user)):
    require_project_role(project_id, "editor", user, db)
    _proj_or_404(db, project_id)
    status = str((body or {}).get("status") or "")
    if status not in ("active", "candidate", "disabled"):
        raise HTTPException(status_code=400, detail="status 取值限 active|candidate|disabled")
    row = (db.query(MappingTemplate)
           .filter(MappingTemplate.id == template_id,
                   MappingTemplate.project_id == project_id).first())
    if row is None:
        raise NotFoundError(f"映射模板不存在: {template_id}")
    row.status = status
    db.commit()
    return {"updated": template_id, "status": status}


@router.delete("/{project_id}/mapping-templates/{template_id}")
def delete_mapping_template(project_id: int, template_id: int,
                            db: Session = Depends(get_db),
                            user: User = Depends(get_current_user)):
    require_project_role(project_id, "editor", user, db)
    _proj_or_404(db, project_id)
    row = (db.query(MappingTemplate)
           .filter(MappingTemplate.id == template_id,
                   MappingTemplate.project_id == project_id).first())
    if row is None:
        raise NotFoundError(f"映射模板不存在: {template_id}")
    db.delete(row)
    db.commit()
    return {"deleted": template_id}


# ── 列级数据规则 ─────────────────────────────────────────────

@router.get("/{project_id}/data-rules")
def list_data_rules(project_id: int, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    require_project_role(project_id, "viewer", user, db)
    _proj_or_404(db, project_id)
    from app.services import column_rules

    return {"items": column_rules.list_rules(db, project_id)}


@router.patch("/{project_id}/data-rules/{rule_id}")
def update_data_rule(project_id: int, rule_id: int, body: dict,
                     db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    require_project_role(project_id, "editor", user, db)
    _proj_or_404(db, project_id)
    status = str((body or {}).get("status") or "")
    if status not in ("active", "candidate", "disabled"):
        raise HTTPException(status_code=400, detail="status 取值限 active|candidate|disabled")
    row = (db.query(DataRule)
           .filter(DataRule.id == rule_id, DataRule.project_id == project_id).first())
    if row is None:
        raise NotFoundError(f"数据规则不存在: {rule_id}")
    row.status = status
    db.commit()
    return {"updated": rule_id, "status": status}
