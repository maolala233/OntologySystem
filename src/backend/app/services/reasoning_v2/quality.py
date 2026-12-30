"""Evidence levels, document verification and high-risk rule gates (R4)."""
from __future__ import annotations

import re
from typing import Any, Iterable

from app.services.reasoning_v2.rules import HIGH_RISK_KINDS, RuleV2

EVIDENCE_LEVELS = (
    "document_explicit", "human_confirmed", "axiom_declared",
    "structural", "statistical_sample", "model_suggestion", "unknown",
)

_EXCEPTION_WORDS = re.compile(
    r"除外|除非|例外|但是|不过|然而|negation|not\s+all|except|unless", re.I)
_NEGATION_WORDS = re.compile(r"禁止|不得|不能|不可|无需|不必|不要求|并非|不是|未|没有")
_TIME_WORDS = re.compile(r"时间窗口|之前|之后|到期前|过期|每年|每月|每季度|时段|日期|时区")
_QUANTIFIER_WORDS = re.compile(r"最多|至少|唯一|至多|只能|全部|所有|任一|任何|每个|每名|每位")
_CONDITION_WORDS = re.compile(r"若|如果|当|且|并且|同时|则|那么|意味着|必然|蕴含|因此|⇒|=>")
_CONNECTOR = re.compile(r"则|那么|意味着|必然|蕴含|因此|⇒|=>|(?:的|者)[^，。；]{0,16}(?:进入|应当|应|必须|视为|属于|构成|禁止|不得|可)")
_STRONG_EXPLICIT = re.compile(
    r"若|如果|当.{0,30}(?:时|则)|且|并且|同时|则|那么|意味着|必然|蕴含|唯一|至多|最多|只能|不能同时")


def _clean(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).casefold()


def classify_evidence(rule: RuleV2, verification: dict | None = None) -> str:
    """Classify the *strongest* verifiable evidence; confidence never substitutes."""
    origin = (rule.origin or "").lower()
    ev = verification or {}
    if ev.get("human_confirmed") or rule.meta.get("human_confirmed"):
        return "human_confirmed"
    if origin in ("manual", "human") or rule.meta.get("human_confirmed"):
        return "human_confirmed"
    if origin == "axiom" and rule.kind in ("subclass", "inverse", "symmetric", "transitive", "subproperty"):
        return "axiom_declared"
    if origin == "structural":
        return "structural"
    if origin in ("statistical",):
        return "statistical_sample"
    if origin in ("model", "llm"):
        return "model_suggestion"
    if origin in ("document", "both"):
        if ev.get("verified_quote") and ev.get("explicit"):
            return "document_explicit"
        if ev.get("verified_quote"):
            return "model_suggestion"
        return "unknown"
    return "unknown"


def verify_quote(quote: str, items: Iterable[bytes | str] | str | None) -> dict:
    """Locate a quote verbatim in active chunks; returns inclusive char offsets."""
    q = str(quote or "").strip()
    if len(q) < 4:
        return {"verified": False, "reason": "引用片段过短"}
    chunks = [items] if isinstance(items, (str, bytes)) else list(items or [])
    for idx, chunk in enumerate(chunks):
        text = chunk.decode("utf-8", "ignore") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
        start = text.find(q)
        if start >= 0:
            return {"verified": True, "chunk_pos": idx, "locator": {"start": start, "end": start + len(q)},
                    "quote": q}
    return {"verified": False, "reason": "原文中未找到逐字引用"}


def verify_evidence_items(evidence: list[dict], chunks: list[dict] | None = None, *,
                          db=None, project_id: int | None = None) -> dict:
    """Verify rule evidence against active document chunks (cross-chunk combination allowed).

    `chunks`: optional [{"document_id", "chunk_index", "text"}] for deterministic tests.
    """
    verified: list[dict] = []
    failures: list[str] = []
    for item in evidence or []:
        if not isinstance(item, dict):
            failures.append("引用格式无效")
            continue
        quote = str(item.get("quote") or "").strip()
        if not quote:
            failures.append("原文引用为空")
            continue
        pool = chunks
        if pool is None and db is not None and project_id is not None:
            from app.infrastructure.database import DocumentChunk, UploadedDocument
            doc_id = item.get("document_id")
            q = (db.query(DocumentChunk.document_id, DocumentChunk.chunk_index, DocumentChunk.text)
                 .join(UploadedDocument, UploadedDocument.id == DocumentChunk.document_id)
                 .filter(UploadedDocument.project_id == project_id,
                         UploadedDocument.deleted_at.is_(None)))
            if doc_id is not None:
                q = q.filter(DocumentChunk.document_id == doc_id)
            pool = [{"document_id": d, "chunk_index": c, "text": t}
                    for d, c, t in q.all()]
        found = None
        for ch in pool or []:
            if item.get("document_id") is not None and ch.get("document_id") != item.get("document_id"):
                continue
            if item.get("chunk") is not None and ch.get("chunk_index") != item.get("chunk"):
                continue
            res = verify_quote(quote, ch.get("text") or "")
            if res.get("verified"):
                for field in ("start", "end"):
                    res["locator"][field] += ch.get("offset", 0)
                found = dict(document_id=ch.get("document_id"), chunk=ch.get("chunk_index"),
                             locator=res["locator"], quote=quote)
                break
        if found:
            verified.append(found)
        else:
            failures.append("引文未能定位到有效文档切片")
    return {"verified": bool(verified) and not failures, "quotes": verified, "failures": failures}


def _rule_terms(rule: RuleV2) -> tuple[list[str], list[str]]:
    """Return (body terms, head terms) that an explicit quote must mention."""
    body_terms: list[str] = []
    head_terms: list[str] = []
    for step in [*rule.body, *rule.conditions]:
        if not isinstance(step, dict):
            continue
        if step.get("p"):
            body_terms.append(str(step["p"]))
        if step.get("attr") or step.get("attribute"):
            body_terms.append(str(step.get("attr") or step.get("attribute")))
    if isinstance(rule.head, dict) and rule.head.get("p"):
        head_terms.append(str(rule.head["p"]))
    return body_terms, head_terms


def verify_document_rule(rule: RuleV2, evidence: list[dict], chunks: list[dict] | None = None, *,
                         db=None, project_id: int | None = None) -> dict:
    """Check that a rule is explicitly grounded, conditions and exceptions included.

    Keyword co-occurrence alone is never enough: the quote must contain an
    implication connector, all premise/head terms, and must not hide unsupported
    exceptions or negations. Combination across chunks is supported when each
    quoted fragment verifies independently.
    """
    result = verify_evidence_items(evidence, chunks, db=db, project_id=project_id)
    quotes = [q["quote"] for q in result["quotes"]]
    text = _clean(" ".join(quotes))
    issues: list[str] = []
    if not result["verified"] or not quotes:
        issues.append("缺少可定位的原文引用")
    else:
        if _EXCEPTION_WORDS.search(text):
            issues.append("原文含例外/转折条件，不能简化为无条件规则")
        if _TIME_WORDS.search(text):
            issues.append("原文含时间窗口条件，首版不支持自动执行")
        if not _CONNECTOR.search(text):
            issues.append("原文未出现明确蕴含连接词")
        body_terms, head_terms = _rule_terms(rule)
        missing = [t for t in (*body_terms, *head_terms) if not _term_present(t, text)]
        if missing:
            issues.append("原文缺少规则要素：" + "、".join(missing[:4]))
        # Each source conjunct needs its own matching premise. One matched
        # predicate cannot justify dropping an additional qualification.
        boundary = re.split(r"则|那么|意味着|必然|蕴含|因此|⇒|=>", text, maxsplit=1)
        antecedent = boundary[0]
        if len(boundary) == 2 and any(_clean(t) not in boundary[1] for t in head_terms):
            issues.append("结论和原文方向不一致")
        if re.search(r"或(?:者)?|任选|至少其一", antecedent):
            issues.append("选择条件不能简化为合取")
        clauses = re.split(r"并且|且|同时|以及", antecedent)
        remaining = list(body_terms)
        for clause in clauses:
            term = next((t for t in sorted(remaining, key=len, reverse=True) if _term_present(t, clause)), None)
            if term is None:
                issues.append("原文缺少前提对应的结构化条件")
                break
            remaining.remove(term)
        if any(not _term_present(t, antecedent) for t in remaining):
            issues.append("规则前提未在原文条件部分出现")
        for step in [*rule.body, *rule.conditions]:
            if not isinstance(step, dict) or not step.get("op"):
                continue
            value = step.get("value")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                ops = {">=": "不低于|至少|大于等于|>=|≥", "<=": "不高于|至多|小于等于|<=|≤",
                       ">": "大于|超过|高于|(?<![=])>", "<": "小于|低于|少于|<",
                       "==": "等于|为|==", "!=": "不等于|!="}
                attr = _clean(step.get("attr") or step.get("attribute"))
                if not re.search(re.escape(attr) + "(?:" + ops.get(step["op"], "(?!)") + ")" +
                                 re.escape(str(value)) + r"(?![\d.])", antecedent):
                    issues.append("原文阈值或比较方向不匹配")
            elif value in ("是", "否"):
                if value == "否" or not re.search(r"通过|完成|合格|批准|为是", antecedent):
                    issues.append("状态条件未得到正向确认")
            elif value is None or isinstance(value, list) or _clean(value) not in antecedent:
                issues.append("原文未明确支持属性取值")
        if _NEGATION_WORDS.search(text):
            issues.append("原文含否定条件，需完整保留语义")
        if _QUANTIFIER_WORDS.search(re.sub(r"(至少|至多|最多)\d+", "", text)) and rule.kind == "implication":
            issues.append("量词未编译，禁止自动启用")
    explicit = bool(quotes) and not issues and bool(_STRONG_EXPLICIT.search(text))
    level = classify_evidence(rule, {"verified_quote": bool(result["quotes"]),
                                     "explicit": explicit})
    return {
        "verified": bool(result["quotes"]) and not issues,
        "verified_quote": bool(result["quotes"]),
        "explicit": explicit,
        "evidence_level": level,
        "quotes": result["quotes"],
        "issues": issues + result["failures"],
    }


def _term_present(term: str, text: str) -> bool:
    t = _clean(term)
    if not t:
        return True
    if t in text:
        return True
    # Attribute labels often add generic suffixes (金额/复核状态) to the prose.
    core = re.sub(r"(状态|名称|值|标志|编码|类型|情况)$", "", t)
    return bool(core and len(core) >= 2 and core in text)


def may_auto_enable(rule: RuleV2, verification: dict | None = None) -> tuple[bool, str]:
    """High-risk rules never auto-enable on statistics/LLM agreement alone."""
    if verification and (verification.get("issues") or verification.get("verified") is False):
        return False, "；".join(verification.get("issues") or ["原文校验未通过"])
    level = classify_evidence(rule, verification)
    if rule.kind in HIGH_RISK_KINDS:
        if level in ("human_confirmed", "axiom_declared"):
            return True, ""
        if level == "document_explicit" and (verification or {}).get("explicit"):
            return True, ""
        if rule.kind == "subclass":
            return False, "类名相似/统计来源的子类只能作为候选，需要原文明确声明或人工确认"
        return False, f"高风险规则证据等级为 {level}，不能仅凭统计/模型自动启用"
    if rule.kind == "implication":
        if level in ("document_explicit", "human_confirmed", "axiom_declared"):
            return True, ""
        return False, f"蕴含规则需要可定位的原文明示依据（当前 {level}）"
    if rule.kind in ("symmetric", "transitive", "inverse", "subproperty"):
        return level in ("axiom_declared", "human_confirmed", "document_explicit"), \
            "" if level in ("axiom_declared", "human_confirmed", "document_explicit") else "关系公理缺少声明依据"
    return False, f"证据等级 {level} 不足"


def shadow_check(baseline: dict, candidate: dict, *, fact_count: int) -> dict:
    """Compare shadow execution impact; reject abnormal blow-up."""
    base_n = int((baseline or {}).get("derived_new") or 0)
    cand_n = int((candidate or {}).get("derived_new") or 0)
    delta = cand_n - base_n
    limit = max(100, int(fact_count * 0.2))
    if delta > limit:
        return {"ok": False, "delta": delta, "reason": f"新增推导 {delta} 条超过安全阈值 {limit}"}
    if int((candidate or {}).get("derived_existing") or 0) > 20 * max(1, fact_count):
        return {"ok": False, "delta": delta, "reason": "候选规则反复命中已有结论，存在递归放大风险"}
    return {"ok": True, "delta": delta, "reason": ""}


def risk_report(rules: Iterable[RuleV2]) -> list[dict]:
    out = []
    for r in rules:
        level = (r.meta or {}).get("evidence_level") or classify_evidence(r)
        if r.kind in HIGH_RISK_KINDS or r.state in ("quarantined", "candidate"):
            out.append({
                "id": r.id, "kind": r.kind, "name": r.name, "state": r.state,
                "origin": r.origin, "evidence_level": level,
                "reason": r.reason or ("" if r.state == "active" else "缺少可执行依据"),
                "support": (r.meta or {}).get("support"),
                "evidence": (r.evidence if isinstance(r.evidence, list) else [r.evidence])[:2],
            })
    return out
