# app/api/reasoning.py — 蕴含推理与规则引擎 API（推理期 R1/R3）
# 运行推理/读结果：resolution 模块（与冲突检测同守卫）；规则 CRUD：另需项目 editor 角色。

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, require_module, require_project_role
from app.infrastructure.database import OntologyRule, Project, User, get_db
from app.services import reasoning_service
from app.services.axiom_store import AXIOM_KINDS, declare_axiom, list_axioms, remove_axiom

router = APIRouter(prefix="/api/projects/{project_id}", tags=["reasoning"])


def _load_project_or_404(project_id: int, db: Session) -> Project:
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


# ── 推理运行与结果 ──

class ReasoningRunBody(BaseModel):
    profile: str = "owlrl"          # 'owlrl'（OWL-RL+RDFS）| 'rdfs'
    rule_ids: list[int] | None = None  # 缺省=全部启用规则


@router.post("/reasoning/run", dependencies=[Depends(require_module("resolution"))])
def run_reasoning_endpoint(
    project_id: int,
    body: ReasoningRunBody | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """执行推理批次：owlrl 语义闭包（蕴含）+ 启用规则（产生式）。

    结果只落 reasoning_results（source 区分 'owlrl'/'rdfs'/'rule'），不回写事实表。
    """
    _load_project_or_404(project_id, db)
    body = body or ReasoningRunBody()
    if body.profile not in ("owlrl", "rdfs"):
        raise HTTPException(status_code=400, detail="profile 仅支持 'owlrl' 或 'rdfs'")
    project = db.query(Project).filter(Project.id == project_id).first()
    summary = reasoning_service.run_reasoning(db, project, profile=body.profile,
                                              rule_ids=body.rule_ids)
    return summary


@router.get("/reasoning/results", dependencies=[Depends(require_module("resolution"))])
def get_reasoning_results(
    project_id: int,
    limit: int = Query(200, ge=1, le=2000),
    offset: int = Query(0, ge=0),
    source: str | None = Query(None, description="过滤：owlrl/rdfs/rule，支持逗号分隔多值（如 owlrl,rdfs=全部蕴含）"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """最新批次推理结果（仅推导三元组；原始事实不在此表）。"""
    _load_project_or_404(project_id, db)
    return reasoning_service.get_latest_results(db, project_id, limit=limit,
                                                offset=offset, source=source)


@router.get("/reasoning/rule-suggestions", dependencies=[Depends(require_module("resolution"))])
def get_rule_suggestions(
    project_id: int,
    channel: str = Query("all", description="挖掘通道：statistical/llm/all（默认双通道）"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """AI 规则挖掘（S9）：统计通道（物质化蕴含）+ LLM 通道（规则抽取）双通道候选，
    只读不落库，采纳走 POST /reasoning/rules 人工门禁（与公理建议同哲学）。"""
    _load_project_or_404(project_id, db)
    if channel not in ("statistical", "llm", "all"):
        raise HTTPException(status_code=400, detail="channel 仅支持 statistical/llm/all")
    project = db.query(Project).filter(Project.id == project_id).first()
    stat: list[dict] = []
    if channel in ("statistical", "all"):
        stat = reasoning_service.mine_rule_suggestions(db, project)
    llm_items: list[dict] = []
    llm_stats: dict | None = None
    if channel in ("llm", "all"):
        llm_items, llm_stats = reasoning_service.llm_rule_suggestions(db, project)
    items = (stat if channel == "statistical"
             else llm_items if channel == "llm"
             else reasoning_service.merge_rule_suggestions(stat, llm_items))
    out = {"items": items}
    if llm_stats is not None:
        out["llm"] = llm_stats
    return out


# ── 推理规则 CRUD ──

class RuleBody(BaseModel):
    name: str
    if_subject_class: str
    if_predicate: str
    if_object_class: str
    then_predicate: str
    enabled: bool = True


def _load_rule_or_404(project_id: int, rule_id: int, db: Session) -> OntologyRule:
    rule = db.query(OntologyRule).filter(
        OntologyRule.id == rule_id, OntologyRule.project_id == project_id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    return rule


@router.get("/reasoning/rules", dependencies=[Depends(require_module("resolution"))])
def list_rules(project_id: int, current_user: User = Depends(get_current_user),
               db: Session = Depends(get_db)):
    _load_project_or_404(project_id, db)
    rules = db.query(OntologyRule).filter(
        OntologyRule.project_id == project_id).order_by(OntologyRule.id).all()
    from app.services.rule_scope import rule_label

    return {"items": [
        {"id": r.id, "name": rule_label(r.name), "if_subject_class": r.if_subject_class,
         "if_predicate": r.if_predicate, "if_object_class": r.if_object_class,
         "then_predicate": r.then_predicate, "enabled": bool(r.enabled),
         "created_at": r.created_at.isoformat() if r.created_at else None}
        for r in rules
    ]}


@router.post("/reasoning/rules", dependencies=[Depends(require_module("resolution"))])
def create_rule(project_id: int, body: RuleBody,
                current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """新建规则。"""
    require_project_role(project_id, "editor", current_user, db)
    _load_project_or_404(project_id, db)
    if not body.name.strip() or not body.then_predicate.strip():
        raise HTTPException(status_code=400, detail="规则名称与结论谓词不能为空")
    from app.services.rule_scope import rule_label

    data = body.model_dump()
    data["name"] = rule_label(data.get("name") or "")
    rule = OntologyRule(project_id=project_id, **data)
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return {"id": rule.id, "name": rule_label(rule.name)}


@router.put("/reasoning/rules/{rule_id}", dependencies=[Depends(require_module("resolution"))])
def update_rule(project_id: int, rule_id: int, body: RuleBody,
                current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """更新规则（含启停）。"""
    require_project_role(project_id, "editor", current_user, db)
    rule = _load_rule_or_404(project_id, rule_id, db)
    from app.services.rule_scope import rule_label

    data = body.model_dump()
    data["name"] = rule_label(data.get("name") or "")
    for k, v in data.items():
        setattr(rule, k, v)
    db.commit()
    return {"id": rule.id, "name": rule_label(rule.name), "enabled": bool(rule.enabled)}


@router.delete("/reasoning/rules/{rule_id}", dependencies=[Depends(require_module("resolution"))])
def delete_rule(project_id: int, rule_id: int,
                current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """删除规则。"""
    require_project_role(project_id, "editor", current_user, db)
    rule = _load_rule_or_404(project_id, rule_id, db)
    db.delete(rule)
    db.commit()
    return {"deleted": True, "id": rule_id}


# ── 公理声明 CRUD（O4 后扩展：规则与公理统一管理）──
# 与审核批准共用 axiom_store.declare_axiom 写入路径（schema 权威键 + 画布双写）；
# 列表/删除按 axiom key 定位。domain_fix/range_fix 与原生 domain/range 不可区分，
# 不在本 CRUD 暴露（经画布属性面板调整）。


class AxiomBody(BaseModel):
    kind: str
    predicate: str | None = None
    predicates: list[str] | None = None
    classes: list[str] | None = None
    value: str | None = None
    min_card: int | None = None
    max_card: int | None = None


@router.get("/reasoning/axioms", dependencies=[Depends(require_module("resolution"))])
def list_axioms_endpoint(project_id: int, current_user: User = Depends(get_current_user),
                         db: Session = Depends(get_db), observation_page: int = Query(0, ge=0)):
    from types import SimpleNamespace
    from app.infrastructure.database import ReviewItem
    from app.services.axiom_store import observation_query
    require_project_role(project_id, "viewer", current_user, db)
    row = db.query(Project.graph_data["schema"], Project.graph_data["data"]["axiom_records"]).filter(Project.id == project_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Project not found")
    schema = row[0] or {}
    proj = SimpleNamespace(graph_data={"schema": schema, "data": {"axiom_records": row[1] or {}}})
    extra = {}
    if observation_page:
        q = observation_query(db, project_id)
        rows = (q.with_entities(ReviewItem.id, ReviewItem.payload, ReviewItem.result_ref)
                .order_by(ReviewItem.id.desc()).offset((observation_page - 1) * 20).limit(20))
        extra = {"observation_total": q.with_entities(ReviewItem.id).count(), "observations": [
            {"id": key, "kind": (p or {}).get("kind"), "summary": str((p or {}).get("summary")
              or (p or {}).get("predicate") or "未记录说明")[:600],
             "note": str((ref or {}).get("note") or "未确认适用范围，仅展示发现依据。")[:360]}
            for key, p, ref in rows]}
    return {
        **extra,
        "items": list_axioms(proj),
        "kinds": list(AXIOM_KINDS),
        "class_labels": sorted({str(c.get("label")) for c in schema.get("classes") or []
                                if isinstance(c, dict) and c.get("label")}),
        "predicate_labels": sorted({str(op_.get("label")) for op_ in schema.get("object_properties") or []
                                    if isinstance(op_, dict) and op_.get("label")}),
    }


@router.post("/reasoning/axioms", dependencies=[Depends(require_module("resolution"))])
def declare_axiom_endpoint(project_id: int, body: AxiomBody,
                           current_user: User = Depends(get_current_user),
                           db: Session = Depends(get_db)):
    """手工声明公理（编辑走 delete + 重新 declare）。"""
    require_project_role(project_id, "editor", current_user, db)
    proj = _load_project_or_404(project_id, db)
    result = declare_axiom(db, proj, body.model_dump())
    if "skipped" in result:
        raise HTTPException(status_code=400, detail=result["skipped"])
    db.commit()
    return result


@router.delete("/reasoning/axioms", dependencies=[Depends(require_module("resolution"))])
def remove_axiom_endpoint(project_id: int, key: str = Query(..., min_length=3),
                          current_user: User = Depends(get_current_user),
                          db: Session = Depends(get_db)):
    """按 key 撤销一条公理声明（同时清理 schema 权威键与画布标记）。"""
    require_project_role(project_id, "editor", current_user, db)
    proj = _load_project_or_404(project_id, db)
    result = remove_axiom(db, proj, key)
    if "skipped" in result:
        raise HTTPException(status_code=400, detail=result["skipped"])
    db.commit()
    return result


class RuleStateBody(BaseModel):
    state: str
    reason: str = ""
    snapshot: str = ""


@router.get("/reasoning/rules-v2")
def list_rules_v2(project_id: int, current_user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """Unified versioned rules: legacy rules, schema axioms/subclasses, stored v2 candidates."""
    require_project_role(project_id, "viewer", current_user, db)
    _load_project_or_404(project_id, db)
    from app.services.topology_query import snapshot_id
    from app.services.reasoning_v2.rules import rule_text
    from app.services.reasoning_v2.store import load_rules, rule_digest
    snap = snapshot_id(db, project_id)
    rules = load_rules(db, project_id, snapshot=snap)
    items = []
    for r in rules:
        level = (r.meta or {}).get("evidence_level") or ""
        items.append({
            "id": r.id, "revision": r.revision, "kind": r.kind,
            "origin": r.origin, "state": r.state, "name": r.name,
            "version": r.schema_version,
            "when": rule_text(r),
            "scope": r.scope,
            "applicable_scope": ("仅当前项目快照" if r.kind != "implication"
                                 else "当前项目推理与问答"),
            "evidence": r.evidence or [],
            "evidence_level": level,
            "reason": r.reason or "",
            "executable": r.state == "active",
            "fingerprint": r.fingerprint(),
        })
    return {"items": items, "digest": rule_digest(rules), "snapshot": snap,
            "counts": {state: sum(1 for x in rules if x.state == state)
                       for state in sorted({x.state for x in rules})}}


@router.put("/reasoning/rules-v2/{rule_id}/state")
def update_rule_v2_state(project_id: int, rule_id: str, body: RuleStateBody,
                         current_user: User = Depends(get_current_user),
                         db: Session = Depends(get_db)):
    require_project_role(project_id, "editor", current_user, db)
    _load_project_or_404(project_id, db)
    from app.services.graph_revision import bump_graph_version
    from app.services.reasoning_v2.store import set_rule_state
    if body.state not in ("active", "disabled", "candidate", "rejected"):
        raise HTTPException(status_code=400, detail="状态仅支持 active/disabled/candidate/rejected")
    note = body.reason.strip() or (
        "人工授权启用" if body.state == "active" else "人工停用/拒绝")
    result = set_rule_state(db, project_id, rule_id, body.state,
                            reason=note, snapshot=body.snapshot or None)
    if "skipped" in result:
        raise HTTPException(status_code=404, detail=result["skipped"])
    try:
        bump_graph_version(db, project_id)
    except Exception:  # noqa: BLE001 —— 兼容旧库
        pass
    db.commit()
    return result


@router.get("/reasoning/discovery")
def latest_discovery(project_id: int, current_user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    require_project_role(project_id, "viewer", current_user, db)
    proj = _load_project_or_404(project_id, db)
    gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
    stored = gd.get("reasoning_v2_discovery")
    if isinstance(stored, dict):
        return stored
    return {"schema_version": "discovery.v1", "status": "not_run",
            "reason": "该构建早于四通道统一发现版本，或尚未执行新流程",
            "channels": {}}


@router.get("/reasoning/inference-report")
def reasoning_report(project_id: int, snapshot: str = "", category: str = "", term: str = "",
                     offset: int = 0, limit: int = 10, target: int | None = None,
                     export: bool = False, direct_only: bool = False, report_id: str = "",
                     user: User = Depends(require_module("resolution")), db: Session = Depends(get_db)):
    from app.api.qa import _report_response
    require_project_role(project_id, "viewer", user, db)
    return _report_response(db, project_id, snapshot, category, term, offset, limit, target, export, direct_only, report_id)
