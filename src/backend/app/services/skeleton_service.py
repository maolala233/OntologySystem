# app/services/skeleton_service.py - R29 骨架资产（非专家模式「骨架管理」）
# 骨架是可复用 TBox 资产：项目应用时复制成自身 schema 快照并锁定（构建跳过骨架提炼，
# 实例按骨架抽取）。资产后续编辑不影响已应用项目，需要显式「重新应用」。
from __future__ import annotations

import datetime
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.core.logging import logger
from app.infrastructure.database import Project, SkeletonTemplate

__all__ = [
    "schema_counts",
    "normalize_schema",
    "list_templates",
    "owned_template",
    "get_template",
    "create_template",
    "update_template",
    "delete_template",
    "duplicate_template",
    "apply_template_to_project",
    "clear_project_skeleton",
    "save_project_as_template",
    "project_skeleton_meta",
]


def _normalize(raw: Any) -> tuple[list[dict], list[dict], list[dict]]:
    # 复用导入契约的校验（label 非空、父类/domain/range 必须存在、属性类型白名单）
    from app.api.ontology import _normalize_import_schema

    return _normalize_import_schema(raw)


def normalize_schema(raw: Any) -> dict:
    """外部骨架（类/关系/数据类型属性）→ 规范化 schema 字典。"""
    classes, ops, dts = _normalize(raw)
    return {"classes": classes, "object_properties": ops,
            "datatype_properties": dts}


def schema_counts(schema: dict | None) -> tuple[int, int, int]:
    """(类数, 关系数, 属性数)；属性按名称去重（同一属性挂多个类是正常建模）。

    TTL 导入会把 datatype_properties 同时挂到所属类并保留顶层清单，
    按条累加会翻倍（83 个属性显示成 207），这里只数唯一名称。
    """
    schema = schema if isinstance(schema, dict) else {}
    classes = schema.get("classes") or []
    ops = schema.get("object_properties") or []
    names = {
        str(p.get("name") or "").strip()
        for c in classes if isinstance(c, dict)
        for p in (c.get("properties") or []) if isinstance(p, dict)
        if str(p.get("name") or "").strip()
    }
    for d in schema.get("datatype_properties") or []:
        if isinstance(d, dict):
            name = str(d.get("name") or "").strip()
            if name:
                names.add(name)
    return len(classes), len(ops), len(names)


def unique_template_name(db: Session, user_id: int, base: str) -> str:
    """同一用户的骨架名去重：重名自动加（2）（3）…（新建/复制共用）。"""
    base = (base or "骨架").strip()[:200]
    name = base
    n = 2
    while (db.query(SkeletonTemplate.id)
           .filter(SkeletonTemplate.owner_id == user_id,
                   SkeletonTemplate.name == name).first() is not None):
        name = f"{base}（{n}）"[:200]
        n += 1
    return name


def owned_template(db: Session, template_id: int, user_id: int, *,
           allow_admin: bool = False) -> SkeletonTemplate:
    from fastapi import HTTPException

    tpl = db.query(SkeletonTemplate).filter(SkeletonTemplate.id == template_id).first()
    if tpl is None:
        raise HTTPException(status_code=404, detail="骨架不存在")
    if tpl.owner_id != user_id:
        if not allow_admin:
            raise HTTPException(status_code=403, detail="无权访问该骨架")
        from app.core.deps import is_super_admin
        from app.infrastructure.database import User

        user = db.query(User).filter(User.id == user_id).first()
        if user is None or not is_super_admin(user):
            raise HTTPException(status_code=403, detail="无权访问该骨架")
    return tpl


def _usage_count(db: Session, template_id: int) -> int:
    return db.query(Project).filter(Project.skeleton_id == template_id).count()


def _serialize(db: Session, tpl: SkeletonTemplate, *, with_schema: bool = False) -> dict:
    data = {
        "id": tpl.id,
        "name": tpl.name,
        "description": tpl.description,
        "class_count": tpl.class_count,
        "relation_count": tpl.relation_count,
        "property_count": tpl.property_count,
        "source": tpl.source,
        "usage_count": _usage_count(db, tpl.id),
        "created_at": tpl.created_at.isoformat() if tpl.created_at else None,
        "updated_at": tpl.updated_at.isoformat() if tpl.updated_at else None,
    }
    if with_schema:
        data["schema"] = tpl.schema or {"classes": [], "object_properties": [],
                                        "datatype_properties": []}
    return data


def list_templates(db: Session, user_id: int) -> list[dict]:
    rows = (db.query(SkeletonTemplate)
            .filter(SkeletonTemplate.owner_id == user_id)
            .order_by(SkeletonTemplate.updated_at.desc(), SkeletonTemplate.id.desc())
            .all())
    return [_serialize(db, r) for r in rows]


def get_template(db: Session, template_id: int, user_id: int) -> dict:
    return _serialize(db, owned_template(db, template_id, user_id), with_schema=True)


def create_template(db: Session, user_id: int, *, name: str, description: str = "",
                    raw_schema: Any, source: str = "manual") -> dict:
    from fastapi import HTTPException

    name = (name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="骨架名称不能为空")
    schema = normalize_schema(raw_schema)
    c, r, p = schema_counts(schema)
    if c == 0:
        raise HTTPException(status_code=400, detail="骨架至少需要一个类")
    # 所有创建入口统一去重：同名自动加（2）（3），避免列表出现两条同名骨架。
    # （之前只在文件导入里做，手动保存/新建仍会重名。）
    name = unique_template_name(db, user_id, name)
    tpl = SkeletonTemplate(owner_id=user_id, name=name,
                           description=(description or "")[:1000] or None,
                           schema=schema, class_count=c, relation_count=r,
                           property_count=p, source=source)
    db.add(tpl)
    db.commit()
    db.refresh(tpl)
    return _serialize(db, tpl, with_schema=True)


def update_template(db: Session, template_id: int, user_id: int, *,
                    name: str | None = None, description: str | None = None,
                    raw_schema: Any = None, source: str | None = None) -> dict:
    tpl = owned_template(db, template_id, user_id)
    if name is not None:
        name = name.strip()
        if not name:
            from fastapi import HTTPException

            raise HTTPException(status_code=400, detail="骨架名称不能为空")
        tpl.name = name[:200]
    if description is not None:
        tpl.description = description[:1000] or None
    if source:
        # 编辑时用文件重新导入，来源标签跟着更新（TTL/OWL 导入 / JSON 导入…）
        tpl.source = source[:32]
    if raw_schema is not None:
        schema = normalize_schema(raw_schema)
        c, r, p = schema_counts(schema)
        if c == 0:
            from fastapi import HTTPException

            raise HTTPException(status_code=400, detail="骨架至少需要一个类")
        tpl.schema = schema
        tpl.class_count, tpl.relation_count, tpl.property_count = c, r, p
    db.commit()
    db.refresh(tpl)
    return _serialize(db, tpl, with_schema=True)


def delete_template(db: Session, template_id: int, user_id: int, *,
                    force: bool = False) -> dict:
    from fastapi import HTTPException

    tpl = owned_template(db, template_id, user_id)
    used = _usage_count(db, template_id)
    if used and not force:
        raise HTTPException(
            status_code=409,
            detail=f"该骨架正被 {used} 个项目使用；请先在项目中改用其他骨架或 AI 抽取，"
                   "或选择强制删除（项目会保留已应用的骨架快照）")
    # 强制删除只解除引用，项目里的 schema 快照仍在（可继续构建）
    if used:
        db.query(Project).filter(Project.skeleton_id == template_id).update(
            {Project.skeleton_id: None}, synchronize_session=False)
    db.delete(tpl)
    db.commit()
    return {"deleted": True, "detached_projects": used}


def duplicate_template(db: Session, template_id: int, user_id: int, *,
                       name: str | None = None) -> dict:
    tpl = owned_template(db, template_id, user_id)
    new = SkeletonTemplate(
        owner_id=user_id,
        name=unique_template_name(db, user_id, name or f"{tpl.name} 副本"),
        description=tpl.description,
        schema=tpl.schema,
        class_count=tpl.class_count, relation_count=tpl.relation_count,
        property_count=tpl.property_count, source="manual")
    db.add(new)
    db.commit()
    db.refresh(new)
    return _serialize(db, new, with_schema=True)


def _set_lock(proj: Project, locked: bool, user_id: int, source: str) -> None:
    proj.schema_locked = bool(locked)
    proj.schema_locked_at = datetime.datetime.utcnow() if locked else None
    proj.schema_locked_by = int(user_id) if locked else None
    proj.schema_lock_source = source[:32] if locked else None


def apply_template_to_project(db: Session, proj: Project, tpl: SkeletonTemplate, *,
                              user_id: int, rebuild_instances: bool = True,
                              lock: bool = True) -> dict:
    """把骨架资产应用到项目：替换 TBox、可选清空旧 ABox、锁定并记快照。"""
    from sqlalchemy.orm.attributes import flag_modified

    from app.api.ontology import generate_ttl_from_graph_data
    from app.services.audit_service import log_action
    from app.tasks.extract_tasks import _auto_version, _build_edges, _build_nodes

    schema = tpl.schema or {}
    classes = schema.get("classes") or []
    ops = schema.get("object_properties") or []
    dts = schema.get("datatype_properties") or []
    nodes, id_by_class = _build_nodes(classes, [], None)
    edges = _build_edges(ops, id_by_class, classes)

    gd = dict(proj.graph_data) if isinstance(proj.graph_data, dict) else {}
    old_nodes = list(gd.get("nodes") or [])
    old_edges = list(gd.get("edges") or [])
    if rebuild_instances:
        inst_nodes: list[dict] = []
        inst_edges: list[dict] = []
    else:
        # 保留 ABox（高级选项）：旧实例可能引用新骨架里已不存在的类，风险由调用方确认
        class_ids = {str(n.get("id")) for n in nodes}
        inst_nodes = [n for n in old_nodes
                      if str((n.get("data") or {}).get("type")) not in ("owl:Class", "Class")]
        inst_edges = [e for e in old_edges
                      if str(e.get("source")) not in class_ids
                      and str(e.get("target")) not in class_ids]
    gd["nodes"] = nodes + inst_nodes
    gd["edges"] = edges + inst_edges

    existing = gd.get("schema") if isinstance(gd.get("schema"), dict) else {}
    now = int(datetime.datetime.utcnow().timestamp())
    new_schema = {
        "classes": classes,
        "object_properties": ops,
        "datatype_properties": dts,
        # 业务规则/结构映射来自文档，应用骨架时保留；类名被删的映射由实例期守卫处理
        "business_rules": existing.get("business_rules") or [],
        "structure_maps": existing.get("structure_maps") or [],
        "imported": True,
        "imported_at": now,
        "imported_by": user_id,
        "skeleton": {
            "id": tpl.id, "name": tpl.name, "applied_at": now,
            "class_count": tpl.class_count, "relation_count": tpl.relation_count,
            "property_count": tpl.property_count,
        },
        "source_document_ids": existing.get("source_document_ids") or [],
        "evolution": None,
        "task_id": None,
        "extracted_at": now,
        "locked": bool(lock),
    }
    gd["schema"] = new_schema
    proj.graph_data = gd
    flag_modified(proj, "graph_data")
    proj.skeleton_id = tpl.id
    try:
        proj.ttl_content = generate_ttl_from_graph_data(gd["nodes"], gd["edges"])
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[skeleton.apply] TTL 生成失败：{exc}")
    _set_lock(proj, lock, user_id, "skeleton")
    db.commit()
    try:
        _auto_version(db, proj.id, "schema", f"应用骨架「{tpl.name}」")
    except Exception:  # noqa: BLE001
        pass
    log_action(db, user_id, "skeleton.apply", "project", str(proj.id),
               {"skeleton_id": tpl.id, "name": tpl.name,
                "classes": len(classes), "relations": len(ops),
                "rebuild_instances": rebuild_instances})
    db.commit()
    return {"classes": len(classes), "relations": len(ops),
            "properties": tpl.property_count, "locked": bool(lock),
            "skeleton_id": tpl.id, "skeleton_name": tpl.name,
            "rebuild_instances": bool(rebuild_instances)}


def clear_project_skeleton(db: Session, proj: Project, *, user_id: int,
                           clear_instances: bool = True) -> dict:
    """改回 AI 抽取：清掉骨架快照（可选连实例），解锁；随后应由调用方触发全量构建。"""
    from sqlalchemy.orm.attributes import flag_modified

    from app.services.audit_service import log_action
    from app.tasks.extract_tasks import _auto_version

    gd = dict(proj.graph_data) if isinstance(proj.graph_data, dict) else {}
    if clear_instances:
        gd["nodes"] = []
        gd["edges"] = []
    gd.pop("schema", None)
    proj.graph_data = gd
    flag_modified(proj, "graph_data")
    proj.skeleton_id = None
    proj.ttl_content = None
    _set_lock(proj, False, user_id, "skeleton")
    db.commit()
    try:
        _auto_version(db, proj.id, "schema", "移除骨架（改回 AI 抽取）")
    except Exception:  # noqa: BLE001
        pass
    log_action(db, user_id, "skeleton.clear", "project", str(proj.id),
               {"clear_instances": bool(clear_instances)})
    db.commit()
    return {"cleared": True, "clear_instances": bool(clear_instances),
            "project_id": proj.id}


def save_project_as_template(db: Session, proj: Project, user_id: int, *,
                             name: str) -> dict:
    schema = (proj.graph_data or {}).get("schema") if isinstance(proj.graph_data, dict) else {}
    schema = schema if isinstance(schema, dict) else {}
    if not (schema.get("classes") or []):
        from fastapi import HTTPException

        raise HTTPException(status_code=400, detail="当前项目还没有骨架可另存")
    classes = [c for c in (schema.get("classes") or []) if isinstance(c, dict)]
    class_labels = {str(c.get("label") or "") for c in classes}
    # 项目骨架可能残留抽取期无效关系（domain/range 为空或不在类里，
    # 例如把表格标题误当关系名）。存为资产时丢弃这些行，避免校验拦截整次保存。
    object_props = []
    for op in (schema.get("object_properties") or []):
        if not isinstance(op, dict):
            continue
        label = str(op.get("label") or "").strip()
        domain = str(op.get("domain") or "").strip()
        rng = str(op.get("range") or "").strip()
        if not label or domain not in class_labels or rng not in class_labels:
            continue
        object_props.append(op)
    payload = {
        "classes": classes,
        "object_properties": object_props,
        "datatype_properties": schema.get("datatype_properties") or [],
    }
    return create_template(db, user_id, name=name,
                           description=(proj.description or "")[:1000],
                           raw_schema=payload, source="from_project")


def project_skeleton_meta(db: Session, proj: Project) -> Optional[dict]:
    """项目详情/摘要用：当前骨架快照 + 资产是否已更新（stale）。"""
    gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
    schema = gd.get("schema") if isinstance(gd.get("schema"), dict) else {}
    meta = schema.get("skeleton")
    if not isinstance(meta, dict) or not meta.get("id"):
        return None
    tpl = db.query(SkeletonTemplate).filter(SkeletonTemplate.id == meta["id"]).first()
    applied_at = int(meta.get("applied_at") or 0)
    stale = False
    if tpl is not None and tpl.updated_at is not None:
        try:
            stale = int(tpl.updated_at.timestamp()) > applied_at
        except Exception:  # noqa: BLE001
            stale = False
    return {
        **meta,
        "usage_count": _usage_count(db, int(meta["id"])),
        "stale": stale,
        "asset_updated_at": tpl.updated_at.isoformat() if tpl is not None and tpl.updated_at else None,
        "exists": tpl is not None,
    }
