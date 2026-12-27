"""Bounded, query-local identity evidence. Never mutates the shared graph."""
import re

from app.adapters.retrieval import RetrievedSource


def definition_matches(short, full, sentence):
    if not full.startswith(short) or len(short) < 2:
        return False
    suffix = full[len(short):]
    if not 2 <= len(suffix) <= 64 or re.search(r'[\d\[【(（]|版本|批次|第.+[版期]', suffix):
        return False
    return bool(re.search(
        r'(?:^|[\s：:，,；;。])' + re.escape(short) + r'\s*(?:即|为|全称为|指的是)\s*'
        + re.escape(suffix) + r'(?=$|[，,；;。])', sentence))


def identity_context(state):
    from app.infrastructure.database import DocumentChunk as Chunk, UploadedDocument as Doc
    from sqlalchemy.orm import Session
    if not isinstance(state.db, Session) or state.query.previous_scope:
        return {}, []
    g, q = state.graph, state.query.question
    version = re.search(r'版本|第.{1,6}版|同一份|同一对象', q)
    shared = re.search(r'共用|共享|共同|交集', q)
    scoped = (len(state.anchors) == 1 and len(state.anchors[0]) == 1
              and (shared or re.search(r"还.{1,10}哪|哪些.{1,30}(?:相关|关联)|有哪些版本", q)))
    if not version and not shared and not scoped:
        return {}, []
    candidates = {}
    if shared and 2 <= len(state.anchors) <= 6:
        for group in state.anchors:
            if len(group) != 1:
                continue
            n = g.nodes[next(iter(group))]
            if len(n.label) < 2:
                continue
            matches = [m for m in g.nodes.values() if m.kind == n.kind and m.id != n.id
                       and m.label.startswith(n.label)]
            if len(matches) == 1:
                candidates[n.id] = matches[0]
    labels = [g.nodes[next(iter(group))].label for group in state.anchors if len(group) == 1]
    pair = shared and len(labels) == len(state.anchors) == 2 and all(len(x) >= 2 for x in labels)
    codes = [code for code in re.findall(r"(?<![A-Za-z0-9])[A-Za-z0-9_-]{2,}(?![A-Za-z0-9])", q)
             if labels and code in labels[0]]
    if not candidates and not version and not pair and not scoped:
        return {}, []
    # Use only the active graph's project-scoped sources. Limit both rows and bytes.
    docs = set(g.filenames)
    if not docs or len(docs) > 128:
        return {}, []
    from sqlalchemy import func
    rows = (state.db.query(Chunk.document_id, Chunk.chunk_index, Chunk.char_start,
                           func.substr(Chunk.text, 1, 16384))
            .join(Doc, Doc.id == Chunk.document_id)
            .filter(Doc.project_id == state.query.project_id, Doc.id.in_(docs), Doc.deleted_at.is_(None))
            .order_by(Chunk.document_id, Chunk.chunk_index).limit(64))
    refs, resolved = [], {}
    for doc, idx, offset, text in rows:
        for match in re.finditer(r'[^。！？\n]{1,512}', text or ''):
            line = match[0]
            hits = {i: m.id for i, m in candidates.items()
                    if definition_matches(g.nodes[i].label, m.label, line)}
            joint = (pair and all(x in line for x in labels)
                     and re.search(r"共同|共用|共享", line))
            variant = (scoped or (version and len(labels)==1)) and any(re.search(r"(?<![A-Za-z0-9_-])" + re.escape(code) + r"\s*[【（(\[]", line)
                                     for code in codes)
            anchored = (scoped and len(labels[0]) >= 2 and labels[0] in line and
                        (not shared or re.search(r"共用|共同|共享", line)))
            if not hits and not joint and not variant and not anchored and not (version and re.search(r'独立|不得合并|分开记录|同一份', line)
                    and any(k in q and k in line for k in re.findall(r'[A-Za-z0-9_-]{2,}|第.{1,5}?版', q))):
                continue
            refs.append(RetrievedSource(doc_file=g.filenames[doc], source_document_id=doc,
                        chunk_index=idx, quote=line, char_start=(offset or 0)+match.start(),
                        char_end=(offset or 0)+match.end(), ref_type='keyword_chunk',
                        evidence_kind='document', predicate='共同关系原文' if joint else ('对象原文' if anchored or variant else '身份定义')))
            resolved.update(hits)
            if len(refs) == 4:
                return resolved, refs
    return resolved, refs


def definition_candidates(nodes, evidence):
    """Index explicit same-document definitions without pairwise comparisons."""
    from collections import defaultdict
    names = defaultdict(list)
    for key, row in nodes.items():
        label = str(row.get("label") or "").strip()
        if not label or re.search(r"[\[（(【]", label):
            continue
        names[row.get("class_label"), label].append(key)
    by_label = defaultdict(set)
    for cls, label in names:
        by_label[label].add(cls)
    matches = {}
    for doc, chunk, text in evidence:
        for hit in re.finditer(r"(?:^|[\n：:，,；;。])([^\s：:，,；;。]{2,48}?)(?:全称为|即|为|指的是)([^\s：:，,；;。]{2,64})(?=$|[，,；;。\n])", text):
            short, suffix = hit.groups()
            full = short + suffix
            if not definition_matches(short, full, hit[0]):
                continue
            for cls in by_label.get(short, ()):
                left, right = names[cls, short], names.get((cls, full), [])
                if len(left) != 1 or len(right) != 1:
                    continue
                if nodes[left[0]].get("source_document_id") != doc:
                    continue
                pair = tuple(sorted((left[0], right[0])))
                matches[pair] = dict(document_id=doc, chunk_no=chunk, quote=hit[0].strip())
    counts = {}
    for pair in matches:
        for key in pair:
            counts[key] = counts.get(key, 0) + 1
    return {pair: ref for pair, ref in matches.items() if all(counts[i] == 1 for i in pair)}
