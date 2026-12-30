# app/api/mcp_gateway.py - 平台 MCP 网关（M5，docs/design/07 §3 / 03 §16）
# HTTP Streamable 传输（POST /mcp，JSON-RPC 2.0；无会话状态的无状态实现，
# GET/SSE 生命周期返回 405——规范允许服务端不提供 server-initiated 流）。
# 令牌 sk-mcp-*（SHA-256 落库 mcp_tokens，user+project+读写范围 绑定）；
# 工具走平台语义：写操作改 graph_data blob（S1 权威）→ commit 触发行表双写 + outbox；
# 只读 Cypher 白名单；audit(mcp.read/mcp.write)；Redis 限流（读 60/分、写 20/分/令牌）。
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session, load_only
from starlette.concurrency import run_in_threadpool

from app.adapters.provider import build_legacy_llm_config
from app.adapters.retrieval import RetrievalQuery, query_with_reasoning
from app.core.config import settings
from app.core.deps import get_db
from app.core.exceptions import APIError
from app.infrastructure.database import (
    Entity,
    McpToken,
    OntologyVersion,
    Project,
    ProvenanceRecord,
    ReasoningResult,
    SessionLocal,
    UploadedDocument,
    User,
)
from app.infrastructure.llm_client import LLMClient
from app.infrastructure.neo4j_client import neo4j_client
from app.services.audit_service import log_action

logger = logging.getLogger(__name__)

router = APIRouter(tags=["mcp"])

MCP_PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "ontology-platform", "version": "0.7.0"}
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 07 §3.3：单响应 ≤ 2MB

RATE_LIMIT_READ = 60   # 次/分/令牌（07 §3.4）
RATE_LIMIT_WRITE = 20

# JSON-RPC 标准错误码 + 平台自定义段
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603
ERR_UNAUTHORIZED = -32001
ERR_FORBIDDEN = -32002
ERR_RATE_LIMITED = -32029

# 只读 Cypher 白名单（07 §3.3：禁 CALL/CREATE/DELETE/SET/MERGE 等）
_CYPHER_FORBIDDEN = re.compile(
    r"(?is)\b(call|create|delete|detach|set|merge|remove|drop|load|foreach|index|constraint)\b"
)
_CYPHER_FORBIDDEN_PREFIX = (";", "--", "/*")

WRITE_TOOLS = {"add_entity", "add_relationship"}

_TOPOLOGY_TOOLS = ("describe_concept", "resolve_objects", "query_objects",
                   "query_relationships", "get_evidence", "explain_result")


def _topology_tools_enabled() -> bool:
    """Independent switch for M3 topology-read surface; legacy tools stay usable."""
    import os
    return str(os.getenv("MCP_TOPOLOGY_TOOLS_ENABLED", "1")).strip().lower() not in (
        "0", "false", "off", "no")


def _sub_topology_tools_enabled() -> bool:
    """Alias kept for readability in tests/tooling."""
    return _topology_tools_enabled()


class McpContext:
    """每次 tools/call 解析一次的令牌上下文（07 §3.2：MCP 无跨请求状态）。"""

    def __init__(self, token: McpToken, user: User, project: Project):
        self.token = token
        self.user = user
        self.project = project

    @property
    def can_write(self) -> bool:
        return bool(self.token.can_write)


# ---------------------------------------------------------------- 令牌鉴权

def _hash_token(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def _auth_token(request: Request, db: Session) -> McpContext:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise _rpc_auth_error("缺少 Authorization: Bearer sk-mcp-* 令牌")
    plaintext = auth[7:].strip()
    if not plaintext.startswith("sk-mcp-"):
        raise _rpc_auth_error("令牌格式非法（须为 sk-mcp- 前缀）")
    tok = (
        db.query(McpToken)
        .filter(McpToken.token_hash == _hash_token(plaintext))
        .first()
    )
    if tok is None or tok.revoked_at is not None:
        raise _rpc_auth_error("令牌无效或已撤销")
    if tok.expires_at is not None:
        expires = tok.expires_at if tok.expires_at.tzinfo else tok.expires_at.replace(tzinfo=timezone.utc)
        if expires < datetime.now(timezone.utc):
            raise _rpc_auth_error("令牌已过期")
    from app.api.mcp_tokens import _require_token_scope
    try:
        user = _require_token_scope(db, tok.user_id, tok.project_id, bool(tok.can_write))
    except APIError as exc:
        raise _rpc_auth_error("令牌绑定权限已失效，请重新申请") from exc
    project = (db.query(Project).options(load_only(Project.id, Project.status, Project.is_published))
               .filter(Project.id == tok.project_id).first())
    if project is None:
        raise _rpc_auth_error("令牌绑定项目不存在")
    # Finish the timestamp write without expiring the project back to a full blob read.
    tok.last_used_at = datetime.now(timezone.utc)
    expire = db.expire_on_commit
    try:
        db.expire_on_commit = False
        db.commit()
    finally:
        db.expire_on_commit = expire
    return McpContext(tok, user, project)


def _rate_limit(ctx: McpContext, tool: str | None) -> None:
    """Redis 计数限流：读 60/分、写 20/分/令牌（07 §3.4）。Redis 不可用时放行（可用性优先）。"""
    try:
        import redis
        is_write = tool in WRITE_TOOLS
        bucket = int(time.time() // 60)
        key = f"mcp:rl:{ctx.token.id}:{'w' if is_write else 'r'}:{bucket}"
        from app.services.env_config_service import redis_url
        client = redis.Redis.from_url(redis_url(), decode_responses=True, socket_connect_timeout=1)
        count = client.incr(key)
        if count == 1:
            client.expire(key, 120)
        if count > (RATE_LIMIT_WRITE if is_write else RATE_LIMIT_READ):
            raise _rpc_error(ERR_RATE_LIMITED, "触发 MCP 限流（读 60/分、写 20/分/令牌）")
    except _RpcError:
        raise
    except Exception as e:
        logger.warning(f"[mcp] 限流计数失败（放行）：{e}")


# ---------------------------------------------------------------- JSON-RPC 骨架

class _RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        self.code = code
        self.message = message
        self.data = data
        super().__init__(message)


def _rpc_error(code: int, message: str, data: Any = None) -> _RpcError:
    return _RpcError(code, message, data)


def _rpc_auth_error(message: str) -> _RpcError:
    return _RpcError(ERR_UNAUTHORIZED, message)


def _rpc_result(rpc_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


def _rpc_fail(rpc_id: Any, code: int, message: str, data: Any = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": rpc_id, "error": err}


def _fit_json_payload(data: Any, budget: int) -> tuple[Any, bool]:
    """Shrink a JSON payload without emitting truncated JSON text."""
    def size(obj: Any) -> int:
        return len(json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"))

    if size(data) <= budget:
        return data, False
    if isinstance(data, list):
        lo, hi = 0, len(data)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if size(data[:mid]) <= budget:
                lo = mid
            else:
                hi = mid - 1
        return data[:lo], True
    if isinstance(data, dict):
        out = dict(data)
        list_keys = ("items", "routes", "rows", "results", "nodes", "edges",
                     "versions", "classes", "relations", "chunks", "sources", "messages")
        shrunk = False
        for key in list_keys:
            seq = out.get(key)
            if not isinstance(seq, list) or not seq:
                continue
            lo, hi = 0, len(seq)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                probe = {**out, key: seq[:mid]}
                if size(probe) <= budget:
                    lo = mid
                else:
                    hi = mid - 1
            out[key] = seq[:lo]
            out["truncated"] = True
            out["complete"] = False
            if key == "routes":
                out["routes_complete"] = False
            out.setdefault("truncated_reason", "response_size")
            if "returned" in out:
                out["returned"] = len(out.get("items", [])) if isinstance(out.get("items"), list) else lo
            cov = out.get("coverage")
            if isinstance(cov, dict):
                out["coverage"] = {**cov, "complete": False, "truncated_reason": "response_size",
                                   "routes_returned": len(out.get("routes") or []) if isinstance(out.get("routes"), list) else cov.get("routes_returned")}
            shrunk = True
            break
        if not shrunk:
            # Drop large nested metadata while keeping identity/envelope keys.
            for key in ("metadata", "meta", "diagnostics", "retrieval_log", "trace", "inferred"):
                if key in out:
                    out[key] = None
                    shrunk = True
                    break
        out["truncated"] = True
        out["complete"] = False
        if size(out) <= budget:
            return out, True
        return None, True
    return None, True


def _text_content(payload: Any, *, is_error: bool = False) -> dict:
    """Serialize valid JSON; never slice JSON strings mid-record."""
    if isinstance(payload, str):
        parsed = None
        try:
            parsed = json.loads(payload)
        except Exception:  # noqa: BLE001
            parsed = None
        if parsed is not None:
            return _text_content(parsed, is_error=is_error)
        if len(payload.encode("utf-8")) <= MAX_RESPONSE_BYTES:
            return {"content": [{"type": "text", "text": payload}], "isError": bool(is_error)}
        envelope = {
            "truncated": True, "complete": False, "truncated_reason": "response_size",
            "content_preview": payload[: max(0, min(len(payload), 4000))],
            "original_chars": len(payload), "error": "响应超过大小上限，请缩小查询范围",
        }
        envelope["content_preview"] = envelope["content_preview"][: max(0, (MAX_RESPONSE_BYTES // 4))]
        return {"content": [{"type": "text", "text": json.dumps(envelope, ensure_ascii=False)}],
                "isError": True}
    data = payload
    fitted, changed = _fit_json_payload(data, MAX_RESPONSE_BYTES)
    if changed and fitted is None:
        base = data if isinstance(data, dict) else {}
        fitted = {
            "error": "响应超过大小上限，请缩小查询范围或使用游标分页",
            "code": "RESPONSE_TOO_LARGE", "truncated": True, "complete": False,
            "truncated_reason": "response_size",
            "snapshot_id": base.get("snapshot_id"), "status": base.get("status"),
            "returned": 0, "items": [],
        }
        is_error = True
    text = json.dumps(fitted, ensure_ascii=False, default=str)
    if len(text.encode("utf-8")) > MAX_RESPONSE_BYTES:
        fitted = {
            "error": "响应超过大小上限，请缩小查询范围或使用游标分页",
            "code": "RESPONSE_TOO_LARGE", "truncated": True, "complete": False,
            "truncated_reason": "response_size", "returned": 0, "items": [],
        }
        text = json.dumps(fitted, ensure_ascii=False, default=str)
        is_error = True
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


_MCP_MAX_CONCURRENCY = max(1, int(os.getenv("MCP_MAX_CONCURRENCY", "8") or "8"))
_MCP_SEMAPHORE = threading.BoundedSemaphore(_MCP_MAX_CONCURRENCY)


class _HeaderRequest:
    """Minimal request-like object for _auth_token inside the worker thread."""

    def __init__(self, auth_header: str):
        self.headers = {"authorization": auth_header or ""}


def _process_rpc_request(auth_header: str, body: dict) -> Response:
    """Run synchronous DB/traversal work in a thread pool with its own Session."""
    method = body.get("method")
    rpc_id = body.get("id")
    is_notification = rpc_id is None
    t_req = time.monotonic()
    acquired = _MCP_SEMAPHORE.acquire(timeout=30)
    if not acquired:
        raise _rpc_error(ERR_RATE_LIMITED, "MCP 并发已满，请稍后重试")
    queue_ms = int((time.monotonic() - t_req) * 1000)
    db = None
    try:
        db = SessionLocal()
        ctx = _auth_token(_HeaderRequest(auth_header), db)
        ctx.rpc_id = rpc_id
        auth_ms = int((time.monotonic() - t_req) * 1000) - queue_ms
        tool_name = ""
        tool_ms = 0
        if method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": _tool_specs(ctx)}
        elif method == "tools/call":
            params = body.get("params") or {}
            tool = params.get("name", "")
            args = params.get("arguments", {})
            if not isinstance(tool, str) or not tool or not isinstance(args, dict):
                raise _rpc_error(ERR_INVALID_PARAMS, "工具名必须为字符串，arguments 必须为对象")
            tool_name = tool
            t_tool = time.monotonic()
            result = _dispatch_tool(ctx, db, tool, args)
            tool_ms = int((time.monotonic() - t_tool) * 1000)
        elif method == "resources/list":
            result = {"resources": _resource_specs(ctx)}
        elif method == "resources/read":
            uri = (body.get("params") or {}).get("uri", "")
            result = _read_resource(ctx, db, uri)
        elif is_notification:
            return Response(status_code=202)
        else:
            raise _rpc_error(ERR_METHOD_NOT_FOUND, f"未知方法: {method}")
        timing = result.get("timings") if isinstance(result, dict) else {}
        if not isinstance(timing, dict):
            timing = {}
        if not timing and isinstance(result, dict):
            try:
                content = result.get("content") or []
                if content and isinstance(content[0], dict):
                    parsed = json.loads(content[0].get("text") or "{}")
                    if isinstance(parsed, dict) and isinstance(parsed.get("timings"), dict):
                        timing = parsed["timings"]
            except Exception:  # noqa: BLE001
                timing = {}
        logger.info(
            "[mcp] rpc method=%s tool=%s queue_ms=%d auth_ms=%d tool_ms=%d sql_ms=%s "
            "traverse_ms=%s total_ms=%d limit=%d",
            method, tool_name or "-", queue_ms, auth_ms, tool_ms,
            timing.get("sql_ms"), timing.get("traverse_ms"),
            int((time.monotonic() - t_req) * 1000), _MCP_MAX_CONCURRENCY,
        )
        return _jsonrpc_response(_rpc_result(rpc_id, result))
    finally:
        try:
            if db is not None:
                db.close()
        finally:
            _MCP_SEMAPHORE.release()


@router.post("/mcp")
async def mcp_endpoint(request: Request):
    """MCP HTTP Streamable 端点（03 §16）。

    同步数据库/遍历工作在独立线程的新会话中执行，避免阻塞事件循环；并发数由
    MCP_MAX_CONCURRENCY 限制，排队/鉴权/总耗时写入日志。令牌校验失败仍返回
    401 + JSON-RPC error。
    """
    try:
        body = await request.json()
    except Exception:
        return _jsonrpc_response(_rpc_fail(None, ERR_PARSE, "请求体不是合法 JSON"), status=400)

    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return _jsonrpc_response(_rpc_fail(body.get("id") if isinstance(body, dict) else None,
                                           ERR_INVALID_REQUEST, "缺少 jsonrpc:2.0 标识"), status=400)

    method = body.get("method")
    rpc_id = body.get("id")
    is_notification = rpc_id is None
    try:
        if "params" in body and not isinstance(body["params"], dict):
            raise _rpc_error(ERR_INVALID_PARAMS, "params 必须为对象")
        if method == "initialize":
            result = {
                "protocolVersion": (body.get("params") or {}).get("protocolVersion", MCP_PROTOCOL_VERSION),
                "capabilities": {"tools": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False}},
                "serverInfo": SERVER_INFO,
            }
            return _jsonrpc_response(_rpc_result(rpc_id, result))
        if method in ("notifications/initialized", "notifications/cancelled"):
            return Response(status_code=202)
        auth_header = request.headers.get("authorization", "")
        return await run_in_threadpool(_process_rpc_request, auth_header, body)
    except _RpcError as e:
        if is_notification:
            return Response(status_code=202)
        return _jsonrpc_response(_rpc_fail(rpc_id, e.code, e.message, e.data),
                                 status=401 if e.code == ERR_UNAUTHORIZED else 200)
    except Exception:
        logger.exception("[mcp] 网关内部错误")
        if is_notification:
            return Response(status_code=202)
        return _jsonrpc_response(_rpc_fail(rpc_id, ERR_INTERNAL, "服务内部错误，请稍后重试"))


@router.get("/mcp")
async def mcp_get():
    """无状态实现不提供 server-initiated SSE 流（规范允许 405）。"""
    return Response(status_code=405, content="该 MCP 端点为无状态 POST-only 实现，请使用 POST /mcp",
                    media_type="text/plain")


def _jsonrpc_response(payload: dict, status: int = 200) -> Response:
    body = json.dumps(payload, ensure_ascii=False, default=str).encode()
    if len(body) > MAX_RESPONSE_BYTES:
        error = _rpc_fail(payload.get("id"), ERR_INTERNAL, "响应过大，请缩小查询范围",
                          {"code": "RESPONSE_TOO_LARGE"})
        body = json.dumps(error, ensure_ascii=False).encode()
        if len(body) > MAX_RESPONSE_BYTES:
            error["id"] = None
            body = json.dumps(error, ensure_ascii=False).encode()
    return Response(
        content=body,
        media_type="application/json",
        status_code=status,
    )


# ---------------------------------------------------------------- 工具清单（07 §3.3 MVP 10 个）

def _doc_graph_tool_specs() -> list[dict]:
    """testfile/工具.docx 的 17 个图谱工具（只读，参数名按文档 camelCase）。

    2026-11-26：schema 补 required —— 这些工具此前只有 properties、没有 required，
    MCP 客户端（含本站 MCP 控制台的「调用参数」卡）无从知道哪些参数必填：
    控制台顶部挂着「带 * 为必填」，表单里却一个星号都没有。必填口径与
    services/mcp_graph_tools 的实现一致：缺了它就没法定位查询目标。
    """
    def spec(name: str, desc: str, props: dict | None = None,
             required: list[str] | None = None) -> dict:
        schema: dict = {"type": "object", "properties": props or {}}
        if required:
            schema["required"] = required
        return {"name": name, "description": desc, "inputSchema": schema}

    return [
        spec("graph_schema_get", "获取图谱完整 Schema（类/对象属性/数据属性）；只要类型清单用 entity_type_list / relation_type_list"),
        spec("entity_type_list", "列出图谱下所有实体类型"),
        spec("relation_type_list", "列出图谱下所有关系类型"),
        spec("entity_type_detail", "按英文名查询实体类型",
             {"typeNameEn": {"type": "string", "description": "实体类型英文名"}},
             ["typeNameEn"]),
        spec("relation_type_detail", "按英文名查询关系类型",
             {"typeNameEn": {"type": "string", "description": "关系类型英文名"}},
             ["typeNameEn"]),
        spec("entity_get", "获取单个实体",
             {"dataId": {"type": "string", "description": "实体数据ID"}},
             ["dataId"]),
        spec("entities_get", "批量获取实体",
             {"dataIds": {"type": "array", "items": {"type": "string"},
                          "description": "实体数据ID列表"}},
             ["dataIds"]),
        spec("relation_get", "获取单条关系",
             {"dataId": {"type": "string", "description": "关系数据ID"}},
             ["dataId"]),
        spec("relations_get", "批量获取关系",
             {"dataIds": {"type": "array", "items": {"type": "string"},
                          "description": "关系数据ID列表"}},
             ["dataIds"]),
        spec("entity_find", "按过滤表达式筛选实体（只返回实体列表；计数/关系清单一律用 query_facts）",
             {"filter": {"type": "string", "description": "SQL风格过滤表达式（=和IN，AND/OR/括号）"},
              "limit": {"type": "integer", "description": "结果数量上限"},
              "typeNameEn": {"type": "string", "description": "实体类型英文名"}}),
        spec("neighbors_get", "获取实体 1 跳邻居；多跳扩展用 subgraph_expand",
             {"direction": {"type": "string", "enum": ["OUT", "IN", "BOTH"], "default": "BOTH"},
              "entityDataId": {"type": "string", "description": "锚点实体dataId"},
              "limit": {"type": "integer", "description": "邻居数量上限"},
              "neighborTypeNameEns": {"type": "array", "items": {"type": "string"}},
              "relationTypeNameEns": {"type": "array", "items": {"type": "string"}}},
             ["entityDataId"]),
        spec("relations_between", "获取两个实体之间的所有关系",
             {"direction": {"type": "string", "enum": ["OUT", "IN", "BOTH"], "default": "BOTH"},
              "fromDataId": {"type": "string", "description": "起点实体dataId"},
              "toDataId": {"type": "string", "description": "终点实体dataId"}},
             ["fromDataId", "toDataId"]),
        spec("subgraph_expand", "多跳子图扩展（hops/maxNodes 可控）；单跳邻居用 neighbors_get",
             {"anchorDataIds": {"type": "array", "items": {"type": "string"}},
              "direction": {"type": "string", "enum": ["OUT", "IN", "BOTH"], "default": "BOTH"},
              "entityTypeNameEns": {"type": "array", "items": {"type": "string"}},
              "hops": {"type": "integer", "minimum": 0, "default": 1},
              "maxNodes": {"type": "integer", "default": 100},
              "relationTypeNameEns": {"type": "array", "items": {"type": "string"}}},
             ["anchorDataIds"]),
        spec("paths_find", "枚举两个实体之间的多条路径；只要最短路径用 shortest_path，只判是否存在用 path_exists",
             {"fromDataId": {"type": "string"}, "toDataId": {"type": "string"},
              "limit": {"type": "integer", "default": 5},
              "maxDepth": {"type": "integer", "minimum": 1, "maximum": 4, "default": 4}},
             ["fromDataId", "toDataId"]),
        spec("path_exists", "判断两个实体之间路径是否存在",
             {"fromDataId": {"type": "string"}, "toDataId": {"type": "string"}},
             ["fromDataId", "toDataId"]),
        spec("shortest_path", "获取两个实体之间的最短路径",
             {"fromDataId": {"type": "string"}, "toDataId": {"type": "string"}},
             ["fromDataId", "toDataId"]),
        spec("semantic_search", "语义检索来源（不生成答案，可带类型/过滤条件）；要自然语言答案用 ask",
             {"queryText": {"type": "string"}, "topK": {"type": "integer", "default": 10},
              "includeInferred": {"type": "boolean", "default": False, "description": "启用规则推导"},
              "includeCandidates": {"type": "boolean", "default": True},
              "typeNameEns": {"type": "array", "items": {"type": "string"}},
              "filter": {"type": "string"}},
             ["queryText"]),
    ]


def _tool_specs(ctx: McpContext) -> list[dict]:
    from app.services.topology_query import TOOL_IMPL as _TOPOLOGY_IMPL

    topology_specs = [
        {
            "name": "describe_concept",
            "description": "查询概念定义：类或关系类型的含义、别名、父类、属性、定义域/值域与规模统计（只读）",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "concept": {"type": "string", "description": "概念/类/关系名称或标识"},
                },
                "required": ["concept"],
            },
        },
        {
            "name": "resolve_objects",
            "description": "把名称/编号解析为项目内候选对象；返回稳定 ID、类型、匹配依据、歧义与分页游标（只读）",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "kind": {"type": "string"},
                    "class_label": {"type": "string"},
                    "include_classes": {"type": "boolean", "default": False},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "cursor": {"type": "string"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "query_objects",
            "description": "按类型/名称/属性筛选并计数对象，游标分页、不截断 JSON；属性按需返回（只读）",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string"},
                    "class_label": {"type": "string"},
                    "label_contains": {"type": "string"},
                    "properties": {"type": "object", "additionalProperties": {"type": ["string", "number", "boolean"]}},
                    "include_classes": {"type": "boolean", "default": False},
                    "include_properties": {"type": "boolean", "default": False},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "cursor": {"type": "string"},
                },
            },
        },
        {
            "name": "query_relationships",
            "description": "只读关系检索：共同资源/共享（shared）、两点路径（paths）、邻域（neighbors）、关联对象（related）；返回统一 topology.v1 片段、方向、规则与游标（只读）",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "anchor": {"type": ["string", "integer"], "description": "锚点名称或稳定 ID（与 anchor_ids/anchors 三选一）"},
                    "anchors": {"type": "array", "items": {"type": ["string", "integer"]}, "maxItems": 6},
                    "anchor_ids": {"type": "array", "items": {"type": "integer"}, "maxItems": 6,
                                   "description": "结构化锚点 ID（推荐；先用 resolve_objects 获取）"},
                    "target": {"type": ["string", "integer"]},
                    "target_ids": {"type": "array", "items": {"type": "integer"}},
                    "mode": {"type": "string", "enum": ["shared", "paths", "neighbors", "related"], "default": "neighbors"},
                    "resource_type": {"type": "string", "description": "共同资源类型（shared）"},
                    "target_type": {"type": "string", "description": "目标对象类型（旧单值参数）"},
                    "target_types": {"type": "array", "items": {"type": "string"},
                                     "description": "目标对象类型集合（结构化输入）"},
                    "direction": {"type": "string", "enum": ["in", "out", "both"], "default": "both"},
                    "predicate": {"type": "string", "description": "关系谓词标签"},
                    "predicate_id": {"type": ["string", "integer"],
                                     "description": "本体对象属性 ID 或谓词标签（与 predicate 等价标准输入）"},
                    "shared_condition": {"type": ["string", "object"],
                                         "description": "共享条件，可传字符串或 {meeting_type: 共同资源类型}"},
                    "hops": {"type": "integer", "minimum": 1, "maximum": 12},
                    "max_hops": {"type": "integer", "minimum": 1, "maximum": 12},
                    "budget_ms": {"type": "integer", "minimum": 1, "maximum": 120000,
                                  "description": "遍历时间预算（毫秒）；超预算返回 partial 与原因"},
                    "include_candidates": {"type": "boolean", "default": True},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "cursor": {"type": "string"},
                },
            },
        },
        {
            "name": "get_evidence",
            "description": "按对象/关系/文档切片定位原文证据：返回来源文件、切片、字符位置、定位器与短摘录，分页游标（只读）",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "object_id": {"type": ["string", "integer"]},
                    "uri": {"type": "string"},
                    "label": {"type": "string"},
                    "relation_id": {"type": "integer"},
                    "source_document_id": {"type": "integer"},
                    "chunk_index": {"type": "integer"},
                    "char_start": {"type": "integer"},
                    "char_end": {"type": "integer"},
                    "max_chars": {"type": "integer", "minimum": 80, "maximum": 2000, "default": 800},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                    "cursor": {"type": "string"},
                },
            },
        },
        {
            "name": "explain_result",
            "description": "解释一次问答或规则：返回输出来源、快照、查询边界、工具轨迹与规则前提；不返回模型私有推理（只读）",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "history_id": {"type": "integer"},
                    "trace_id": {"type": "string"},
                    "rule_id": {"type": "integer"},
                },
            },
        },
    ]
    specs: list[dict] = [*(topology_specs if _topology_tools_enabled() else []),
        {
            "name": "search_entities",
            "description": "按关键词检索项目内实体（label/别名 子串匹配），返回实体 uri/类/属性/置信度",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "关键词"},
                    "class_label": {"type": "string", "description": "按所属类过滤（可选）"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
                },
                "required": ["query"],
            },
        },
        {
            "name": "get_entity",
            "description": "按 uri 获取实体详情：属性 + 溯源摘要（evidence/文档/char 定位）",
            "inputSchema": {
                "type": "object",
                "properties": {"uri": {"type": "string", "description": "实体 uri 或行表 id"}},
                "required": ["uri"],
            },
        },
        {
            "name": "get_neighbors",
            "description": "获取实体 1~2 跳邻域（Neo4j 只读；图库不可用时回退行表）",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "uri": {"type": "string"},
                    "hops": {"type": "integer", "minimum": 1, "maximum": 2, "default": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
                },
                "required": ["uri"],
            },
        },
        {
            "name": "query_graph",
            "description": "执行只读 Cypher（白名单：禁 CREATE/DELETE/SET/MERGE/CALL 等，超时 5s）；自动限定 project_id。include_inferred=true 时附带语义推理衍生三元组（独立 inferred 字段，非 Cypher 查询结果）",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cypher": {"type": "string", "description": "只读 Cypher，可用 $project_id 参数"},
                    "params": {"type": "object", "default": {}},
                    "include_inferred": {"type": "boolean", "default": False,
                                         "description": "附带最新推理批次的衍生三元组（语义推理产物，标注推导方式，至多 50 条）"},
                },
                "required": ["cypher"],
            },
        },
        {
            "name": "query_sparql",
            "description": "执行只读 SPARQL 1.1 查询（Oxigraph 命名图：tbox/abox/prov/pub:{vno}）；"
                           "查询自动限定本项目命名图（default_graph 并集 + GRAPH 子句隔离），"
                           "只读（UPDATE 语法被拒）。适合 TBox 结构查询与跨图联合查询",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "sparql": {"type": "string", "description": "只读 SPARQL 查询（SELECT/ASK/CONSTRUCT）"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 200},
                },
                "required": ["sparql"],
            },
        },
        {
            "name": "get_ontology_schema",
            "description": "获取项目 TBox：类清单 + 属性 + 关系声明（graph_data 快照）",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "ask",
            "description": "本体问答：默认 agent 策略走本体智能体 ReAct 工具调用；"
                           "显式 qa_mode=grounded 可切确定性接地检索对照。输出结构 = "
                           "{answer, confidence, sources[], reasoning_path, latency_ms}。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 30, "default": 12},
                    "use_graph": {"type": "boolean", "default": True,
                                  "description": "是否做图谱扩展召回"},
                    "graph_agent": {"type": "boolean",
                                    "description": "兼容旧参数：未传时由服务端 QA_DEFAULT_MODE 决定（缺省 agent）"},
                    "qa_mode": {"type": "string", "enum": ["grounded", "agent"],
                                "description": "执行策略；显式 qa_mode 优先于 graph_agent"},
                    "include_candidates": {"type": "boolean", "default": True},
                    "use_inferred": {"type": "boolean", "default": True,
                                     "description": "是否注入语义推理引用（独立标注不与事实混排）"},
                    "system_prompt": {"type": "string",
                                      "description": "自定义提示词（替换内置问答提示词；引用标注"
                                                     "[n] 的要求写明才保证输出带引用）"},
                    "temperature": {"type": "number", "minimum": 0, "maximum": 2,
                                    "default": 0.1},
                },
                "required": ["question"],
            },
        },
        {
            "name": "retrieve",
            "description": "结构化检索（非问答场景，零 LLM）：与 ask 相同的召回链"
                           "（向量 + 图扩展 + 推理引用）但不生成答案，返回结构化来源列表。"
                           "输出结构 = {results: [{rank, ref_type, quote, doc_file, "
                           "source_document_id, char_start, char_end, score}], total, "
                           "query, latency_ms}。适合 Agent 二次加工 / 喂给自有模型",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "检索问题/关键词"},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 30, "default": 12},
                    "use_graph": {"type": "boolean", "default": True},
                    "use_inferred": {"type": "boolean", "default": True},
                    "knowledge_domain": {"type": "string",
                                         "description": "知识域过滤（可空）"},
                },
                "required": ["question"],
            },
        },
        {
            "name": "query_facts",
            "description": "确定性清单/计数查询（分页，不受问答上下文预算限制）："
                           "kind=entities 查实体清单/计数，kind=relations 查关系清单/计数。"
                           "支持 class_label/label_contains/predicate/subject_label/object_label/"
                           "offset/limit；返回 total(全集计数)、returned、has_more、next_offset、items。"
                           "清单类问题优先用本工具翻页取全量，不要根据 retrieve/ask 的截断引用推断全集",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["entities", "relations"],
                             "default": "entities"},
                    "class_label": {"type": "string", "description": "按类过滤（entities）"},
                    "label_contains": {"type": "string", "description": "标签子串（entities）"},
                    "include_classes": {"type": "boolean", "default": False,
                                        "description": "entities 是否包含类节点"},
                    "predicate": {"type": "string", "description": "谓词精确过滤（relations）"},
                    "subject_label": {"type": "string", "description": "主体标签过滤（relations）"},
                    "object_label": {"type": "string", "description": "宾语标签过滤（relations）"},
                    "entity_label": {"type": "string",
                                     "description": "主体或宾语命中该标签（relations，双向）"},
                    "include_structural": {"type": "boolean", "default": False,
                                           "description": "relations 是否包含 instance_of/subclass_of"},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
                },
            },
        },
        {
            "name": "export_graph",
            "description": "导出图谱：format=turtle（TTL 内容）或 jsonld（graph_data JSON）",
            "inputSchema": {
                "type": "object",
                "properties": {"format": {"type": "string", "enum": ["turtle", "jsonld"], "default": "turtle"}},
            },
        },
        {
            "name": "list_versions",
            "description": "列出项目本体版本（版本号/标签/时间/统计）",
            "inputSchema": {"type": "object", "properties": {}},
        },
    ]
    # 旧名/重复能力保留为兼容别名（tools/call 仍可调），但不再出现在 tools/list：
    # - get_entity/get_neighbors/get_ontology_schema ↔ entity_get/neighbors_get/graph_schema_get
    # - search_entities ↔ entity_find（后者支持 SQL 风格过滤，能力更全）
    # - retrieve ↔ semantic_search（同一 retrieve_structured 链路，仅参数命名不同）
    hidden_aliases = {
        "get_entity", "get_neighbors", "get_ontology_schema",
        "search_entities", "retrieve",
    }
    specs = [s for s in specs if s.get("name") not in hidden_aliases]
    specs.extend(_doc_graph_tool_specs())
    if ctx.can_write:
        specs += [
            {
                "name": "add_entity",
                "description": "新增实体（editor 令牌）：label + 所属类；写入画布 blob 并自动同步行表/图库，低置信进审核队列",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string"},
                        "class_label": {"type": "string", "description": "所属类名称（须已在 TBox 中）"},
                        "properties": {"type": "object", "default": {}},
                    },
                    "required": ["label", "class_label"],
                },
            },
            {
                "name": "add_relationship",
                "description": "新增关系（editor 令牌）：subject/object 实体 uri + 谓词；自动同步行表/图库",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "subject_uri": {"type": "string"},
                        "predicate": {"type": "string"},
                        "object_uri": {"type": "string"},
                        "properties": {"type": "object", "default": {}},
                    },
                    "required": ["subject_uri", "predicate", "object_uri"],
                },
            },
        ]
    return specs


def _resource_specs(ctx: McpContext) -> list[dict]:
    return [
        {"uri": "ontology://graph/summary", "name": f"项目 {ctx.project.id} 图谱规模统计",
         "description": "节点/边/类/实例计数与知识域", "mimeType": "application/json"},
        {"uri": "ontology://schema/info", "name": f"项目 {ctx.project.id} TBox（TTL）",
         "description": "本体骨架 turtle 文本", "mimeType": "text/turtle"},
        {"uri": "ontology://skill/ontology-retrieval",
         "name": "图谱检索 Skill（给 Agent 用）",
         "description": "何时用哪些工具、计数闭合规则与引用格式；可直接作为 harness skill 加载",
         "mimeType": "text/markdown"},
    ]


# ---------------------------------------------------------------- 工具实现

def _resolve_entity(db: Session, project_id: int, uri: str) -> Entity | None:
    """uri 兼容三种形态：完整 urn、graph_data 节点 id、行表数字 id。"""
    if uri is None:
        return None
    s = str(uri).strip()
    ent = db.query(Entity).filter(Entity.project_id == project_id, Entity.uri == s).first()
    if ent:
        return ent
    node_id = s.rsplit("/", 1)[-1] if s.startswith("urn:") else s
    ent = db.query(Entity).filter(Entity.project_id == project_id, Entity.uri == f"urn:onto:{project_id}:entity/{node_id}").first()
    if ent:
        return ent
    if s.isdigit():
        return db.query(Entity).filter(Entity.project_id == project_id, Entity.id == int(s)).first()
    return None


def _t_search_entities(ctx: McpContext, db: Session, args: dict) -> dict:
    q = str(args.get("query", "")).strip()
    if not q:
        raise _rpc_error(ERR_INVALID_PARAMS, "query 不能为空")
    limit = int(args.get("limit") or 10)
    rows = (
        db.query(Entity)
        .filter(
            Entity.project_id == ctx.project.id,
            Entity.is_class_node.is_(False),
            Entity.status != "rejected",
            Entity.label_normalized.contains(q.lower()),
        )
        .limit(min(max(limit, 1), 50))
        .all()
    )
    # label 未命中时再扫别名
    if len(rows) < limit:
        alias_hit = [
            e for e in db.query(Entity)
            .filter(Entity.project_id == ctx.project.id, Entity.is_class_node.is_(False))
            .limit(500).all()
            if any(q.lower() in str(a).lower() for a in (e.aliases or []))
        ]
        seen = {e.id for e in rows}
        rows += [e for e in alias_hit if e.id not in seen]
    class_filter = args.get("class_label")
    out = []
    for e in rows[: min(max(limit, 1), 50)]:
        if class_filter and e.class_label != class_filter:
            continue
        out.append({"uri": e.uri, "label": e.label, "class_label": e.class_label,
                    "aliases": e.aliases, "confidence": float(e.confidence) if e.confidence is not None else None,
                    "status": e.status})
    return _text_content({"count": len(out), "entities": out})


def _t_get_entity(ctx: McpContext, db: Session, args: dict) -> dict:
    ent = _resolve_entity(db, ctx.project.id, args.get("uri"))
    if ent is None:
        raise _rpc_error(ERR_INVALID_PARAMS, f"实体不存在: {args.get('uri')}")
    provs = (
        db.query(ProvenanceRecord, UploadedDocument.filename)
        .join(UploadedDocument, ProvenanceRecord.source_document_id == UploadedDocument.id)
        .filter(ProvenanceRecord.project_id == ctx.project.id,
                ProvenanceRecord.target_type == "entity", ProvenanceRecord.target_id == ent.id)
        .limit(5).all()
    )
    provenance = [
        {"evidence": p.evidence_text, "document": fname, "chunk_index": p.chunk_index,
         "char_start": p.char_start, "char_end": p.char_end, "method": p.extraction_method}
        for p, fname in provs
    ]
    return _text_content({
        "uri": ent.uri, "label": ent.label, "class_label": ent.class_label,
        "aliases": ent.aliases, "properties": ent.props or {},
        "confidence": float(ent.confidence) if ent.confidence is not None else None,
        "status": ent.status, "provenance": provenance,
    })


def _t_get_neighbors(ctx: McpContext, db: Session, args: dict) -> dict:
    ent = _resolve_entity(db, ctx.project.id, args.get("uri"))
    if ent is None:
        raise _rpc_error(ERR_INVALID_PARAMS, f"实体不存在: {args.get('uri')}")
    hops = min(int(args.get("hops") or 1), 2)
    limit = min(int(args.get("limit") or 30), 100)
    node_id = ent.uri.rsplit("/", 1)[-1]
    rows: list[dict] = []
    if neo4j_client.driver is not None:
        try:
            with neo4j_client.driver.session() as session:
                tx = session.begin_transaction(timeout=5.0)
                result = tx.run(
                    f"MATCH (n {{project_id: $pid, id: $nid}})-[r*1..{hops}]-(m {{project_id: $pid}}) "
                    "RETURN n.id AS source, [rel IN r | type(rel)] AS predicates, "
                    "m.id AS target_id, m.label AS target_label LIMIT $lim",
                    {"pid": ctx.project.id, "nid": node_id, "lim": limit},
                )
                rows = result.data()
                tx.commit()
        except Exception as e:
            logger.warning(f"[mcp] Neo4j 邻域查询失败，回退行表：{e}")
    if not rows:  # 行表兜底（Neo4j 投影不可用时，事实源 relations 行表直查）
        from app.infrastructure.database import Relation
        rel_rows = (
            db.query(Relation, Entity)
            .join(Entity, (Relation.subject_id == Entity.id) | (Relation.object_id == Entity.id))
            .filter(
                Relation.project_id == ctx.project.id,
                (Relation.subject_id == ent.id) | (Relation.object_id == ent.id),
            )
            .limit(limit)
            .all()
        )
        for rel, other in rel_rows:
            if other.id == ent.id:
                continue
            rows.append({"target_id": other.uri, "target_label": other.label,
                         "predicates": [rel.predicate]})
    return _text_content({"uri": ent.uri, "label": ent.label, "hops": hops, "neighbors": rows})


def _t_query_graph(ctx: McpContext, db: Session, args: dict) -> dict:
    cypher = str(args.get("cypher", "")).strip()
    if not cypher:
        raise _rpc_error(ERR_INVALID_PARAMS, "cypher 不能为空")
    if _CYPHER_FORBIDDEN.search(cypher) or any(cypher.startswith(p) for p in _CYPHER_FORBIDDEN_PREFIX):
        _audit(ctx, db, "mcp.read", "query_graph", args, blocked=True)
        raise _rpc_error(ERR_FORBIDDEN, "只允许只读 Cypher（禁 CALL/CREATE/DELETE/SET/MERGE/REMOVE/DROP/LOAD 等）")
    params = dict(args.get("params") or {})
    params["project_id"] = ctx.project.id  # 强制项目限定，覆盖调用方同名参数
    if neo4j_client.driver is None:
        raise _rpc_error(ERR_INTERNAL, "Neo4j 不可用")
    try:
        with neo4j_client.driver.session() as session:
            tx = session.begin_transaction(timeout=5.0)
            rows = tx.run(cypher, params).data()
            tx.commit()
    except _RpcError:
        raise
    except Exception as e:
        raise _rpc_error(ERR_INVALID_PARAMS, f"Cypher 执行失败：{e}")
    _audit(ctx, db, "mcp.read", "query_graph", args)
    out: dict = {"rows": rows[:200], "row_count": len(rows)}
    # 推理衍生三元组（可选）：独立 inferred 字段返回，不与 Cypher 查询结果混排——
    # 语义推理产物不得冒充事实，供调用方在答案中显式区分来源
    if args.get("include_inferred"):
        try:
            out.update(inferred=[], inferred_count=0, inferred_truncated=True)
            out["inference_note"] = "inferred 为语义推理产物（本体公理/规则推导），非原始事实记载"
            # Unified rule.v2 report summary (same counts as QA/build inference-report).
            try:
                from app.adapters.retrieval import RetrievalQuery
                from app.services.inference_report import get_report
                from app.services.topology_query import snapshot_id
                snap = snapshot_id(db, ctx.project.id)
                rep = get_report(db, RetrievalQuery(project_id=ctx.project.id,
                                                    question="项目推理分析",
                                                    retrieval_snapshot=snap))
                out["inference_report"] = {
                    k: rep.summary.get(k) for k in
                    ("snapshot", "engine_version", "rule_digest", "facts", "rules_declared",
                     "rules_executable", "rules_executed", "rules_hit", "quarantined_rules",
                     "skipped_rules", "templates", "derived", "types", "constraints",
                     "counts", "complete", "limits")
                }
                # Use the same effective plan as QA, never mix old materialised rows with v2.
                page = rep.page(category="rule", limit=50, paths=False)
                out["inferred"] = [{"subject": e["subject"], "predicate": e["predicate"],
                                    "object": e["object"], "origin": e["reason"],
                                    "rule_id": e.get("rule_id")} for e in page["items"]]
                out["inferred_count"] = page["total"]
                out["inferred_truncated"] = not rep.summary["complete"] or page["total"] > len(page["items"])
            except Exception as rep_err:  # noqa: BLE001
                logger.warning(f"[mcp] 统一推理报告附带失败，忽略：{rep_err}")
        except Exception as e:
            logger.warning(f"[mcp] 推理三元组附带失败，忽略：{e}")
    return _text_content(out)


def _t_query_sparql(ctx: McpContext, db: Session, args: dict) -> dict:
    sparql = str(args.get("sparql", "")).strip()
    if not sparql:
        raise _rpc_error(ERR_INVALID_PARAMS, "sparql 不能为空")
    limit = max(1, min(int(args.get("limit") or 200), 1000))
    from app.services.oxigraph_sink import StoreBusy, query_sparql_standalone

    try:
        out = query_sparql_standalone(sparql, ctx.project.id, limit)
        _audit(ctx, db, "mcp.read", "query_sparql", args)
        return _text_content(out)
    except StoreBusy:
        # worker-rdf 持锁（prod 形态）：经 rdf 队列中继
        from app.tasks.celery_app import celery_app

        try:
            ar = celery_app.send_task("app.tasks.rdf_tasks.query_sparql",
                                      args=[sparql, ctx.project.id, limit])
            out = ar.get(timeout=20)
        except Exception as e:
            _audit(ctx, db, "mcp.read", "query_sparql", args, blocked=True)
            raise _rpc_error(ERR_INTERNAL,
                             f"SPARQL 查询中继失败（rdf 队列不可达）：{e}")
        _audit(ctx, db, "mcp.read", "query_sparql", args)
        return _text_content(out)
    except SyntaxError as e:
        raise _rpc_error(ERR_INVALID_PARAMS, f"SPARQL 语法错误：{e}")


def _t_get_ontology_schema(ctx: McpContext, db: Session, args: dict) -> dict:
    gd = ctx.project.graph_data or {}
    classes = []
    for n in gd.get("nodes", []):
        data = n.get("data") or {}
        if data.get("type") in ("owl:Class", "Class"):
            classes.append({
                "id": n.get("id"), "label": data.get("label"),
                "raw_id": data.get("raw_id"), "properties": data.get("properties") or [],
            })
    relations = [
        {"source": e.get("source"), "target": e.get("target"),
         "predicate": (e.get("data") or {}).get("relation") or (e.get("data") or {}).get("label")}
        for e in gd.get("edges", [])
    ]
    return _text_content({"class_count": len(classes), "classes": classes, "relations": relations[:300]})


def _t_ask(ctx: McpContext, db: Session, args: dict) -> dict:
    question = str(args.get("question", "")).strip()
    if not question:
        raise _rpc_error(ERR_INVALID_PARAMS, "question 不能为空")
    llm = None
    try:
        cfg = build_legacy_llm_config(db, ctx.project.id)
        if cfg.get("base_url") and cfg.get("model"):
            llm = LLMClient(api_key=cfg.get("api_key"), base_url=cfg.get("base_url"),
                            model=cfg.get("model"))
    except Exception as e:  # noqa: BLE001 —— 无模型配置时确定性问答仍可用
        logger.warning(f"[mcp] ask 未解析到模型配置，按无模型降级：{e}")
    query = RetrievalQuery(
        project_id=ctx.project.id, question=question,
        top_k=max(1, min(int(args.get("top_k") or 12), 30)),
        use_graph=bool(args.get("use_graph", True)),
        use_inferred=bool(args.get("use_inferred", True)),
        include_candidates=bool(args.get("include_candidates", True)),
        graph_agent=(bool(args["graph_agent"]) if args.get("graph_agent") is not None else None),
        qa_mode=(str(args.get("qa_mode")).strip() if args.get("qa_mode") else None),
    )
    system_prompt = str(args.get("system_prompt") or "").strip() or None
    if system_prompt and len(system_prompt) > 8000:
        raise _rpc_error(ERR_INVALID_PARAMS, "system_prompt 超长（≤8000 字符）")
    temperature = args.get("temperature")
    result = query_with_reasoning(query, db=db, llm=llm,
                                  system_prompt=system_prompt,
                                  temperature=(float(temperature)
                                               if temperature is not None else None))
    _audit(ctx, db, "mcp.read", "ask", args)
    return _text_content({
        "answer": result.answer, "confidence": result.confidence,
        "sources": [s.model_dump() for s in result.sources],
        "reasoning_path": result.reasoning_path, "latency_ms": result.latency_ms,
        "retrieval_trace": result.retrieval_trace, "retrieval_log": result.retrieval_log,
        "failed": result.failed,
    })


def _t_retrieve(ctx: McpContext, db: Session, args: dict) -> dict:
    """结构化检索（非问答场景）：与 ask 同召回链但不生成答案（零 LLM）。"""
    question = str(args.get("question", "")).strip()
    if not question:
        raise _rpc_error(ERR_INVALID_PARAMS, "question 不能为空")
    query = RetrievalQuery(
        project_id=ctx.project.id, question=question,
        top_k=max(1, min(int(args.get("top_k") or 12), 30)),
        use_graph=bool(args.get("use_graph", True)),
        use_inferred=bool(args.get("use_inferred", True)),
        include_candidates=bool(args.get("include_candidates", True)),
        knowledge_domain=(str(args.get("knowledge_domain")).strip()
                          if args.get("knowledge_domain") else None),
    )
    from app.adapters.retrieval import retrieve_structured

    payload = retrieve_structured(query, db=db)
    _audit(ctx, db, "mcp.read", "retrieve", args)
    return _text_content(payload)


def _t_query_facts(ctx: McpContext, db: Session, args: dict) -> dict:
    """确定性清单/计数：分页取全量，不依赖问答上下文里的截断清单。"""
    from app.services.fact_query import query_facts

    try:
        payload = query_facts(db, ctx.project.id, args or {})
    except ValueError as e:
        raise _rpc_error(ERR_INVALID_PARAMS, str(e))
    _audit(ctx, db, "mcp.read", "query_facts", args or {})
    return _text_content(payload)


def _t_export_graph(ctx: McpContext, db: Session, args: dict) -> dict:
    fmt = str(args.get("format") or "turtle").lower()
    if fmt == "turtle":
        ttl = ctx.project.ttl_content
        if not ttl:
            # 项目可能只构建了 graph_data 还没同步 TTL：给一个可用的 TBox 摘要，
            # 而不是让工具在“项目存在但未同步 TTL”时直接失败。
            gd = ctx.project.graph_data or {}
            lines = [
                "@prefix owl: <http://www.w3.org/2002/07/owl#> .",
                "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .",
                f"# generated from graph_data for project {ctx.project.id}; "
                "run TTL sync for the full graph",
                f"<urn:onto:{ctx.project.id}:> a owl:Ontology .",
            ]
            for n in gd.get("nodes") or []:
                d = n.get("data") or {}
                if d.get("type") not in ("Class", "owl:Class"):
                    continue
                label = str(d.get("label") or "").replace('"', '\\"')
                node_id = str(n.get("id") or "").replace('"', '\\"')
                if label and node_id:
                    lines.append(
                        f'<urn:onto:{ctx.project.id}:entity/{node_id}> a owl:Class ; '
                        f'rdfs:label "{label}" .')
            ttl = "\n".join(lines)
        return _text_content({"format": "turtle", "content": ttl})
    if fmt == "jsonld":
        gd = ctx.project.graph_data or {}
        return _text_content({"format": "jsonld",
                              "@context": {"onto": f"urn:onto:{ctx.project.id}:"},
                              "@graph": gd.get("nodes", [])})
    raise _rpc_error(ERR_INVALID_PARAMS, "format 仅支持 turtle|jsonld")


def _t_list_versions(ctx: McpContext, db: Session, args: dict) -> dict:
    from app.infrastructure.database import GraphSnapshot
    vers = (
        db.query(OntologyVersion)
        .filter(OntologyVersion.project_id == ctx.project.id)
        .order_by(OntologyVersion.version_no.desc())
        .limit(50).all()
    )
    return _text_content({"versions": [
        {"version_no": v.version_no, "label": v.label,
         "kind": getattr(v, "kind", None), "created_at": str(v.created_at),
         "stats": v.stats if hasattr(v, "stats") else None}
        for v in vers
    ]})


def _entity_payload(ent: Entity) -> dict:
    return {"uri": ent.uri, "label": ent.label, "class_label": ent.class_label,
            "status": ent.status}


def _t_add_entity(ctx: McpContext, db: Session, args: dict) -> dict:
    label = str(args.get("label", "")).strip()
    class_label = str(args.get("class_label", "")).strip()
    if not label or not class_label:
        raise _rpc_error(ERR_INVALID_PARAMS, "label 与 class_label 必填")
    gd = ctx.project.graph_data or {"nodes": [], "edges": []}
    nodes = gd.setdefault("nodes", [])
    # 类必须已在 TBox（防悬空类型）
    cls_node = next((n for n in nodes
                     if (n.get("data") or {}).get("label") == class_label
                     and (n.get("data") or {}).get("type") in ("owl:Class", "Class")), None)
    if cls_node is None:
        raise _rpc_error(ERR_INVALID_PARAMS, f"类「{class_label}」不在本项目 TBox 中")
    # 重复判重：同 label 同类直接返回已有实体
    dup = next((n for n in nodes
                if (n.get("data") or {}).get("label") == label
                and (n.get("data") or {}).get("class_label") == class_label
                and (n.get("data") or {}).get("type") == "owl:NamedIndividual"), None)
    if dup is not None:
        return _text_content({"created": False, "reason": "同名同类实体已存在", **_entity_payload_from_node(dup, ctx.project.id)})
    node_id = f"mcp_{secrets.token_hex(6)}"
    props = dict(args.get("properties") or {})
    node = {
        "id": node_id, "type": "custom",
        "position": {"x": 60.0 + len(nodes) * 24 % 480, "y": 60.0 + len(nodes) * 32 % 360},
        "data": {"label": label, "type": "owl:NamedIndividual", "class_label": class_label,
                 "properties": props, "_source": "mcp", "_created_by": ctx.user.username},
    }
    edge = {
        "id": f"edge_{secrets.token_hex(6)}", "source": node_id, "target": cls_node.get("id"),
        "data": {"label": "rdf:type", "relation": "instance_of"},
    }
    nodes.append(node)
    gd.setdefault("edges", []).append(edge)
    ctx.project.graph_data = gd
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(ctx.project, "graph_data")
    db.commit()  # commit 触发 M3-3 监听器：行表双写 + outbox project.graph_rebuilt
    _audit(ctx, db, "mcp.write", "add_entity", args)
    return _text_content({"created": True, "uri": f"urn:onto:{ctx.project.id}:entity/{node_id}",
                          "label": label, "class_label": class_label,
                          "note": "实体经行表双写自动同步；如为低置信/缺证据将进入审核队列"})


def _entity_payload_from_node(node: dict, project_id: int) -> dict:
    return {"uri": f"urn:onto:{project_id}:entity/{node.get('id')}",
            "label": (node.get("data") or {}).get("label"),
            "class_label": (node.get("data") or {}).get("class_label")}


def _t_add_relationship(ctx: McpContext, db: Session, args: dict) -> dict:
    subj = _resolve_entity(db, ctx.project.id, args.get("subject_uri"))
    obj = _resolve_entity(db, ctx.project.id, args.get("object_uri"))
    predicate = str(args.get("predicate", "")).strip()
    if subj is None or obj is None:
        raise _rpc_error(ERR_INVALID_PARAMS, "subject_uri/object_uri 对应实体不存在")
    if not predicate:
        raise _rpc_error(ERR_INVALID_PARAMS, "predicate 必填")
    gd = ctx.project.graph_data or {"nodes": [], "edges": []}
    edges = gd.setdefault("edges", [])
    subject_node_id = subj.uri.rsplit("/", 1)[-1]
    object_node_id = obj.uri.rsplit("/", 1)[-1]
    dup = next((e for e in edges if e.get("source") == subject_node_id
                and e.get("target") == object_node_id
                and ((e.get("data") or {}).get("relation") == predicate
                     or (e.get("data") or {}).get("label") == predicate)), None)
    if dup is not None:
        return _text_content({"created": False, "reason": "同三元组关系已存在"})
    edge = {
        "id": f"edge_{secrets.token_hex(6)}", "source": subject_node_id, "target": object_node_id,
        "data": {"label": predicate, "relation": predicate},
    }
    edges.append(edge)
    ctx.project.graph_data = gd
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(ctx.project, "graph_data")
    subj_uri, obj_uri = subj.uri, obj.uri  # commit 触发行表重建，commit 后不可再访问旧 ORM 实例
    db.commit()
    _audit(ctx, db, "mcp.write", "add_relationship", args)
    return _text_content({"created": True, "subject": subj_uri, "predicate": predicate,
                          "object": obj_uri, "note": "关系经行表双写自动同步"})


def _make_doc_graph_handler(name: str):
    def _handler(ctx: McpContext, db: Session, args: dict) -> dict:
        from app.services.mcp_graph_tools import call_tool

        try:
            payload = call_tool(name, db, ctx.project.id, args or {})
        except ValueError as e:
            raise _rpc_error(ERR_INVALID_PARAMS, str(e))
        _audit(ctx, db, "mcp.read", name, args or {})
        return _text_content(payload)
    return _handler


_DOC_GRAPH_TOOL_NAMES = (
    "graph_schema_get", "entity_type_list", "relation_type_list",
    "entity_type_detail", "relation_type_detail", "entity_get", "entities_get",
    "relation_get", "relations_get", "entity_find", "neighbors_get",
    "relations_between", "subgraph_expand", "paths_find", "path_exists",
    "shortest_path", "semantic_search",
)


_TOOL_TABLE = {
    "search_entities": _t_search_entities,
    "get_entity": _t_get_entity,
    "get_neighbors": _t_get_neighbors,
    "query_graph": _t_query_graph,
    "query_sparql": _t_query_sparql,
    "get_ontology_schema": _t_get_ontology_schema,
    "ask": _t_ask,
    "retrieve": _t_retrieve,
    "query_facts": _t_query_facts,
    "export_graph": _t_export_graph,
    "list_versions": _t_list_versions,
    "add_entity": _t_add_entity,
    "add_relationship": _t_add_relationship,
}
for _name in _DOC_GRAPH_TOOL_NAMES:
    _TOOL_TABLE[_name] = _make_doc_graph_handler(_name)


def _make_topology_handler(name: str):
    def _handler(ctx: McpContext, db: Session, args: dict) -> dict:
        from app.services.topology_query import CursorError, TopologyQueryError, call_tool, fit_page

        try:
            payload = call_tool(name, db, ctx.project.id, args or {},
                                user_id=ctx.user.id, token_id=ctx.token.id)
            payload = fit_page(payload, tool=name, args=args or {}, project_id=ctx.project.id,
                               user_id=ctx.user.id, token_id=ctx.token.id, budget=MAX_RESPONSE_BYTES,
                               rpc_envelope=_rpc_result(getattr(ctx, "rpc_id", None), _text_content("")))
        except CursorError as exc:
            raise _rpc_error(ERR_INVALID_PARAMS, str(exc), {
                "code": exc.code or "cursor_invalid",
                "requires_requery": True,
            })
        except TopologyQueryError as exc:
            if exc.code == "forbidden":
                _audit(ctx, db, "mcp.read", name, args or {}, blocked=True)
                raise _rpc_error(ERR_FORBIDDEN, str(exc))
            if exc.code == "invalid":
                raise _rpc_error(ERR_INVALID_PARAMS, str(exc))
            _audit(ctx, db, "mcp.read", name, args or {}, blocked=True)
            return _text_content({"error": str(exc), "code": exc.code}, is_error=True)
        _audit(ctx, db, "mcp.read", name, args or {})
        return _text_content(payload)
    return _handler


for _name in ("describe_concept", "resolve_objects", "query_objects",
              "query_relationships", "get_evidence", "explain_result"):
    _TOOL_TABLE[_name] = _make_topology_handler(_name)


def _dispatch_tool(ctx: McpContext, db: Session, tool: str, args: dict) -> dict:
    if tool in _TOPOLOGY_TOOLS and not _topology_tools_enabled():
        raise _rpc_error(ERR_METHOD_NOT_FOUND, f"M3 只读拓扑工具已关闭: {tool}")
    if tool not in _TOOL_TABLE:
        raise _rpc_error(ERR_METHOD_NOT_FOUND, f"未知工具: {tool}")
    if tool in WRITE_TOOLS:
        if not ctx.can_write:
            _audit(ctx, db, "mcp.read", tool, args, blocked=True)
            raise _rpc_error(ERR_FORBIDDEN, "该令牌为只读（viewer），无权调用写工具")
        if ctx.project.status == "published" or ctx.project.is_published:
            _audit(ctx, db, "mcp.read", tool, args, blocked=True)
            raise _rpc_error(ERR_FORBIDDEN, "项目已发布，MCP 写操作被只读拦截（PUBLISHED_READONLY）")
    _rate_limit(ctx, tool)
    return _TOOL_TABLE[tool](ctx, db, args)


def _audit(ctx: McpContext, db: Session, action: str, tool: str, args: dict,
           blocked: bool = False) -> None:
    digest = hashlib.sha256(json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
                            .encode("utf-8")).hexdigest()[:16]
    log_action(db, ctx.user.id, action, resource_type="mcp_tool",
               resource_id=tool,
               detail={"tool": tool, "args_digest": digest, "project_id": ctx.project.id,
                       "token_id": ctx.token.id, "blocked": blocked})
    db.commit()  # log_action 为同事务写入，请求会话 close 不 commit，须在此落盘


# ---------------------------------------------------------------- Resources

def _read_resource(ctx: McpContext, db: Session, uri: str) -> dict:
    if uri == "ontology://graph/summary":
        gd = ctx.project.graph_data or {}
        nodes = gd.get("nodes", [])
        edges = gd.get("edges", [])
        class_count = sum(1 for n in nodes
                          if (n.get("data") or {}).get("type") in ("owl:Class", "Class"))
        instance_count = sum(1 for n in nodes
                             if (n.get("data") or {}).get("type") == "owl:NamedIndividual")
        ent_rows = (db.query(Entity)
                    .filter(Entity.project_id == ctx.project.id, Entity.is_class_node.is_(False))
                    .count())
        return {"contents": [{
            "uri": uri, "mimeType": "application/json",
            "text": json.dumps({
                "project": {"id": ctx.project.id, "name": ctx.project.name,
                            "status": ctx.project.status},
                "knowledge_domain": ctx.project.domains,
                "nodes": len(nodes), "edges": len(edges),
                "classes": class_count, "instances": instance_count,
                "entity_rows": ent_rows,
            }, ensure_ascii=False),
        }]}
    if uri == "ontology://schema/info":
        ttl = ctx.project.ttl_content or ""
        if not ttl:
            # Legacy projects may lack TTL. Reading a resource must not advance graph_version.
            gd = ctx.project.graph_data if isinstance(ctx.project.graph_data, dict) else {}
            nodes = gd.get("nodes") or []
            edges = gd.get("edges") or []
            if nodes:
                try:
                    from app.api.ontology import generate_ttl_from_graph_data

                    ttl = generate_ttl_from_graph_data(nodes, edges) or ""
                except Exception as e:  # noqa: BLE001 —— 生成失败保留概要兜底
                    logger.warning(f"[mcp] schema/info 即时生成 TTL 失败 project={ctx.project.id}: {e}")
        if not ttl:
            class_count = sum((node.get("data") or {}).get("type") in ("owl:Class", "Class")
                              for node in nodes)
            ttl = (f"# 项目 {ctx.project.id} 的 TTL 暂不可用（画布数据存在但生成失败）；"
                   f"TBox 概要：{class_count} 类")
        return {"contents": [{"uri": uri, "mimeType": "text/turtle", "text": ttl}]}
    if uri == "ontology://skill/ontology-retrieval":
        from app.services.mcp_skill import MCP_SKILL_MD

        return {"contents": [{"uri": uri, "mimeType": "text/markdown",
                              "text": MCP_SKILL_MD}]}
    raise _rpc_error(ERR_INVALID_PARAMS, f"未知资源: {uri}")
