# app/api/skeletons.py - R29 骨架资产（非专家模式「骨架管理」）
# 骨架 = 可复用 TBox（类/关系/属性）；项目应用时复制快照并锁定，构建跳过骨架提炼。
# 入口在「我的项目 → 骨架管理」，不依赖专家模式(schema_build)模块授权。
from __future__ import annotations

import json
import os

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, require_module
from app.infrastructure.database import Project, User, get_db
from app.services import skeleton_service

skeleton_router = APIRouter(prefix="/api/skeletons", tags=["skeletons"],
                            dependencies=[Depends(require_module("projects"))])
project_skeleton_router = APIRouter(prefix="/api/projects", tags=["skeletons"])


def _parse_upload(data: bytes, filename: str) -> tuple[dict, str]:
    """文件 → 规范化前的 schema 字典 + source 标记（JSON/CSV/XLSX/TTL）。"""
    ext = os.path.splitext(filename or "")[1].lower()
    if ext == ".json":
        try:
            raw = json.loads(data.decode("utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=400,
                detail=f"JSON 解析失败：{exc}。请确认文件是合法 JSON（不要带注释/尾逗号），"
                       "或直接使用页面提供的 JSON 模板")
        if not isinstance(raw, (dict, list)):
            raise HTTPException(status_code=400, detail="骨架 JSON 顶层必须是对象或 classes 数组")
        # 平台导出的实体/关系或画布 nodes/edges 也能直接当骨架导入：
        # 用户手上往往只有「导出本体」的 JSON，不该要求先手工改成 classes 契约。
        if isinstance(raw, dict) and "classes" not in raw and "schema" not in raw:
            from app.api.ontology import (
                _convert_json_schema_to_graph, build_schema_from_graph_data,
            )

            if isinstance(raw.get("entities"), list):
                nodes, edges = _convert_json_schema_to_graph(raw)
                raw = build_schema_from_graph_data(nodes, edges)
            elif isinstance(raw.get("nodes"), list) and isinstance(raw.get("edges"), list):
                raw = build_schema_from_graph_data(raw["nodes"], raw["edges"])
        return raw, "import_json"
    if ext in (".csv", ".tsv", ".xlsx", ".xlsm", ".xls"):
        from app.api.ontology import _read_table_records, _schema_from_table_rows

        rows = _read_table_records(data, ext)
        return _schema_from_table_rows(rows, source_name=os.path.basename(filename)), "import_file"
    if ext in (".ttl", ".nt", ".ntriples", ".n3", ".rdf", ".owl", ".xml", ".jsonld", ".trig"):
        from app.api.ontology import _normalize_rdf_to_turtle, extract_schema_from_ttl

        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("utf-8", errors="replace")
        try:
            ttl = _normalize_rdf_to_turtle(text, None, os.path.basename(filename))
            raw = extract_schema_from_ttl(ttl)
        except Exception as exc:  # noqa: BLE001 —— 语法/编码问题给可操作的提示
            raise HTTPException(
                status_code=400,
                detail=f"TTL/OWL 解析失败：{exc}。请确认文件是合法的 Turtle/RDF/OWL，"
                       "类用 owl:Class 声明，关系用 owl:ObjectProperty + rdfs:domain/range")
        if not (raw.get("classes") if isinstance(raw, dict) else None):
            raise HTTPException(
                status_code=400,
                detail="TTL/OWL 中没有识别到 owl:Class（或 rdfs:Class）："
                       "请确认文件声明了类，而不是只有实例数据")
        return raw, "import_ttl"
    raise HTTPException(status_code=400,
                        detail=f"不支持的文件类型 {ext or '（无扩展名）'}："
                               "可用 .json / .csv / .xlsx / .ttl / .owl")


@skeleton_router.get("")
def list_skeletons(current_user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)):
    return {"items": skeleton_service.list_templates(db, current_user.id)}


@skeleton_router.post("")
def create_skeleton(body: dict | None = None,
                    current_user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    body = body or {}
    raw = body.get("schema")
    if raw is None and isinstance(body.get("content"), str):
        try:
            raw = json.loads(body["content"])
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"JSON 解析失败：{exc}")
    return skeleton_service.create_template(
        db, current_user.id, name=str(body.get("name") or ""),
        description=str(body.get("description") or ""), raw_schema=raw,
        source=str(body.get("source") or "manual"))


@skeleton_router.post("/import-file")
async def import_skeleton_file(file: UploadFile = File(...),
                               name: str = Form(""),
                               description: str = Form(""),
                               template_id: int = Form(0),
                               dry_run: bool = Form(False),
                               current_user: User = Depends(get_current_user),
                               db: Session = Depends(get_db)):
    data = await file.read()
    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="骨架文件超过 8MB，请精简后重试")
    raw, source = _parse_upload(data, file.filename or "")
    default_name = os.path.splitext(os.path.basename(file.filename or "导入骨架"))[0]
    final_name = (name or default_name).strip()
    if dry_run:
        # 只解析、不落库：上传后先载入编辑器，用户点「保存」才真正新建/覆盖。
        # 否则在编辑已有骨架时上传即生效，点取消也回不去（2026-12-07 反馈）。
        schema = skeleton_service.normalize_schema(raw)
        c, r, p = skeleton_service.schema_counts(schema)
        if c == 0:
            raise HTTPException(status_code=400, detail="骨架至少需要一个类")
        return {
            "dry_run": True,
            "schema": schema,
            "classes": c,
            "relations": r,
            "datatype_properties": len(schema.get("datatype_properties") or []),
            "class_count": c,
            "relation_count": r,
            "property_count": p,
            "suggested_name": final_name,
            "source": source,
        }
    # 只有「编辑已有骨架」时才覆盖：由前端显式带 template_id。
    # 新建骨架一律新建——之前按同名自动覆盖，导致「新建骨架 → 上传文件同名 →
    # 保存」把老骨架替换掉了（2026-12-07 反馈）。
    if template_id > 0:
        result = skeleton_service.update_template(
            db, template_id, current_user.id, name=final_name,
            description=(description or None), raw_schema=raw, source=source)
        result["updated"] = True
        return result
    # 新建时若同名已存在，由 create_template 统一加序号（（2）/（3））
    return skeleton_service.create_template(
        db, current_user.id, name=final_name,
        description=description, raw_schema=raw, source=source)


@skeleton_router.get("/template/json")
def skeleton_template_json(current_user: User = Depends(get_current_user)):
    """JSON 骨架模板（含示例）：可直接粘贴给大模型改写，也可下载后编辑导入。"""
    return {
        "classes": [
            {
                "label": "参与方",
                "definition": "参与业务关系的自然人或组织（根类）",
                "parent_classes": [],
                "aliases": [],
                "properties": [],
            },
            {
                "label": "客户",
                "definition": "与机构建立业务关系的自然人或组织",
                "parent_classes": ["参与方"],
                "aliases": ["客户方"],
                "properties": [
                    {"name": "客户编号", "data_type": "string",
                     "description": "客户唯一标识", "required": True, "enum_values": []},
                    {"name": "客户等级", "data_type": "enum",
                     "description": "客户分层", "required": False,
                     "enum_values": ["普通", "白金", "钻石"]},
                ],
            },
            {
                "label": "账户",
                "definition": "客户开立的资金或业务账户",
                "parent_classes": [],
                "aliases": [],
                "properties": [
                    {"name": "账号", "data_type": "string", "required": True},
                    {"name": "开户日期", "data_type": "date", "required": False},
                ],
            },
        ],
        "object_properties": [
            {"label": "持有", "domain": "客户", "range": "账户"},
        ],
        "datatype_properties": [],
    }


@skeleton_router.get("/template/xlsx")
def skeleton_template_xlsx(current_user: User = Depends(get_current_user)):
    """Excel 骨架模板（单表三类行）：类 / 关系 / 属性，带示例与表头说明。"""
    from io import BytesIO

    from fastapi.responses import StreamingResponse
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "骨架模板"
    headers = ["元素类型", "名称", "父类/所属类", "起点类", "目标类",
               "定义", "别名", "数据类型", "枚举值", "必填"]
    ws.append(headers)
    rows = [
        ["类", "参与方", "", "", "", "参与业务关系的自然人或组织（根类）", "", "", "", ""],
        ["类", "客户", "参与方", "", "", "与机构建立业务关系的自然人或组织", "客户方", "", "", ""],
        ["类", "账户", "", "", "", "客户开立的资金或业务账户", "", "", "", ""],
        ["关系", "持有", "", "客户", "账户", "客户持有账户", "", "", "", ""],
        ["属性", "客户编号", "客户", "", "", "客户唯一标识", "", "string", "", "是"],
        ["属性", "客户等级", "客户", "", "", "客户分层", "", "enum", "普通、白金、钻石", "否"],
        ["属性", "账号", "账户", "", "", "", "", "string", "", "是"],
        ["属性", "开户日期", "账户", "", "", "", "", "date", "", "否"],
    ]
    for r in rows:
        ws.append(r)
    from openpyxl.utils import get_column_letter

    for i, w in enumerate([12, 18, 18, 14, 14, 36, 18, 14, 24, 8], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="skeleton_template.xlsx"'})


@skeleton_router.get("/{template_id}")
def get_skeleton(template_id: int,
                 current_user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    return skeleton_service.get_template(db, template_id, current_user.id)


@skeleton_router.put("/{template_id}")
def update_skeleton(template_id: int, body: dict | None = None,
                    current_user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    body = body or {}
    raw = body.get("schema")
    if raw is None and isinstance(body.get("content"), str):
        try:
            raw = json.loads(body["content"])
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"JSON 解析失败：{exc}")
    return skeleton_service.update_template(
        db, template_id, current_user.id,
        name=body.get("name"), description=body.get("description"), raw_schema=raw,
        source=body.get("source"))


@skeleton_router.post("/{template_id}/duplicate")
def duplicate_skeleton(template_id: int, body: dict | None = None,
                       current_user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    return skeleton_service.duplicate_template(
        db, template_id, current_user.id, name=(body or {}).get("name"))


@skeleton_router.delete("/{template_id}")
def delete_skeleton(template_id: int, force: bool = Query(False),
                    current_user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    return skeleton_service.delete_template(db, template_id, current_user.id,
                                            force=force)


# ── 项目侧：查看/应用/移除/另存为 ──

def _project_for_edit(project_id: int, user: User, db: Session) -> Project:
    from app.core.deps import require_project_role

    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_role(project_id, "editor", user, db)
    # 构建中不允许改骨架（会与正在跑的 TBox/实例阶段打架）。
    # 2026-12-07 修正：原来写的是 `project_id in pipeline_active_project_ids()`，
    # 而该函数返回 (running_ids, scheduled_ids) 两个集合的元组，成员判断永远为假，
    # 这道锁实际上从未生效——构建中换骨架会被静默应用、随后被正在跑的构建覆盖。
    # 改用与文档接口同一个单项目判定（锁 + 进度新鲜度，停止中仍视为构建中）。
    try:
        from app.tasks.pipeline_tasks import pipeline_build_active

        if pipeline_build_active(project_id):
            raise HTTPException(status_code=409,
                                detail="项目正在构建，请等待完成后再调整骨架")
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 —— Redis 不可用时不阻断
        pass
    return proj


@project_skeleton_router.get("/{project_id}/skeleton")
def get_project_skeleton(project_id: int,
                         current_user: User = Depends(get_current_user),
                         db: Session = Depends(get_db)):
    from app.core.deps import require_project_role

    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    require_project_role(project_id, "viewer", current_user, db)
    meta = skeleton_service.project_skeleton_meta(db, proj)
    return {"skeleton": meta, "schema_locked": bool(getattr(proj, "schema_locked", False))}


@project_skeleton_router.post("/{project_id}/skeleton/apply")
def apply_project_skeleton(project_id: int, body: dict | None = None,
                           current_user: User = Depends(get_current_user),
                           db: Session = Depends(get_db)):
    body = body or {}
    try:
        template_id = int(body.get("skeleton_id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="skeleton_id 必填")
    proj = _project_for_edit(project_id, current_user, db)
    tpl = skeleton_service.owned_template(db, template_id, current_user.id)  # noqa: SLF001
    return skeleton_service.apply_template_to_project(
        db, proj, tpl, user_id=current_user.id,
        rebuild_instances=bool(body.get("rebuild_instances", True)),
        lock=bool(body.get("lock", True)))


@project_skeleton_router.delete("/{project_id}/skeleton")
def clear_project_skeleton(project_id: int,
                           clear_instances: bool = Query(True),
                           current_user: User = Depends(get_current_user),
                           db: Session = Depends(get_db)):
    proj = _project_for_edit(project_id, current_user, db)
    return skeleton_service.clear_project_skeleton(
        db, proj, user_id=current_user.id, clear_instances=clear_instances)


@project_skeleton_router.post("/{project_id}/skeleton/save-as")
def save_project_skeleton(project_id: int, body: dict | None = None,
                          current_user: User = Depends(get_current_user),
                          db: Session = Depends(get_db)):
    body = body or {}
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="骨架名称不能为空")
    proj = _project_for_edit(project_id, current_user, db)
    return skeleton_service.save_project_as_template(
        db, proj, current_user.id, name=name)
