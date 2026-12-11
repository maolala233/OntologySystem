# SPDX-License-Identifier: Apache-2.0
"""LLM 结构化调用：复用平台 model_configs 与 LLMClient。

- 生产：按项目级 → 全局级、extract → chat 的兜底链选模型配置；
- 单测：传入任意 `callable(system, user, schema) -> dict` 即可，无需数据库。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

JsonCall = Callable[[str, str, dict[str, Any] | None], dict[str, Any]]


def build_project_llm(db: Any, project_id: int, *, fast: bool = False):
    """从 model_configs 构造 LLMClient；无可用配置时返回 None。

    优先级：项目级 extract → 全局 extract → 项目级 chat → 全局 chat。

    ``fast=True``：强制关闭"思考模式"。问答链路上 SQL 生成 / 成文都是一次
    结构化 JSON 输出，不需要长思考；实测同一条 SQL 提示词，思考模式 21.1s、
    关闭后 3.3s（2026-12-11，glm-5-3-flash-260828），而 SQL 结果一致。
    编译（离线、要求质量）仍沿用模型配置里的 disable_think 设置。
    """
    try:
        from app.core.security import decrypt_str
        from app.infrastructure.database import ModelConfig
        from app.infrastructure.llm_client import LLMClient
    except Exception as exc:  # noqa: BLE001 — 平台未提供时降级
        logger.warning("[data-ontology] LLM 依赖不可用: %s", exc)
        return None

    rows = (
        db.query(ModelConfig)
        .filter(ModelConfig.enabled.is_(True))
        .filter(ModelConfig.purpose.in_(("extract", "chat")))
        .order_by(ModelConfig.id.asc())
        .all()
    )
    if not rows:
        return None

    def rank(row) -> tuple[int, int, int]:
        purpose_rank = 0 if row.purpose == "extract" else 1
        scope_rank = 0 if (row.scope == "project" and row.project_id == project_id) else 1
        default_rank = 0 if row.is_default else 1
        return (purpose_rank, scope_rank, default_rank)

    row = sorted(rows, key=rank)[0]
    api_key = ""
    if row.api_key_encrypted:
        try:
            api_key = decrypt_str(bytes(row.api_key_encrypted))
        except Exception:  # noqa: BLE001
            api_key = ""
    params = row.params or {}
    quiet = fast or bool(params.get("disable_think"))
    return LLMClient(
        api_key=api_key,
        base_url=row.base_url,
        model=row.model_name,
        think_mode="disabled" if quiet else None,
        default_timeout=params.get("llm_timeout"),
        default_max_retries=params.get("max_retries"),
        streaming_enabled=False,
    )


def invoke_json(
    llm: JsonCall | Any | None,
    system_prompt: str,
    user_prompt: str,
    json_schema: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """统一的 JSON 调用入口：LLMClient、可调用对象、None 三种形态。"""
    if llm is None:
        return None
    if hasattr(llm, "call_llm"):
        try:
            return llm.call_llm(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                json_schema=json_schema,
                stream=False,
            )
        except Exception as exc:  # noqa: BLE001 — 单步失败不阻断编译
            logger.warning("[data-ontology] LLM 调用失败: %s", exc)
            return None
    try:
        return llm(system_prompt, user_prompt, json_schema)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[data-ontology] 注入的 LLM 调用失败: %s", exc)
        return None
