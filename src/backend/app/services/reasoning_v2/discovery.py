"""R1 unified discovery orchestration: document rules, axioms, structural paths,
and statistical patterns run independently. Empty document rules never block others.

All candidates are shadow-only unless evidence gates pass in quality.py.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter, defaultdict
from typing import Any, Iterable

from app.services.reasoning_v2.engine import GraphSnapshot, Limits
from app.services.reasoning_v2.quality import (
    classify_evidence, may_auto_enable, risk_report, verify_document_rule,
)
from app.services.reasoning_v2.rules import (
    RuleV2, SchemaContext, build_schema_context, dedupe_rules,
    schema_rule_candidates, validate_rule,
)

DISCOVERY_VERSION = "discovery.v4"
POLICY_VERSION = "policy.v2"
PROMPT_VERSION = "rule-prompt.v2"
MAX_PATTERNS = 24
MAX_SAMPLES = 5
_STRUCTURAL_PREDS = {"instance_of", "rdf:type", "type", "subclass_of",
                     "rdfs:subclassof", "subclassof"}


def discovery_fingerprint(graph: GraphSnapshot, schema: dict | None, *,
                          doc_rules: list | None = None, document_hashes: list | None = None,
                          model_id: str | None = None, policy: str = POLICY_VERSION) -> str:
    payload = {
        "graph": graph.snapshot or graph.generation,
        "facts": len(graph.facts),
        "nodes": len(graph.nodes),
        "schema": {
            "classes": sorted(str(c.get("label")) for c in (schema or {}).get("classes") or []
                              if isinstance(c, dict)),
            "predicates": sorted(str(o.get("label")) for o in (schema or {}).get("object_properties") or []
                                 if isinstance(o, dict)),
            "axiom_records": sorted(((schema or {}).get("axiom_records") or {}).keys())
            if isinstance(schema, dict) else [],
        },
        "doc_rules": doc_rules or [],
        "document_hashes": sorted(document_hashes or []),
        "model_id": model_id or "",
        "policy": policy,
        "prompt": PROMPT_VERSION,
        "version": DISCOVERY_VERSION,
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                     default=str).encode("utf-8")).hexdigest()


def _node_class(graph: GraphSnapshot, nid: int) -> str:
    node = graph.nodes.get(nid)
    return (node.ontology_class or node.kind) if node else ""


def _channel(status: str, *, reason: str = "", **extra) -> dict:
    return {"status": status, "reason": reason, "candidates": 0, "accepted": 0,
            "deduped": 0, "rejected": [], **extra}


def _source_facts(graph: GraphSnapshot):
    for fact in graph.facts:
        if fact.status not in ("auto", "approved"):
            continue
        if fact.src not in graph.nodes or fact.dst not in graph.nodes or fact.src == fact.dst:
            continue
        yield fact



_NUM_OPS = (("不低于", ">="), ("不小于", ">="), ("大于等于", ">="),
            ("不超过", "<="), ("不高于", "<="), ("小于等于", "<="),
            ("超过", ">"), ("大于", ">"), ("低于", "<"), ("小于", "<"))
_CONNECTORS = ("则", "那么", "意味着", "=>", "⇒", "->")


def _num_condition(text: str, schema: dict, class_labels: list[str]) -> list[dict] | None:
    conditions: list[dict] = []
    ops = "|".join(name for name, _ in _NUM_OPS)
    for match in re.finditer(r"([\u4e00-\u9fff]{2,16}?)(" + ops + r"|>=|<=|>|<)\s*(-?\d+(?:\.\d+)?)", text):
        raw_attr, op_word, raw_val = match.group(1), match.group(2), match.group(3)
        attr = raw_attr
        for cls in sorted(class_labels, key=len, reverse=True):
            if attr.startswith(cls) and len(attr) > len(cls):
                attr = attr[len(cls):]
                break
        attr = attr[-8:].strip() or raw_attr
        op = dict(_NUM_OPS).get(op_word, op_word)
        try:
            value = float(raw_val)
            value = int(value) if value.is_integer() else value
        except ValueError:
            return None
        conditions.append({"var": "x", "attr": attr, "op": op, "value": value})
    return conditions


def _status_conditions(text: str, schema: dict) -> list[dict]:
    out: list[dict] = []
    dts = [str(dp.get("name") or "") for dp in schema.get("datatype_properties") or []
           if isinstance(dp, dict) and dp.get("name")]
    if dts:
        for attr in dts:
            core = attr.replace("状态", "").replace("标志", "")
            if core and core in text:
                # Only attach a boolean condition when the text clearly states passed/not passed.
                if re.search(r"(未通过|不通过|未完成|未复核|否)" + re.escape(core), text) or \
                        re.search(re.escape(core) + r"(未通过|不通过|未完成|未复核)", text):
                    out.append({"var": "x", "attr": attr, "op": "==", "value": "否"})
                elif re.search(r"(已通过|通过|已完成|已复核|合格)" + re.escape(core), text) or \
                        re.search(re.escape(core) + r"(已通过|通过|已完成|已复核|合格)", text):
                    out.append({"var": "x", "attr": attr, "op": "==", "value": "是"})
    if not out:
        # Generic boolean status phrasing: "已通过复核的申请" -> attr 复核状态 = 是
        m = re.search(r"(?:已通过|已复核|已完成|已批准)([\u4e00-\u9fff]{2,4}?)(?:的|者|，|,|。|$|\s)", text)
        if m:
            out.append({"var": "x", "attr": m.group(1) + "状态", "op": "==", "value": "是"})
        m = re.search(r"(?:未通过|未复核|未完成|未批准)([\u4e00-\u9fff]{2,4}?)(?:的|者|，|,|。|$|\s)", text)
        if m:
            out.append({"var": "x", "attr": m.group(1) + "状态", "op": "==", "value": "否"})
    return out


def parse_document_statement(raw: dict, schema: dict | None, *,
                             predicate_weights: dict | None = None) -> tuple[RuleV2 | None, str]:
    """Deterministic parser for explicit Chinese implication statements.

    Handles single/multi-premise predicates, shared middle classes and typed
    attribute conditions. Anything with exceptions/negation/time windows is left
    as a candidate (never stripped). Unrecognized wording returns None so the model
    channel can handle it instead.
    """
    schema = schema if isinstance(schema, dict) else {}
    statement = str(raw.get("statement") or raw.get("text") or "").strip()
    if not statement:
        return None, "规则语句为空"
    # Strip section headings/titles such as "客户合同关联产品的确定条件：..."
    if "：" in statement:
        head, tail = statement.split("：", 1)
        if len(tail.strip()) >= 6:
            statement = tail.strip()
    elif ":" in statement and len(statement.split(":", 1)[1].strip()) >= 6:
        statement = statement.split(":", 1)[1].strip()
    if re.search(r"除外|除非|例外|但是|不过|然而|negation|not\b", statement):
        # Parse risk wording as candidate only; do not strip conditions.
        pass
    ctx = build_schema_context(schema)
    classes = [c for c in ctx.classes if c]
    ops = [op for op in schema.get("object_properties") or []
           if isinstance(op, dict) and isinstance(op.get("label"), str)]
    ops_by_label = {op["label"]: op for op in ops}
    left, right, connector = statement, "", ""
    for conn in _CONNECTORS:
        if conn in statement:
            idx = statement.find(conn)
            left, right, connector = statement[:idx], statement[idx + len(conn):], conn
            break
    variables: dict[str, str] = {}
    var_order: list[str] = []
    var_by_class: dict[str, str] = {}

    def var_for(cls: str) -> str:
        if cls not in var_by_class:
            name = "xyzuvw"[len(var_order)] if len(var_order) < 6 else f"v{len(var_order)}"
            var_by_class[cls] = name
            variables[name] = cls
            var_order.append(name)
        return var_by_class[cls]

    def resolve_cls(raw_cls: Any) -> str:
        if not isinstance(raw_cls, str):
            return ""
        return raw_cls if raw_cls in ctx.classes or not ctx.classes else raw_cls

    # Candidate relation predicates inside left side. Prefer predicates that exist in
    # observed graph facts (weights) and drop overlapping/synonymous labels.
    weights = predicate_weights or {}
    present = []
    for label, op in ops_by_label.items():
        if label and label in left:
            pos = left.find(label)
            present.append((pos, label, op))
    present.sort(key=lambda x: (-int(weights.get(x[1], 0)), -len(x[1]), x[0]))
    body: list[dict] = []
    used_preds: set[str] = set()
    used_spans: list[tuple[int, int]] = []
    used_pairs: set[tuple[str, str]] = set()
    for pos, label, op in present:
        if label in used_preds:
            continue
        span = (pos, pos + len(label))
        if any(a <= span[0] < b or a < span[1] <= b or span[0] <= a and b <= span[1]
               for a, b in used_spans):
            continue
        domain, rng = resolve_cls(op.get("domain")), resolve_cls(op.get("range"))
        if not domain or not rng:
            continue
        if (domain, rng) in used_pairs:
            continue
        # Reuse a variable already bound to the shared class (exact class, not name).
        sv = var_for(domain)
        ov = var_for(rng)
        if sv == ov:
            continue
        body.append({"s": sv, "p": label, "o": ov})
        used_preds.add(label)
        used_spans.append(span)
        used_pairs.add((domain, rng))
    # Same-type roles require explicit identifiers, never collapse them by class.
    def role_steps(fragment):
        roles = []
        for label, op in ops_by_label.items():
            cls = op.get("domain")
            if not isinstance(cls, str) or not cls or cls != op.get("range"):
                continue
            token = re.escape(cls) + r"([a-zA-Z0-9_]+|甲|乙|丙|丁|戊)"
            for match in re.finditer(token + re.escape(label) + token, re.sub(r"\s+", "", fragment)):
                roles.append((match.start(), cls, match[1], label, match[2]))
        return sorted(roles)

    same_roles = role_steps(left)
    if same_roles:
        conclusions = role_steps(right)
        if body or len(conclusions) != 1:
            return None, "同类对象的前提或结论角色不明确"
        aliases = {}
        def role(cls, tag):
            return aliases.setdefault((cls, tag), f"v{len(aliases)}")
        links = [{"s": role(c, a), "p": pred, "o": role(c, b)} for _, c, a, pred, b in same_roles]
        _, c, a, pred, b = conclusions[0]
        if (c, a) not in aliases or (c, b) not in aliases:
            return None, "结论包含未绑定的角色"
        quote = str(raw.get("evidence") or "").strip()
        return RuleV2(id="doc:" + hashlib.sha256(statement.encode()).hexdigest()[:16],
                      kind="implication", origin="document", state="candidate",
                      variables={v: cls for (cls, tag), v in aliases.items()}, body=links,
                      head={"s": role(c, a), "p": pred, "o": role(c, b)}, name=statement[:120],
                      evidence=[{"quote": quote, "document_id": raw.get("document_id"),
                                 "chunk": raw.get("chunk_index")}]), ""
    attr_conditions = _num_condition(left or statement, schema, classes) or []
    status = _status_conditions(left or statement, schema)
    attr_conditions.extend(status)
    statement_classes = [c for c in classes if c and c in statement]
    subject_cls = ""
    if attr_conditions:
        if not var_order:
            subject_cls = max(statement_classes,
                              key=lambda c: (statement.count(c) * len(c), len(c)), default="") \
                or (classes[0] if classes else "对象")
            if subject_cls:
                var_for(subject_cls)
        else:
            subject_cls = variables.get(var_order[0], "")
        for cond in attr_conditions:
            cond["var"] = var_order[0]
        conditions_body = [c for c in attr_conditions]
    else:
        conditions_body = []
    body = body + conditions_body
    if not body:
        return None, "未识别到可执行前提（谓词/属性条件）"

    # Head predicate: prefer a declared predicate appearing in right, else at the end.
    head_label = None
    head_op = None
    if right:
        candidates = [(right.find(label), label, op) for label, op in ops_by_label.items()
                      if label in right and label not in used_preds]
        candidates.sort(key=lambda x: (-int(weights.get(x[1], 0)), -len(x[1]), x[0]))
        if candidates:
            head_label, head_op = candidates[0][1], candidates[0][2]
    if head_label is None:
        tail_candidates = [(statement.find(label), label, op) for label, op in ops_by_label.items()
                           if label in statement and label not in used_preds]
        tail_candidates.sort(key=lambda x: (x[0], -len(x[1])))
        if tail_candidates:
            head_label, head_op = tail_candidates[-1][1], tail_candidates[-1][2]
    if not head_label and attr_conditions and var_order:
        # Generic unary head phrase after the subject class mention, e.g.
        # "…且已通过复核的申请进入二级审批" -> predicate 进入二级审批.
        cls = subject_cls or variables.get(var_order[0], "")
        if cls and cls in statement:
            tail = statement.rsplit(cls, 1)[-1].lstrip("的 ").strip()
            tail = re.split(r"[，,。；;！？]", tail)[0].strip()
            if 2 <= len(tail) <= 24 and not re.search(r"^(?:是|为|有|可以|能够|不会|不能)", tail):
                head_label = tail
    if not head_label:
        return None, "未识别到结论谓词"
    hdom, hrng = resolve_cls((head_op or {}).get("domain")), resolve_cls((head_op or {}).get("range"))
    if hdom and hdom in var_by_class:
        hs = var_by_class[hdom]
    elif var_order:
        hs = var_order[0]
    else:
        return None, "结论主语类型未绑定"
    if not hrng:
        head = {"s": hs, "p": head_label}
    else:
        if hrng not in var_by_class:
            return None, f"结论宾语类「{hrng}」未在前提中绑定"
        head = {"s": hs, "p": head_label, "o": var_by_class[hrng]}
    quote = str(raw.get("evidence") or "").strip()
    evidence = []
    if quote:
        ev = {"quote": quote}
        if raw.get("document_id") is not None:
            ev["document_id"] = raw.get("document_id")
        if raw.get("chunk_index") is not None:
            ev["chunk"] = raw.get("chunk_index")
        evidence.append(ev)
    rule = RuleV2(
        id=f"doc:{hashlib.sha256((statement + quote).encode('utf-8')).hexdigest()[:12]}",
        kind="implication", origin="document", state="candidate",
        name=statement[:120], variables=variables, body=body, head=head,
        evidence=evidence, scope={"snapshot": None},
        conditions=[{"type": "exception", "text": statement}] if re.search(r"除外|除非|例外", statement) else [],
    )
    issues = validate_rule(rule, ctx)
    if issues:
        rule.reason = "；".join(i["message"] for i in issues[:3])
        rule.state = "candidate"
        return rule, rule.reason
    return rule, ""



def extract_explicit_subclasses(chunks: list[dict] | None) -> list[dict]:
    """Deterministic scan for explicit natural-language subclass declarations."""
    out: dict[tuple[str, str], dict] = {}
    for ch in chunks or []:
        text = str(ch.get("text") or "")
        for sentence in re.split(r"[。！？；;\n]", text):
            sentence = sentence.strip()
            if not sentence or len(sentence) > 240:
                continue
            for m in re.finditer(
                    r"([\u4e00-\u9fffA-Za-z0-9_]{1,20})是([\u4e00-\u9fffA-Za-z0-9_]{1,20})的子类",
                    sentence):
                child, parent = m.group(1).strip(), m.group(2).strip()
                if not child or not parent or child == parent:
                    continue
                key = (child, parent)
                if key not in out:
                    out[key] = {
                        "child": child, "parent": parent,
                        "document_id": ch.get("document_id"),
                        "chunk": ch.get("chunk_index"),
                        "quote": sentence[:300],
                    }
    return list(out.values())


def discover_document_rules(doc_rules: list[dict] | None, *, schema: dict | None = None,
                            chunks: list[dict] | None = None, db=None,
                            project_id: int | None = None,
                            proposed_rules: list[RuleV2] | None = None,
                            llm_status: dict | None = None,
                            predicate_weights: dict | None = None) -> tuple[dict, list[RuleV2]]:
    """Verify document-level rules and model-proposed rules against raw text."""
    ctx = build_schema_context(schema or {})
    rules = list(doc_rules or [])
    proposed = list(proposed_rules or [])
    channel = _channel("not_run", reason="没有可分析的原文档规则素材，跳过原文通道",
                       model_called=False, prompt_version=PROMPT_VERSION,
                       material_count=0)
    if rules or proposed:
        channel["status"] = "ok"
        channel["material_count"] = len(rules) + len(proposed)
        channel["reason"] = ""
    produced: list[RuleV2] = []
    if rules:
        channel["candidates"] = (channel.get("candidates") or 0) + len(rules)
        seen: set[str] = set()
        for idx, raw in enumerate(rules):
            if not isinstance(raw, dict):
                channel["rejected"].append({"index": idx, "reason": "规则素材格式无效"})
                continue
            # Accept structured rule.v2-like entries or simple {statement,evidence}.
            if raw.get("body") and raw.get("head"):
                raw = dict(raw)
                if isinstance(raw.get("evidence"), str):
                    raw["evidence"] = [{"quote": raw["evidence"], "document_id": raw.get("document_id"),
                                        "chunk": raw.get("chunk_index")}]
                rule = RuleV2.from_dict({**raw, "id": raw.get("id") or f"doc:{idx}",
                                         "origin": "document", "state": "candidate", "meta": {}})
            else:
                statement = str(raw.get("statement") or raw.get("text") or "").strip()
                channel.setdefault("statements", []).append(statement[:300])
                # Deterministic structured parse of explicit implication wording; if it
                # cannot be represented safely, keep it as an auditable rejected material.
                parsed, parse_reason = parse_document_statement(
                    raw, schema or {}, predicate_weights=predicate_weights)
                if parsed is None:
                    channel["rejected"].append({
                        "index": idx,
                        "reason": parse_reason or "原文规则未形式化（缺少可执行变量绑定），保持素材记录",
                    })
                    continue
                fp_parsed = parsed.fingerprint()
                if fp_parsed in seen:
                    channel["deduped"] += 1
                    continue
                seen.add(fp_parsed)
                issues_parsed = validate_rule(parsed, ctx)
                if issues_parsed:
                    parsed.state = "candidate"
                    parsed.reason = "；".join(i["message"] for i in issues_parsed[:3])
                    channel["rejected"].append({"index": idx, "reason": parsed.reason})
                    produced.append(parsed)
                    continue
                verification = verify_document_rule(
                    parsed, parsed.evidence, chunks, db=db, project_id=project_id)
                parsed.meta["evidence_level"] = verification["evidence_level"]
                ok, why = may_auto_enable(parsed, verification)
                parsed.evidence = verification["quotes"] or parsed.evidence
                if ok:
                    parsed.state = "active"
                    channel["accepted"] += 1
                else:
                    parsed.state = "candidate"
                    parsed.reason = why or "；".join(verification["issues"][:3])
                    channel["rejected"].append({"index": idx, "reason": parsed.reason})
                produced.append(parsed)
                continue
            fp = rule.fingerprint()
            if fp in seen:
                channel["deduped"] += 1
                continue
            seen.add(fp)
            issues = validate_rule(rule, ctx)
            if issues:
                rule.state = "candidate"
                rule.reason = "；".join(i["message"] for i in issues[:3])
                channel["rejected"].append({"index": idx, "reason": rule.reason})
                produced.append(rule)
                continue
            evidence = rule.evidence or [dict(e, quote=str(e.get("quote") or e.get("evidence") or ""))
                                         for e in raw.get("evidence") or [] if isinstance(e, dict)]
            verification = verify_document_rule(rule, evidence, chunks, db=db, project_id=project_id)
            ok, why = may_auto_enable(rule, verification)
            rule.meta["evidence_level"] = verification["evidence_level"]
            rule.evidence = verification["quotes"]
            if ok:
                rule.state = "active"
                channel["accepted"] += 1
            else:
                rule.state = "candidate"
                rule.reason = why or "；".join(verification["issues"][:3])
                channel["rejected"].append({"index": idx, "reason": rule.reason})
            produced.append(rule)
    # Model-proposed rules are evaluated only against verified document evidence.
    for cand in proposed:
        channel.setdefault("proposed", 0)
        channel["proposed"] += 1
        fp = cand.fingerprint()
        issues = validate_rule(cand, ctx)
        verification = verify_document_rule(cand, cand.evidence, chunks, db=db, project_id=project_id) \
            if cand.evidence else {"verified": False, "verified_quote": False, "explicit": False,
                                   "evidence_level": "unknown", "quotes": [], "issues": ["缺少原文引用"]}
        cand.meta["evidence_level"] = verification["evidence_level"]
        ok, why = may_auto_enable(cand, verification)
        if issues:
            cand.state = "candidate"
            cand.reason = "；".join(i["message"] for i in issues[:3])
            channel["rejected"].append({"id": cand.id, "reason": cand.reason})
        elif ok:
            cand.state = "active"
            channel["accepted"] += 1
        else:
            cand.state = "candidate"
            cand.reason = why or "；".join(verification["issues"][:3])
            channel["rejected"].append({"id": cand.id, "reason": cand.reason})
        cand.evidence = verification.get("quotes") or cand.evidence
        if fp in {r.fingerprint() for r in produced}:
            channel["deduped"] += 1
            continue
        produced.append(cand)
    if llm_status:
        channel["llm"] = llm_status
        channel["model_called"] = bool(llm_status.get("called"))
    channel["candidates"] = max(channel.get("candidates", 0), len(produced))
    if (rules or proposed) and not produced:
        channel["status"] = "no_result"
        channel["reason"] = "原文材料存在，但未形成可执行/候选规则"
    return channel, produced


def discover_axioms(schema: dict | None, *, rules: list[RuleV2] | None = None,
                    records: dict | None = None, project_id: int | None = None,
                    snapshot: str | None = None) -> tuple[dict, list[RuleV2]]:
    declared = schema_rule_candidates(schema or {}, records=records,
                                      project_id=project_id, snapshot=snapshot)
    existing = list(rules or [])
    all_rules, dups = dedupe_rules([*declared, *existing])
    channel = _channel("ok" if declared else "no_result",
                       reason="" if declared else "未发现已声明公理或子类关系",
                       declared=len(declared), duplicate=len(dups),
                       breakdown={})
    for r in declared:
        channel["breakdown"].setdefault(r.kind, {}).setdefault(r.state, 0)
        channel["breakdown"][r.kind][r.state] += 1
        if r.state == "active":
            channel["accepted"] += 1
        elif r.state == "quarantined":
            channel["rejected"].append({"id": r.id, "reason": r.reason or "高风险公理隔离"})
        else:
            channel["candidates"] += 1
    channel["deduped"] = len(dups)
    channel["risk"] = risk_report(declared)
    return channel, all_rules


def discover_structural_paths(graph: GraphSnapshot, *, max_patterns: int = MAX_PATTERNS,
                              limits: Limits | None = None) -> tuple[dict, list[dict]]:
    """Mine repeated exact-ID two-hop paths first, then bounded three-hop extensions."""
    limits = limits or Limits()
    started = time.monotonic()
    channel = _channel("ok", path_budget={"max_patterns": max_patterns,
                                          "max_hops": 3, "work_limit": limits.max_work})
    fact_count = 0
    work = 0
    # sig -> src -> set(dst), plus per-middle incoming/outgoing signatures.
    by_type: dict[tuple[str, str, str], dict[int, set[int]]] = defaultdict(lambda: defaultdict(set))
    in_sigs: dict[int, dict[tuple[str, str, str], set[int]]] = defaultdict(lambda: defaultdict(set))
    out_sigs: dict[int, dict[tuple[str, str, str], set[int]]] = defaultdict(lambda: defaultdict(set))
    out_facts: dict[int, list[tuple[int, str, int]]] = defaultdict(list)
    for fact in _source_facts(graph):
        if str(fact.predicate).casefold().replace("_", "") in {
                "instanceof", "rdftype", "type", "subclassof"}:
            continue
        fact_count += 1
        work += 1
        if limits.cancel:
            limits.cancel()
        if limits.deadline and time.monotonic() >= limits.deadline:
            channel["partial"] = True
            channel["reason"] = "结构发现达到时间上限"
            break
        if work >= limits.max_work:
            channel["partial"] = True
            channel["reason"] = "结构发现达到工作量上限"
            break
        a, b = _node_class(graph, fact.src), _node_class(graph, fact.dst)
        if not a or not b or fact.src == fact.dst:
            continue
        sig = (a, fact.predicate, b)
        by_type[sig][fact.src].add(fact.dst)
        in_sigs[fact.dst][sig].add(fact.src)
        out_sigs[fact.src][sig].add(fact.dst)
        out_facts[fact.src].append((fact.dst, fact.predicate, fact.dst))
    channel["facts_scanned"] = fact_count
    if not by_type:
        channel["status"] = "no_result"
        channel["reason"] = "图中没有可用于结构发现的已核验关系"
        return channel, []

    # Two-hop mining through real middle entity IDs (no class-name stitching).
    pattern_middles: dict[tuple, set[int]] = defaultdict(set)
    pattern_subjects: dict[tuple, set[int]] = defaultdict(set)
    pattern_targets: dict[tuple, set[int]] = defaultdict(set)
    pattern_samples: dict[tuple, list[dict]] = defaultdict(list)
    middles = set(in_sigs) & set(out_sigs)
    for mid in sorted(middles):
        ins = sorted(in_sigs[mid].items(), key=lambda kv: str(kv[0]))
        outs = sorted(out_sigs[mid].items(), key=lambda kv: str(kv[0]))
        for sig1, srcs in ins:
            for sig2, dsts in outs:
                work += 1
                if work % 256 == 0:
                    if limits.cancel:
                        limits.cancel()
                    if limits.deadline and time.monotonic() >= limits.deadline:
                        channel["partial"] = True
                        break
                    if work >= limits.max_work:
                        channel["partial"] = True
                        break
                if len(srcs) == len(dsts) == 1 and srcs == dsts:
                    continue  # Exclude self-returning paths, not all same-class pairs.
                chain = (sig1, sig2)
                pattern_middles[chain].add(mid)
                pattern_subjects[chain].update(srcs)
                pattern_targets[chain].update(dsts)
                if len(pattern_samples[chain]) < MAX_SAMPLES:
                    sample_src, sample_dst = min(srcs), min(dsts)
                    if sample_src == sample_dst:
                        if len(dsts) > 1:
                            sample_dst = min(dsts - {sample_src})
                        else:
                            sample_src = min(srcs - {sample_dst})
                    pattern_samples[chain].append({
                        "middle_id": mid,
                        "middle_label": graph.nodes.get(mid).label if mid in graph.nodes else str(mid),
                        "subject_id": sample_src,
                        "subject_label": graph.nodes.get(sample_src).label if sample_src in graph.nodes else str(sample_src),
                        "object_id": sample_dst,
                        "object_label": graph.nodes.get(sample_dst).label if sample_dst in graph.nodes else str(sample_dst),
                    })
            if channel.get("partial"):
                break
        if channel.get("partial"):
            break

    ordered = sorted(pattern_middles, key=lambda ch: (-len(pattern_middles[ch]), str(ch)))
    patterns: list[dict] = []
    for chain in ordered[:max_patterns]:
        support = len(pattern_middles[chain])
        if support < 2:
            continue
        patterns.append({
            "path": [list(step) for step in chain],
            "support": {
                "distinct_middles": support,
                "distinct_subjects": len(pattern_subjects[chain]),
                "distinct_targets": len(pattern_targets[chain]),
                "samples": len(pattern_samples[chain]),
                "coverage": round(min(1.0, len(pattern_samples[chain]) / support), 3),
            },
            "samples": pattern_samples[chain][:MAX_SAMPLES],
            "origin": "structural",
            "semantics": "存在中间实体支持的有向连接路径，未断言调用、依赖或故障传播",
        })
    # Three-hop extension: extend frequent 2-hop patterns using real target edges.
    three_hop: dict[tuple, dict] = {}
    if patterns and not channel.get("partial"):
        for base in patterns[:12]:
            sig1, sig2 = tuple(map(tuple, base["path"]))
            targets = pattern_targets[(sig1, sig2)]
            third_counts: dict[tuple, dict] = {}
            for tgt in sorted(targets):
                origins = set()
                for middle in in_sigs[tgt].get(sig2, ()):
                    origins.update(in_sigs[middle].get(sig1, ()))
                for dst, pred, _ in out_facts.get(tgt, ()):
                    work += 1
                    if work % 512 == 0:
                        if limits.cancel:
                            limits.cancel()
                        if limits.deadline and time.monotonic() >= limits.deadline:
                            channel["partial"] = True
                            break
                        if work >= limits.max_work:
                            channel["partial"] = True
                            break
                    cls_b = _node_class(graph, dst)
                    if not cls_b:
                        continue
                    sig3 = (sig2[2], pred, cls_b)
                    if sig1[0] == sig3[2] or sig3 in (sig1, sig2):
                        continue
                    info = third_counts.setdefault((sig1, sig2, sig3),
                                                   {"middles": set(), "subjects": set(), "targets": set()})
                    info["middles"].add(tgt)
                    info["subjects"].update(origins)
                    info["targets"].add(dst)
                if channel.get("partial"):
                    break
            for chain, info in third_counts.items():
                if len(info["middles"]) < 2:
                    continue
                three_hop[chain] = info
            if channel.get("partial"):
                break
    # Leave space for deeper chains even on dense graphs with many two-hop patterns.
    if three_hop and max_patterns >= 4:
        patterns = patterns[:max_patterns - min(len(three_hop), max_patterns // 4)]
    for chain, info in sorted(three_hop.items(),
                              key=lambda kv: (-len(kv[1]["middles"]), str(kv[0])))[:max(0, max_patterns - len(patterns))]:
        patterns.append({
            "path": [list(step) for step in chain],
            "support": {
                "distinct_middles": len(info["middles"]),
                "distinct_subjects": len(info["subjects"]),
                "distinct_targets": len(info["targets"]),
                "samples": 0,
                "coverage": 0.0,
            },
            "samples": [],
            "origin": "structural",
            "semantics": "存在中间实体支持的多跳有向路径，未断言更强业务语义",
        })
    channel["candidates"] = len(pattern_middles) + len(three_hop)
    channel["accepted"] = 0  # structural candidates are shadow-only by default
    channel["mined"] = len(patterns)
    channel["patterns"] = patterns
    channel["selection_limit"] = max_patterns
    channel["eligible_patterns"] = sum(len(ms) >= 2 for ms in pattern_middles.values()) + len(three_hop)
    channel["complete"] = not channel.get("partial", False)
    if not patterns:
        channel["status"] = "no_result"
        channel["reason"] = "没有重复出现的两跳结构路径（需要至少 2 个真实中间实体支持）"
    return channel, patterns


def discover_statistical_patterns(graph: GraphSnapshot, *, chunk_size: int = 5000,
                                 project_id: int | None = None,
                                 snapshot: str | None = None) -> tuple[dict, list[RuleV2]]:
    """Distinct entity/relation statistics and candidate hypotheses (never auto-enabled)."""
    channel = _channel("ok", batches=0, batch_failures=[], uncovered=0,
                       sample_policy="dedup_by_entity_and_relation; balanced_signature_sample")
    # Dedup by (entity id) and relation (s,p,o), excluding candidates/merged/derived.
    facts = list(_source_facts(graph))
    seen_pairs: set[tuple[int, str, int]] = set()
    deduped = []
    for f in facts:
        if str(f.predicate).casefold().replace("_", "") in {
                "instanceof", "rdftype", "type", "subclassof"}:
            continue
        key = (f.src, f.predicate, f.dst)
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        deduped.append(f)
    channel["facts_total"] = len(facts)
    channel["facts_deduped"] = len(deduped)
    signature_counts: Counter = Counter()
    predicate_subjects: dict[str, dict[int, set[int]]] = defaultdict(lambda: defaultdict(set))
    predicate_objects: dict[str, dict[int, set[int]]] = defaultdict(lambda: defaultdict(set))
    predicate_totals: Counter = Counter()
    samples: dict[tuple, list[dict]] = defaultdict(list)
    for batch_start in range(0, len(deduped), chunk_size):
        batch = deduped[batch_start:batch_start + chunk_size]
        channel["batches"] += 1
        try:
            for fact in batch:
                a, b = _node_class(graph, fact.src), _node_class(graph, fact.dst)
                if not a or not b:
                    continue
                sig = (a, fact.predicate, b)
                signature_counts[sig] += 1
                predicate_totals[fact.predicate] += 1
                predicate_subjects[fact.predicate][fact.src].add(fact.dst)
                predicate_objects[fact.predicate][fact.dst].add(fact.src)
                if len(samples[sig]) < 3:
                    samples[sig].append({
                        "subject": graph.nodes[fact.src].label if fact.src in graph.nodes else str(fact.src),
                        "subject_id": fact.src,
                        "object": graph.nodes[fact.dst].label if fact.dst in graph.nodes else str(fact.dst),
                        "object_id": fact.dst,
                        "doc": fact.doc, "chunk": fact.chunk,
                    })
        except Exception as exc:  # noqa: BLE001 —— keep batch failure visible
            channel["batch_failures"].append({"start": batch_start, "reason": str(exc)[:120]})
            channel["status"] = "failed"
    channel["signatures"] = len(signature_counts)
    channel["typed_support"] = [
        {"subject_class": s, "predicate": p, "object_class": o, "support": n,
         "samples": samples[(s, p, o)]}
        for (s, p, o), n in signature_counts.most_common(80)
    ]
    channel["samples_sent"] = sum(len(v) for v in samples.values())
    channel["uncovered"] = max(0, len(signature_counts) - 80)
    candidates: list[RuleV2] = []
    for pred, total in predicate_totals.most_common():
        subs = predicate_subjects[pred]
        objs = predicate_objects[pred]
        if not subs or not objs:
            continue
        multi_sub = {s: sorted(os_) for s, os_ in subs.items() if len(os_) > 1}
        multi_obj = {o: sorted(ss) for o, ss in objs.items() if len(ss) > 1}
        support_f = len(subs) - len(multi_sub)
        denominator_f = len(subs)
        support_inv = len(objs) - len(multi_obj)
        denominator_inv = len(objs)
        counter_f = [{"subject_id": s, "objects": v[:4]} for s, v in list(multi_sub.items())[:3]]
        counter_inv = [{"object_id": o, "subjects": v[:4]} for o, v in list(multi_obj.items())[:3]]
        base_meta = {
            "statistical": True,
            "support": support_f,
            "denominator": denominator_f,
            "rate": round(support_f / max(1, denominator_f), 4),
            "counterexamples": counter_f,
            "scope_note": "统计规律仅在本快照当前样本范围内成立，不代表永久有效公理",
        }
        if not multi_sub and support_f >= 3:
            r = RuleV2(
                id=f"stat:functional:{pred}", kind="functional", origin="statistical",
                state="candidate", name=f"候选（统计）：{pred} 在本样本中为单值",
                scope={k: v for k, v in (("project_id", project_id),
                                         ("snapshot", snapshot or graph.snapshot)) if v is not None},
                evidence=[base_meta], reason="统计样本 100% 单值仅作为候选，不自动升级为唯一性/函数性公理",
                meta={"predicate": pred, "support": support_f, "denominator": denominator_f,
                      "evidence_level": "statistical_sample"},
            )
            candidates.append(r)
        inv_meta = {
            "statistical": True,
            "support": support_inv,
            "denominator": denominator_inv,
            "rate": round(support_inv / max(1, denominator_inv), 4),
            "counterexamples": counter_inv,
            "scope_note": "统计规律仅在本快照当前样本范围内成立，不代表永久有效公理",
        }
        if not multi_obj and support_inv >= 3:
            r = RuleV2(
                id=f"stat:inverse_functional:{pred}", kind="inverse_functional",
                origin="statistical", state="candidate",
                name=f"候选（统计）：{pred} 在本样本中客体唯一",
                scope={k: v for k, v in (("project_id", project_id),
                                         ("snapshot", snapshot or graph.snapshot)) if v is not None},
                evidence=[inv_meta], reason="统计样本 100% 唯一仅作为候选，不自动升级为身份唯一性公理",
                meta={"predicate": pred, "support": support_inv, "denominator": denominator_inv,
                      "evidence_level": "statistical_sample"},
            )
            candidates.append(r)
        channel.setdefault("observations", []).append({
            "predicate": pred, "facts": total,
            "functional": {"support": support_f, "denominator": denominator_f,
                           "multi_subjects": len(multi_sub), "counterexamples": counter_f[:3]},
            "inverse_functional": {"support": support_inv, "denominator": denominator_inv,
                                   "multi_objects": len(multi_obj), "counterexamples": counter_inv[:3]},
        })
    channel["candidates"] = len(candidates)
    channel["accepted"] = 0  # never auto-enable statistical hypotheses
    channel["rules"] = [r.to_dict() for r in candidates]
    if not candidates:
        channel["status"] = "no_result"
        channel["reason"] = "没有可归纳的统计规律（或样本存在反例）"
    return channel, candidates


def discover(graph: GraphSnapshot, schema: dict | None, *, project_id: int | None = None,
             snapshot: str | None = None, doc_rules: list[dict] | None = None,
             proposed_rules: list[RuleV2] | None = None, rules: list[RuleV2] | None = None,
             evidence_chunks: list[dict] | None = None, db=None,
             llm_status: dict | None = None, limits: Limits | None = None) -> dict:
    """Run all four channels independently and return an auditable report."""
    started = time.monotonic()
    schema = schema if isinstance(schema, dict) else {}
    limits = limits or Limits()
    records = ((schema.get("axiom_records") if isinstance(schema.get("axiom_records"), dict)
                else None) or
               ((schema.get("data") or {}).get("axiom_records")
                if isinstance(schema.get("data"), dict) else None))
    from collections import Counter as _Counter
    pred_weights = _Counter(str(f.predicate) for f in _source_facts(graph))
    doc_channel, doc_rules_out = discover_document_rules(
        doc_rules, schema=schema, chunks=evidence_chunks, db=db, project_id=project_id,
        proposed_rules=proposed_rules, llm_status=llm_status,
        predicate_weights=dict(pred_weights))
    axiom_channel, axiom_rules_out = discover_axioms(
        schema, rules=rules, records=records, project_id=project_id, snapshot=snapshot)
    structural_channel, patterns = discover_structural_paths(graph, limits=limits)
    stat_channel, stat_rules = discover_statistical_patterns(
        graph, project_id=project_id, snapshot=snapshot or graph.snapshot)

    channels = {
        "document_rules": doc_channel,
        "axioms": axiom_channel,
        "structural_paths": structural_channel,
        "statistical_patterns": stat_channel,
    }
    for item in [*doc_rules_out, *axiom_rules_out, *stat_rules]:
        item.scope.update(project_id=project_id, snapshot=snapshot or graph.snapshot)
    all_rules, dups = dedupe_rules([*doc_rules_out, *axiom_rules_out, *stat_rules])
    channel_by_kind_origin = {}
    for r in all_rules:
        channel_by_kind_origin.setdefault(f"{r.origin}:{r.kind}", 0)
        channel_by_kind_origin[f"{r.origin}:{r.kind}"] += 1
    complete = (not structural_channel.get("partial") and
                not stat_channel.get("batch_failures") and
                not doc_channel.get("truncated"))
    result = {
        "schema_version": DISCOVERY_VERSION,
        "scope": {"project_id": project_id, "snapshot": snapshot or graph.snapshot},
        "fingerprint": discovery_fingerprint(graph, schema, doc_rules=doc_rules,
                                             model_id=(llm_status or {}).get("model")),
        "channels": channels,
        "patterns": patterns,
        "statistical": stat_channel.get("observations") or [],
        "rules": [r.to_dict() for r in all_rules],
        "rule_counts": channel_by_kind_origin,
        "complete": complete,
        "limits": [c.get("reason") for c in channels.values() if c.get("partial")][:8],
        "elapsed_ms": round((time.monotonic() - started) * 1000),
    }
    return result
