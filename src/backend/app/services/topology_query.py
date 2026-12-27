"""Read-only, token-scoped topology query service shared by MCP task tools.

All responses are deterministic projections of the project graph/evidence
visible to the bound MCP token. Cursors are opaque, HMAC-signed and bound to
caller identity, project, tool, query digest, snapshot and expiry.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from typing import Any

from sqlalchemy import String, case, func, or_, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import logger
from app.infrastructure.database import (
    DocumentChunk,
    Entity,
    OntologyRule,
    Project,
    ProvenanceRecord,
    QaHistory,
    ReviewItem,
    Relation,
    UploadedDocument,
)

_SNAPSHOT_CACHE: dict = {}
_SNAPSHOT_LOCK = None
_SNAPSHOT_CACHE_MAX = 128


def _snapshot_lock():
    global _SNAPSHOT_LOCK
    if _SNAPSHOT_LOCK is None:
        import threading
        _SNAPSHOT_LOCK = threading.Lock()
    return _SNAPSHOT_LOCK


CURSOR_TTL = 600
CURSOR_VERSION = 2
MAX_HOPS = 12
DEFAULT_LIMIT = 20
MAX_LIMIT = 100


class TopologyQueryError(Exception):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


class CursorError(TopologyQueryError):
    def __init__(self, message: str, code: str = "cursor_invalid"):
        super().__init__(message, code)


def _norm(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).casefold()


def _derived_secret(kid: str, secret: str) -> bytes:
    return hashlib.sha256(f"topology-cursor-v{CURSOR_VERSION}:{kid}:{secret}".encode()).digest()


def _cursor_keyring() -> tuple[str, dict[str, tuple[bytes, bool]]]:
    """Return current key id and {kid: (key, is_previous)}.

    Production must configure an independent managed key; development keeps a
    deterministic fallback so local tests and existing graphs keep working.
    Previous keys are accepted only for cursors issued inside the rotation
    window, which bounds the time a retired key can still validate a request.
    """
    current_id = str(getattr(settings, "TOPOLOGY_CURSOR_KEY_ID", "c1") or "c1").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", current_id):
        current_id = "c1"
    current_secret = str(getattr(settings, "TOPOLOGY_CURSOR_SECRET", "") or "")
    if not current_secret:
        from app.core.config import is_production

        if is_production():
            raise RuntimeError("TOPOLOGY_CURSOR_SECRET 未配置")
        base = str(getattr(settings, "SECRET_MASTER_KEY", "") or getattr(settings, "JWT_SECRET_KEY", "") or "ontology-local")
        current_secret = base
    ring: dict[str, tuple[bytes, bool]] = {current_id: (_derived_secret(current_id, current_secret), False)}
    raw_prev = str(getattr(settings, "TOPOLOGY_CURSOR_PREVIOUS", "") or "")
    for pos, item in enumerate([x.strip() for x in raw_prev.split(",") if x.strip()], 1):
        if ":" in item:
            kid, secret = item.split(":", 1)
        else:
            kid, secret = f"prev{pos}", item
        kid = kid.strip()
        secret = secret.strip()
        if kid and secret and kid != current_id:
            ring.setdefault(kid, (_derived_secret(kid, secret), True))
    return current_id, ring


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def encode_cursor(*, user_id: int, token_id: int, project_id: int, tool: str,
                  query_hash: str, snapshot_id: str, offset: int, ttl: int = CURSOR_TTL) -> str:
    kid, ring = _cursor_keyring()
    key = ring[kid][0]
    now = int(time.time())
    payload = {
        "v": CURSOR_VERSION, "kid": kid, "uid": int(user_id), "tid": int(token_id),
        "pid": int(project_id), "tool": tool, "qh": query_hash, "snap": snapshot_id,
        "off": int(offset), "iat": now, "exp": now + int(ttl),
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    sig = hmac.new(key, raw, hashlib.sha256).hexdigest()
    return _b64e(raw) + "." + sig


def decode_cursor(cursor: str, *, user_id: int, token_id: int, project_id: int,
                  tool: str, query_hash: str, snapshot_id: str) -> int:
    if not isinstance(cursor, str) or len(cursor) > 4096 or not re.fullmatch(r"[A-Za-z0-9_-]+[.][0-9a-f]{64}", cursor):
        raise CursorError("游标格式无效，请重新查询")
    raw_part, sig = cursor.split(".", 1)
    try:
        raw = _b64d(raw_part)
    except Exception as exc:  # noqa: BLE001
        raise CursorError("游标编码无效，请重新查询") from exc
    try:
        payload = json.loads(raw.decode())
    except Exception as exc:  # noqa: BLE001
        raise CursorError("游标内容无效，请重新查询") from exc
    if not isinstance(payload, dict) or int(payload.get("v", 0) or 0) != CURSOR_VERSION:
        raise CursorError("游标版本已失效，请重新查询")
    kid = str(payload.get("kid") or "")
    _current_id, ring = _cursor_keyring()
    entry = ring.get(kid)
    if entry is None:
        raise CursorError("游标签名密钥版本无效，请重新查询")
    key, is_previous = entry
    expected = hmac.new(key, raw, hashlib.sha256).hexdigest()
    if _b64e(raw) != raw_part or not hmac.compare_digest(sig, expected):
        raise CursorError("游标签名无效，请重新查询")
    now = int(time.time())
    if (
        int(payload.get("uid", -1)) != int(user_id)
        or int(payload.get("tid", -1)) != int(token_id)
        or int(payload.get("pid", -1)) != int(project_id)
        or payload.get("tool") != tool
        or payload.get("qh") != query_hash
    ):
        raise CursorError("游标与当前调用身份、范围或查询不一致，请重新查询")
    if payload.get("snap") != snapshot_id:
        raise CursorError("快照已变化，请重新查询后再翻页", code="snapshot_changed")
    if int(payload.get("exp", 0)) <= now:
        raise CursorError("游标已过期，请重新查询")
    if is_previous:
        window = int(getattr(settings, "TOPOLOGY_CURSOR_ROTATION_WINDOW_SECONDS", 3600) or 0)
        issued = int(payload.get("iat", 0) or 0)
        if window <= 0 or now - issued > window:
            raise CursorError("游标签名密钥已超过轮换窗口，请重新查询")
    offset = payload.get("off")
    if type(offset) is not int or offset < 0:
        raise CursorError("游标偏移无效，请重新查询")
    return offset


def query_hash(tool: str, args: dict) -> str:
    clean = {k: v for k, v in (args or {}).items() if k != "cursor" and not str(k).startswith("_")}
    raw = json.dumps({"tool": tool, "args": clean}, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def snapshot_id(db: Session, project_id: int) -> str:
    """Deterministic digest of the readable graph/evidence generation.

    ``projects.graph_version`` is bumped in the write transaction for graph,
    entity/relation, review, rule and document mutations (including same-second
    in-place edits).  Row aggregates and status buckets are kept as a second
    line of defence for direct SQL maintenance paths.
    """
    from sqlalchemy import case

    proj = (
        db.query(
            Project.graph_version,
            Project.current_version_id,
            Project.status,
            Project.is_published,
        )
        .filter(Project.id == project_id)
        .first()
    )
    version_row = tuple(proj) if proj else ()
    docs = tuple(
        (int(i), str(n or ""), str(u or ""), str(s or ""), str(st or ""))
        for i, n, u, s, st in db.query(
            UploadedDocument.id, UploadedDocument.filename, UploadedDocument.updated_at,
            UploadedDocument.sha256, UploadedDocument.parse_status,
        )
        .filter(UploadedDocument.project_id == project_id,
                UploadedDocument.deleted_at.is_(None))
        .order_by(UploadedDocument.id).all()
    )
    doc_ids = [row[0] for row in docs]
    from app.services.graph_revision import can_share_graph_cache
    shared = can_share_graph_cache(db)
    cache_key = (int(project_id), version_row, docs, db.get_bind().engine)
    # Only large graphs use the bounded per-version cache; small graphs always
    # recompute content checksum so same-second direct SQL edits stay visible.
    try:
        with _snapshot_lock():
            hit = _SNAPSHOT_CACHE.get(cache_key) if shared else None
        if hit is not None:
            return hit
    except Exception:  # noqa: BLE001
        pass

    def agg(model, *criteria):
        return tuple(int(x or 0) for x in (
            db.query(func.count(model.id), func.max(model.id), func.coalesce(func.sum(model.id), 0))
            .filter(*criteria).one()
        ))

    entity_agg = agg(
        Entity, Entity.project_id == project_id,
        Entity.status.notin_(("merged", "rejected")),
    ) + tuple(str(x or "") for x in db.query(
        func.sum(case((Entity.status == "approved", 1), else_=0)),
        func.sum(case((Entity.status == "pending_review", 1), else_=0)),
        func.max(Entity.updated_at),
    ).filter(Entity.project_id == project_id,
             Entity.status.notin_(("merged", "rejected"))).one())
    rel_agg = agg(Relation, Relation.project_id == project_id, Relation.status != "rejected") + tuple(
        str(x or "") for x in db.query(
            func.sum(case((Relation.status == "approved", 1), else_=0)),
            func.sum(case((Relation.status == "pending_review", 1), else_=0)),
        ).filter(Relation.project_id == project_id, Relation.status != "rejected").one()
    )
    prov_agg = agg(ProvenanceRecord, ProvenanceRecord.project_id == project_id)
    chunk_agg = (agg(DocumentChunk, DocumentChunk.document_id.in_(doc_ids))
                 if doc_ids else (0, 0, 0))
    rule_agg = agg(OntologyRule, OntologyRule.project_id == project_id) + (
        int(db.query(func.coalesce(func.sum(OntologyRule.enabled), 0))
             .filter(OntologyRule.project_id == project_id).scalar() or 0),
    )
    review_agg = agg(ReviewItem, ReviewItem.project_id == project_id) + tuple(
        str(x or "") for x in db.query(
            func.sum(case((ReviewItem.status == "pending", 1), else_=0)),
            func.sum(case((ReviewItem.status == "claimed", 1), else_=0)),
            func.max(ReviewItem.decided_at),
        ).filter(ReviewItem.project_id == project_id).one()
    )
    # For small/medium graphs include a cheap row-content digest so an in-place
    # UPDATE (even within the same second and bypassing ORM) still invalidates
    # cursors. Large graphs rely on graph_version + status buckets (bounded cost).
    content_sig = None
    try:
        if db.get_bind().dialect.name == "mysql" and (entity_agg[0] + rel_agg[0]) <= 5000:
            e_sig = db.execute(text(
                "SELECT COALESCE(SUM(CRC32(CONCAT_WS('|', id, label, class_label, status, "
                "COALESCE(CAST(props AS CHAR), '')))), 0) FROM entities WHERE project_id = :pid"
            ), {"pid": project_id}).scalar()
            r_sig = db.execute(text(
                "SELECT COALESCE(SUM(CRC32(CONCAT_WS('|', subject_id, predicate, object_id, status))), 0) "
                "FROM relations WHERE project_id = :pid"
            ), {"pid": project_id}).scalar()
            rule_sig = db.execute(text(
                "SELECT COALESCE(SUM(CRC32(CONCAT_WS('|', name, if_subject_class, if_predicate, "
                "if_object_class, then_predicate, enabled))), 0) FROM ontology_rules WHERE project_id = :pid"
            ), {"pid": project_id}).scalar()
            rev_sig = db.execute(text(
                "SELECT COALESCE(SUM(CRC32(CONCAT_WS('|', item_type, status, priority, "
                "COALESCE(CAST(payload AS CHAR), ''), COALESCE(decided_at, '')))), 0) "
                "FROM review_items WHERE project_id = :pid"
            ), {"pid": project_id}).scalar()
            content_sig = (int(e_sig or 0), int(r_sig or 0), int(rule_sig or 0), int(rev_sig or 0))
    except Exception:  # noqa: BLE001 -- non-MySQL/old schema fallback
        content_sig = None
    raw = repr((
        int(project_id), version_row, docs, entity_agg, rel_agg, prov_agg,
        chunk_agg, rule_agg, review_agg, content_sig,
    ))
    digest = "snap-" + hashlib.sha256(raw.encode()).hexdigest()[:20]
    if shared and int(entity_agg[0] or 0) + int(rel_agg[0] or 0) > 5000:
        try:
            with _snapshot_lock():
                if len(_SNAPSHOT_CACHE) >= _SNAPSHOT_CACHE_MAX:
                    # Drop oldest generation entries for this project first.
                    stale = [k for k in _SNAPSHOT_CACHE if k[0] == int(project_id)][:-32]
                    for k in stale:
                        _SNAPSHOT_CACHE.pop(k, None)
                    while len(_SNAPSHOT_CACHE) >= _SNAPSHOT_CACHE_MAX:
                        _SNAPSHOT_CACHE.pop(next(iter(_SNAPSHOT_CACHE)), None)
                _SNAPSHOT_CACHE[cache_key] = digest
        except Exception:  # noqa: BLE001
            pass
    return digest


def _limit(value: Any, default: int = DEFAULT_LIMIT, maximum: int = MAX_LIMIT) -> int:
    try:
        n = int(value if value is not None else default)
    except (TypeError, ValueError):
        raise TopologyQueryError("limit 必须为整数")
    if not 1 <= n <= maximum:
        raise TopologyQueryError(f"limit 必须在 1 至 {maximum} 之间")
    return n


def _check_project_arg(project_id: int, args: dict) -> None:
    if args.get("project_id") is not None:
        try:
            requested = int(args["project_id"])
        except (TypeError, ValueError):
            raise TopologyQueryError("project_id 必须为整数")
        if requested != int(project_id):
            raise TopologyQueryError("跨项目访问被拒绝", "forbidden")


def _route_sort_key(route: dict) -> tuple:
    return (
        str(route.get("target_id") or ""),
        str(route.get("target") or ""),
        tuple(str(x) for x in (route.get("node_ids") or [])),
        tuple(str(x) for x in (route.get("refs") or [])),
        json.dumps(route.get("edges") or [], ensure_ascii=False, sort_keys=True, default=str),
    )


def _entity_kind(e: Entity) -> str:
    props = e.props if isinstance(e.props, dict) else {}
    return str(props.get("category") or e.class_label or "")


def _entity_out(e: Entity, *, include_properties: bool = False) -> dict:
    out = {
        "id": e.id,
        "uri": e.uri,
        "label": e.label,
        "kind": _entity_kind(e),
        "class_label": e.class_label,
        "aliases": list(e.aliases or []),
        "confidence": float(e.confidence) if e.confidence is not None else None,
        "status": e.status,
    }
    if include_properties:
        out["properties"] = dict(e.props or {})
    else:
        out["property_keys"] = sorted((e.props or {}).keys())[:50]
    return out


def _active_entities(db: Session, project_id: int, *, include_classes: bool = False):
    q = db.query(Entity).filter(Entity.project_id == project_id,
                                Entity.status.notin_(("rejected", "merged")))
    if not include_classes:
        q = q.filter(Entity.is_class_node.is_(False))
    return q


def _resolve_anchor(db: Session, project_id: int, ident: Any, *,
                    include_classes: bool = True) -> tuple[Entity | None, list[Entity]]:
    s = str(ident if ident is not None else "").strip()
    if not s:
        return None, []
    q = db.query(Entity).filter(Entity.project_id == project_id,
                                Entity.status.notin_(("rejected", "merged")))
    if s.isdigit():
        hit = q.filter(Entity.id == int(s)).first()
        if hit:
            return hit, [hit]
    hit = q.filter(Entity.uri == s).first()
    if hit:
        return hit, [hit]
    exact = q.filter(or_(Entity.label == s, func.json_contains(
        func.lower(func.cast(Entity.aliases, String)), func.json_quote(s.casefold())) == 1)).limit(13).all()
    if not exact:
        n = _norm(s)
        exact = q.filter(or_(func.lower(Entity.label_normalized) == n,
                             func.lower(Entity.label) == n.casefold())).all()
    if len(exact) == 1:
        return exact[0], exact
    if len(exact) > 1:
        return None, exact
    return None, []


def _schema(db: Session, project_id: int) -> dict:
    from sqlalchemy import text as sa_text

    raw = db.execute(sa_text("SELECT JSON_EXTRACT(graph_data, '$.schema') FROM projects WHERE id = :pid"),
                     {"pid": project_id}).scalar()
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode()
    if isinstance(raw, str) and raw:
        try:
            val = json.loads(raw)
            return val if isinstance(val, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    if isinstance(raw, dict) and isinstance(raw.get("schema"), dict):
        return raw["schema"]
    return {}


# ── tool implementations ────────────────────────────────────────────────────

def describe_concept(db: Session, project_id: int, args: dict) -> dict:
    allowed = {"concept", "concept_id", "name", "project_id"}
    bad = {k for k in (args or {}) if not str(k).startswith("_")} - allowed
    if bad:
        raise TopologyQueryError(f"不支持的参数: {', '.join(sorted(bad))}")
    _check_project_arg(project_id, args)
    token = str(args.get("concept") or args.get("name") or args.get("concept_id") or "").strip()
    if not token:
        raise TopologyQueryError("concept 不能为空")
    schema = _schema(db, project_id)
    classes = [c for c in (schema.get("classes") or []) if isinstance(c, dict)]
    relations = [o for o in (schema.get("object_properties") or []) if isinstance(o, dict)]
    ntok = token.casefold()
    class_matches = []
    for c in classes:
        label = str(c.get("label") or "")
        aliases = [str(a) for a in (c.get("aliases") or []) if isinstance(a, str)]
        if token == str(c.get("id") or "") or ntok in {label.casefold(), *[a.casefold() for a in aliases]}:
            class_matches.append(c)
    rel_matches = []
    for o in relations:
        label = str(o.get("label") or "")
        if ntok == label.casefold():
            rel_matches.append(o)
    if not class_matches and not rel_matches:
        # bounded substring fallback when unambiguous
        class_matches = [c for c in classes if ntok in str(c.get("label") or "").casefold()]
        rel_matches = [o for o in relations if ntok in str(o.get("label") or "").casefold()]
    if not class_matches and not rel_matches:
        raise TopologyQueryError(f"未找到概念: {token}", "not_found")
    snap = snapshot_id(db, project_id)
    if len(class_matches) == 1 and (not rel_matches or token == str(class_matches[0].get("label"))):
        c = class_matches[0]
        label = str(c.get("label") or "")
        inst_count = (db.query(func.count(Entity.id))
                      .filter(Entity.project_id == project_id, Entity.is_class_node.is_(False),
                              Entity.status.notin_(("rejected", "merged")),
                              Entity.class_label == label).scalar() or 0)
        rels_out = [
            {"label": o.get("label"), "domain": o.get("domain"), "range": o.get("range")}
            for o in relations if label in (str(o.get("domain") or ""), str(o.get("range") or ""))
        ]
        return {
            "found": True, "type": "class", "concept": label,
            "definition": c.get("definition") or "", "aliases": c.get("aliases") or [],
            "parents": c.get("parent_classes") or c.get("parent") or [],
            "properties": c.get("properties") or [],
            "relations": rels_out[:100], "counts": {"instances": int(inst_count), "relations": len(rels_out)},
            "snapshot_id": snap, "complete": True,
        }
    if len(rel_matches) == 1 and len(class_matches) == 0:
        o = rel_matches[0]
        label = str(o.get("label") or "")
        rel_count = (db.query(func.count(Relation.id))
                     .filter(Relation.project_id == project_id, Relation.predicate == label,
                             Relation.status != "rejected", Relation.is_class_edge.is_(False)).scalar() or 0)
        return {
            "found": True, "type": "relation", "concept": label,
            "definition": o.get("definition") or o.get("description") or "",
            "domains": o.get("domain"), "ranges": o.get("range"),
            "aliases": o.get("aliases") or [], "counts": {"relations": int(rel_count)},
            "snapshot_id": snap, "complete": True,
        }
    candidates = [{"label": c.get("label"), "type": "class", "definition": (c.get("definition") or "")[:160]}
                  for c in class_matches[:20]]
    candidates += [{"label": o.get("label"), "type": "relation",
                    "domain": o.get("domain"), "range": o.get("range")} for o in rel_matches[:20]]
    return {"found": False, "ambiguous": True, "query": token, "candidates": candidates,
            "snapshot_id": snap, "complete": False}


def resolve_objects(db: Session, project_id: int, args: dict) -> dict:
    allowed = {"query", "kind", "class_label", "limit", "cursor", "include_classes", "project_id"}
    bad = {k for k in (args or {}) if not str(k).startswith("_")} - allowed
    if bad:
        raise TopologyQueryError(f"不支持的参数: {', '.join(sorted(bad))}")
    _check_project_arg(project_id, args)
    query = str(args.get("query") or "").strip()
    if not query:
        raise TopologyQueryError("query 不能为空")
    limit = _limit(args.get("limit"), 20, 100)
    snap = snapshot_id(db, project_id)
    qh = query_hash("resolve_objects", args)
    off = decode_cursor(args["cursor"], user_id=args["_uid"], token_id=args["_tid"],
                        project_id=project_id, tool="resolve_objects", query_hash=qh,
                        snapshot_id=snap) if args.get("cursor") else 0
    base = db.query(Entity).filter(Entity.project_id == project_id,
                                   Entity.status.notin_(("rejected", "merged")))
    if not args.get("include_classes"):
        base = base.filter(Entity.is_class_node.is_(False))
    kind = str(args.get("kind") or args.get("class_label") or "").strip()
    if kind:
        base = base.filter(Entity.class_label == kind)
    tok = query.casefold()
    # Rank in SQL before pagination. A pre-sort cap can hide even an exact match.
    label = func.lower(Entity.label)
    aliases = func.lower(func.cast(Entity.aliases, String))
    exact = or_(label == tok, func.json_contains(aliases, func.json_quote(tok)) == 1)
    matched = base.filter(or_(
        label.contains(tok, autoescape=True),
        func.lower(Entity.label_normalized).contains(_norm(query), autoescape=True),
        aliases.contains(tok, autoescape=True),
    ))
    total, exact_count = matched.with_entities(
        func.count(Entity.id), func.count(case((exact, 1)))).one()
    rank = case((exact, 0), (label.startswith(tok, autoescape=True), 1), else_=2)
    page = matched.order_by(rank, label, Entity.id).offset(off).limit(limit).all()
    nxt = encode_cursor(user_id=args["_uid"], token_id=args["_tid"], project_id=project_id,
                        tool="resolve_objects", query_hash=qh, snapshot_id=snap, offset=off + len(page)) \
        if off + limit < total else None
    items = []
    for e in page:
        item = _entity_out(e)
        lab = str(e.label or "").casefold()
        aliases = [str(a).casefold() for a in (e.aliases or []) if isinstance(a, str)]
        item["match_basis"] = "exact" if (lab == tok or tok in aliases) else "prefix" if lab.startswith(tok) else "contains"
        items.append(item)
    return {
        "query": query, "kind": kind or None, "items": items, "total": total,
        "returned": len(items), "has_more": nxt is not None, "next_cursor": nxt,
        "ambiguous": exact_count > 1, "exact_count": exact_count,
        "snapshot_id": snap, "complete": nxt is None,
    }


def query_objects(db: Session, project_id: int, args: dict) -> dict:
    allowed = {"kind", "class_label", "label_contains", "properties", "include_classes",
               "include_properties", "limit", "cursor", "status", "project_id"}
    bad = {k for k in (args or {}) if not str(k).startswith("_")} - allowed
    if bad:
        raise TopologyQueryError(f"不支持的参数: {', '.join(sorted(bad))}")
    _check_project_arg(project_id, args)
    limit = _limit(args.get("limit"), 20, 100)
    snap = snapshot_id(db, project_id)
    qh = query_hash("query_objects", args)
    off = decode_cursor(args["cursor"], user_id=args["_uid"], token_id=args["_tid"],
                        project_id=project_id, tool="query_objects", query_hash=qh,
                        snapshot_id=snap) if args.get("cursor") else 0
    q = db.query(Entity).filter(Entity.project_id == project_id,
                                Entity.status.notin_(("rejected", "merged")))
    if not args.get("include_classes"):
        q = q.filter(Entity.is_class_node.is_(False))
    kind = str(args.get("kind") or args.get("class_label") or "").strip()
    if kind:
        q = q.filter(Entity.class_label == kind)
    if "status" in args:
        if args["status"] not in ("auto", "pending_review", "approved"):
            raise TopologyQueryError("不支持该对象状态")
        q = q.filter(Entity.status == args["status"])
    if args.get("label_contains"):
        q = q.filter(func.lower(Entity.label).contains(str(args["label_contains"]).lower(), autoescape=True))
    props = args.get("properties")
    if props is not None:
        if not isinstance(props, dict) or len(props) > 20:
            raise TopologyQueryError("properties 必须为不超过 20 个键值对的对象")
        for key, val in props.items():
            if not isinstance(key, str) or not key or len(key) > 64:
                raise TopologyQueryError("properties 字段名非法")
            if type(val) not in (bool, str, int, float):
                raise TopologyQueryError("属性值必须是字符串、数字或布尔值")
            path = "$." + json.dumps(key, ensure_ascii=False)
            q = q.filter(func.json_contains(Entity.props, json.dumps(val, ensure_ascii=False), path) == 1)
    total = q.count()
    rows = q.order_by(Entity.id.asc()).offset(off).limit(limit).all()
    nxt = encode_cursor(user_id=args["_uid"], token_id=args["_tid"], project_id=project_id,
                        tool="query_objects", query_hash=qh, snapshot_id=snap, offset=off + len(rows)) \
        if off + limit < total else None
    items = [_entity_out(e, include_properties=bool(args.get("include_properties"))) for e in rows]
    return {
        "items": items, "total": int(total), "returned": len(items),
        "has_more": nxt is not None, "next_cursor": nxt,
        "snapshot_id": snap, "complete": nxt is None,
    }


def _parse_ids(raw: Any, field: str) -> list[int]:
    if raw is None:
        return []
    if isinstance(raw, bool):
        raise TopologyQueryError(f"{field} 必须是整数数组")
    vals = raw if isinstance(raw, list) else ([raw] if not isinstance(raw, str) else re.split(r"[,，、;；\s]+", raw.strip()))
    out = []
    for value in vals:
        if value is None or value == "":
            continue
        if isinstance(value, bool):
            raise TopologyQueryError(f"{field} 必须是整数数组")
        if isinstance(value, int):
            out.append(value)
        elif isinstance(value, str) and value.strip().lstrip("#").isdigit():
            out.append(int(value.strip().lstrip("#")))
        else:
            raise TopologyQueryError(f"{field} 必须是整数数组")
    if len(out) != len(set(out)):
        raise TopologyQueryError(f"{field} 不能包含重复 ID")
    return out


def _predicate_label(db: Session, project_id: int, raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        raise TopologyQueryError("predicate_id 必须是字符串或整数")
    token = str(raw).strip()
    if not token:
        return None
    schema = _schema(db, project_id)
    for op in schema.get("object_properties") or []:
        if not isinstance(op, dict):
            continue
        if str(op.get("id") or "") == token or str(op.get("label") or "") == token:
            return str(op.get("label") or token)
    return token


def _structured_spec(db: Session, project_id: int, args: dict, resolved: list[Entity],
                     target: Entity | None, *, mode: str, resource_type: str,
                     target_types: list[str], predicate: str | None, predicate_id: Any,
                     direction: str, hops: int, budget_ms: int | None,
                     include_candidates: bool) -> dict:
    return {
        "schema_version": "topology.query.v1",
        "mode": mode,
        "anchor_ids": [int(e.id) for e in resolved],
        "target_ids": [int(target.id)] if target is not None else [],
        "target_types": list(target_types),
        "predicate": predicate,
        "predicate_id": str(predicate_id) if predicate_id is not None else None,
        "direction": direction,
        "hops": hops,
        "max_hops": hops,
        "budget_ms": budget_ms,
        "include_candidates": bool(include_candidates),
        "shared_condition": {"meeting_type": resource_type} if resource_type else None,
    }


def _contract_for_relationships(db: Session, project_id: int, args: dict) -> tuple[dict, Any]:
    from app.adapters.retrieval import QAResult, RetrievalQuery
    from app.adapters.graph_paths import project_path_index
    from app.services.graph_agent import SessionTools
    from app.services.topology_contract import build_topology_result

    mode = str(args.get("mode") or "neighbors").strip().lower()
    if mode not in ("shared", "paths", "neighbors", "related"):
        raise TopologyQueryError("mode 仅支持 shared|paths|neighbors|related")
    if args.get("anchors") is not None and args.get("anchor") is not None:
        raise TopologyQueryError("anchor 和 anchors 不能同时使用")
    if args.get("anchor_ids") is not None and (args.get("anchor") is not None or args.get("anchors") is not None):
        raise TopologyQueryError("anchor_ids 不能与 anchor/anchors 同时使用")
    if args.get("target_ids") is not None and args.get("target") is not None:
        raise TopologyQueryError("target_ids 不能与 target 同时使用")
    raw_anchor_ids = _parse_ids(args.get("anchor_ids"), "anchor_ids") if args.get("anchor_ids") is not None else []
    raw_target_ids = _parse_ids(args.get("target_ids"), "target_ids") if args.get("target_ids") is not None else []
    if raw_anchor_ids:
        anchor_names = raw_anchor_ids
    else:
        anchor_names = args.get("anchors") or ([args["anchor"]] if args.get("anchor") is not None else [])
    if isinstance(anchor_names, (str, int)):
        anchor_names = [anchor_names]
    if not isinstance(anchor_names, list) or not anchor_names or len(anchor_names) > 6:
        raise TopologyQueryError("anchor/anchor_ids 需提供 1 至 6 个对象")
    resolved: list[Entity] = []
    for name in anchor_names:
        hit, group = _resolve_anchor(db, project_id, name)
        if hit is None:
            if group:
                return {
                    "schema_version": "topology.v1", "status": "ambiguous",
                    "candidates": [{"id": e.id, "label": e.label, "class_label": e.class_label,
                                    "uri": e.uri} for e in group[:12]],
                    "message": f"对象「{name}」存在多个候选，请先用 resolve_objects 消歧",
                    "scope": {"mode": mode, "anchor_ids": raw_anchor_ids or [str(x) for x in anchor_names]},
                }, None
            raise TopologyQueryError(f"未找到对象: {name}", "not_found")
        if hit not in resolved:
            resolved.append(hit)
    if len(resolved) != len(anchor_names):
        raise TopologyQueryError("锚点不能重复")
    target = None
    target_names = raw_target_ids if raw_target_ids else ([args.get("target")] if args.get("target") is not None else [])
    if raw_target_ids:
        if len(raw_target_ids) > 1 and mode != "paths":
            raise TopologyQueryError("target_ids 当前仅支持 paths 或单个共享目标")
        target_names = raw_target_ids[:1]
    elif args.get("target") is not None:
        target_names = [args.get("target")]
    else:
        target_names = []
    if target_names:
        target, group = _resolve_anchor(db, project_id, target_names[0])
        if target is None:
            if group and len(group) > 1:
                return {
                    "schema_version": "topology.v1", "status": "ambiguous",
                    "candidates": [{"id": e.id, "label": e.label, "class_label": e.class_label,
                                    "uri": e.uri} for e in group[:12]],
                    "message": f"目标「{target_names[0]}」存在多个候选，请先 resolve_objects 消歧",
                    "scope": {"mode": mode, "anchor_ids": [e.id for e in resolved]},
                }, None
            raise TopologyQueryError(f"未找到目标对象: {target_names[0]}", "not_found")
    if len(resolved) > 1:
        if target or mode not in ("shared", "paths") or (mode == "paths" and len(resolved) != 2):
            raise TopologyQueryError("请提供单一起点和目标，或使用 shared 查询多个起点")
        if len(resolved) == 2:
            target = resolved.pop()
    elif mode == "paths" and target is None and len(raw_target_ids) == 2:
        # anchor_ids + target_ids both empty is rejected above; target_ids two ids
        # with a single anchor is ambiguous, so require an explicit target.
        raise TopologyQueryError("paths 模式需要 target/target_ids")
    if target in resolved:
        raise TopologyQueryError("两端必须是不同节点")
    hops = args.get("max_hops", args.get("hops", 6))
    if type(hops) is not int or not 1 <= hops <= MAX_HOPS:
        raise TopologyQueryError(f"max_hops 必须是 1 至 {MAX_HOPS} 的整数")
    directive = str(args.get("direction") or "both").lower()
    if directive not in ("in", "out", "both"):
        raise TopologyQueryError("direction 仅支持 in|out|both")
    budget_ms = args.get("budget_ms")
    if budget_ms is not None:
        if type(budget_ms) is not int or not 1 <= budget_ms <= 120000:
            raise TopologyQueryError("budget_ms 必须是 1 至 120000 的整数")
    raw_types = args.get("target_types")
    target_types: list[str] = []
    if raw_types is not None:
        if isinstance(raw_types, str):
            raw_types = [raw_types]
        if not isinstance(raw_types, list) or any(not isinstance(x, str) or not x.strip() for x in raw_types):
            raise TopologyQueryError("target_types 必须是字符串数组")
        target_types = [x.strip() for x in raw_types]
    if args.get("target_type"):
        target_types.append(str(args["target_type"]).strip())
    target_types = list(dict.fromkeys(x for x in target_types if x))
    cond = args.get("shared_condition")
    resource_type = str(args.get("resource_type") or "").strip()
    if cond is not None:
        if isinstance(cond, dict):
            resource_type = str(cond.get("meeting_type") or cond.get("type") or cond.get("meeting") or resource_type).strip()
        elif isinstance(cond, str):
            resource_type = cond.strip() or resource_type
        else:
            raise TopologyQueryError("shared_condition 必须是字符串或对象")
    predicate_id = args.get("predicate_id")
    predicate = _predicate_label(db, project_id, predicate_id) if predicate_id is not None else str(args.get("predicate") or "").strip() or None
    if args.get("predicate") and predicate_id is not None and predicate != str(args.get("predicate")):
        raise TopologyQueryError("predicate 与 predicate_id 不一致")
    if predicate and mode not in ("neighbors", "shared", "related"):
        raise TopologyQueryError("predicate 仅适用于 neighbors/shared/related")
    if target and mode in ("neighbors", "related"):
        raise TopologyQueryError("当前模式不支持 target，请使用 paths 或 shared")
    spec = _structured_spec(
        db, project_id, args, resolved, target, mode=mode, resource_type=resource_type,
        target_types=target_types, predicate=predicate, predicate_id=predicate_id,
        direction=directive, hops=hops, budget_ms=budget_ms,
        include_candidates=bool(args.get("include_candidates", True)),
    )
    q = RetrievalQuery(project_id=project_id, question=str(args.get("question") or ""),
                       max_expansion_hops=hops, use_inferred=False,
                       include_candidates=bool(args.get("include_candidates", True)),
                       structured_spec=spec)
    graph = project_path_index(db, q, required=True)
    if graph is None or not graph.nodes:
        raise TopologyQueryError("项目图谱为空或不可用", "not_found")
    missing = [e.id for e in resolved + ([target] if target else []) if e.id not in graph.nodes]
    if missing:
        raise TopologyQueryError("对象未进入可查询图谱（缺少有效证据）", "not_found")
    state = SessionTools(graph, q, [], db=db)
    for e in resolved + ([target] if target else []):
        state.node_row(e.id)
    if mode == "shared":
        if len(resolved) >= 3:
            tool_args = {"sources": ",".join(str(e.id) for e in resolved), "direction": directive}
            if resource_type:
                tool_args["meeting"] = resource_type
            if predicate:
                tool_args["predicate"] = predicate
            tool = "multi_common"
        else:
            tool_args = {"source": resolved[0].id, "direction": directive}
            if target is not None:
                tool_args["target"] = target.id
            if len(target_types) == 1:
                tool_args["kind"] = target_types[0]
            if resource_type:
                tool_args["meeting"] = resource_type
            if predicate:
                tool_args["predicate"] = predicate
            tool = "common"
    elif mode == "paths":
        if target is None:
            raise TopologyQueryError("paths 模式需要 target")
        tool, tool_args = "paths", {"source": resolved[0].id, "target": target.id, "hops": hops}
        if predicate:
            tool_args["predicate"] = predicate
    elif mode == "neighbors":
        tool_args = {"source": resolved[0].id, "direction": directive}
        if predicate:
            tool_args["predicate"] = predicate
        if len(target_types) == 1:
            tool_args["kind"] = target_types[0]
        tool = "neighbors"
    else:
        tool_args = {"source": resolved[0].id, "hops": hops}
        if len(target_types) == 1:
            tool_args["kind"] = target_types[0]
        if predicate:
            tool_args["predicate"] = predicate
        tool = "related"
    try:
        obs = state.execute(tool, tool_args)
    except ValueError as exc:
        raise TopologyQueryError(str(exc)) from exc
    trace = [{"stage": tool, "tool": tool, "state": "done", "count": obs.count}]
    qaresult = QAResult(answer="", sources=list(obs.sources), retrieval_trace=trace)
    contract = build_topology_result(qaresult, question="", query=q, spec=spec,
                                     snapshot_id=snapshot_id(db, project_id))
    contract["query"] = str(args.get("question") or "")
    return contract, obs


def query_relationships(db: Session, project_id: int, args: dict) -> dict:
    allowed = {"anchor", "anchors", "anchor_ids", "target", "target_ids", "mode",
               "resource_type", "target_type", "target_types", "direction", "predicate",
               "predicate_id", "shared_condition", "hops", "max_hops", "budget_ms",
               "limit", "cursor", "include_candidates", "question", "project_id"}
    bad = {k for k in (args or {}) if not str(k).startswith("_")} - allowed
    if bad:
        raise TopologyQueryError(f"不支持的参数: {', '.join(sorted(bad))}")
    _check_project_arg(project_id, args)
    limit = _limit(args.get("limit"), 20, 100)
    t_sql = time.perf_counter()
    snap = snapshot_id(db, project_id)
    sql_ms = round((time.perf_counter() - t_sql) * 1000, 2)
    qh = query_hash("query_relationships", args)
    off = decode_cursor(args["cursor"], user_id=args["_uid"], token_id=args["_tid"],
                        project_id=project_id, tool="query_relationships", query_hash=qh,
                        snapshot_id=snap) if args.get("cursor") else 0
    t_trav = time.perf_counter()
    contract, obs = _contract_for_relationships(db, project_id, args)
    traverse_ms = round((time.perf_counter() - t_trav) * 1000, 2)
    timings = {"sql_ms": sql_ms, "traverse_ms": traverse_ms,
               "total_ms": round((time.perf_counter() - t_sql) * 1000, 2)}
    logger.debug("[topology-timing] tool=query_relationships project=%s sql_ms=%s traverse_ms=%s total_ms=%s",
                 project_id, sql_ms, traverse_ms, timings["total_ms"])
    scope = {
        **(contract.get("scope") or {}),
        "max_hops": args.get("max_hops", args.get("hops", 6)),
        "mode": str(args.get("mode") or "neighbors").lower(),
        "direction": str(args.get("direction") or "both").lower(),
    }
    if obs is None:
        return {
            **contract, "snapshot_id": snap, "scope": scope, "complete": False,
            "routes_complete": False, "next_cursor": None, "has_more": False,
            "returned": 0, "targets_total": len(contract.get("targets") or []),
            "targets_listed": len(contract.get("targets") or []),
            "routes_total": 0, "routes_returned": 0,
            "coverage": {"targets_total": len(contract.get("targets") or []),
                         "targets_listed": len(contract.get("targets") or []),
                         "routes_total": 0, "routes_returned": 0,
                         "complete": False, "truncated_reason": contract.get("truncated_reason")},
            "timings": timings,
        }
    routes = sorted(list(contract.get("routes") or []), key=_route_sort_key)
    if off > len(routes):
        raise CursorError("游标位置超出当前结果范围，请重新查询")
    page = routes[off:off + limit]
    nxt = encode_cursor(user_id=args["_uid"], token_id=args["_tid"], project_id=project_id,
                        tool="query_relationships", query_hash=qh, snapshot_id=snap,
                        offset=off + len(page)) if off + limit < len(routes) else None
    targets = contract.get("targets") or []
    target_ids = contract.get("target_ids") or []
    total = int(contract.get("total", 0) or 0)
    complete = bool(contract.get("complete")) and nxt is None
    routes_complete = bool(contract.get("routes_complete")) and nxt is None
    coverage = {
        "targets_total": total,
        "targets_listed": len(targets),
        "target_ids_listed": sum(1 for x in target_ids if x),
        "routes_total": len(routes),
        "routes_returned": len(page),
        "route_semantics": "representative_per_target",
        "complete": complete,
        "routes_complete": routes_complete,
        "truncated_reason": contract.get("truncated_reason") or ("page_incomplete" if nxt else None),
    }
    return {
        "schema_version": contract.get("schema_version"),
        "snapshot_id": snap,
        "status": contract.get("status"),
        "intent": contract.get("intent"),
        "scope": scope,
        "targets": targets,
        "target_ids": target_ids,
        "total": total,
        "targets_total": total,
        "targets_listed": len(targets),
        "items": page,
        "routes": page,
        "routes_total": len(routes),
        "routes_returned": len(page),
        "returned": len(page),
        "has_more": nxt is not None,
        "next_cursor": nxt,
        "complete": complete,
        "routes_complete": routes_complete,
        "truncated_reason": contract.get("truncated_reason"),
        "inferences": contract.get("inferences") or [],
        "query": contract.get("query"),
        "trace_id": contract.get("trace_id"),
        "evidence_refs": list(range(1, len(obs.sources) + 1)),
        "coverage": coverage,
        "timings": {**timings, "total_ms": round((time.perf_counter() - t_sql) * 1000, 2)},
    }


def get_evidence(db: Session, project_id: int, args: dict) -> dict:
    allowed = {"source_document_id", "chunk_index", "char_start", "char_end",
               "object_id", "uri", "label", "relation_id", "limit", "cursor", "max_chars",
               "project_id"}
    bad = {k for k in (args or {}) if not str(k).startswith("_")} - allowed
    if bad:
        raise TopologyQueryError(f"不支持的参数: {', '.join(sorted(bad))}")
    _check_project_arg(project_id, args)
    limit = _limit(args.get("limit"), 20, 50)
    try:
        max_chars = max(80, min(2000, int(args.get("max_chars") or 800)))
    except (TypeError, ValueError):
        raise TopologyQueryError("max_chars 必须为整数")
    snap = snapshot_id(db, project_id)
    qh = query_hash("get_evidence", args)
    off = decode_cursor(args["cursor"], user_id=args["_uid"], token_id=args["_tid"],
                        project_id=project_id, tool="get_evidence", query_hash=qh,
                        snapshot_id=snap) if args.get("cursor") else 0
    active = {int(i): str(n) for i, n in db.query(UploadedDocument.id, UploadedDocument.filename)
              .filter(UploadedDocument.project_id == project_id,
                      UploadedDocument.deleted_at.is_(None)).all()}

    def excerpt(text: str, start: int | None = None, end: int | None = None):
        raw = str(text or "")
        if start is not None or end is not None:
            if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(raw):
                raise TopologyQueryError("请提供切片内有效的 char_start 和 char_end")
            raw = raw[start:end]
        clipped = raw[:max_chars]
        return clipped, len(raw) > len(clipped), len(raw)

    if args.get("source_document_id") is not None or args.get("chunk_index") is not None:
        try:
            doc_id = int(args.get("source_document_id"))
            chunk_idx = int(args.get("chunk_index"))
        except (TypeError, ValueError):
            raise TopologyQueryError("source_document_id 与 chunk_index 必须为整数")
        if doc_id not in active:
            raise TopologyQueryError("文档不存在或不在当前项目/权限范围", "not_found")
        chunk = (db.query(DocumentChunk)
                 .filter(DocumentChunk.document_id == doc_id, DocumentChunk.chunk_index == chunk_idx)
                 .first())
        if chunk is None:
            raise TopologyQueryError("切片不存在", "not_found")
        text, truncated, raw_len = excerpt(chunk.text, args.get("char_start"), args.get("char_end"))
        return {
            "items": [{
                "source_document_id": doc_id, "file": active[doc_id], "chunk_index": chunk_idx,
                "quote": text, "truncated": truncated, "full_length": raw_len,
                "char_start": args.get("char_start"), "char_end": args.get("char_end"),
                "ref_id": f"doc:{doc_id}:chunk:{chunk_idx}",
            }],
            "total": 1, "returned": 1, "has_more": False, "next_cursor": None,
            "snapshot_id": snap, "complete": True,
        }
    target_type, target_id = "entity", None
    if args.get("relation_id") is not None:
        try:
            rid = int(args.get("relation_id"))
        except (TypeError, ValueError):
            raise TopologyQueryError("relation_id 必须为整数")
        row = (db.query(Relation.id).filter(Relation.project_id == project_id,
                                            Relation.id == rid, Relation.status != "rejected").first())
        if row is None:
            raise TopologyQueryError("关系不存在", "not_found")
        target_type, target_id = "relation", rid
    else:
        ident = args.get("object_id", args.get("uri", args.get("label")))
        if ident is None:
            raise TopologyQueryError("需要提供 object_id/uri/label 或 source_document_id+chunk_index")
        ent, _group = _resolve_anchor(db, project_id, ident)
        if ent is None and _group:
            raise TopologyQueryError("对象存在多个候选，请先解析并指定 object_id", "ambiguous")
        if ent is None:
            raise TopologyQueryError("对象不存在", "not_found")
        target_id = ent.id
    rows = (db.query(ProvenanceRecord)
            .filter(ProvenanceRecord.project_id == project_id,
                    ProvenanceRecord.target_type == target_type,
                    ProvenanceRecord.target_id == target_id)
            .order_by(ProvenanceRecord.id.asc()).all())
    items = []
    chunks_cache: dict[tuple[int, int], Any] = {}
    for p in rows:
        if p.source_document_id not in active:
            continue
        quote = str(p.evidence_text or "")
        if not quote and p.chunk_index is not None:
            key = (p.source_document_id, p.chunk_index)
            if key not in chunks_cache:
                chunks_cache[key] = (db.query(DocumentChunk.text)
                                     .filter(DocumentChunk.document_id == p.source_document_id,
                                             DocumentChunk.chunk_index == p.chunk_index).scalar())
            quote = str(chunks_cache[key] or "")
        text, truncated, raw_len = excerpt(quote)
        if not text:
            continue
        items.append({
            "ref_id": f"prov:{p.id}", "target_type": target_type, "target_id": target_id,
            "source_document_id": p.source_document_id, "file": active[p.source_document_id],
            "chunk_index": p.chunk_index, "evidence_text": text, "quote": text,
            "truncated": truncated, "full_length": raw_len,
            "char_start": p.char_start, "char_end": p.char_end,
            "locator": p.locator, "extraction_method": p.extraction_method,
        })
    total = len(items)
    page = items[off:off + limit]
    nxt = encode_cursor(user_id=args["_uid"], token_id=args["_tid"], project_id=project_id,
                        tool="get_evidence", query_hash=qh, snapshot_id=snap,
                        offset=off + len(page)) if off + limit < total else None
    return {
        "target_type": target_type, "target_id": target_id,
        "items": page, "total": total, "returned": len(page),
        "has_more": nxt is not None, "next_cursor": nxt,
        "snapshot_id": snap, "complete": nxt is None,
    }


def explain_result(db: Session, project_id: int, args: dict) -> dict:
    allowed = {"history_id", "trace_id", "rule_id", "project_id"}
    bad = {k for k in (args or {}) if not str(k).startswith("_")} - allowed
    if bad:
        raise TopologyQueryError(f"不支持的参数: {', '.join(sorted(bad))}")
    _check_project_arg(project_id, args)
    uid = int(args.get("_uid", 0))
    if args.get("rule_id") is not None:
        try:
            rid = int(args["rule_id"])
        except (TypeError, ValueError):
            raise TopologyQueryError("rule_id 必须为整数")
        rule = (db.query(OntologyRule)
                .filter(OntologyRule.project_id == project_id, OntologyRule.id == rid).first())
        if rule is None:
            raise TopologyQueryError("规则不存在", "not_found")
        from app.services.rule_scope import rule_label

        return {
            "schema_version": "topology.v1", "status": "ok", "type": "rule",
            "rule_id": rule.id, "rule": rule_label(rule.name), "enabled": bool(rule.enabled),
            "if_subject_class": rule.if_subject_class, "if_predicate": rule.if_predicate,
            "if_object_class": rule.if_object_class, "then_predicate": rule.then_predicate,
            "boundaries": {"rule_scope": "仅对同一项目当前启用规则生效；不改变原始事实"},
            "snapshot_id": snapshot_id(db, project_id), "complete": True,
        }
    row = None
    if args.get("history_id") is not None:
        try:
            hid = int(args["history_id"])
        except (TypeError, ValueError):
            raise TopologyQueryError("history_id 必须为整数")
        row = (db.query(QaHistory)
               .filter(QaHistory.id == hid, QaHistory.project_id == project_id, QaHistory.user_id == uid).first())
    elif args.get("trace_id"):
        tid = str(args["trace_id"])
        rows = (db.query(QaHistory)
                .filter(QaHistory.project_id == project_id,
                        QaHistory.user_id == uid,
                        func.json_unquote(func.json_extract(QaHistory.retrieval_trace,
                                                            "$[0].diagnostics.request_id")) == tid)
                .order_by(QaHistory.id.desc()).limit(5).all())
        if not rows:
            rows = (db.query(QaHistory)
                    .filter(QaHistory.project_id == project_id, QaHistory.user_id == uid)
                    .order_by(QaHistory.id.desc()).limit(500).all())
            rows = [r for r in rows if isinstance(r.retrieval_trace, list) and r.retrieval_trace
                    and isinstance(r.retrieval_trace[0], dict)
                    and str((r.retrieval_trace[0].get("diagnostics") or {}).get("request_id")) == tid]
        row = rows[0] if rows else None
    else:
        raise TopologyQueryError("需要提供 history_id、trace_id 或 rule_id")
    if row is None:
        raise TopologyQueryError("结果不存在或无权访问", "not_found")
    if row.user_id is None or int(row.user_id) != uid:
        # Do not reveal whether another user's result exists.
        raise TopologyQueryError("结果不存在或无权访问", "not_found")
    from app.services.topology_contract import CONTRACT_VERSION, build_topology_result
    from app.adapters.retrieval import QAResult, RetrievedSource

    stored = getattr(row, "result", None)
    if isinstance(stored, dict) and stored.get("schema_version") == CONTRACT_VERSION:
        contract = stored
    else:
        try:
            srcs = [RetrievedSource.model_validate(s) for s in (row.sources or [])
                    if isinstance(s, dict)]
        except Exception:  # noqa: BLE001
            srcs = []
        replay = QAResult(answer=row.answer or "", sources=srcs,
                          retrieval_trace=row.retrieval_trace or [],
                          failed=row.status == "failed", model=row.model,
                          latency_ms=int(row.latency_ms or 0),
                          confidence=float(row.confidence or 0))
        contract = build_topology_result(replay, question=row.question or "",
                                         snapshot_id=f"history-{project_id}")
    trace = []
    for step in (row.retrieval_trace or []):
        if not isinstance(step, dict):
            continue
        clean = {k: step.get(k) for k in ("stage", "what", "state", "tool", "count",
                                          "refs", "rows", "elapsed_ms", "origin", "quality")
                 if k in step}
        if isinstance(step.get("diagnostics"), dict):
            d = step["diagnostics"]
            clean["diagnostics"] = {k: d.get(k) for k in
                                    ("request_id", "graph_generation", "status", "elapsed_ms",
                                     "tool_ms", "source_count") if k in d}
        trace.append(clean)
    current_snap = snapshot_id(db, project_id)
    stored_snap = contract.get("snapshot_id")
    return {
        "schema_version": CONTRACT_VERSION,
        "history_id": row.id, "question": row.question, "status": row.status,
        "quality": contract.get("quality"), "snapshot_id": contract.get("snapshot_id"),
        "result_status": contract.get("status"), "intent": contract.get("intent"),
        "scope": contract.get("scope"), "targets": contract.get("targets") or [],
        "total": contract.get("total", 0), "complete": bool(contract.get("complete")),
        "routes_complete": bool(contract.get("routes_complete")),
        "truncated_reason": contract.get("truncated_reason"),
        "evidence_count": contract.get("evidence_count", 0),
        "trace_id": contract.get("trace_id"),
        "inferences": contract.get("inferences") or [],
        "boundaries": {
            "status": contract.get("status"),
            "complete": bool(contract.get("complete")),
            "routes_complete": bool(contract.get("routes_complete")),
            "truncated_reason": contract.get("truncated_reason"),
            "scope": contract.get("scope"),
            "note": "解释仅基于本轮可见证据与工具轨迹；不包含模型私有推理过程。",
        },
        "trace": trace,
        "result": contract,
        "snapshot_id_current": current_snap,
        "snapshot_changed": bool(stored_snap and stored_snap != current_snap),
        "is_historical": bool(stored_snap and stored_snap != current_snap),
        "requires_requery": bool(stored_snap and stored_snap != current_snap),
    }


TOOL_IMPL = {
    "describe_concept": describe_concept,
    "resolve_objects": resolve_objects,
    "query_objects": query_objects,
    "query_relationships": query_relationships,
    "get_evidence": get_evidence,
    "explain_result": explain_result,
}


def call_tool(name: str, db: Session, project_id: int, args: dict | None = None, *,
              user_id: int, token_id: int) -> dict:
    fn = TOOL_IMPL.get(name)
    if fn is None:
        raise TopologyQueryError(f"未知工具: {name}")
    if args is not None and not isinstance(args, dict):
        raise TopologyQueryError("参数必须为对象")
    clean = dict(args or {})
    if any(str(k).startswith("_") for k in clean):
        raise TopologyQueryError("不支持内部参数")
    for field in ("limit", "max_chars", "project_id", "hops", "max_hops"):
        if field in clean and type(clean[field]) is not int:
            raise TopologyQueryError(f"{field} 必须为整数")
    for field in ("include_classes", "include_properties", "include_candidates"):
        if field in clean and type(clean[field]) is not bool:
            raise TopologyQueryError(f"{field} 必须为布尔值")
    clean["_uid"] = int(user_id)
    clean["_tid"] = int(token_id)
    return fn(db, project_id, clean)


def fit_page(payload: dict, *, tool: str, args: dict, project_id: int,
             user_id: int, token_id: int, budget: int, rpc_envelope: dict | None = None) -> dict:
    """Preserve the original query digest and advance only by records actually sent."""
    items_key = "items" if isinstance(payload.get("items"), list) and payload.get("items") else (
        "routes" if isinstance(payload.get("routes"), list) and payload.get("routes") else None)
    if not items_key or not payload.get("snapshot_id"):
        return payload
    items = payload[items_key]

    overhead = len(json.dumps(rpc_envelope, ensure_ascii=False).encode()) - 2 if rpc_envelope else 0

    def fits(page):
        content = json.dumps(page, ensure_ascii=False, default=str)
        if rpc_envelope:
            # MCP embeds the page as an escaped string in content[0].text.
            content = json.dumps(content, ensure_ascii=False)
        return overhead + len(content.encode()) <= budget

    if fits(payload):
        return payload
    binding = dict(user_id=user_id, token_id=token_id, project_id=project_id,
                   tool=tool, query_hash=query_hash(tool, args), snapshot_id=payload["snapshot_id"])
    start = decode_cursor(args["cursor"], **binding) if args.get("cursor") else 0

    def page(rows):
        more = len(rows) < len(items) or bool(payload.get("has_more"))
        reason = payload.get("truncated_reason") or "response_size"
        data = dict(payload, **{items_key: rows}, returned=len(rows), has_more=more, complete=False,
                    next_cursor=encode_cursor(offset=start + len(rows), **binding) if more else None,
                    truncated=True, truncated_reason=reason)
        if isinstance(payload.get("items"), list) and payload.get("items") is items:
            data["items"] = rows
        if isinstance(payload.get("routes"), list) and payload.get("routes") is items:
            data["routes"] = rows
        if "routes" in data:
            data["routes_complete"] = False
            data["routes_returned"] = len(data["routes"]) if isinstance(data["routes"], list) else 0
        cov = data.get("coverage")
        if isinstance(cov, dict):
            data["coverage"] = {
                **cov, "complete": False, "routes_complete": False,
                "truncated_reason": reason,
                "routes_returned": len(data.get("routes") or []) if isinstance(data.get("routes"), list) else cov.get("routes_returned"),
            }
        return data

    lo, hi = 0, len(items) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(page(items[:mid])):
            lo = mid
        else:
            hi = mid - 1
    if lo:
        return page(items[:lo])
    first = items[0]
    summary = {k: first[k] for k in (
        "id", "ref_id", "target_id", "source_document_id", "chunk_index",
        "label", "kind", "class_label", "quote", "evidence_text", "file",
        "target", "via", "refs",
    ) if isinstance(first, dict) and k in first}
    if summary:
        short = page([{**summary, "truncated": True}])
        if fits(short):
            return short
        # One record still exceeds the budget: keep its stable locator and trim
        # long text fields progressively instead of failing the whole page.
        minimal = {k: summary[k] for k in (
            "id", "ref_id", "target_id", "source_document_id", "chunk_index", "file",
        ) if k in summary}
        for qlen in (120, 60, 30, 10, 0):
            trimmed = dict(minimal)
            for field in ("quote", "evidence_text", "label", "file"):
                if isinstance(summary.get(field), str) and summary[field]:
                    value = summary[field]
                    trimmed[field] = value[:qlen] if field in ("quote", "evidence_text") else value[:80]
            trimmed["truncated"] = True
            candidate = page([trimmed])
            if fits(candidate):
                return candidate
        for candidate_item in ({k: summary[k] for k in ("id", "ref_id", "target_id",
                                                        "source_document_id", "chunk_index")
                                if k in summary}, {}):
            if not candidate_item:
                continue
            candidate = page([{**candidate_item, "truncated": True}])
            if fits(candidate):
                return candidate
    raise TopologyQueryError("单条记录或公共元数据超限，请缩小查询范围", "response_too_large")
