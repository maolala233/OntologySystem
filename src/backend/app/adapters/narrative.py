"""Bounded second pass over adjacent prose. Questions are never source material."""

import re
from collections import defaultdict


def prose(chunks):
    return {
        c["index"]: c
        for c in chunks
        if isinstance(c, dict)
        and "index" in c
        and "chunk_no" in c
        and c.get("document_id") is not None
        and c.get("text")
        and not any((c.get("meta") or {}).get(k) for k in ("record_format", "structural", "table_header"))
    }


def window(rows, i):
    cur = rows[i]
    prev = rows.get(i - 1)
    if not prev or prev["document_id"] != cur["document_id"] or prev["chunk_no"] + 1 != cur["chunk_no"]:
        return [(cur, 0, cur["text"][:3200])]
    overlap = max(0, prev.get("char_end", 0) - cur.get("char_start", 0))
    left, right = prev["text"], cur["text"]
    if overlap and left[-overlap:] == right[:overlap]:
        left = left[:-overlap]
    return [(prev, max(0, len(left) - 1400), left[-1400:]), (cur, 0, right[:1800])]


def compact(s):
    return "".join(s.split())


def anchor(parts, quote):
    key = compact(quote)
    if not key:
        return []
    if len(parts) == 1:
        row, offset, text = parts[0]
        start = text.find(quote)
        if start >= 0:
            return [
                dict(
                    document_id=row["document_id"],
                    chunk_no=row["chunk_no"],
                    chunk_index=row["index"],
                    start=offset + start,
                    end=offset + start + len(quote),
                    quote=quote,
                )
            ]
    joined = "".join(compact(t) for _, _, t in parts)
    start = joined.find(key)
    if start < 0:
        return []
    end = start + len(key)
    out = []
    for row, offset, t in parts:
        if end <= 0:
            break
        pos = [m.start() for m in re.finditer(r"\S", t)]
        if start < len(pos) and end > 0 and pos:
            a, b = pos[max(0, start)], pos[min(len(pos), end) - 1] + 1
            out.append(
                dict(
                    document_id=row["document_id"],
                    chunk_no=row["chunk_no"],
                    chunk_index=row["index"],
                    start=offset + a,
                    end=offset + b,
                    quote=t[a:b],
                )
            )
        start -= len(pos)
        end -= len(pos)
    return out


def attach(item, hits):
    item.chunk_index = hits[0]["chunk_index"]
    item.evidence = hits[0]["quote"]
    item.locator = {"kind": "prose", "parts": hits}


def terms(s):
    s = s.lower()
    return set(re.findall(r"[a-z0-9_-]{2,}", s)) | set(re.findall(r"(?=([一-鿿]{2}))", s))


def select(rows, questions, relations):
    # Rank windows by uncovered question terms. Multiple CQs share one call.
    covered = set()
    for r in relations:
        covered.update(terms(r.subject_label + r.predicate + r.object_label))
    queries = [(q, terms(q["question"]), terms(q.get("missing", ""))) for q in questions[:32]]
    best = {}
    bridges = {}
    docs = {row["document_id"] for row in rows.values()}
    budget = min(12, max(3, 2 * len(docs)))
    for i in sorted(rows):
        parts = window(rows, i)
        body = "\n".join(t for _, _, t in parts)
        if (
            len(parts) == 2
            and rows[i]["document_id"] not in bridges
            and re.search(r"该|上述|其|它|此|\b(it|they|this)\b", parts[-1][2][:120], re.I)
        ):
            bridges[rows[i]["document_id"]] = i
        if not queries:
            continue
        tokens = terms(body)
        for j, (q, keys, gaps) in enumerate(queries):
            matches = tokens & keys
            gain = (matches - covered) | (tokens & gaps)
            if matches and (gain or q.get("failed")):
                score = len(matches) + 2 * len(gain) + 4 * bool(q.get("failed"))
                if j not in best or score > best[j][0]:
                    best[j] = (score, i)
    selected = defaultdict(list)
    for j, (_, i) in sorted(best.items(), key=lambda x: -x[1][0]):
        if len(selected) < budget or i in selected:
            selected[i].append(queries[j][0])
    for i in bridges.values():
        if len(selected) < budget:
            selected[i]
    return selected


def contradicted(item):
    # An explicitly negated assertion cannot support a positive edge.
    pred = compact(item.predicate)
    return bool(pred and re.search(r"(?:并未|不再|没有|禁止|未|不)" + re.escape(pred), compact(item.evidence)))


def enrich(rows, questions, entities, relations, ask, cancel):
    """Validate first-pass quotes and feed supported candidates to the common schema gate."""
    from app.adapters.extraction import ExtractedEntity, ExtractedRelation

    stats = dict(windows=0, failed=0, rejected=0, added_entities=0, added_relations=0, cross_chunk=0)
    if not rows:
        return stats
    from app.adapters.schema_gate import LOW_CONFIDENCE_THRESHOLD

    # Do not store a generated summary as a literal quote. A name alone supports
    # existence but cannot support the properties attached to a fabricated quote.
    verified = []
    for entity in entities:
        row = rows.get(entity.chunk_index)
        if row:
            source = [(row, 0, row["text"])]
            hits = anchor(source, entity.evidence)
            if not hits:
                stats["rejected"] += 1
                hits = anchor(source, entity.label)
                if not hits:
                    continue
                entity.props = {}
            entity.evidence = hits[0]["quote"]
        verified.append(entity)
    entities[:] = verified
    keep = []
    for r in relations:
        if r.chunk_index in rows:
            c = rows[r.chunk_index]
            hits = anchor([(c, 0, c["text"])], r.evidence) or anchor(window(rows, r.chunk_index), r.evidence)
            if not hits or contradicted(r):
                stats["rejected"] += 1
                continue
            attach(r, hits)
            stats["cross_chunk"] += int(len(hits) > 1)
        keep.append(r)
    relations[:] = keep
    known = {(e.label, e.class_label) for e in entities}
    labels = {e.label for e in entities}
    seen = {(r.subject_label, r.predicate, r.object_label) for r in relations}
    for i, qs in select(rows, questions, relations).items():
        if cancel:
            cancel()
        parts = window(rows, i)
        stats["windows"] += 1
        try:
            payload = ask("\n".join(t for _, _, t in parts), qs[:3])
            if payload is None:
                stats["failed"] += 1
                continue
        except Exception:
            stats["failed"] += 1
            continue
        for kind, model in (("entities", ExtractedEntity), ("relations", ExtractedRelation)):
            for data in payload.get(kind) or []:
                try:
                    item = model.model_validate(data)
                except ValueError:
                    stats["rejected"] += 1
                    continue
                hits = anchor(parts, item.evidence)
                quote = compact(item.evidence)
                if (
                    not hits
                    or (kind == "relations" and contradicted(item))
                    or not LOW_CONFIDENCE_THRESHOLD <= item.confidence <= 1
                ):
                    stats["rejected"] += 1
                    continue
                attach(item, hits)
                item.props = {}  # Only quoted nodes and edges are eligible for this pass.
                if kind == "entities":
                    key = (item.label, item.class_label)
                    if not item.label or compact(item.label) not in quote:
                        stats["rejected"] += 1
                    elif key not in known:
                        entities.append(item)
                        known.add(key)
                        labels.add(item.label)
                        stats["added_entities"] += 1
                else:
                    key = (item.subject_label, item.predicate, item.object_label)
                    if any(x not in labels or compact(x) not in quote for x in (key[0], key[2])):
                        stats["rejected"] += 1
                    elif key not in seen:
                        relations.append(item)
                        seen.add(key)
                        stats["added_relations"] += 1
                        stats["cross_chunk"] += int(len(hits) > 1)
    return stats


def stitch_source(segment, quote, texts, rows):
    """Search only snippets sent in this segment, never a different document's matching text."""
    key = compact(quote)
    if not key:
        return []
    snippets = re.split(r"\[切片 (\d+)\] ", segment)
    visible = {}
    for label, snippet in zip(snippets[1::2], snippets[2::2]):
        idx = int(label)
        if idx not in texts:
            continue
        visible[idx] = compact(snippet)
        if key in visible[idx]:
            row = rows.get(idx, dict(index=idx, document_id=None, chunk_no=idx))
            hits = anchor([(row, 0, texts[idx])], quote)
            if hits:
                return hits
    for i in visible:
        if i not in rows or i - 1 not in visible:
            continue
        hits = anchor(window(rows, i), quote)
        if len(hits) == 2 and all(compact(h["quote"]) in visible[h["chunk_index"]] for h in hits):
            return hits
    return []
