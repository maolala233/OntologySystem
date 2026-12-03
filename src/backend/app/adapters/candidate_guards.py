# app/adapters/candidate_guards.py - 抽取期确定性守卫（qOntology 对齐 M1，2026-11-30）
# 设计：纯函数、零 LLM、零 DB。只产出 issue 列表，不改动候选本身。
# issue 形状与 schema_gate.GateViolation 口径互通：
#   {code, severity, target:{kind,label,class_label,chunk_index}, detail, evidence}
# 复用 schema_gate 的归一化与证据定位口径（_norm / locate_quote）。

from __future__ import annotations

import re
from typing import Any, Iterable, Optional

from app.adapters.schema_gate import _norm, locate_quote

__all__ = [
    "issue",
    "check_evidence",
    "check_props_against_tbox",
    "check_tbox_coverage",
    "check_orphan_relations",
    "check_unmapped_columns",
    "check_schema_chunk_payload",
    "check_instance_chunk_payload",
]

_NUM_RE = re.compile(r"^-?\d+(\.\d+)?$")
_DATE_RE = re.compile(r"^\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?$")


def issue(code: str, severity: str, target: dict, detail: str,
          evidence: Optional[dict] = None) -> dict:
    return {
        "code": code,
        "severity": severity if severity in ("info", "warning", "error") else "warning",
        "target": target or {},
        "detail": detail or "",
        "evidence": evidence or {},
    }


def _get(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _ev_anchor(evidence: str, chunk_index: Optional[int], quote: str = "") -> dict:
    return {
        "chunk_index": chunk_index,
        "quote": (evidence or quote or "")[:1024],
    }


# ── 证据可定位性 ──────────────────────────────────────────────

def check_evidence(label: str, kind: str, evidence: str, chunk_text: str,
                   chunk_index: Optional[int], class_label: str = "") -> list[dict]:
    """空证据/无法在切片内定位 → 产出 issue（qa：闸门只在证据非空时校验的缺口）。"""
    target = {"kind": kind, "label": label, "class_label": class_label,
              "chunk_index": chunk_index}
    if not evidence or not str(evidence).strip():
        return [issue("missing_evidence", "warning", target,
                      f"{kind}「{label}」未给出原文证据",
                      _ev_anchor("", chunk_index))]
    if chunk_text and not locate_quote(str(evidence), chunk_text):
        return [issue("evidence_unlocatable", "warning", target,
                      f"{kind}「{label}」的证据无法在当前切片中逐字定位",
                      _ev_anchor(str(evidence), chunk_index))]
    return []


# ── 属性与 TBox 一致性 ────────────────────────────────────────

def _prop_specs(tbox: dict, class_label: str) -> dict[str, dict]:
    """{属性名: 声明}（class_properties 兼容 dict/list 两种历史形态）。"""
    class_props = (tbox or {}).get("class_properties") or {}
    specs = class_props.get(class_label) if isinstance(class_props, dict) else None
    if isinstance(class_props, list):  # 兜底：list[{name,...}] 形态
        specs = class_props
    out: dict[str, dict] = {}
    for spec in specs or []:
        if isinstance(spec, dict) and spec.get("name"):
            out[str(spec["name"])] = spec
    return out


def _value_matches_type(value: Any, data_type: str) -> bool:
    if value is None or value == "":
        return True
    text = str(value).strip()
    dt = (data_type or "").lower()
    if dt in ("integer", "int", "long"):
        return bool(re.match(r"^-?\d+$", text))
    if dt in ("float", "double", "decimal", "number"):
        return bool(_NUM_RE.match(text))
    if dt in ("boolean", "bool"):
        return text.lower() in ("true", "false", "是", "否", "0", "1")
    if dt in ("date", "datetime"):
        return bool(_DATE_RE.match(text))
    return True


def check_props_against_tbox(entity: Any, tbox: dict,
                             chunk_index: Optional[int] = None) -> list[dict]:
    """属性键/枚举/必填/类型与 TBox 声明的一致性（确定性）。"""
    label = str(_get(entity, "label") or "")
    class_label = str(_get(entity, "class_label") or "")
    props = _get(entity, "props") or {}
    if not isinstance(props, dict):
        return []
    specs = _prop_specs(tbox, class_label)
    out: list[dict] = []
    target = {"kind": "entity", "label": label, "class_label": class_label,
              "chunk_index": chunk_index}
    for prop_name, spec in specs.items():
        val = props.get(prop_name)
        if spec.get("required") and (val is None or str(val).strip() == ""):
            out.append(issue("prop_required_missing", "warning", dict(target),
                             f"实体「{label}」缺少必填属性「{prop_name}」"))
            continue
        if val is None or str(val).strip() == "":
            continue
        enum_values = spec.get("enum_values") or []
        if enum_values and str(val) not in {str(v) for v in enum_values}:
            out.append(issue("prop_enum_mismatch", "warning", dict(target),
                             f"实体「{label}」属性「{prop_name}」取值「{val}」不在枚举内"))
        if not _value_matches_type(val, str(spec.get("data_type") or "")):
            out.append(issue("prop_type_mismatch", "warning", dict(target),
                             f"实体「{label}」属性「{prop_name}」取值「{val}」与类型 "
                             f"{spec.get('data_type')} 不符"))
    return out


# ── TBox 覆盖（占位类补丁之前调用，否则悬空被自动洗掉） ─────────

def check_tbox_coverage(classes: Iterable[dict], object_properties: Iterable[dict]) -> list[dict]:
    """类集合/关系 domain-range/父级 的悬空与重名检查。"""
    class_labels: dict[str, str] = {}
    out: list[dict] = []
    for c in classes or []:
        label = str(_get(c, "label") or "").strip()
        if not label:
            continue
        key = _norm(label)
        if key in class_labels and class_labels[key] != label:
            out.append(issue("duplicate_class", "warning",
                             {"kind": "class", "label": label},
                             f"类名归一化后重复：「{label}」与「{class_labels[key]}」"))
        else:
            class_labels.setdefault(key, label)
    for op in object_properties or []:
        rel = str(_get(op, "label") or "").strip()
        for role, code in (("domain", "dangling_domain"), ("range", "dangling_range")):
            ref = str(_get(op, role) or "").strip()
            if ref and _norm(ref) not in class_labels:
                out.append(issue(code, "warning",
                                 {"kind": "relation", "label": rel, "role": role},
                                 f"关系「{rel}」的 {role}「{ref}」不在类集合中（后续会被补为占位类）"))
    for c in classes or []:
        label = str(_get(c, "label") or "").strip()
        parents = _get(c, "parent_classes") or _get(c, "parent")
        if isinstance(parents, str):
            parents = [parents] if parents else []
        for p in parents or []:
            if _norm(str(p)) not in class_labels:
                out.append(issue("dangling_parent", "warning",
                                 {"kind": "class", "label": label, "parent": str(p)},
                                 f"类「{label}」的父类「{p}」不在类集合中"))
    return out


# ── 实例关系端点完整性 ────────────────────────────────────────

def check_orphan_relations(relations: Iterable[Any],
                           entity_labels: Iterable[str]) -> list[dict]:
    known = {_norm(str(x)) for x in entity_labels if x}
    out: list[dict] = []
    for rel in relations or []:
        s = str(_get(rel, "subject_label") or "")
        o = str(_get(rel, "object_label") or "")
        p = str(_get(rel, "predicate") or "")
        if not s or not o:
            continue
        missing = [x for x in (s, o) if _norm(x) not in known]
        if missing:
            out.append(issue("orphan_relation", "warning",
                             {"kind": "relation", "label": p,
                              "subject": s, "object": o},
                             f"关系「{s}-[{p}]->{o}」端点不在实体集中：{'、'.join(missing)}",
                             _ev_anchor(str(_get(rel, "evidence") or ""),
                                        _get(rel, "chunk_index"))))
    return out


# ── 表格列映射完整性 ──────────────────────────────────────────

def check_unmapped_columns(maps: Iterable[dict], table_headers: Iterable[str]) -> list[dict]:
    """结构映射里 kind=ignore / 缺列的列，以及有表头但无映射的签名。"""
    out: list[dict] = []
    mapped_sigs = set()
    for m in maps or []:
        sig = str(m.get("signature") or "")
        if sig:
            mapped_sigs.add(_norm(sig))
        cols = m.get("columns") or []
        for c in cols:
            if str(c.get("kind") or "") == "ignore":
                out.append(issue("unmapped_column", "info",
                                 {"kind": "column", "label": str(c.get("column") or ""),
                                  "signature": sig},
                                 f"表「{sig[:40]}」的列「{c.get('column')}」未映射（ignore）"))
    for hdr in table_headers or []:
        if hdr and _norm(hdr) not in mapped_sigs:
            out.append(issue("unmapped_signature", "info",
                             {"kind": "table", "label": hdr[:200]},
                             f"表头签名「{hdr[:60]}」没有结构映射（将回落 LLM 逐片抽取）"))
    return out


# ── 切片级汇总入口（供 extraction.one() 调用） ─────────────────

def check_schema_chunk_payload(payload: dict, chunk_text: str,
                               chunk_index: Optional[int]) -> list[dict]:
    """骨架切片：business_rules 证据可定位性 + 类名空白检查。"""
    out: list[dict] = []
    for rule in (payload or {}).get("business_rules") or []:
        stmt = str(rule.get("statement") or "").strip()
        ev = str(rule.get("evidence") or "").strip()
        if not stmt:
            continue
        if not ev:
            out.append(issue("missing_evidence", "warning",
                             {"kind": "business_rule", "label": stmt[:80],
                              "chunk_index": chunk_index},
                             f"业务规则「{stmt[:60]}」未给出原文证据",
                             _ev_anchor("", chunk_index)))
        elif not locate_quote(ev, chunk_text):
            out.append(issue("evidence_unlocatable", "warning",
                             {"kind": "business_rule", "label": stmt[:80],
                              "chunk_index": chunk_index},
                             f"业务规则「{stmt[:60]}」的证据无法在当前切片中逐字定位",
                             _ev_anchor(ev, chunk_index)))
    for cls in (payload or {}).get("classes") or []:
        label = str(cls.get("label") or "").strip()
        if not label:
            out.append(issue("empty_class_label", "warning",
                             {"kind": "class", "chunk_index": chunk_index},
                             "模型返回了空类名候选（已忽略）"))
    return out


def check_instance_chunk_payload(payload: dict, chunk_text: str,
                                 chunk_index: Optional[int], tbox: dict) -> list[dict]:
    """实例切片：证据 + 属性一致性。"""
    out: list[dict] = []
    entities = (payload or {}).get("entities") or []
    for ent in entities:
        out.extend(check_evidence(str(ent.get("label") or ""), "entity",
                                  str(ent.get("evidence") or ""), chunk_text,
                                  chunk_index, str(ent.get("class_label") or "")))
        out.extend(check_props_against_tbox(ent, tbox, chunk_index))
    for rel in (payload or {}).get("relations") or []:
        out.extend(check_evidence(str(rel.get("predicate") or ""), "relation",
                                  str(rel.get("evidence") or ""), chunk_text,
                                  chunk_index))
    return out
