# app/api/model_configs.py - 模型配置 API（M2，docs/design/03 §5）
# 权限：global 配置 admin；project 配置 [PR:owner]。api_key 落库密文、响应掩码。

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.adapters.provider import (
    PROVIDER_META,
    ModelPurpose,
    mark_test_result,
    resolve_provider,
    test_connectivity,
)
from app.core.deps import get_current_user, get_db, require_project_role, require_role
from app.core.exceptions import ForbiddenError, NotFoundError, ValidationError
from app.core.security import decrypt_str, encrypt_str, mask_secret
from app.infrastructure.database import ModelConfig, Project, ProjectMember, UserModelPick, User
from app.core.logging import logger

router = APIRouter(prefix="/api/model-configs", tags=["model-configs"])


class _ModelSettings(BaseModel):
    @field_validator("params", check_fields=False)
    @classmethod
    def validate_budget(cls, params):
        if params is not None:
            width = params.get("parallelism")
            if width is not None and (type(width) is not int or not 1 <= width <= 64):
                raise ValueError("并行度应为 1 到 64 的整数")
            interval = params.get("request_interval")
            if interval is not None and (type(interval) not in (float, int) or not 0 <= interval <= 60):
                raise ValueError("请求间隔应在 0 到 60 秒之间")
            for key, upper in (("llm_timeout", 1800), ("qa_total_timeout", 7200)):
                value = params.get(key)
                if value is not None and (type(value) is not int or not 1 <= value <= upper):
                    raise ValueError(f"{key} 应为 1 到 {upper} 的整数秒数")
        return params


class ModelConfigIn(_ModelSettings):
    scope: str = "global"
    project_id: Optional[int] = None
    purpose: ModelPurpose
    name: str = Field(min_length=1, max_length=64)
    provider: str
    base_url: str
    api_key: Optional[str] = None       # 明文仅出现在请求中；落库前加密
    model_name: str
    params: dict[str, Any] = Field(default_factory=dict)
    dims: Optional[int] = None          # purpose=embedding 必填
    is_default: bool = False


class ModelConfigPatch(_ModelSettings):
    name: Optional[str] = None
    provider: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None       # 提供才更新；None 保持不变
    model_name: Optional[str] = None
    params: Optional[dict[str, Any]] = None
    dims: Optional[int] = None
    is_default: Optional[bool] = None
    enabled: Optional[bool] = None


class TestIn(BaseModel):
    purpose: ModelPurpose
    provider: str
    base_url: str
    api_key: Optional[str] = None       # 未提供且带 config_id 时取库内密文
    model_name: str
    dims: Optional[int] = None
    config_id: Optional[int] = None     # 保存后测试：回填 last_test_at/ok


def _scope_guard(data_scope: str, project_id: Optional[int], user: User, db: Session):
    """global → admin；project → [PR:owner]。授权失败统一 403。"""
    if data_scope == "global":
        if user.role != "admin":
            raise ForbiddenError("全局模型配置需要管理员权限", code="ADMIN_REQUIRED")
        return
    if project_id is None:
        raise ValidationError("scope=project 必须提供 project_id")
    require_project_role(project_id, "owner", user, db)


def _out(row: ModelConfig) -> dict:
    masked = ""
    if row.api_key_encrypted:
        try:
            masked = mask_secret(decrypt_str(bytes(row.api_key_encrypted)))
        except Exception:  # noqa: BLE001 —— 密钥主密钥更换等场景，掩码降级
            masked = "****"
    return {
        "id": row.id, "scope": row.scope, "project_id": row.project_id,
        "purpose": row.purpose, "name": row.name, "provider": row.provider,
        "base_url": row.base_url, "model_name": row.model_name,
        "api_key_masked": masked, "api_key_set": bool(row.api_key_encrypted),
        "params": row.params or {}, "dims": row.dims,
        "is_default": row.is_default, "enabled": row.enabled,
        "last_test_at": row.last_test_at.isoformat() if row.last_test_at else None,
        "last_test_ok": row.last_test_ok,
    }


def _unset_other_defaults(db: Session, scope: str, project_id: Optional[int], purpose: str,
                          keep_id: Optional[int] = None):
    q = (db.query(ModelConfig)
         .filter(ModelConfig.scope == scope, ModelConfig.purpose == purpose,
                 ModelConfig.is_default.is_(True)))
    q = q.filter(ModelConfig.project_id == project_id) if scope == "project" else \
        q.filter(ModelConfig.scope == "global")
    for row in q.all():
        if keep_id is None or row.id != keep_id:
            row.is_default = False


@router.get("/providers")
def list_providers(_user: User = Depends(get_current_user)):
    """provider 元数据（表单动态渲染，03 §5）。"""
    return {"items": [{"id": k, **v} for k, v in PROVIDER_META.items()]}


@router.get("")
def list_configs(purpose: Optional[str] = None, scope: Optional[str] = None,
                 project_id: Optional[int] = None,
                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """列表（api_key 只回掩码）。项目级配置要求项目成员。"""
    if project_id is not None:
        require_project_role(project_id, "viewer", user, db)
    q = db.query(ModelConfig)
    if purpose:
        q = q.filter(ModelConfig.purpose == purpose)
    if scope:
        q = q.filter(ModelConfig.scope == scope)
    if project_id is not None:
        q = q.filter(ModelConfig.project_id == project_id)
    if user.role != "admin":
        # 非管理员：全局配置 + 自己拥有/参与项目的项目级配置。
        # 此前不带 project_id 时会全表返回，普通用户可以枚举到别人项目的模型端点信息。
        member_pids = [r[0] for r in
                       db.query(ProjectMember.project_id)
                       .filter(ProjectMember.user_id == user.id).all()]
        owned_pids = [r[0] for r in
                      db.query(Project.id).filter(Project.owner_id == user.id).all()]
        allowed_pids = set(member_pids) | set(owned_pids)
        q = q.filter(or_(
            ModelConfig.scope == "global",
            and_(ModelConfig.scope == "project",
                 ModelConfig.project_id.in_(allowed_pids)),
        ))
    rows = q.order_by(ModelConfig.purpose, ModelConfig.scope, ModelConfig.id).all()
    # 普通用户不可见 global 行的完整信息？——可见（只读用于选择），密钥已掩码
    return {"items": [_out(r) for r in rows]}


@router.post("", status_code=201)
def create_config(data: ModelConfigIn, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    _scope_guard(data.scope, data.project_id, user, db)
    if data.purpose == ModelPurpose.EMBEDDING and not data.dims:
        raise ValidationError("嵌入模型必须声明 dims（与 Milvus collection 一致）")
    if data.provider not in PROVIDER_META:
        raise ValidationError(f"未知 provider: {data.provider}，可选 {sorted(PROVIDER_META)}")
    row = ModelConfig(
        scope=data.scope, project_id=data.project_id if data.scope == "project" else None,
        purpose=data.purpose.value, name=data.name, provider=data.provider,
        base_url=data.base_url,
        api_key_encrypted=encrypt_str(data.api_key) if data.api_key else None,
        model_name=data.model_name, params=data.params or {},
        dims=data.dims, is_default=data.is_default, enabled=True,
        created_by=user.id,
    )
    db.add(row)
    db.flush()
    if data.is_default:
        _unset_other_defaults(db, row.scope, row.project_id, row.purpose, keep_id=row.id)
    db.commit()
    db.refresh(row)
    logger.info(f"[audit] action=model.create operator={user.username} target={row.name} "
                f"purpose={row.purpose} scope={row.scope}")
    return _out(row)


@router.patch("/{config_id}")
def patch_config(config_id: int, data: ModelConfigPatch,
                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    row = db.query(ModelConfig).filter(ModelConfig.id == config_id).first()
    if not row:
        raise NotFoundError("配置不存在", code="MODEL_CONFIG_NOT_FOUND")
    _scope_guard(row.scope, row.project_id, user, db)

    if data.name is not None:
        row.name = data.name
    if data.provider is not None:
        if data.provider not in PROVIDER_META:
            raise ValidationError(f"未知 provider: {data.provider}")
        row.provider = data.provider
    if data.base_url is not None:
        row.base_url = data.base_url
    if data.api_key:  # 提供非空才轮换密钥；空串=清除
        row.api_key_encrypted = encrypt_str(data.api_key)
    elif data.api_key == "":
        row.api_key_encrypted = None
    if data.model_name is not None:
        row.model_name = data.model_name
    if data.params is not None:
        row.params = data.params
    if data.dims is not None:
        row.dims = data.dims
    if data.enabled is not None:
        row.enabled = data.enabled
    if data.is_default is not None:
        row.is_default = data.is_default
        if data.is_default:
            _unset_other_defaults(db, row.scope, row.project_id, row.purpose, keep_id=row.id)
    row.updated_at = datetime.utcnow()
    db.commit()
    logger.info(f"[audit] action=model.update operator={user.username} target={row.name}")
    return _out(row)


@router.delete("/{config_id}")
def delete_config(config_id: int, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    row = db.query(ModelConfig).filter(ModelConfig.id == config_id).first()
    if not row:
        raise NotFoundError("配置不存在", code="MODEL_CONFIG_NOT_FOUND")
    _scope_guard(row.scope, row.project_id, user, db)
    if row.is_default:
        raise ValidationError("默认配置不可删除：请先将默认标记移到其他配置")
    # 个人模型选择引用（FK → model_configs.id）：先清掉指向该配置的选择，否则删除撞外键
    db.query(UserModelPick).filter(UserModelPick.config_id == config_id).delete(
        synchronize_session=False)
    db.delete(row)
    db.commit()
    logger.info(f"[audit] action=model.delete operator={user.username} target={row.name}")
    return {"message": "ok"}


@router.put("/{config_id}/default")
def set_default(config_id: int, user: User = Depends(get_current_user),
                db: Session = Depends(get_db)):
    row = db.query(ModelConfig).filter(ModelConfig.id == config_id).first()
    if not row:
        raise NotFoundError("配置不存在", code="MODEL_CONFIG_NOT_FOUND")
    _scope_guard(row.scope, row.project_id, user, db)
    row.is_default = True
    row.enabled = True
    _unset_other_defaults(db, row.scope, row.project_id, row.purpose, keep_id=row.id)
    db.commit()
    logger.info(f"[audit] action=model.default operator={user.username} target={row.name}")
    return _out(row)


@router.post("/test")
def test_config(data: TestIn, user: User = Depends(get_current_user),
                db: Session = Depends(get_db)):
    """连通性测试：支持未保存的表单值，也支持已保存配置（config_id → 更新测试状态）。

    安全约束（2026-11-24）：带 config_id 时必须能管理该配置（_scope_guard），且只有
    「请求的 base_url/provider/model_name 与库内一致」时才复用库内密钥——否则任何人
    都能传自己的 base_url，让服务端把库里存的 API Key 发出去。端点被改动时只用请求
    自带的 key，测试结果也不回写已保存配置（那测的不是它）。
    """
    api_key = data.api_key or ""
    base_url, provider, model_name = data.base_url, data.provider, data.model_name
    purpose, dims = data.purpose, data.dims
    should_mark = False

    if data.config_id:
        row = db.query(ModelConfig).filter(ModelConfig.id == data.config_id).first()
        if row is None:
            raise NotFoundError("配置不存在", code="MODEL_CONFIG_NOT_FOUND")
        _scope_guard(row.scope, row.project_id, user, db)
        same_endpoint = (data.base_url == row.base_url
                         and data.model_name == row.model_name
                         and data.provider == row.provider)
        if same_endpoint:
            purpose = ModelPurpose(row.purpose)
            # 维度不是机密：表单里新填了就按新维度测；没填才用库内值
            dims = data.dims if data.dims is not None else row.dims
            if not data.api_key and row.api_key_encrypted:
                api_key = decrypt_str(bytes(row.api_key_encrypted))
            # 复用库内密钥且参数未变，才回写状态；带新 key / 新维度测的是未保存内容
            should_mark = (not data.api_key
                           and (data.dims is None or data.dims == row.dims))

    result = test_connectivity(purpose, provider, base_url, api_key, model_name, dims)
    if should_mark:
        mark_test_result(db, data.config_id, result.get("ok", False))
    return result


# ---- R14 用户个人模型选择（/me/pick）：普通用户可点选全局抽取模型 ----

class PickIn(BaseModel):
    purpose: str = "extract"
    config_id: int


def _pick_out(db: Session, purpose: str, pick: Optional[UserModelPick]) -> dict:
    config = None
    if pick:
        row = db.query(ModelConfig).filter(ModelConfig.id == pick.config_id).first()
        if row:
            config = _out(row)
    return {"purpose": purpose, "config_id": pick.config_id if pick else None,
            "config": config}


@router.get("/me/pick")
def get_my_pick(purpose: str = "extract", user: User = Depends(get_current_user),
                db: Session = Depends(get_db)):
    """当前用户的个人模型选择（无则跟随项目默认→全局默认）。"""
    pick = (db.query(UserModelPick)
            .filter(UserModelPick.user_id == user.id, UserModelPick.purpose == purpose)
            .first())
    return _pick_out(db, purpose, pick)


@router.put("/me/pick")
def set_my_pick(data: PickIn, user: User = Depends(get_current_user),
                db: Session = Depends(get_db)):
    """设置个人模型选择：仅全局启用的同 purpose 配置可选（对所有项目生效）。"""
    row = db.query(ModelConfig).filter(ModelConfig.id == data.config_id,
                                       ModelConfig.enabled.is_(True)).first()
    if row is None:
        raise NotFoundError("模型配置不存在或已停用", code="MODEL_CONFIG_NOT_FOUND")
    if row.purpose != data.purpose:
        raise ValidationError("所选配置的用途与请求不一致")
    if row.scope != "global":
        raise ValidationError("个人模型选择仅支持全局配置（项目级配置在项目内管理）")
    pick = (db.query(UserModelPick)
            .filter(UserModelPick.user_id == user.id, UserModelPick.purpose == data.purpose)
            .first())
    if pick is None:
        pick = UserModelPick(user_id=user.id, purpose=data.purpose, config_id=row.id)
        db.add(pick)
    else:
        pick.config_id = row.id
    db.commit()
    logger.info(f"[audit] action=model.pick operator={user.username} "
                f"target={row.name} purpose={data.purpose}")
    return _pick_out(db, data.purpose, pick)


@router.delete("/me/pick")
def clear_my_pick(purpose: str = "extract", user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """清除个人模型选择，恢复跟随项目默认→全局默认。"""
    (db.query(UserModelPick)
     .filter(UserModelPick.user_id == user.id, UserModelPick.purpose == purpose)
     .delete(synchronize_session=False))
    db.commit()
    return {"purpose": purpose, "config_id": None, "config": None}


@router.get("/resolve")
def resolve_current(purpose: str = "extract", project_id: Optional[int] = None,
                    user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """调试用：按当前解析优先级返回生效配置（密钥掩码）。"""
    try:
        resolved = resolve_provider(ModelPurpose(purpose), project_id, db=db)
        return {
            "base_url": resolved.base_url, "model_name": resolved.model_name,
            "source": resolved.source, "params": resolved.params,
            "api_key_masked": mask_secret(resolved.api_key) if resolved.api_key else "",
        }
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
