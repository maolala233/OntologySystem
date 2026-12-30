"""Scoped attribute evidence shared by the agent and competency evaluation."""

import re
from collections import Counter


def explicit_fields(question):
    return set(re.findall(r"[a-zA-Z_][a-zA-Z_0-9]{1,63}", question.casefold())) | {
        name.casefold() for name in re.findall(r"[「“‘`\"]([^」”’`\"]{1,64})[」”’`\"]", question)
    }


def grouped_fields(index, question):
    """Keep every value per source. Never turn a neighbour property into a source property."""
    fields = explicit_fields(question)
    match = re.search(r"(?:每个|各个|各|每类|每一)([\u4e00-\u9fffA-Za-z0-9_]+)", question)
    if not fields or not match or not re.search("关联|相连|连接|承载|下游|邻接", question):
        return []
    if re.search("上游|间接|多跳|路径|共同|排名|最多|筛选|仅限", question):
        return []
    classes = {n.ontology_class or n.kind for n in index.nodes.values()}
    cls = max((c for c in classes if c and match[1].startswith(c)), key=len, default=None)
    if not cls:
        return []
    sources = [(i, n) for i, n in index.nodes.items() if (n.ontology_class or n.kind) == cls]
    if not sources or len(sources) > 40 or any(n.label in question for _, n in sources if len(n.label) > 1):
        return []
    rows = []
    for i, n in sources:
        values = Counter()
        dests = {e.dst for e in index.down.get(i, ()) if e.verified and e.dst in index.nodes}
        missing = 0
        for dest in dests:
            found = False
            for key, value in index.nodes[dest].props.items():
                if key.casefold() in fields and isinstance(value, (str, int, float)) and str(value).strip():
                    values[f"{key}={value}"] += 1
                    found = True
            missing += int(not found)
        if not values:
            return []
        tags = " ".join(str(v) for k, v in n.props.items() if k.lower().endswith("code") and v)
        text = f"{n.label} {tags} 直接关联的下游对象属性：" + "、".join(sorted(values))
        if missing:
            text += f"（另有 {missing} 个关联对象缺少该字段）"
        if len(text) > 600:
            return []
        rows.append((n, text))
    return rows


def record_field(db, pid, index, question):
    """Explicit source-column question. Verify offsets before using an entire record."""
    from app.infrastructure.database import DocumentChunk as C, UploadedDocument as D
    from app.adapters.explicit_graph import _read_record

    fields = explicit_fields(question)
    if len(fields) < 2 or not re.search("哪些|种类|几种|取值|类别", question):
        return []
    candidates = [
        n for n in index.nodes.values() if n.doc and n.chunk is not None and len(n.label) >= 2 and n.label in question
    ]
    if len(candidates) != 1:
        return []
    n = candidates[0]
    base = (
        db.query(C)
        .join(D, D.id == C.document_id)
        .filter(D.project_id == pid, D.deleted_at.is_(None), C.document_id == n.doc)
    )
    first = base.filter(C.chunk_index == n.chunk).first()
    meta = first.meta if first else {}
    if not meta or meta.get("record_format") != "graph" or not meta.get("record_id"):
        return []
    column = str(meta.get("record_column") or "").casefold()
    if column not in fields or n.label not in (meta.get("record_fields") or {}).values():
        return []
    if (
        not all(isinstance(meta.get(k), int) for k in ("record_end", "record_start"))
        or meta["record_end"] - meta["record_start"] > 24_000_000
    ):
        return []
    parts = [
        dict(meta=c.meta, index=c.chunk_index, text=c.text)
        for c in base.filter(C.meta["record_id"].as_string() == meta["record_id"]).order_by(C.chunk_index)
    ]
    try:
        vertices, _ = _read_record(parts)
    except (ValueError, KeyError, TypeError, IndexError):
        return []
    rows = []
    for field in fields - {column}:
        vals = Counter(
            str(v)
            for _, _, item, _ in vertices.values()
            for k, v in item.items()
            if k.casefold() == field and isinstance(v, (str, int, float)) and str(v).strip()
        )
        if not vals or len(vals) > 60:
            continue
        text = (
            f"{n.label} 原文 {column} 第{parts[0]['index'] + 1}至{parts[-1]['index'] + 1}段，"
            f"{len(vertices)} 个节点，{field} 有值 {sum(vals.values())} 个，共 {len(vals)} 种："
            + "、".join(f"{k}（{v}）" for k, v in sorted(vals.items()))
        )
        if len(text) <= 1800:
            rows.append((n, text))
    return rows
