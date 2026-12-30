"""Single-edge implications preserve both endpoint variables."""

import re


def preserves_endpoints(subject, predicate, obj, classes):
    # Only interpret a compound label when BOTH endpoint types are explicit.
    # Ordinary verbs and opaque identifiers have no implied type signature.
    label = predicate.strip().casefold()
    names = {c.strip().casefold() for c in classes if isinstance(c, str) and c.strip()}
    left = max((c for c in names if label.startswith(c)), key=len, default="")
    right = max((c for c in names if label.endswith(c)), key=len, default="")
    subj = subject.strip().casefold()
    objc = obj.strip().casefold()
    # A target change requires a separate typed path with all its premises.
    if right and label[:-len(right)].endswith(("于", "至", "到", "为", "向", "属于", "连接", "访问", "包含")):
        if right != objc:
            return False
    if not left or not right or len(left) + len(right) >= len(label):
        return True
    return (left, right) == (subj, objc)


_RULE_IMPL = re.compile(r"^\s*(.+?)\s*蕴含\s*(.+?)\s*$")


def rule_label(name):
    """Display a rule name in plain Chinese: A蕴含B -> 若A，则B."""
    if not isinstance(name, str):
        return ""
    m = _RULE_IMPL.match(name)
    if m:
        return f"若{m.group(1).strip()}，则{m.group(2).strip()}"
    return name.replace("蕴含", "推导")


def declared_signatures(schema):
    """Resolve ID-based, named and multi-valued endpoint declarations once per build."""
    from collections import defaultdict
    labels = {c["label"] for c in schema.get("classes") or []
              if isinstance(c, dict) and isinstance(c.get("label"), str)}
    aliases = {str(c["id"]): c["label"] for c in schema.get("classes") or []
               if isinstance(c, dict) and c.get("id") and isinstance(c.get("label"), str)}
    declarations = defaultdict(list)

    def endpoints(raw):
        values = raw if isinstance(raw, list) else [raw]
        return frozenset(aliases.get(str(x), str(x)) for x in values if isinstance(x, (str, int))) & labels

    for op in schema.get("object_properties") or []:
        if isinstance(op, dict) and isinstance(op.get("label"), str):
            declarations[op["label"]].append((endpoints(op.get("domain")), endpoints(op.get("range"))))
    return labels, declarations


def valid_implication(signature, conclusion, classes, declarations):
    left, predicate, right = signature
    if not all(isinstance(v, str) and v.strip() and len(v) <= 128 for v in (*signature, conclusion)):
        return False
    if predicate == conclusion or not preserves_endpoints(left, conclusion, right, classes):
        return False

    def matches(name):
        return any(left in domains and right in ranges for domains, ranges in declarations.get(name, ()))

    return matches(predicate) and (conclusion not in declarations or matches(conclusion))


def supported_paths(nodes, edges, proposed):
    """Validate exact joins after fusion. Mine repeated structural patterns without assigning semantics."""
    from collections import Counter, defaultdict

    kinds = {n["id"]: n["data"]["class_label"] for n in nodes
             if (n.get("data") or {}).get("class_label") and not n["data"].get("archived")}
    by_type, incoming, outgoing = defaultdict(lambda: defaultdict(set)), defaultdict(set), defaultdict(set)
    for edge in edges:
        a, b = edge.get("source"), edge.get("target")
        d = edge.get("data") or {}
        p = d.get("relation") or edge.get("label")
        if (a not in kinds or b not in kinds or a == b or not isinstance(p, str) or not p
                or d.get("inferred") or d.get("archived") or d.get("status") not in (None, "auto", "approved")):
            continue
        sig = (kinds[a], p, kinds[b])
        by_type[sig][a].add(b)
        incoming[b].add(sig)
        outgoing[a].add(sig)
    support = Counter()
    for mid in incoming.keys() & outgoing.keys():
        for first in sorted(incoming[mid])[:24]:
            for second in sorted(outgoing[mid])[:24]:
                if first[0] != second[2] and (len(support) < 25000 or (first, second) in support):
                    support[first, second] += 1
    selected = {}
    for path in proposed[:12]:
        if not isinstance(path, list) or not 2 <= len(path) <= 5 or not all(
            isinstance(s, (tuple, list)) and len(s) == 3 and all(isinstance(x, str) for x in s) for s in path
        ):
            continue
        chain = tuple(map(tuple, path))
        current = set(by_type.get(chain[0], ()))
        for sig in chain:
            links = by_type.get(sig, {})
            current = {dst for src in current for dst in links.get(src, ())}
            if not current:
                break
        if current:
            selected[chain] = "模型建议，已验证实例链"
    valid = len(selected)
    for chain, count in sorted(support.items(), key=lambda item: (-item[1], item[0])):
        if len(selected) >= 12 or count < 2:
            break
        selected.setdefault(chain, f"{count} 个不同中间节点支持")
    return [[list(step) for step in path] for path in selected], dict(
        validated=valid, rejected=len(proposed)-valid, mined=len(selected)-valid, basis=list(selected.values()))


def grounded_implications(db, project_id, candidates, doc_rules):
    """Require a quoted, unconditional implication in an active source before automatic publication."""
    from app.infrastructure.database import DocumentChunk, UploadedDocument

    def clean(s):
        return re.sub(r"\s+", "", str(s or "")).casefold()

    valid, rejected = [], []
    # Verify wording against the raw document, not the model's paraphrase.
    lookups = {}
    for cand in candidates:
        left = cand["if_subject_class"]
        right = cand["if_object_class"]
        p, q = cand["if_predicate"], cand["then_predicate"]
        found = None
        for row in doc_rules[:15]:
            quote = str(row.get("evidence") or "").strip()
            if not 8 <= len(quote) <= 1000:
                continue
            text = clean(quote)
            if not all(clean(v) in text for v in (left, right, p, q)):
                continue
            if re.search(r"不|禁止|除外|除非|可能|仅当|尚未|不得|或者|且|同时|满足|超过|低于|若干|依情况|示例|例如|[<>≤≥]", text):
                continue
            parts = re.split(r"则|意味着|必然|蕴含|因此|⇒|=>", text)
            if len(parts) != 2 or clean(p) not in parts[0] or clean(q) not in parts[1]:
                continue
            if quote not in lookups:
                lookups[quote] = (db.query(DocumentChunk.document_id, DocumentChunk.chunk_index)
                    .join(UploadedDocument, UploadedDocument.id == DocumentChunk.document_id)
                    .filter(UploadedDocument.project_id == project_id, UploadedDocument.deleted_at.is_(None),
                            DocumentChunk.text.contains(quote, autoescape=True)).first())
            if lookups[quote]:
                doc, chunk = lookups[quote]
                found = dict(document_id=doc, chunk=chunk, quote=quote)
                break
        if not found:
            rejected.append(f"{p} → {q}：缺少可定位、无额外条件的明确蕴含原文")
        else:
            valid.append(dict(cand, evidence=found))
    return valid, rejected
