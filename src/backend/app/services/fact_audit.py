"""Bounded, read-only diagnostics over document assertions and their actual source locations."""
from collections import defaultdict


def audit_facts(graph, locations):
    schema = graph.get("schema") or {}
    classes = {c["label"]: c for c in schema.get("classes") or [] if isinstance(c, dict) and c.get("label")}
    ancestors = {}
    for label in classes:
        seen, stack = set(), [label]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(x for x in classes.get(current, {}).get("parent_classes") or [] if isinstance(x, str))
        ancestors[label] = seen
    rules = defaultdict(list)
    for op in schema.get("object_properties") or []:
        if isinstance(op, dict) and op.get("label"):
            rules[op["label"]].append(op)

    def anchored(data):
        refs = [data, *(data.get("additional_sources") or [])]
        return any(isinstance(r, dict) and str(r.get("source_quote") or "").strip()
                   and (r.get("source_document_id"), r.get("source_chunk_no")) in locations for r in refs)

    nodes = {str(n["id"]): n.get("data") or {} for n in graph.get("nodes") or [] if n.get("id")}
    instances = {i: d for i, d in nodes.items() if d.get("type") == "owl:NamedIndividual" and not d.get("archived")}
    supported = {i for i, d in instances.items() if anchored(d)}
    summary = dict(total=0, anchored=0, missing_endpoints=0, incompatible=0, cardinality=0, undeclared=0)
    unique = {}
    seen = set()
    for e in graph.get("edges") or []:
        d = e.get("data") or {}
        a, b = str(e.get("source")), str(e.get("target"))
        predicate = d.get("relation") or e.get("label")
        if d.get("archived") or str(predicate).lower() in ("rdf:type", "instance_of", "subclass_of"):
            continue
        if a not in nodes or b not in nodes:
            summary["missing_endpoints"] += 1
            continue
        if a not in instances or b not in instances or (a, predicate, b) in seen:
            continue
        seen.add((a, predicate, b))
        summary["total"] += 1
        if a in supported and b in supported and anchored(d):
            summary["anchored"] += 1
        if predicate not in rules:
            summary["undeclared"] += 1
            continue
        left, right = instances[a].get("class_label"), instances[b].get("class_label")
        def compatible(cls, expected):
            if not expected or not isinstance(expected, (str, list)):
                return True
            return any(x in ancestors.get(cls, {cls}) for x in ([expected] if isinstance(expected, str) else expected)
                       if isinstance(x, str))
        matched = [op for op in rules[predicate] if compatible(left, op.get("domain")) and compatible(right, op.get("range"))]
        if not matched:
            summary["incompatible"] += 1
            continue
        for flag, src, dst in (("functional", a, b), ("inverse_functional", b, a)):
            if any(op.get(flag) is True for op in matched):
                key = (flag, predicate, src)
                if unique.setdefault(key, dst) != dst:
                    summary["cardinality"] += 1
    return summary


def project_audit(db, project_id, graph):
    from app.infrastructure.database import DocumentChunk, UploadedDocument
    locations = set(db.query(DocumentChunk.document_id, DocumentChunk.chunk_index)
                    .join(UploadedDocument, UploadedDocument.id == DocumentChunk.document_id)
                    .filter(UploadedDocument.project_id == project_id, UploadedDocument.deleted_at.is_(None)))
    return audit_facts(graph, locations)
