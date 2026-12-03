# app/services/mapping_templates.py - 表头签名结构映射模板（M3，2026-11-30）
# qOntology 映射模板的对应物：把 schema 阶段"每签名一次 LLM 决策"沉淀为可复用资产。
# 命中条件：signature_hash 相同 + 指纹兼容（列数一致、样例值 token 重叠）→ 零 LLM。
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Iterable, Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.adapters.structure_expand import _norm_signature, parse_md_tables
from app.infrastructure.database import MappingTemplate, Project

logger = logging.getLogger(__name__)

__all__ = [
    "signature_of",
    "build_profiles",
    "load_seed_maps",
    "save_maps",
    "bump_hits",
    "list_templates",
]

_MAX_TOKENS = 12
_TOKEN_CHARS = 16


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def signature_of(hdr: str) -> tuple[str, str]:
    """(归一签名, sha256) —— 入参可以是 meta 表头或 "|" 连接的表头串。"""
    sig = _norm_signature(hdr)
    return sig, _sha(sig)


def build_profiles(prepared: Iterable) -> dict[str, dict]:
    """从切片集合构建 {signature_hash: profile}。

    profile = {signature, signature_hash, column_count, sample_tokens[]}
    sample_tokens 取前 3 行每列非空值的前 16 字符（归一化后去重，上限 12）。
    """
    profiles: dict[str, dict] = {}
    for _idx, text, _doc, hdr in prepared or []:
        chunks_tables = parse_md_tables(text or "")
        header_hint = _norm_signature(hdr) if hdr else ""
        for header, rows in chunks_tables:
            sig = _norm_signature("|".join(header)) or header_hint
            if not sig:
                continue
            _sig, sig_hash = signature_of(sig)
            prof = profiles.get(sig_hash)
            if prof is None:
                prof = {"signature": sig, "signature_hash": sig_hash,
                        "column_count": len(header), "sample_tokens": []}
                profiles[sig_hash] = prof
            tokens = prof["sample_tokens"]
            if len(tokens) < _MAX_TOKENS:
                for row in (rows or [])[:3]:
                    for cell in row:
                        val = str(cell or "").strip()
                        if not val or len(val) > _TOKEN_CHARS:
                            continue
                        if val not in tokens:
                            tokens.append(val)
                        if len(tokens) >= _MAX_TOKENS:
                            break
                    if len(tokens) >= _MAX_TOKENS:
                        break
    return profiles


def _fingerprint(profile: dict) -> tuple[dict, str]:
    fp = {
        "column_count": int(profile.get("column_count") or 0),
        "sample_tokens": sorted(profile.get("sample_tokens") or [])[:_MAX_TOKENS],
    }
    return fp, _sha(json.dumps(fp, ensure_ascii=False, sort_keys=True))


def _compatible(tpl_fp: Optional[dict], profile: dict) -> bool:
    """列数一致 + 样例 token Jaccard ≥ 0.25（无 token 时只比列数）。"""
    if not isinstance(tpl_fp, dict):
        return False
    if int(tpl_fp.get("column_count") or -1) != int(profile.get("column_count") or -2):
        return False
    old = {str(x) for x in (tpl_fp.get("sample_tokens") or [])}
    new = {str(x) for x in (profile.get("sample_tokens") or [])}
    if not old or not new:
        return True
    inter = len(old & new)
    union = len(old | new)
    return union > 0 and (inter / union) >= 0.25


def load_seed_maps(db: Session, project: Project,
                   prepared: Iterable) -> tuple[list[dict], list[int]]:
    """按当前切片的表头签名加载 active 模板 → structure_maps 形态。

    返回 (maps, template_ids)；maps 里带 _template_id / _template_hit 标记，
    供 generate_structure_maps(existing_maps=...) 直接跳过这些签名的 LLM 决策。
    """
    profiles = build_profiles(prepared)
    if not profiles:
        return [], []
    domain_id = getattr(project, "domain_id", None)
    scopes = [MappingTemplate.scope == "global"]
    scopes.append((MappingTemplate.scope == "project")
                  & (MappingTemplate.project_id == project.id))
    if domain_id:
        scopes.append((MappingTemplate.scope == "domain")
                      & (MappingTemplate.domain_id == domain_id))
    rows = (db.query(MappingTemplate)
            .filter(MappingTemplate.status == "active", or_(*scopes))
            .order_by(MappingTemplate.hit_count.desc(), MappingTemplate.id.desc())
            .limit(200).all())
    if not rows:
        return [], []
    maps: list[dict] = []
    hit_ids: list[int] = []
    used_sigs: set[str] = set()
    for prof in profiles.values():
        for tpl in rows:
            if tpl.signature_hash != prof["signature_hash"]:
                continue
            if tpl.signature_hash in used_sigs:
                continue
            if not _compatible(tpl.fingerprint, prof):
                continue
            try:
                columns = json.loads(tpl.columns) if isinstance(tpl.columns, str) else tpl.columns
            except Exception:  # noqa: BLE001
                columns = []
            if not isinstance(columns, list):
                continue
            maps.append({
                "signature": tpl.signature,
                "subject_class": tpl.subject_class,
                "key_column": tpl.key_column or "",
                "columns": columns,
                "_template_id": tpl.id,
                "_template_hit": True,
            })
            hit_ids.append(tpl.id)
            used_sigs.add(tpl.signature_hash)
            break
    if maps:
        logger.info("[mapping_templates] 命中 %s 套模板（零 LLM）: %s",
                    len(maps), [m["signature"][:30] for m in maps])
    return maps, hit_ids


def save_maps(db: Session, project: Project, maps: Iterable[dict],
              prepared: Iterable, created_by: int | None = None) -> dict:
    """把本次 LLM 生成的映射沉淀为项目级模板（已存在的跳过）。

    项目内自洽风险低：仅当 subject_class/columns 结构完整时直接 active；
    结构不完整（缺 subject_class 或 columns 非 list）不落库。
    """
    profiles = build_profiles(prepared)
    by_sig = {p["signature"]: p for p in profiles.values()}
    created = activated = skipped = 0
    for m in maps or []:
        sig = str(m.get("signature") or "").strip()
        subject = str(m.get("subject_class") or "").strip()
        columns = m.get("columns")
        if not sig or not subject or not isinstance(columns, list) or not columns:
            skipped += 1
            continue
        if m.get("_template_hit"):
            continue
        _sig, sig_hash = signature_of(sig)
        prof = by_sig.get(sig) or {
            "signature": sig, "signature_hash": sig_hash,
            "column_count": len(columns), "sample_tokens": [],
        }
        fp, fp_hash = _fingerprint(prof)
        exists = (db.query(MappingTemplate.id)
                  .filter(MappingTemplate.scope == "project",
                          MappingTemplate.project_id == project.id,
                          MappingTemplate.signature_hash == sig_hash)
                  .first())
        if exists:
            skipped += 1
            continue
        db.add(MappingTemplate(
            scope="project",
            project_id=project.id,
            domain_id=getattr(project, "domain_id", None),
            signature=sig[:1024],
            signature_hash=sig_hash,
            fingerprint=fp,
            fingerprint_hash=fp_hash,
            subject_class=subject[:128],
            key_column=(str(m.get("key_column") or "")[:128] or None),
            columns=columns,
            source="llm",
            status="active",
            created_by=created_by,
        ))
        created += 1
        activated += 1
    if created:
        logger.info("[mapping_templates] 新增项目模板 %s 套（active=%s）",
                    created, activated)
    return {"created": created, "activated": activated, "skipped": skipped}


def bump_hits(db: Session, template_ids: Iterable[int]) -> int:
    ids = [int(i) for i in (template_ids or []) if i]
    if not ids:
        return 0
    rows = db.query(MappingTemplate).filter(MappingTemplate.id.in_(ids)).all()
    now = datetime.utcnow()
    for row in rows:
        row.hit_count = int(row.hit_count or 0) + 1
        row.last_used_at = now
    return len(rows)


def list_templates(db: Session, project: Project) -> list[dict]:
    domain_id = getattr(project, "domain_id", None)
    scopes = [MappingTemplate.scope == "global",
              (MappingTemplate.scope == "project") & (MappingTemplate.project_id == project.id)]
    if domain_id:
        scopes.append((MappingTemplate.scope == "domain")
                      & (MappingTemplate.domain_id == domain_id))
    rows = (db.query(MappingTemplate)
            .filter(or_(*scopes))
            .order_by(MappingTemplate.status.asc(), MappingTemplate.hit_count.desc(),
                      MappingTemplate.id.desc())
            .limit(500).all())
    out = []
    for r in rows:
        out.append({
            "id": r.id,
            "scope": r.scope,
            "project_id": r.project_id,
            "domain_id": r.domain_id,
            "signature": r.signature,
            "subject_class": r.subject_class,
            "key_column": r.key_column,
            "columns": r.columns if isinstance(r.columns, list) else [],
            "status": r.status,
            "source": r.source,
            "hit_count": int(r.hit_count or 0),
            "fingerprint": r.fingerprint,
            "last_used_at": r.last_used_at.isoformat() if r.last_used_at else None,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        })
    return out
