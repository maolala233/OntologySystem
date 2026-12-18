"""Bounded reading of the original evidence of an already resolved ontology entity.

Only a verified section title opens a range. An ordinary mention cannot grant
access to adjacent paragraphs. This tool never supplies edges or rule premises.
"""

from __future__ import annotations

import re

from sqlalchemy import func

from app.adapters.retrieval import RetrievedSource
from app.infrastructure.database import DocumentChunk, Entity, ProvenanceRecord, UploadedDocument

_MAX_CHUNKS = 12
_MAX_CHARS = 16000
_MAX_ANCHORS = 4
_QUOTE = 1000
_TITLE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_NUM = r"[零〇一二三四五六七八九十百千万两\d]+"
_ORDINAL = re.compile(rf"^(第{_NUM}(?:部分|[章节篇条卷])|\w{{1,12}}?{_NUM}|{_NUM})\s*(?:[：:、.．]\s*|\s+)(.+)$")


def _plain(text):
    """Drop Markdown emphasis around a heading or locator.

    PDF converters often emit `## **预案五：惠通和马坡职场切换预案**`; the bold
    markers are layout, not part of the title. Keeping them made the title
    comparison fail, so evidence degraded to a single-line mention and the whole
    section body (roles, systems, handover tables) was never opened.
    """
    text = re.sub(r"^(\*{1,3}|_{1,3})(.+?)\1$", r"\2", text.strip())
    return text.strip()


def _heading(line):
    match = _TITLE.fullmatch(line)
    if not match:
        return None
    level, name = match.groups()
    name = _plain(name)
    prefix = _ORDINAL.fullmatch(name)
    family = re.sub(_NUM, "#", prefix[1]) if prefix else None
    return len(level), name, family, prefix[2] if prefix else name


def _normalize(line):
    return re.sub(r"\s+", " ", line).strip()


def _mention(lines, name, marker):
    if name not in marker:
        return ""
    if name != marker:
        return marker
    # A name-only locator can disambiguate exactly one sentence or row, never
    # a whole paragraph containing multiple statements about other subjects.
    matches = [
        sentence.strip() for line in lines for sentence in re.split(r"(?<=[。！？；])", line) if name in sentence
    ]
    if len(matches) == 1 and matches[0] != name and not _heading(matches[0]):
        return matches[0]
    return ""


def _section(label, evidence, start, chunks):
    """Return excerpts, not whole adjacent chunks. Stop at gaps, clipping or a sibling."""
    fragments = []
    title = None
    expected = start
    for index, text in chunks:
        if index != expected:
            return fragments, True
        expected += 1
        lines = [_normalize(s) for s in text[:_MAX_CHARS].splitlines() if s.strip()]
        if title is None:
            # Verify both the locator text and the entity. Never widen a body mention
            # or a table cell to the enclosing chapter on the strength of proximity.
            marker = _plain(_normalize(evidence))
            name = _plain(_normalize(label))
            if not marker or not name or marker not in _normalize(text[:_MAX_CHARS]):
                return [], False
            for pos, line in enumerate(lines):
                h = _heading(line)
                plain = _plain(line)
                if h and name in (h[1], h[3]) and (marker in (plain, h[1], h[3]) or marker.startswith(plain + " ")):
                    title = h
                    lines = lines[pos + 1 :]
                    break
            if title is None:
                quote = _mention(lines, name, marker)
                if not quote or name not in quote[:_QUOTE]:
                    return [], False
                return [(index, "", quote[:_QUOTE])], len(quote) > _QUOTE
        body = []
        closed = False
        for line in lines:
            h = _heading(line)
            if not h and title[2] and _ORDINAL.fullmatch(line):
                # A flattened sibling may have lost its Markdown prefix.
                plain = _heading("# " + line)
                if plain[2] == title[2] and plain[1] != title[1]:
                    closed = True
                    break
            if h:
                if h == title:
                    continue
                # Some PDF converters flatten numbered headings and subheadings
                # to the same depth. Distinguish their numbering families.
                child = title[2] and ((h[2] and title[2] != h[2]) or h[1].startswith(("◆", "◇", "•")))
                if h[0] < title[0] or (h[0] == title[0] and not child):
                    closed = True
                    break
            if re.fullmatch(r"\|[\s|:-]+\|", line):
                continue
            if not body or body[-1] != line:
                body.append(line)
        part = ""
        for line in body:
            if part and len(part) + len(line) + 1 > _QUOTE:
                fragments.append((index, title[1], part))
                part = ""
            while len(line) > _QUOTE:
                fragments.append((index, title[1], line[:_QUOTE]))
                line = line[_QUOTE:]
            part = (part + "\n" + line).strip()
        if part:
            fragments.append((index, title[1], part))
        if closed:
            return fragments, False
        if len(text) > _MAX_CHARS:
            return fragments, True
    return fragments, len(chunks) == _MAX_CHUNKS


def load_evidence(db, project_id, node, limit):
    """Read active provenance, including multiple documents for a merged topic."""
    p, d, c = ProvenanceRecord, UploadedDocument, DocumentChunk
    anchors = (
        db.query(p.source_document_id, d.filename, p.chunk_index, p.evidence_text)
        .select_from(p)
        .join(Entity, Entity.id == p.target_id)
        .join(d, d.id == p.source_document_id)
        .filter(
            p.project_id == project_id,
            p.target_id == node.id,
            p.target_type == "entity",
            Entity.project_id == project_id,
            Entity.status.notin_(("merged", "rejected")),
            Entity.is_class_node.is_(False),
            Entity.label == node.label,
            d.project_id == project_id,
            d.deleted_at.is_(None),
            p.extraction_method.in_(("llm_ner", "llm_re")),
            p.chunk_index.isnot(None),
            p.evidence_text != "",
        )
        .order_by(p.id)
        .limit(_MAX_ANCHORS + 1)
        .all()
    )
    out = []
    seen = set()
    partial = len(anchors) > _MAX_ANCHORS
    for doc, filename, start, evidence in anchors[:_MAX_ANCHORS]:
        marker = _normalize(evidence)
        count = _MAX_CHUNKS if _heading(marker) or marker.endswith(_normalize(node.label)) else 1
        chunks = (
            db.query(c.chunk_index, func.substring(c.text, 1, _MAX_CHARS + 1))
            .filter(c.document_id == doc, c.chunk_index >= start)
            .order_by(c.chunk_index)
            .limit(count)
            .all()
        )
        parts, clipped = _section(node.label, evidence, start, chunks)
        partial |= clipped
        for index, title, quote in parts:
            if (doc, index, quote) in seen:
                continue
            if len(out) >= limit:
                partial = True
                break
            seen.add((doc, index, quote))
            out.append(
                RetrievedSource(
                    ref_type="entity_evidence",
                    evidence_kind="document",
                    predicate="节点出处",
                    subject=node.label,
                    doc_file=filename,
                    source_document_id=doc,
                    chunk_index=index,
                    quote=quote,
                    score=0.85,
                    verified_claims=dict(
                        operation="entity_evidence", entity_id=node.id, heading=title, anchor_chunk=start
                    ),
                )
            )
    for ref in out:
        ref.verified_claims["partial"] = partial
    return out
