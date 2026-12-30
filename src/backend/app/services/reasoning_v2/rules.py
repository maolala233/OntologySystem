"""Versioned rule model (rule.v2): parser, validator, compiler and legacy adapters.

Only restricted JSON ASTs are accepted. No expression is ever evaluated as code.
Rules keep provenance and evidence separate from execution state.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

SCHEMA_VERSION = "rule.v2"
STATES = ("active", "candidate", "disabled", "rejected", "stale", "quarantined")
ORIGINS = ("document", "axiom", "structural", "statistical", "manual", "model", "both")
HIGH_RISK_KINDS = frozenset({
    "functional", "inverse_functional", "cardinality", "disjoint", "unique",
    "subclass", "equivalent_classes",
})
_UNSUPPORTED_FLAGS = ("negation", "not", "exception", "unless", "time_window",
                      "temporal", "recursive_aggregate", "recursion", "exists")
_COMPARISON_OPS = {">=", "<=", "==", "!=", ">", "<", "in", "exists", "is_null"}
_SUPPORTED_KINDS = frozenset({
    "implication", "subclass", "subproperty", "inverse", "symmetric", "transitive",
    "functional", "inverse_functional", "cardinality", "disjoint", "aggregate",
})


@dataclass
class SchemaContext:
    classes: set[str] = field(default_factory=set)
    parents: dict[str, set[str]] = field(default_factory=dict)
    declarations: dict[str, list[tuple[set[str], set[str]]]] = field(default_factory=dict)
    predicates: set[str] = field(default_factory=set)

    def closure(self, label: str) -> set[str]:
        seen, todo = set(), [label]
        while todo and len(seen) < 256:
            cur = todo.pop()
            if cur in seen:
                continue
            seen.add(cur)
            todo.extend(self.parents.get(cur, ()))
        return seen

    def compatible(self, actual: str, expected: str) -> bool:
        if not actual or not expected:
            return True
        return expected in self.closure(actual)

    def supports_composition(self, pred: str, other: str, *, transitive=False) -> bool:
        """Check typed joins across all signatures, including multi-domain predicates."""
        left = self.declarations.get(pred)
        right = self.declarations.get(other)
        if not left or not right:
            return True

        def overlaps(a, b):
            return not a or not b or any(
                self.compatible(x, y) or self.compatible(y, x) for x in a for y in b)
        return any(overlaps(rng, dom2) and (transitive or overlaps(dom, rng2))
                   for dom, rng in left for dom2, rng2 in right)

    def declares(self, predicate: str) -> bool:
        return predicate in self.declarations

    def predicate_matches(self, predicate: str, subject: str, obj: str) -> bool:
        decls = self.declarations.get(predicate)
        if not decls:
            return True
        if not self.classes and not self.predicates:
            return True
        return any(
            (not dom or any(self.compatible(subject, c) for c in dom))
            and (not rng or any(self.compatible(obj, c) for c in rng))
            for dom, rng in decls
        )


def build_schema_context(schema: dict | None) -> SchemaContext:
    from app.services.rule_scope import declared_signatures

    schema = schema if isinstance(schema, dict) else {}
    classes, declarations = declared_signatures(schema)
    labels = {str(c.get("label")) for c in schema.get("classes") or []
              if isinstance(c, dict) and isinstance(c.get("label"), str)}
    classes = set(classes) | labels
    parents: dict[str, set[str]] = {}
    for c in schema.get("classes") or []:
        if not (isinstance(c, dict) and isinstance(c.get("label"), str)):
            continue
        raw = c.get("parent_classes") or []
        if isinstance(raw, str):
            raw = [raw]
        parents.setdefault(c["label"], set()).update(
            str(p) for p in raw if isinstance(p, str) and p and p != c["label"])
    predicates = {str(op.get("label")) for op in schema.get("object_properties") or []
                  if isinstance(op, dict) and isinstance(op.get("label"), str)}
    return SchemaContext(classes=classes, parents=parents,
                         declarations={k: list(v) for k, v in declarations.items()},
                         predicates=predicates)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass
class RuleV2:
    id: str
    kind: str
    body: list[dict] = field(default_factory=list)
    head: dict | None = None
    variables: dict[str, str] = field(default_factory=dict)
    origin: str = "manual"
    state: str = "active"
    scope: dict = field(default_factory=dict)
    evidence: list[dict] = field(default_factory=list)
    conditions: list[dict] = field(default_factory=list)
    reason: str = ""
    revision: int = 1
    name: str = ""
    meta: dict = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def fingerprint(self) -> str:
        """Semantic identity: scope, normalized variables, premises, direction, conditions, conclusion."""
        payload = {
            "kind": self.kind,
            # Snapshot is temporal metadata, not rule semantics: the same rule keeps
            # one identity across snapshots/rebuilds; scope.project_id isolates projects.
            "scope": {k: self.scope.get(k) for k in ("project_id",) if k in self.scope},
            "variables": {k: self.variables.get(k) for k in sorted(self.variables)},
            "body": self.body,
            "head": self.head,
            "conditions": self.conditions,
            "meta_semantics": self._semantic_meta(),
        }
        return hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()

    def _semantic_meta(self) -> dict:
        meta = self.meta or {}
        kind = self.kind
        if kind in ("functional", "inverse_functional", "symmetric", "transitive"):
            keys = ("predicate",)
        elif kind == "inverse":
            keys = ("predicates",)
        elif kind in ("subclass", "subproperty"):
            keys = ("child", "parent")
        elif kind == "cardinality":
            keys = ("predicate", "class", "min", "max")
        elif kind == "disjoint":
            keys = ("classes",)
        elif kind == "aggregate":
            keys = ("group_by", "count_var", "order")
        else:
            keys = ("predicate",)
        out = {}
        for k in keys:
            if k not in meta:
                continue
            v = meta.get(k)
            if k == "predicates" and isinstance(v, list):
                v = sorted(str(x) for x in v)
            elif k == "classes" and isinstance(v, list):
                v = sorted(str(x) for x in v)
            out[k] = v
        return out

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "revision": self.revision,
            "kind": self.kind,
            "origin": self.origin,
            "state": self.state,
            "scope": self.scope,
            "variables": self.variables,
            "body": self.body,
            "head": self.head,
            "conditions": self.conditions,
            "evidence": self.evidence,
            "reason": self.reason,
            "name": self.name,
            "fingerprint": self.fingerprint(),
            "meta": self.meta,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "RuleV2":
        meta = copy.deepcopy(data.get("meta") or {})
        for key in ("predicate", "predicates", "classes", "class", "min", "max",
                    "child", "parent", "group_by", "count_var", "order"):
            if key in data and key not in meta:
                meta[key] = data[key]
        return cls(
            id=str(data.get("id") or ""),
            kind=str(data.get("kind") or ""),
            body=copy.deepcopy(data.get("body") or []),
            head=copy.deepcopy(data.get("head")),
            variables=dict(data.get("variables") or {}),
            origin=str(data.get("origin") or "manual"),
            state=str(data.get("state") or "active"),
            scope=dict(data.get("scope") or {}),
            evidence=copy.deepcopy(data.get("evidence") or []),
            conditions=copy.deepcopy(data.get("conditions") or []),
            reason=str(data.get("reason") or ""),
            revision=int(data.get("revision") or 1),
            name=str(data.get("name") or ""),
            meta=meta,
            schema_version=str(data.get("schema_version") or SCHEMA_VERSION),
        )


def _issue(code: str, message: str) -> dict:
    return {"code": code, "message": message}


def _check_var(var: Any, variables: dict[str, str], ctx: SchemaContext, issues: list[dict], where: str) -> None:
    if not isinstance(var, str) or not var:
        issues.append(_issue("INVALID_VARIABLE", f"{where} 变量名无效"))
        return
    if var not in variables:
        issues.append(_issue("UNBOUND_VARIABLE", f"{where} 使用了未声明变量 {var}"))
        return
    cls = variables[var]
    if ctx.classes and cls not in ctx.classes:
        issues.append(_issue("UNKNOWN_CLASS", f"{where} 变量 {var} 的类「{cls}」不在本体中"))


def _check_premise(step: Any, variables: dict[str, str], ctx: SchemaContext, issues: list[dict]) -> None:
    if not isinstance(step, dict):
        issues.append(_issue("INVALID_PREMISE", "前提必须是对象"))
        return
    flagged = [k for k in _UNSUPPORTED_FLAGS if step.get(k) is True or
               (isinstance(step.get(k), str) and step.get(k).strip())]
    if step.get("negated") is True or flagged:
        issues.append(_issue("UNSUPPORTED_PREMISE", "不支持否定/例外/时间窗口/存在性前提，规则保持候选"))
        return
    if any(k in step for k in ("attr", "attribute", "op")):
        var = step.get("var") or step.get("s") or step.get("subject")
        _check_var(var, variables, ctx, issues, "属性条件")
        op = step.get("op")
        if op not in _COMPARISON_OPS:
            issues.append(_issue("INVALID_OPERATOR", f"不支持的比较运算符 {op!r}"))
        attr = step.get("attr") or step.get("attribute")
        if not isinstance(attr, str) or not attr.strip():
            issues.append(_issue("MISSING_ATTRIBUTE", "属性条件缺少字段名"))
        if op == "in" and not isinstance(step.get("value"), list):
            issues.append(_issue("INVALID_VALUE", "in 条件的值必须是数组"))
        if op in _COMPARISON_OPS - {"exists", "is_null"} and "value" not in step:
            issues.append(_issue("MISSING_VALUE", "比较条件缺少 value"))
        return
    s, p, o = step.get("s"), step.get("p"), step.get("o")
    _check_var(s, variables, ctx, issues, "前提主语")
    _check_var(o, variables, ctx, issues, "前提宾语")
    if not isinstance(p, str) or not p.strip():
        issues.append(_issue("MISSING_PREDICATE", "前提缺少谓词"))
        return
    if ctx.predicates and p not in ctx.predicates:
        issues.append(_issue("UNKNOWN_PREDICATE", f"前提谓词「{p}」不在本体声明中"))
        return
    if s in variables and o in variables and not ctx.predicate_matches(p, variables[s], variables[o]):
        issues.append(_issue("PREDICATE_DIRECTION",
                             f"谓词「{p}」的域/值域与 {variables[s]} → {variables[o]} 不匹配"))


def validate_rule(rule: RuleV2, ctx: SchemaContext) -> list[dict]:
    issues: list[dict] = []
    if rule.schema_version != SCHEMA_VERSION:
        issues.append(_issue("SCHEMA_VERSION", f"未知规则版本 {rule.schema_version}"))
    if rule.kind not in _SUPPORTED_KINDS:
        issues.append(_issue("UNKNOWN_KIND", f"不支持的规则类型 {rule.kind}"))
        return issues
    if rule.state not in STATES:
        issues.append(_issue("INVALID_STATE", f"无效状态 {rule.state}"))
    # Unsupported conditions are never stripped and executed.
    for cond in rule.conditions or []:
        if not isinstance(cond, dict):
            issues.append(_issue("INVALID_CONDITION", "条件必须是对象"))
            continue
        ctype = str(cond.get("type") or cond.get("kind") or "").lower()
        if ctype in {"exception", "unless", "negation", "not", "time_window", "temporal",
                     "recursive_aggregate"} or any(cond.get(k) for k in ("negated", "except", "unless")):
            issues.append(_issue("UNSUPPORTED_CONDITION",
                                 f"不支持的条件类型「{ctype or 'negation/exception'}」，规则只能保持候选"))
        elif (rule.kind not in ("implication", "aggregate") or
              ctype not in ("", "attribute", "comparison", "datetime", "property") or
              not (cond.get("attr") or cond.get("attribute"))):
            issues.append(_issue("UNSUPPORTED_CONDITION", "条件未能编译为可执行属性检查"))
        else:
            _check_premise(cond, rule.variables, ctx, issues)
    if rule.kind in ("implication", "aggregate"):
        steps = [st for st in rule.body if isinstance(st, dict)]
        links = [st for st in steps if st.get("p")]
        bound_vars = {v for st in links for v in (st.get("s"), st.get("o")) if isinstance(v, str)}
        if not links:
            bound_vars = {st.get("var") or st.get("s") or st.get("subject") for st in steps
                          if isinstance(st.get("var") or st.get("s") or st.get("subject"), str)}
        for st in steps + [c for c in rule.conditions if isinstance(c, dict)]:
            if (st.get("attr") or st.get("attribute")) and (st.get("var") or st.get("s") or st.get("subject")) not in bound_vars:
                issues.append(_issue("UNBOUND_VARIABLE", "属性条件的对象未绑定"))
        if len(steps) > 32:
            issues.append(_issue("BODY_LIMIT", "前提超过执行深度限制"))

    if rule.kind == "implication":
        if not rule.body:
            issues.append(_issue("EMPTY_BODY", "蕴含规则至少需要一个前提"))
        if not isinstance(rule.head, dict):
            issues.append(_issue("MISSING_HEAD", "蕴含规则缺少结论"))
            return issues
        hs, hp, ho = rule.head.get("s"), rule.head.get("p"), rule.head.get("o")
        if not isinstance(hp, str) or not hp.strip():
            issues.append(_issue("MISSING_PREDICATE", "结论缺少谓词"))
        for step in rule.body:
            _check_premise(step, rule.variables, ctx, issues)
        _check_var(hs, rule.variables, ctx, issues, "结论主语")
        if ho is not None:
            _check_var(ho, rule.variables, ctx, issues, "结论宾语")
        if not all(isinstance(v, str) and v in rule.variables for v in (hs, ho) if v is not None):
            issues.append(_issue("UNBOUND_HEAD_VAR", "结论变量必须全部在前提中绑定"))
        if isinstance(hp, str) and rule.variables.get(hs) and (ho is None or rule.variables.get(ho)):
            if ho is None:
                decls = ctx.declarations.get(hp)
                if decls and not any(not dom or any(ctx.compatible(rule.variables[hs], c) for c in dom)
                                     for dom, _ in decls):
                    issues.append(_issue("PREDICATE_DIRECTION",
                                         f"结论谓词「{hp}」的域与变量类不匹配"))
            elif not ctx.predicate_matches(hp, rule.variables[hs], rule.variables[ho]):
                issues.append(_issue("PREDICATE_DIRECTION",
                                     f"结论谓词「{hp}」的域/值域与变量类不匹配"))
        # Connectivity: all variables used by relation premises and head must be in one component.
        edges: dict[str, set[str]] = {}
        used: set[str] = set()
        bound: set[str] = set()
        for step in rule.body:
            if not isinstance(step, dict):
                continue
            s, o = step.get("s"), step.get("o")
            if isinstance(s, str) and isinstance(o, str):
                used.update((s, o))
                bound.update((s, o))
                edges.setdefault(s, set()).add(o)
                edges.setdefault(o, set()).add(s)
            var = step.get("var") or step.get("s") or step.get("subject")
            if isinstance(var, str):
                used.add(var)
                bound.add(var)
        for hv in (hs, ho):
            if isinstance(hv, str):
                if hv not in bound:
                    issues.append(_issue("UNBOUND_HEAD_VAR", f"结论变量 {hv} 未在前提中绑定"))
                used.add(hv)
        if len(used) > 1 and all(isinstance(v, str) for v in used):
            start = next(iter(used))
            seen, todo = set(), [start]
            while todo:
                cur = todo.pop()
                if cur in seen:
                    continue
                seen.add(cur)
                todo.extend(edges.get(cur, ()))
            if not used <= seen:
                issues.append(_issue("DISCONNECTED_BODY", "前提与结论的变量未连通"))
    elif rule.kind == "subclass":
        child, parent = rule.meta.get("child"), rule.meta.get("parent")
        if not (isinstance(child, str) and isinstance(parent, str) and child and parent):
            issues.append(_issue("INVALID_SUBCLASS", "子类规则需要 child 与 parent"))
        elif child == parent:
            issues.append(_issue("CYCLE", "类不能是自己的子类"))
        elif ctx.classes and (child not in ctx.classes or parent not in ctx.classes):
            issues.append(_issue("UNKNOWN_CLASS", f"类不在本体中: {child} / {parent}"))
        elif child in ctx.closure(parent):
            issues.append(_issue("CYCLE", f"声明 {child} ⊑ {parent} 会形成继承环"))
    elif rule.kind in {"symmetric", "transitive"}:
        pred = rule.meta.get("predicate")
        if not isinstance(pred, str) or not pred:
            issues.append(_issue("MISSING_PREDICATE", f"{rule.kind} 规则缺少谓词"))
        elif ctx.predicates and pred not in ctx.predicates:
            issues.append(_issue("UNKNOWN_PREDICATE", f"谓词「{pred}」不在本体中"))
        elif not ctx.supports_composition(pred, pred, transitive=rule.kind == "transitive"):
            issues.append(_issue("ENDPOINT_MISMATCH", f"「{pred}」两端类型不支持此关系公理"))
    elif rule.kind == "inverse":
        pair = rule.meta.get("predicates") or []
        if not (isinstance(pair, list) and len(pair) == 2 and all(isinstance(x, str) and x for x in pair)):
            issues.append(_issue("INVALID_INVERSE", "互逆规则需要两个谓词"))
        elif pair[0] == pair[1]:
            issues.append(_issue("INVALID_INVERSE", "互逆谓词不能相同"))
        elif ctx.predicates and any(x not in ctx.predicates for x in pair):
            issues.append(_issue("UNKNOWN_PREDICATE", "互逆谓词不在本体中"))
        elif not ctx.supports_composition(*pair):
            issues.append(_issue("ENDPOINT_MISMATCH", "互逆关系的定义域和值域无法对调"))
    elif rule.kind == "subproperty":
        child, parent = rule.meta.get("child"), rule.meta.get("parent")
        if not (isinstance(child, str) and child and isinstance(parent, str) and parent):
            issues.append(_issue("INVALID_SUBPROPERTY", "子属性规则需要 child 与 parent"))
        elif child == parent:
            issues.append(_issue("CYCLE", "子属性不能等于父属性"))
        elif ctx.predicates and (child not in ctx.predicates or parent not in ctx.predicates):
            issues.append(_issue("UNKNOWN_PREDICATE", "子属性或父属性不在本体中"))
    elif rule.kind in {"functional", "inverse_functional", "cardinality"}:
        pred = rule.meta.get("predicate")
        if not isinstance(pred, str) or not pred:
            issues.append(_issue("MISSING_PREDICATE", f"{rule.kind} 约束缺少谓词"))
        elif ctx.predicates and pred not in ctx.predicates:
            issues.append(_issue("UNKNOWN_PREDICATE", f"谓词「{pred}」不在本体中"))
        if rule.kind == "cardinality":
            mn, mx = rule.meta.get("min"), rule.meta.get("max")
            for name, value in (("min", mn), ("max", mx)):
                if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                    issues.append(_issue("INVALID_CARDINALITY", f"{name} 必须是非负整数"))
            if isinstance(mn, int) and isinstance(mx, int) and mn > mx:
                issues.append(_issue("INVALID_CARDINALITY", "min 不能大于 max"))
            if mn is None and mx is None:
                issues.append(_issue("INVALID_CARDINALITY", "基数约束至少需要 min 或 max"))
        cls = rule.meta.get("class")
        if isinstance(cls, str) and cls and ctx.classes and cls not in ctx.classes:
            issues.append(_issue("UNKNOWN_CLASS", f"约束范围类「{cls}」不在本体中"))
    elif rule.kind == "disjoint":
        pair = rule.meta.get("classes") or []
        if not (isinstance(pair, list) and len(pair) == 2 and all(isinstance(x, str) and x for x in pair)):
            issues.append(_issue("INVALID_DISJOINT", "互斥约束需要两个类"))
        elif ctx.classes and any(x not in ctx.classes for x in pair):
            issues.append(_issue("UNKNOWN_CLASS", "互斥类不在本体中"))
    elif rule.kind == "aggregate":
        if not rule.body:
            issues.append(_issue("EMPTY_BODY", "聚合规则至少需要一个前提"))
        for step in rule.body:
            _check_premise(step, rule.variables, ctx, issues)
        group_by = rule.meta.get("group_by") or []
        if not isinstance(group_by, list) or not group_by:
            issues.append(_issue("INVALID_AGGREGATE", "聚合规则需要 group_by 变量"))
        else:
            for var in group_by:
                if var not in bound_vars:
                    issues.append(_issue("UNBOUND_VARIABLE", f"分组变量 {var} 未绑定"))
        if links and all(isinstance(st.get(k), str) for st in links for k in ("s", "o")):
            connected = {links[0]["s"]}
            for _ in range(len(links)):
                for st in links:
                    if st["s"] in connected or st["o"] in connected:
                        connected.update((st["s"], st["o"]))
            if not bound_vars <= connected:
                issues.append(_issue("DISCONNECTED_BODY", "聚合前提未连通"))
        count_var = rule.meta.get("count_var")
        if not links or not isinstance(count_var, str) or count_var not in bound_vars:
            issues.append(_issue("INVALID_AGGREGATE", "计数对象必须绑定到关系前提"))
        if isinstance(count_var, str) and rule.head is None:
            issues.append(_issue("MISSING_HEAD", "聚合规则缺少结论"))
    return issues


def prepare_rules(rules: Iterable[RuleV2], ctx: SchemaContext) -> tuple[list[RuleV2], list[dict]]:
    """Compile rules: active & valid rules execute; others stay as explainable candidates."""
    executable: list[RuleV2] = []
    inactive: list[dict] = []
    seen: set[str] = set()
    for original in rules:
        rule = copy.deepcopy(original)
        if rule.state != "active":
            inactive.append({"id": rule.id, "state": rule.state,
                             "reason": rule.reason or f"规则状态为 {rule.state}"})
            continue
        issues = validate_rule(rule, ctx)
        if issues:
            rule.state = "candidate"
            rule.reason = "；".join(i["message"] for i in issues[:4])
            inactive.append({"id": rule.id, "state": rule.state,
                             "reason": rule.reason, "issues": issues})
            continue
        fp = rule.fingerprint()
        if fp in seen:
            inactive.append({"id": rule.id, "state": "candidate", "reason": "重复规则（语义相同）"})
            continue
        seen.add(fp)
        # Compile all supported filters once. No execution path may drop a condition.
        rule.body.extend(rule.conditions)
        rule.conditions = []
        executable.append(rule)
    return executable, inactive


def legacy_rule_to_v2(row: Any, *, project_id: int | None = None,
                      snapshot: str | None = None) -> RuleV2:
    def get(key, default=None):
        if isinstance(row, dict):
            return row.get(key, default)
        return getattr(row, key, default)

    rid = get("id")
    enabled = bool(get("enabled", True))
    subj = str(get("if_subject_class") or "")
    obj = str(get("if_object_class") or "")
    pred = str(get("if_predicate") or "")
    then = str(get("then_predicate") or "")
    scope = {"project_id": project_id, "snapshot": snapshot, "legacy_id": rid}
    return RuleV2(
        id=f"legacy:{rid}", kind="implication",
        name=str(get("name") or ""),
        variables={"x": subj, "y": obj},
        body=[{"s": "x", "p": pred, "o": "y"}],
        head={"s": "x", "p": then, "o": "y"},
        origin="manual", state="active" if enabled else "disabled",
        scope={k: v for k, v in scope.items() if v is not None},
        reason="" if enabled else "旧规则已停用",
        meta={"legacy": True},
    )


def adapt_legacy_rules(rows: Iterable[Any], *, project_id: int | None = None,
                       snapshot: str | None = None) -> list[RuleV2]:
    return [legacy_rule_to_v2(row, project_id=project_id, snapshot=snapshot) for row in rows]


def _ev_list(value) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, dict) and value:
        return [value]
    return []


def _record_for(records: dict | None, key: str) -> dict:
    if not isinstance(records, dict):
        return {}
    rec = records.get(key)
    return rec if isinstance(rec, dict) else {}


def _evidence_state(origin: str, record: dict, *, high_risk: bool,
                    kind: str = "", child: str = "", parent: str = "") -> tuple[str, str]:
    """Existing manual/authoritative declarations stay active; weak statistical/LLM
    high-risk declarations are quarantined and need explicit authorization."""
    if kind == "subclass":
        ev = record.get("evidence") or {}
        quote = str(ev.get("quote") or "").strip()
        if origin in ("manual", "human", "axiom"):
            return "active", ""
        if record.get("human_approved"):
            return "active", ""
        if (origin == "model" and ev.get("tier") == "concept" and ev.get("shadow_passed") is True
                and ev.get("classification") == [child, parent] and ev.get("model_review")):
            return "active", str(ev["model_review"])
        docs = ev.get("doc_evidence") or record.get("doc_evidence") or []
        quotes = [quote, *(str(d.get("quote") or "") for d in docs if isinstance(d, dict))]
        if origin == "document" and child and parent and any(
            re.search(r"(?:^|[，。；：、])" + re.escape(child) + "是" + re.escape(parent) + r"的子类(?:$|[，。；])",
                      re.sub(r"\s+", "", q)) for q in quotes
        ):
            return "active", ""
        return "quarantined", "缺少明确的子类归属声明，实例或名称相似不能证明继承关系"
    if not high_risk:
        return "active", ""
    if origin in ("manual", "human", "axiom"):
        return "active", ""
    if origin == "document":
        ev = record.get("evidence") or {}
        quote = str(ev.get("quote") or "").strip()
        docs = ev.get("doc_evidence") or record.get("doc_evidence") or []
        explicit = bool(quote) or bool(docs)
        # A bare statistical summary pasted with doc snippets is not an explicit rule.
        text = (quote + " " + " ".join(str(d.get("quote") or "") for d in docs if isinstance(d, dict))).lower()
        strong = bool(re.search(r"(唯一|至多|只能|不能同时|仅能|不可同时|单值|一个主体.*只)", text)) if text else False
        if explicit and (strong or record.get("human_approved") or
                         (ev.get("shadow_passed") and ev.get("model_review") and quote)):
            return "active", ""
        if explicit:
            return "quarantined", "仅有文档片段，缺少明确唯一性/排他性表述，需显式授权"
        return "candidate", "缺少可定位原文依据"
    if origin in ("statistical", "model", "llm", "both"):
        return "quarantined", "高风险规则仅有统计/模型依据，已隔离，需显式授权"
    return "active", ""


def schema_rule_candidates(schema: dict | None, *, records: dict | None = None,
                           project_id: int | None = None,
                           snapshot: str | None = None) -> list[RuleV2]:
    """Adapt existing schema axioms/subclass declarations to rule.v2.

    Never invents stronger business predicates. High-risk statistical axioms are
    quarantined instead of being silently executed for identity merging/constraints.
    """
    schema = schema if isinstance(schema, dict) else {}
    aliases = {str(c.get("id")): c["label"] for c in schema.get("classes") or []
               if isinstance(c, dict) and c.get("id") and isinstance(c.get("label"), str)}
    labels = {str(c.get("label")) for c in schema.get("classes") or []
              if isinstance(c, dict) and isinstance(c.get("label"), str)}
    rules: list[RuleV2] = []

    def scope() -> dict:
        return {k: v for k, v in (("project_id", project_id), ("snapshot", snapshot)) if v is not None}

    # 1) Explicit subclass declarations (including legacy parent_classes).
    for c in schema.get("classes") or []:
        if not (isinstance(c, dict) and isinstance(c.get("label"), str)):
            continue
        child = c["label"]
        raw = c.get("parent_classes") or []
        if isinstance(raw, str):
            raw = [raw]
        for parent_raw in raw:
            parent = aliases.get(str(parent_raw), str(parent_raw))
            if parent not in labels or parent == child:
                continue
            key = f"subclass_of:{child}|{parent}"
            rec = _record_for(records, key)
            origin = str(rec.get("origin") or "axiom")
            state, reason = _evidence_state(origin, rec, high_risk=True, kind="subclass", child=child, parent=parent)
            rules.append(RuleV2(
                id=f"axiom:{key}", kind="subclass", origin=origin if origin in ORIGINS else "axiom",
                state=state, scope=scope(), name=f"{child} 是 {parent} 的子类",
                evidence=_ev_list(rec.get("evidence")), reason=reason,
                meta={"child": child, "parent": parent,
                      "evidence_level": origin},
            ))
    # 2) Object-property axioms.
    for op in schema.get("object_properties") or []:
        if not (isinstance(op, dict) and isinstance(op.get("label"), str)):
            continue
        pred = op["label"]
        if op.get("symmetric") is True:
            key = f"symmetric:{pred}"
            rec = _record_for(records, key)
            rules.append(RuleV2(id=f"axiom:{key}", kind="symmetric", origin="axiom",
                                state="active", scope=scope(), name=f"{pred} 对称",
                                evidence=_ev_list(rec.get("evidence")), meta={"predicate": pred}))
        if op.get("transitive") is True:
            key = f"transitive:{pred}"
            rec = _record_for(records, key)
            rules.append(RuleV2(id=f"axiom:{key}", kind="transitive", origin="axiom",
                                state="active", scope=scope(), name=f"{pred} 传递",
                                evidence=_ev_list(rec.get("evidence")), meta={"predicate": pred}))
        inv = op.get("inverse_of")
        if isinstance(inv, str) and inv and inv != pred:
            pair = sorted([pred, inv])
            key = f"inverse_of:{pair[0]}|{pair[1]}"
            rec = _record_for(records, key)
            rules.append(RuleV2(id=f"axiom:{key}", kind="inverse", origin="axiom",
                                state="active", scope=scope(), name=f"{pred} 与 {inv} 互逆",
                                evidence=_ev_list(rec.get("evidence")), meta={"predicates": [pred, inv]}))
        parent = op.get("subproperty_of")
        if isinstance(parent, str) and parent and parent != pred:
            key = f"subproperty_of:{pred}|{parent}"
            rec = _record_for(records, key)
            rules.append(RuleV2(id=f"axiom:{key}", kind="subproperty", origin="axiom",
                                state="active", scope=scope(), name=f"{pred} 是 {parent} 的子关系",
                                evidence=_ev_list(rec.get("evidence")),
                                meta={"child": pred, "parent": parent}))
        for flag in ("functional", "inverse_functional"):
            snapshot_hash = (op.get("snapshot_constraints") or {}).get(flag)
            if snapshot_hash and not op.get(flag):
                key = f"{flag}:{pred}"
                rec = _record_for(records, key)
                ev = rec.get("evidence") or {}
                if (ev.get("tier") == "snapshot" and ev.get("relation_snapshot") == snapshot_hash
                        and ev.get("model_review") and ev.get("shadow_passed") is True):
                    label = "起点最多对应一个终点" if flag == "functional" else "终点最多对应一个起点"
                    rules.append(RuleV2(id=f"axiom:{key}", kind=flag, origin="model",
                        state="active", scope=scope(), name=f"{pred} · 快照内{label}",
                        reason=str(ev["model_review"]), evidence=[ev],
                        meta={"predicate": pred, "relation_snapshot": snapshot_hash,
                              "evidence_level": "snapshot"}))
            if op.get(flag) is True:
                key = f"{flag}:{pred}"
                rec = _record_for(records, key)
                origin = str(rec.get("origin") or "axiom")
                state, reason = _evidence_state(origin, rec, high_risk=True)
                rules.append(RuleV2(
                    id=f"axiom:{key}", kind=flag, origin=origin if origin in ORIGINS else "axiom",
                    state=state, scope=scope(), name=f"{pred} 满足 {flag}",
                    evidence=_ev_list(rec.get("evidence")), reason=reason,
                    meta={"predicate": pred, "class": op.get("domain") or "",
                          "evidence_level": origin}))
        for index, restr in enumerate(op.get("cardinality_restrictions") or []):
            if not isinstance(restr, dict):
                continue
            key = f"cardinality:{pred}#{index}"
            rec = _record_for(records, key)
            origin = str(rec.get("origin") or "axiom")
            state, reason = _evidence_state(origin, rec, high_risk=True)
            rules.append(RuleV2(
                id=f"axiom:{key}", kind="cardinality", origin=origin if origin in ORIGINS else "axiom",
                state=state, scope=scope(), name=f"{pred} 基数约束",
                evidence=_ev_list(rec.get("evidence")), reason=reason,
                meta={"predicate": pred, "class": restr.get("class") or op.get("domain") or "",
                      "min": restr.get("min"), "max": restr.get("max"),
                      "evidence_level": origin}))
    # 3) Disjoint classes.
    seen_disjoint: set[tuple[str, str]] = set()
    for c in schema.get("classes") or []:
        if not (isinstance(c, dict) and isinstance(c.get("label"), str)):
            continue
        for peer in c.get("disjoint_with") or []:
            if not isinstance(peer, str) or peer == c["label"] or peer not in labels:
                continue
            pair = tuple(sorted((c["label"], peer)))
            if pair in seen_disjoint:
                continue
            seen_disjoint.add(pair)
            key = f"disjoint_with:{pair[0]}|{pair[1]}"
            rec = _record_for(records, key)
            rules.append(RuleV2(id=f"axiom:{key}", kind="disjoint", origin="axiom",
                                state="active", scope=scope(), name=f"{pair[0]} 与 {pair[1]} 互斥",
                                evidence=_ev_list(rec.get("evidence")), meta={"classes": list(pair)}))
    return rules


def dedupe_rules(rules: Iterable[RuleV2]) -> tuple[list[RuleV2], list[RuleV2]]:
    """Merge identical semantic rules; keep the strongest state and combine evidence."""
    by_fp: dict[str, RuleV2] = {}
    duplicates: list[RuleV2] = []
    strength = {"active": 5, "quarantined": 4, "candidate": 3, "disabled": 2, "stale": 1, "rejected": 0}
    for rule in rules:
        fp = rule.fingerprint()
        existing = by_fp.get(fp)
        if existing is None:
            by_fp[fp] = copy.deepcopy(rule)
            continue
        duplicates.append(rule)
        if strength.get(rule.state, 0) > strength.get(existing.state, 0):
            merged_evidence = existing.evidence + rule.evidence
            keep = copy.deepcopy(rule)
            keep.evidence = merged_evidence
            by_fp[fp] = keep
        else:
            existing.evidence = existing.evidence + rule.evidence
    return list(by_fp.values()), duplicates


def to_json(rules: Iterable[RuleV2]) -> list[dict]:
    return [r.to_dict() for r in rules]


def rule_text(rule: RuleV2) -> str:
    """Human-readable 'when ... then ...' description for UI and reports."""
    kind = rule.kind
    if kind == "implication":
        parts = []
        for step in [*rule.body, *rule.conditions]:
            if not isinstance(step, dict):
                continue
            if step.get("attr") or step.get("attribute"):
                parts.append(f"{step.get('var', 'x')}.{step.get('attr') or step.get('attribute')} "
                             f"{step.get('op')} {step.get('value')}")
            else:
                s, p, o = step.get("s"), step.get("p"), step.get("o")
                cls_s = (rule.variables or {}).get(s, "")
                parts.append(f"{s}（{cls_s}）—{p}→ {o}" if cls_s else f"{s} —{p}→ {o}")
        head = rule.head or {}
        if head.get("o") is None:
            conclusion = f"{head.get('s')} 满足「{head.get('p')}」"
        else:
            conclusion = f"{head.get('s')} —{head.get('p')}→ {head.get('o')}"
        return ("当 " + " 且 ".join(parts) + " 时，可推出 " + conclusion) if parts else conclusion
    if kind == "subclass":
        return f"当 X 属于「{rule.meta.get('child')}」时，可推出 X 属于「{rule.meta.get('parent')}」"
    if kind == "subproperty":
        return f"当 X —{rule.meta.get('child')}→ Y 时，可推出 X —{rule.meta.get('parent')}→ Y"
    if kind == "inverse":
        pair = rule.meta.get("predicates") or ["", ""]
        return f"若 X —{pair[0]}→ Y，则 Y —{pair[1]}→ X；反向同理"
    if kind == "symmetric":
        return f"若 X —{rule.meta.get('predicate')}→ Y，则 Y —{rule.meta.get('predicate')}→ X"
    if kind == "transitive":
        return f"若 X —{rule.meta.get('predicate')}→ Y 且 Y —{rule.meta.get('predicate')}→ Z，则 X —{rule.meta.get('predicate')}→ Z"
    if kind == "functional":
        return f"每个 X 至多关联一个 Y（{rule.meta.get('predicate')}，数据校验）"
    if kind == "inverse_functional":
        return f"每个 Y 至多对应一个 X（{rule.meta.get('predicate')}，数据校验）"
    if kind == "cardinality":
        return (f"「{rule.meta.get('class') or '主体'}」经 {rule.meta.get('predicate')} "
                f"关联数量限 min={rule.meta.get('min')} max={rule.meta.get('max')}")
    if kind == "disjoint":
        pair = rule.meta.get("classes") or ["", ""]
        return f"「{pair[0]}」与「{pair[1]}」互斥"
    if kind == "aggregate":
        return f"按 {rule.meta.get('group_by')} 分组去重计数"
    return rule.name or rule.id


def rule_from_axiom_payload(payload: dict, *, project_id: int | None = None,
                            snapshot: str | None = None, review_id: int | None = None) -> RuleV2 | None:
    """Adapt a review-item axiom suggestion payload to a non-executable candidate rule."""
    kind = str((payload or {}).get("kind") or "")
    scope = {k: v for k, v in (("project_id", project_id), ("snapshot", snapshot)) if v is not None}
    rid = f"review:{review_id}" if review_id is not None else f"review:{kind}"
    if kind in ("functional", "inverse_functional", "symmetric", "transitive"):
        pred = str(payload.get("predicate") or "")
        if not pred:
            return None
        return RuleV2(id=rid, kind=kind, origin=str(payload.get("source") or "model"),
                      state="candidate", scope=scope, name=str(payload.get("summary") or "")[:200],
                      evidence=[payload.get("evidence") or {}] if isinstance(payload.get("evidence"), dict) else [],
                      reason="模型/统计公理候选，需明确授权后才能执行",
                      meta={"predicate": pred, "evidence_level": "model_suggestion"})
    if kind == "cardinality":
        pred = str(payload.get("predicate") or "")
        if not pred:
            return None
        return RuleV2(id=rid, kind="cardinality", origin=str(payload.get("source") or "model"),
                      state="candidate", scope=scope, name=str(payload.get("summary") or "")[:200],
                      evidence=[payload.get("evidence") or {}] if isinstance(payload.get("evidence"), dict) else [],
                      reason="模型/统计基数候选，需明确授权后才能执行",
                      meta={"predicate": pred, "class": payload.get("class") or "",
                            "min": payload.get("min_card") if payload.get("min_card") is not None else payload.get("min"),
                            "max": payload.get("max_card") if payload.get("max_card") is not None else payload.get("max"),
                            "evidence_level": "model_suggestion"})
    if kind == "subclass_of":
        classes = payload.get("classes") or []
        if len(classes) < 2:
            return None
        return RuleV2(id=rid, kind="subclass", origin=str(payload.get("source") or "model"),
                      state="candidate", scope=scope, name=str(payload.get("summary") or "")[:200],
                      evidence=[payload.get("evidence") or {}] if isinstance(payload.get("evidence"), dict) else [],
                      reason="模型/名称相似子类候选，需明确授权后才能执行",
                      meta={"child": classes[0], "parent": classes[1],
                            "evidence_level": "model_suggestion"})
    if kind == "disjoint_with":
        classes = payload.get("classes") or []
        if len(classes) < 2:
            return None
        return RuleV2(id=rid, kind="disjoint", origin=str(payload.get("source") or "model"),
                      state="candidate", scope=scope, name=str(payload.get("summary") or "")[:200],
                      evidence=[payload.get("evidence") or {}] if isinstance(payload.get("evidence"), dict) else [],
                      reason="模型/统计互斥候选，需明确授权后才能执行",
                      meta={"classes": classes[:2], "evidence_level": "model_suggestion"})
    if kind == "inverse_of":
        pair = payload.get("predicates") or []
        if len(pair) < 2:
            return None
        return RuleV2(id=rid, kind="inverse", origin=str(payload.get("source") or "model"),
                      state="candidate", scope=scope, name=str(payload.get("summary") or "")[:200],
                      evidence=[payload.get("evidence") or {}] if isinstance(payload.get("evidence"), dict) else [],
                      reason="模型/统计互逆候选，需明确授权后才能执行",
                      meta={"predicates": pair[:2], "evidence_level": "model_suggestion"})
    if kind == "subproperty_of":
        pred, parent = payload.get("predicate"), payload.get("value")
        if not (pred and parent):
            return None
        return RuleV2(id=rid, kind="subproperty", origin=str(payload.get("source") or "model"),
                      state="candidate", scope=scope, name=str(payload.get("summary") or "")[:200],
                      evidence=[], reason="子属性候选，需明确授权后才能执行",
                      meta={"child": pred, "parent": parent, "evidence_level": "model_suggestion"})
    return None


def composition_description(rule: RuleV2) -> tuple[str, str]:
    """Use the compiled conclusion and directed premises, never a stronger model title."""
    def term(step, key):
        value = str(step.get(key) or "")
        return str(rule.variables.get(value) or value)
    head = rule.head or {}
    left, right = term(head, "s"), term(head, "o")
    title = (f"两个{left}{head.get('p', '')}" if rule.meta.get("shared_target") and left == right
             else f"{left} {head.get('p', '')} {right}")
    basis = "；".join(f"{term(step,'s')} —{step.get('p','')}→ {term(step,'o')}" for step in rule.body)
    if rule.meta.get("shared_target"):
        basis = f"两个不同对象指向同一目标（{basis}）"
    return title, basis
