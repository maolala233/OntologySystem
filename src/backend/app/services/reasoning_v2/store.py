"""Persistence and legacy adapters for versioned rule.v2 definitions."""
from __future__ import annotations

import datetime
from typing import Iterable

from sqlalchemy.orm import Session

from app.infrastructure.database import OntologyRule, Project, ReasoningRuleV2
from app.services.reasoning_v2.rules import (
    RuleV2, adapt_legacy_rules, dedupe_rules, schema_rule_candidates,
)

MANUAL_STATES = frozenset({"disabled", "rejected"})


def re_search_strong(text: str) -> bool:
    import re
    return bool(re.search(r"(唯一|至多|只能|不能同时|仅能|不可同时|单值|只能归属|只属于)", text or ""))


def _now() -> datetime.datetime:
    return datetime.datetime.utcnow()


def save_rules(db: Session, project_id: int, rules: Iterable[RuleV2], *,
               snapshot: str | None = None, allow_reactivate: bool = False) -> dict:
    """Insert or merge rules by semantic fingerprint.

    Manual disable/reject decisions are never overwritten by automatic discovery.
    Evidence is merged so multiple sources remain traceable.
    """
    created = updated = merged = skipped = 0
    rules = list(rules)
    # Batch fetch once per project. Models often produce many short candidates.
    existing = {r.fingerprint: r for r in db.query(ReasoningRuleV2).filter(
        ReasoningRuleV2.project_id == project_id)}
    for rule in rules:
        rule.scope["project_id"] = project_id
        if snapshot:
            rule.scope["snapshot"] = snapshot
        fp = rule.fingerprint()
        row = existing.get(fp)
        if row is None:
            spec = rule.to_dict()
            row = ReasoningRuleV2(
                project_id=project_id, rule_key=str(rule.id)[:160], revision=rule.revision,
                fingerprint=fp, kind=rule.kind, origin=rule.origin, state=rule.state,
                name=(rule.name or "")[:255], spec=spec,
                evidence=rule.evidence or [], reason=rule.reason or None,
            )
            db.add(row)
            existing[fp] = row
            created += 1
            continue
        # Never replace a manually governed rule's evidence or source.
        spec = dict(row.spec or {})
        if not allow_reactivate and ((spec.get("meta") or {}).get("manual_decision")
                                    or row.state in MANUAL_STATES or row.origin == "manual"):
            skipped += 1
            continue
        if rule.id != spec.get("id"):
            # A promoted candidate must expose its current declaration key.
            spec["id"] = rule.id
            row.rule_key = str(rule.id)[:160]
        if row.origin != rule.origin:
            row.origin = rule.origin
            spec["origin"] = rule.origin
            spec["meta"] = dict(rule.meta)
            spec["name"] = rule.name
            row.name = (rule.name or "")[:255]
        old_ev = list(spec.get("evidence") or row.evidence or [])
        if (snapshot and row.origin not in ("manual", "human") and
                not (spec.get("meta") or {}).get("manual_decision") and
                (spec.get("scope") or {}).get("snapshot") != snapshot):
            old_ev = []
            spec["scope"] = dict(rule.scope)
            row.revision += 1
            spec["revision"] = row.revision
        seen = {str(e) for e in old_ev}
        for item in rule.evidence or []:
            key = str(item)
            if key not in seen:
                old_ev.append(item)
                seen.add(key)
        spec["evidence"] = old_ev
        if rule.meta.get("composition"):
            spec["meta"] = dict(rule.meta)
            row.name = rule.name[:255]
            spec["name"] = rule.name
        if rule.name and not spec.get("name"):
            spec["name"] = rule.name
        if rule.meta:
            spec["meta"] = {**(spec.get("meta") or {}), **rule.meta}
        row_meta = (row.spec or {}).get("meta") if isinstance(row.spec, dict) else {}
        manual_decision = bool((row_meta or {}).get("manual_decision"))
        if (row.state in MANUAL_STATES or manual_decision) and not allow_reactivate:
            skipped += 1
        else:
            row.state = rule.state
            row.reason = rule.reason or None
            spec.update(state=rule.state, reason=rule.reason or "")
            updated += 1
        row.evidence = old_ev
        row.spec = spec
        merged += 1
    db.flush()
    return {"created": created, "updated": updated, "merged": merged, "manual_preserved": skipped}


def load_rules(db: Session, project_id: int, *, snapshot: str | None = None,
               include_schema_axioms: bool = True,
               include_legacy: bool = True) -> list[RuleV2]:
    """Load stored v2 rules + legacy OntologyRule rows + schema axiom declarations."""
    rules: list[RuleV2] = []
    if include_schema_axioms:
        row = (db.query(Project.graph_data["schema"],
                        Project.graph_data["data"]["axiom_records"])
               .filter(Project.id == project_id).first())
        if row:
            schema, records = row[0], row[1]
            schema = schema if isinstance(schema, dict) else {}
            records = records if isinstance(records, dict) else {}
            rules.extend(schema_rule_candidates(schema, records=records,
                                                project_id=project_id, snapshot=snapshot))
    if include_legacy:
        legacy = (db.query(OntologyRule)
                  .filter(OntologyRule.project_id == project_id)
                  .order_by(OntologyRule.id).all())
        rules.extend(adapt_legacy_rules(legacy, project_id=project_id, snapshot=snapshot))
    stored = []
    from sqlalchemy import inspect as _sa_inspect
    if _sa_inspect(db.get_bind()).has_table("reasoning_rules_v2"):
        stored = (db.query(ReasoningRuleV2)
                  .filter(ReasoningRuleV2.project_id == project_id)
                  .order_by(ReasoningRuleV2.id).all())
    stored_rules: list[RuleV2] = []
    for row in stored:
        spec = dict(row.spec or {})
        spec["state"] = row.state
        spec["scope"] = {**(spec.get("scope") or {}), "project_id": project_id}
        spec["reason"] = row.reason or ""
        spec.setdefault("name", row.name or "")
        rule = RuleV2.from_dict(spec)
        rule.revision = int(row.revision or 1)
        # preserve manual decisions over auto-generated schema states
        stored_rules.append(rule)
    # Safety: a stored "active" automatic high-risk rule without an explicit manual
    # decision must still satisfy the evidence gate (old auto-approved review rows).
    from app.services.reasoning_v2.quality import may_auto_enable
    from app.services.reasoning_v2.rules import HIGH_RISK_KINDS
    for rule in stored_rules:
        meta = rule.meta or {}
        if (rule.state == "active" and rule.kind in HIGH_RISK_KINDS
                and not meta.get("manual_decision") and rule.origin not in ("manual", "human")):
            quotes = [str(e.get("quote") or "") for e in (rule.evidence or [])
                      if isinstance(e, dict) and e.get("quote")]
            explicit = any(re_search_strong(q) for q in quotes)
            if rule.kind == "subclass" and rule.origin == "document":
                explicit = any(f"{meta.get('child')}是{meta.get('parent')}的子类" in q.replace(" ", "")
                               for q in quotes)
            ok, why = may_auto_enable(rule, {"verified_quote": bool(quotes), "explicit": explicit})
            if not ok:
                rule.state = "quarantined"
                rule.reason = why or "缺少明确原文依据，自动隔离"
    # Stored rows override same-fingerprint auto/schema rules (manual state wins).
    # Disabled legacy entries must also suppress their automatic mirrors.
    disabled = {r.fingerprint() for r in rules if r.state == "disabled" and r.meta.get("legacy")}
    for r in stored_rules:
        if r.fingerprint() in disabled and not r.meta.get("manual_decision"):
            r.state, r.reason = "disabled", "兼容规则已停用"
    # Approval happens after discovery. A new verified schema declaration
    # supersedes only its automatic candidate, never a manual override.
    current_axioms = {r.fingerprint() for r in rules if r.id.startswith("axiom:")}
    stored_rules = [r for r in stored_rules if not (
        r.id.startswith("axiom:") and not r.meta.get("manual_decision")
        and (r.fingerprint() in current_axioms or r.origin != "manual")
        and r.state not in MANUAL_STATES)]
    declared = {r.fingerprint() for r in rules if r.state == "active" and
                r.id.startswith("axiom:") and any(
                    isinstance(e, dict) and e.get("shadow_passed") and e.get("model_review")
                    for e in r.evidence)}
    stored_rules = [r for r in stored_rules if not (
        r.fingerprint() in declared and r.state in ("candidate", "quarantined", "stale")
        and not r.meta.get("manual_decision") and r.origin != "manual")]
    by_fp = {r.fingerprint(): r for r in stored_rules}
    merged: list[RuleV2] = list(stored_rules)
    for r in rules:
        fp = r.fingerprint()
        if fp in by_fp:
            continue
        merged.append(r)
    unique, _ = dedupe_rules(merged)
    return unique


def set_rule_state(db: Session, project_id: int, rule_id: str, state: str, *,
                   reason: str = "", snapshot: str | None = None) -> dict:
    """Persist a manual decision (enable/disable/reject/authorize)."""
    if state not in ("active", "disabled", "candidate", "rejected"):
        return {"skipped": f"不支持的状态: {state}"}
    try:
        from sqlalchemy import inspect as _sa_inspect
        row = ((db.query(ReasoningRuleV2)
                .filter(ReasoningRuleV2.project_id == project_id).all())
               if _sa_inspect(db.get_bind()).has_table("reasoning_rules_v2") else [])
    except Exception:  # noqa: BLE001
        row = []
    target = None
    for candidate in row:
        spec = candidate.spec or {}
        if str(spec.get("id")) == rule_id or str(candidate.rule_key) == rule_id:
            target = candidate
            break
    if target is None:
        rules = load_rules(db, project_id, snapshot=snapshot)
        src = next((r for r in rules if r.id == rule_id), None)
        if src is None:
            return {"skipped": "规则不存在"}
        spec = src.to_dict()
        spec.update(state=state, reason=reason,
                    meta={**(spec.get("meta") or {}), "manual_decision": True})
        target = ReasoningRuleV2(
            project_id=project_id, rule_key=str(src.id)[:160], revision=src.revision,
            fingerprint=src.fingerprint(), kind=src.kind, origin=src.origin,
            state=state, name=(src.name or "")[:255], spec=spec,
            evidence=src.evidence or [], reason=reason or None,
        )
        db.add(target)
    else:
        spec = dict(target.spec or {})
        spec["state"] = state
        spec["reason"] = reason
        spec["meta"] = {**(spec.get("meta") or {}), "manual_decision": True}
        target.spec = spec
        target.state = state
        target.reason = reason or None
    db.flush()
    # Legacy OntologyRule toggle stays aligned for implication rules.
    spec = target.spec or {}
    legacy_id = ((spec.get("scope") or {}).get("legacy_id"))
    if isinstance(legacy_id, int) and spec.get("kind") == "implication":
        legacy = db.query(OntologyRule).filter(
            OntologyRule.id == legacy_id, OntologyRule.project_id == project_id).first()
        if legacy is not None:
            legacy.enabled = state == "active"
    return {"id": rule_id, "state": state, "reason": reason,
            "row_id": target.id}


def rule_digest(rules: Iterable[RuleV2]) -> str:
    import hashlib
    import json
    parts = sorted(json.dumps(r.to_dict(), ensure_ascii=False, sort_keys=True, default=str) for r in rules)
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def mark_stale_automatic(db: Session, project_id: int, keep_fingerprints: set[str], *,
                         snapshot: str | None = None, compositions_only: bool = False) -> dict:
    """Stop automatic rules that lost their source in the latest discovery run.

    Manual decisions (enable/disable/reject) and manual rules are preserved.
    """
    from sqlalchemy import inspect as _sa_inspect
    try:
        if not _sa_inspect(db.get_bind()).has_table("reasoning_rules_v2"):
            return {"stale": 0}
    except Exception:  # noqa: BLE001
        return {"stale": 0}
    rows = (db.query(ReasoningRuleV2)
            .filter(ReasoningRuleV2.project_id == project_id).all())
    stale = 0
    for row in rows:
        spec = row.spec if isinstance(row.spec, dict) else {}
        meta = spec.get("meta") if isinstance(spec.get("meta"), dict) else {}
        if compositions_only and not meta.get("composition"):
            continue
        if meta.get("manual_decision") is True:
            continue
        if row.origin in ("manual", "human"):
            continue
        if row.fingerprint in keep_fingerprints:
            continue
        if row.state in MANUAL_STATES or row.state == "stale":
            continue
        row.state = "stale"
        spec = dict(spec)
        spec["state"] = "stale"
        spec["reason"] = "来源/快照已变化，本轮重新发现未再命中，规则已过期停用"
        row.spec = spec
        row.reason = spec["reason"]
        stale += 1
    db.flush()
    return {"stale": stale}
