"""从带显式节点和端点的 JSON 记录提取图。按记录验证，不依赖领域、文件名或列名。"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field

from app.adapters.structured_records import graph_keys


def _field(item, *names, default=""):
    for name in names:
        v = item.get(name)
        if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v).strip():
            return str(v).strip()
    return default


def _members(raw, key, values):
    """定位实际数组元素，而非在已重新序列化的 JSON 上估算字符位置。"""
    decoder = json.JSONDecoder()
    for match in re.finditer(r'"' + re.escape(key) + r'"\s*:\s*\[', raw):
        pos = match.end()
        positions = []
        for value in values:
            while pos < len(raw) and raw[pos] in " \t\r\n,":
                pos += 1
            item, end = decoder.raw_decode(raw, pos)
            if item != value:
                break
            positions.append((pos, end))
            pos = end
        else:
            return positions
    raise ValueError("无法定位原始数组")


def _recover_prefix(parts):
    """Join overlapping windows and decode complete members only, stopping at first error."""
    parts = sorted(parts, key=lambda p: p["meta"]["fragment_start"])
    start = parts[0]["meta"]["record_start"]
    cursor = start
    fragments = []
    tail = ""
    for part in parts:
        at = part["meta"]["fragment_start"]
        overlap = cursor - at
        text = part["text"]
        if at < start:
            text, overlap = text[start-at:], cursor-start
        if overlap > len(text):
            if overlap > len(tail) or tail[len(tail)-overlap:len(tail)-overlap+len(text)] != text:
                break
            continue
        if overlap < 0 or (overlap and not tail.endswith(text[:overlap])):
            break
        fragments.append(text[overlap:])
        cursor += len(text) - overlap
        tail = text
        if cursor-start >= 8_000_000:
            break
    row = "".join(fragments)
    match = re.search(r'(?:^|\|)\s*(?P<graph>\{\s*"(?P<nodes>nodes|vertices|entities)"\s*:\s*\[)', row)
    if not match:
        raise ValueError("缺少可定位的节点数组")
    decoder = json.JSONDecoder()
    pos = match.end()
    nodes, edges = [], []
    spans = [[], []]
    for phase, members in enumerate((nodes, edges)):
        while pos < len(row) and len(members) < 50000:
            pos = re.compile(r"\s*").match(row, pos).end()
            if row[pos:pos+1] != "{":
                break
            try:
                value, end = decoder.raw_decode(row, pos)
            except (ValueError, RecursionError):
                break
            if not isinstance(value, dict):
                break
            members.append(value)
            spans[phase].append((pos, end))
            pos = re.compile(r"\s*").match(row, end).end()
            if row[pos:pos+1] != ",":
                break
            pos += 1
        if phase == 0:
            boundary = re.compile(r'\]\s*,\s*"(?:edges|links|relationships)"\s*:\s*\[').match(row, pos)
            if not boundary:
                break
            pos = boundary.end()
    if not nodes:
        raise ValueError("没有可验证的完整节点")
    return row, start, nodes, edges, spans


def _read_record(parts, *, layered=False, locators=True):
    meta = parts[0]["meta"]
    partial = meta["record_format"] == "incomplete"
    parts = sorted(parts, key=lambda p: p["meta"]["fragment_start"])
    starts = [part["meta"]["fragment_start"] for part in parts]
    if partial:
        raw, start, nodes, edges, (node_spans, edge_spans) = _recover_prefix(parts)
    else:
        offset = cursor = starts[0]
        for part in parts:
            if part["meta"]["fragment_start"] != cursor:
                raise ValueError("片段不连续")
            cursor += len(part["text"])
        if cursor != meta["record_end"] or offset > meta["record_start"]:
            raise ValueError("记录片段缺失")
        start = meta["json_start"]
        raw = "".join(p["text"] for p in parts)[start - offset : meta["json_end"] - offset]
        obj = json.loads(raw)
        keys = graph_keys(obj)
        if not keys:
            raise ValueError("缺少图数据")
        nk, ek = keys
        nodes, edges = obj[nk], obj[ek]
        stats = obj.get("stats")
        if isinstance(stats, dict):
            if stats.get("nodeCount", len(nodes)) != len(nodes) or stats.get("edgeCount", len(edges)) != len(edges):
                raise ValueError("节点或边数量与源统计不符")
        if not nodes or not all(isinstance(i, dict) for i in (*nodes, *edges)):
            raise ValueError("节点或边的结构不完整")
        if locators:
            node_spans, edge_spans = _members(raw, nk, nodes), _members(raw, ek, edges)
        else:
            node_spans,edge_spans=range(len(nodes)),range(len(edges))

    def anchor(span):
        if not locators:
            return None
        a, b = span
        idx = bisect_right(starts, start + a) - 1
        part = parts[idx]
        stop = min(b, a + 512, starts[idx] + len(part["text"]) - start)
        return dict(
            chunk_index=part["index"],
            evidence=raw[a:stop],
            locator={"kind": "json", "start": start + a, "end": start + b, **({"recovered": True} if partial else {})},
        )

    vertices = {}
    ambiguous = set()
    for item, span in zip(nodes, node_spans):
        uid = _field(item, "id", "key", "name")
        if partial and (not uid or uid in vertices or uid in ambiguous):
            ambiguous.add(uid)
            vertices.pop(uid, None)
            continue
        if not uid or uid in vertices:
            raise ValueError("节点标识缺失或重复")
        # In layered graphs "type" can be the platform shared by an entire
        # branch. category describes the actual vertex at this level.
        if layered and "level" in item:
            cls = _field(item, "class_label", "category", "type", default="图节点")
        else:
            cls = _field(item, "type", "class_label", "category", default="图节点")
        if len(cls) > 128:
            raise ValueError("节点类型过长")
        name = _field(item, "name", "label", default=uid)
        vertices[uid] = (cls, name, item, anchor(span))
    links = []
    if not vertices:
        raise ValueError("无唯一可定位的节点")
    for edge, span in zip(edges, edge_spans):
        src = _field(edge, "from", "source", "subject", "source_name")
        dst = _field(edge, "to", "target", "object", "target_name")
        if src not in vertices or dst not in vertices:
            if partial:
                continue
            raise ValueError("存在未定义的边端点")
        pred = _field(edge, "predicate", "relation", "type", "label", default="连接")
        if layered and pred == "连接" and not _field(edge, "predicate", "relation", "type", "label"):
            a, b = vertices[src], vertices[dst]
            if all("level" in n[2] and _field(n[2], "category") for n in (a, b)):
                # Preserve direction without guessing "hosts", "calls" or transitivity.
                qualified = f"{a[0]}连接{b[0]}"
                if len(qualified) <= 128:
                    pred = qualified
        if len(pred) > 128:
            raise ValueError("关系名过长")
        links.append((src, pred, dst, edge, anchor(span)))
    return vertices, links


@dataclass
class ExplicitGraphs:
    """保留切片的全局序号，避免混合文件的证据指向错误文档。"""

    classes: dict = field(default_factory=dict)
    predicates: dict = field(default_factory=dict)
    entities: list = field(default_factory=list)
    relations: list = field(default_factory=list)
    handled: set = field(default_factory=set)
    warnings: list = field(default_factory=list)
    labels: set = field(default_factory=set)
    label_counts: dict = field(default_factory=dict)
    node_count: int = 0
    edge_count: int = 0
    records: int = 0
    duplicates: int = 0
    recovered: list = field(default_factory=list)

    def consume(self, chunks, *, tbox=None, cancel=None):
        from app.adapters.extraction import ExtractedEntity, ExtractedRelation

        groups = defaultdict(list)
        for c in chunks:
            meta = c["meta"]
            if meta.get("record_format") in {"graph", "incomplete"}:
                groups[c.get("document_id"), c["doc"], meta["record_start"]].append(c)
        for (doc_id, doc, offset), parts in groups.items():
            if cancel:
                cancel()
            meta = parts[0]["meta"]
            try:
                nodes, links = _read_record(parts, layered=tbox is None or tbox.get("layered_graph", False))
            except (ValueError, RecursionError) as exc:
                self.warnings.append(f"{doc} 字符 {offset}，跳过图记录：{exc}")
                self.handled.update(p["index"] for p in parts)
                continue
            # 人工框架或锁定的领域约束不能由输入文件覆盖。
            if tbox is not None and (
                not tbox.get("explicit_graph")
                or any(cls not in tbox["classes"] for cls, *_ in nodes.values())
                or any(
                    p not in tbox["object_properties"]
                    or any(
                        tbox["object_properties"][p].get(side)
                        not in (None, "", nodes[uid][0], *tbox.get("class_parents", {}).get(nodes[uid][0], []))
                        for side, uid in (("domain", src), ("range", dst))
                    )
                    for src, p, dst, *_ in links
                )
            ):
                if meta["record_format"] == "incomplete":
                    self.handled.update(p["index"] for p in parts)
                    self.warnings.append(f"{doc} 字符 {offset}，残缺记录的已恢复片段与当前本体定义冲突，已跳过")
                continue
            if meta["record_format"] == "incomplete":
                self.recovered.append(dict(document_id=doc_id, offset=offset, nodes=len(nodes), edges=len(links)))
            self.records += 1
            self.node_count += len(nodes)
            self.handled.update(p["index"] for p in parts)
            context = meta.get("record_fields") or {}
            labels = {}
            for uid, (cls, name, item, anchor) in nodes.items():
                entry = self.classes.setdefault(
                    cls,
                    {
                        "label": cls,
                        "properties": {},
                        "_source_chunk_index": anchor["chunk_index"],
                        "_source_doc": doc,
                        "locator": anchor["locator"],
                        "evidence": anchor["evidence"],
                    },
                )
                props = {**context, **item}
                # Keep row metadata distinguishable from intrinsic node properties.
                anchor["locator"]["record_fields"] = sorted(context.keys() - item.keys())
                anchor["locator"]["node_fields"] = sorted(item)
                anchor["locator"]["original_label"] = name
                for k in props:
                    if len(k) <= 128:
                        entry["properties"][k] = {"name": k, "data_type": "string"}
                if tbox is None:
                    continue
                # 画布按标签连边。同名实体、不同记录复用局部 ID 均不能串边。
                label = name[:250]
                if label.casefold() in self.labels:
                    qualifier = next((str(v).strip() for v in context.values()
                                      if isinstance(v, (str, int)) and str(v).strip()), str(uid))
                    base = f"{name[:140]} [{qualifier[:85]}]"
                    label = base
                    n = self.label_counts.get(base.casefold(), 1)
                    while label.casefold() in self.labels:
                        n += 1
                        label = f"{base} · 记录 {n}"
                    self.label_counts[base.casefold()] = n
                self.labels.add(label.casefold())
                labels[uid] = label
                self.entities.append(
                    ExtractedEntity(label=label, class_label=cls, props=props, confidence=1.0, **anchor)
                )
            seen = set()
            for src, pred, dst, edge, anchor in links:
                if (src, pred.lower(), dst) in seen:
                    self.duplicates += 1
                    continue
                seen.add((src, pred.lower(), dst))
                self.edge_count += 1
                op = self.predicates.setdefault(
                    pred,
                    {
                        "label": pred,
                        "domain": nodes[src][0],
                        "range": nodes[dst][0],
                        "_source_chunk_index": anchor["chunk_index"],
                        "_source_doc": doc,
                        "locator": anchor["locator"],
                        "evidence": anchor["evidence"],
                    },
                )
                for side, uid in (("domain", src), ("range", dst)):
                    if op[side] != nodes[uid][0]:
                        op[side] = "图节点"
                if tbox is not None:
                    self.relations.append(
                        ExtractedRelation(
                            subject_label=labels[src],
                            predicate=pred,
                            object_label=labels[dst],
                            confidence=1.0,
                            props=edge,
                            **anchor,
                        )
                    )
        if self.warnings and not self.records and len(self.handled) == len(chunks):
            raise ValueError(self.warnings[0])
        return [c for c in chunks if c["index"] not in self.handled]

    def merge_schema(self, result):
        existing = {c["label"] for c in result.classes}
        common = any("图节点" in (op["domain"], op["range"]) for op in self.predicates.values())
        if common and "图节点" not in existing and "图节点" not in self.classes:
            result.classes.append({"label": "图节点", "properties": []})
        for name, cls in self.classes.items():
            if name not in existing:
                parents = ["图节点"] if common and name != "图节点" else []
                result.classes.append(
                    {**cls, "properties": list(cls["properties"].values()), "parent_classes": parents}
                )
        known = {op["label"] for op in result.object_properties}
        result.object_properties.extend(op for p, op in self.predicates.items() if p not in known)
        result.warnings.extend(self.warnings)
        result.chunks_processed += len(self.handled)

    def merge_instances(self, result):
        # 已经按记录验证过的局部 ID（含纯数字）不应再被当成表格序号清理。
        # 混合资料若有同名实体，显式边仍须绑定到本记录的节点。
        reserved = {e.label.casefold() for e in result.entities}
        renamed = {}
        for e in self.entities:
            if e.label.casefold() in reserved:
                label = e.label
                i = 1
                while label.casefold() in reserved or label.casefold() in self.labels:
                    label = f"{e.label[:230]} [{i}]"
                    i += 1
                renamed[e.label] = label
                e.label = label
                reserved.add(label.casefold())
        for r in self.relations:
            r.subject_label = renamed.get(r.subject_label, r.subject_label)
            r.object_label = renamed.get(r.object_label, r.object_label)
        result.entities.extend(self.entities)
        result.relations.extend(self.relations)
        result.warnings.extend(self.warnings)
        result.chunks_processed += len(self.handled)

    def stats(self):
        return {
            "records": self.records,
            "invalid": len(self.warnings), "recovered": self.recovered[:20],
            "duplicates": self.duplicates,
            "nodes": self.node_count,
            "edges": self.edge_count,
        }
