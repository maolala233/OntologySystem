"""Exact inventories for document records containing an explicit graph."""

from collections import Counter
from itertools import groupby
import json
import re

from app.adapters.explicit_graph import _read_record
from app.infrastructure.database import DocumentChunk, UploadedDocument
from app.services.cq_grounding import explicit_fields
from app.services.record_analysis import analysis_plan, analyze, summarize

ANALYSIS = {
    "levels": "层级连接",
    "distribution": "分类统计",
    "group_fields": "直接下游属性分组",
    "node_fields": "对象及下游明细",
    "prefix_fields": "按标识核对字段",
    "context_field": "原文记录字段",
}

MAX_ROWS = 5000
MAX_BYTES = 1_000_000


def plan(question, classes):
    if not re.search("哪些|列出|清单|所有", question) or re.search(
        "不包含|不含|排除|只有|至少|路径|调用|之间|最多|最少|排名|开头|结尾|筛选", question
    ):
        return
    # Prefer the longest ontology name at each position, e.g. Product vs ProductGroup.
    labels = sorted({c for c in classes if c}, key=lambda x: (-len(x), x))
    if not labels or len(labels) > 5000:
        return
    if re.search("同时出现|同时包含|同时具有", question) and re.search("节点清单|记录|列表|明细|清单", question):
        left, right = re.split("同时出现|同时包含|同时具有", question, maxsplit=1)
        root = next((c for c in labels if c in left), None)
        targets = list(dict.fromkeys(re.findall("|".join(map(re.escape, labels)), right)))
        if root and len(targets) >= 2 and not re.search("或|否|分别|不同时|不存在", question):
            return root, targets
    if re.search(r"(?:包含|包括)哪些节点[？?。\s]*$", question):
        return None, [""]
    suffix = re.search(r"的([^的？?]+?)有哪些[？?。\s]*$", question)
    if suffix:
        target = next((c for c in labels if suffix[1] in (c, c + "节点", c + "实例")), None)
        if target:
            return None, [target]
    match = re.search(r"(?:包含|包括|列出|具有|拥有)\s*(?:了)?(?:哪些|全部|所有)?\s*(.+)", question)
    if match:
        target = next((c for c in labels if match[1].startswith(c)), None)
        if target and not any(c in match[1][len(target) :] for c in labels):
            return None, [target]


def check_rows(expected, rows, issues=0):
    """Compare full value tuples as multisets, not just row totals."""
    wanted = Counter(map(tuple, expected))
    seen = Counter(map(tuple, rows))
    matched = sum((wanted & seen).values())
    empty = sum(any(v is None or not str(v).strip() for v in row) for row in rows)
    ok = bool(wanted) and wanted == seen and not empty and not issues
    return dict(
        total=len(expected),
        matched=matched,
        missing=len(expected) - matched,
        extra=len(rows) - matched,
        empty=empty,
        issues=issues,
        complete=ok,
    )


# Keep predicates on one source node. A record's subject is only inferred
# when the same name column independently agrees across records.
def projection(question):
    q = re.sub(r'[“”‘’"？?。\s]', "", question)
    m = re.fullmatch(
        r"(?:请问)?(?:如果|当)?(?:节点|对象|实例)?的?(?:层级|层次|level|depth)(?:是|为|等于|=)(-?\d+)(?:的节点|时)?[，,]?(?:那么)?(?:它|该节点)?(?:代表什么|表示什么|是什么意思|有什么含义|是什么含义)",
        q,
        re.I,
    )
    if m:
        return "level", m[1], ""
    m = re.fullmatch(r"(.+?)(?:包含|包括)哪些(?:类型|类别)的节点", q)
    if m:
        return "categories", m[1], ""
    m = re.fullmatch(r"(?:节点|对象|实例)([^的，,]+)的([\w]+?)(?:是什么|是多少)", q)
    aliases = {
        "集群名称": "cluster",
        "集群": "cluster",
        "ip地址": "ip",
        "类型": "type",
        "类别": "category",
        "层级": "level",
    }
    if m:
        return "value", m[1], aliases.get(m[2].lower(), m[2])
    m = re.fullmatch(r"(?:如果|当)?(?:节点|对象|实例)的类别[是为]([^，,]+)[，,](?:那么)?它的(\w+?)是什么", q)
    if m:
        return "category", m[1], aliases.get(m[2].lower(), m[2])
    m = re.fullmatch(r"哪些(?:系统|记录|项目|对象)的节点中(?:同时)?包含类别为(.+?)且类型为(.+?)的节点", q)
    if m:
        return "records", m[1], m[2]
    return analysis_plan(question)


def level_rows(nodes, ctx, value):
    matches = []
    missing = 0
    for cls, name, item, _ in nodes.values():
        levels = {str(item[k]) for k in ("level", "depth", "层级", "层次") if item.get(k) not in (None, "")}
        if len(levels) != 1:
            missing += 1
        elif value in levels:
            matches.append([name, cls, value])
    fields = set()
    if len(matches) == 1 and not missing:
        fields = {k for k, v in ctx.items() if str(v) == matches[0][0] and k.lower().endswith(("name", "名称"))}
    return matches, fields, missing


def inventory(db, pid, question, classes, cancel=None, *, cache=None):
    projection_spec = projection(question)
    mode, key_filter, field = projection_spec or ("", "", "")
    spec = (None, [""]) if mode else plan(question, classes)
    if not spec:
        return
    root, targets = spec
    C, D = DocumentChunk, UploadedDocument
    stmt = (
        db.query(C.document_id, D.filename, C.chunk_index, C.meta, C.text)
        .join(D, D.id == C.document_id)
        .filter(
            D.project_id == pid,
            D.deleted_at.is_(None),
            C.meta["record_format"].as_string().in_(["graph", "incomplete"]),
        )
    )
    if not root and mode in ("", "categories", "distribution", "node_fields", "context_field"):
        # Limit wide-row reconstruction to records with an exact context match.
        tokens = set(re.findall(r"[\w.-]{2,255}", question))
        prefix = re.split(r"包含|包括|具有|拥有", question, maxsplit=1)[0].rsplit("的", 1)[0].strip()
        tokens.add(prefix)
        tokens.update(
            prefix[len(c) :] for c in (*classes, "系统", "项目", "对象", "记录", "实例") if c and prefix.startswith(c)
        )
        if not tokens:
            return
        keys = set()
        for doc, meta in stmt.with_entities(C.document_id, C.meta).yield_per(256):
            if any(str(v) in tokens and len(str(v)) >= 2 for v in (meta.get("record_fields") or {}).values()):
                keys.add((doc, meta.get("record_id")))
                if mode != "context_field" and len(keys) > 1:
                    return
        if mode == "context_field":
            if len(keys) < 2 or len(keys) > 100:
                return
            from sqlalchemy import tuple_

            stmt = stmt.filter(tuple_(C.document_id, C.meta["record_id"].as_string()).in_(list(keys)))
        elif len(keys) != 1 or not next(iter(keys))[1]:
            return
        else:
            doc, rid = next(iter(keys))
            stmt = stmt.filter(C.document_id == doc, C.meta["record_id"].as_string() == rid)
    fields = explicit_fields(question)
    scope = ""
    expected, locations, columns = [], [], []
    issues = scanned = omitted = 0
    budget = MAX_BYTES
    rows = []
    seen = set()
    common_fields = None
    stream = stmt.order_by(C.document_id, C.chunk_index).yield_per(128)
    for (doc, rid), group in groupby(stream, lambda r: (r.document_id, r.meta.get("record_id"))):
        if cancel:
            cancel()
        parts = []
        size = 0
        for row in group:
            size += len(row.text)
            if size <= 24_000_000:
                parts.append(dict(index=row.chunk_index, meta=row.meta, text=row.text))
        scanned += 1
        if not rid or size > 24_000_000 or parts[0]["meta"]["record_format"] != "graph":
            issues += 1
            continue
        meta = parts[0]["meta"]
        try:
            cache_key = (pid, doc, rid, parts[0]["index"], parts[-1]["index"])
            pair = cache.get(cache_key) if cache is not None else None
            if pair is None:
                pair = _read_record(parts, layered=True, locators=False)
                # Shared only within a single CQ evaluation. Bound retained source size.
                if cache is not None and cache.get("size", 0) + size <= 4_000_000:
                    cache[cache_key] = pair
                    cache["size"] = cache.get("size", 0) + size
        except (TypeError, KeyError, ValueError, IndexError, RecursionError):
            issues += 1
            continue
        nodes, links = pair
        ctx = meta.get("record_fields") or {}
        if mode in ANALYSIS:
            projected = analyze(projection_spec, nodes, links, ctx, classes)
            if projected is None:
                return
            columns, records = projected
            if mode in ("node_fields", "distribution"):
                scope = " / ".join(str(v)[:120] for v in ctx.values() if str(v) in tokens)
        elif mode == "level":
            columns = ["名称", "类别", "层级"]
            records, fields_here, missing = level_rows(nodes, ctx, key_filter)
            issues += int(bool(missing))
            common_fields = fields_here if common_fields is None else common_fields & fields_here
        elif mode:
            records = []
            if mode == "categories":
                scope = " / ".join(str(v) for v in ctx.values() if str(v) in tokens)
                columns = ["类别"]
                records = [[c] for c in sorted({cls for cls, *_ in nodes.values()})]
            elif mode == "records":
                names = {str(v) for k, v in ctx.items() if k.lower().endswith(("name", "名称")) and v}
                if len(names) != 1:
                    return
                columns = ["记录名称", "匹配节点数"]
                count = sum(cls == key_filter and item.get("type") == field for cls, _, item, _ in nodes.values())
                if count:
                    records = [[names.pop(), str(count)]]
            else:
                columns = [field]
                for cls, name, item, _ in nodes.values():
                    if (name if mode == "value" else cls) != key_filter:
                        continue
                    v = item.get(field)
                    if v is None or not isinstance(v, (str, int, float)) or not str(v).strip():
                        issues += 1
                    elif str(v) not in seen:
                        if len(seen) >= MAX_ROWS or budget < 0:
                            issues += 1
                            break
                        seen.add(str(v))
                        records.append([str(v)])
        elif root:
            counts = Counter(c for c, *_ in nodes.values())
            candidates = [(name, item) for c, name, item, _ in nodes.values() if c == root]
            if not candidates:
                continue
            if len(candidates) != 1:
                issues += 1
                continue
            if not all(counts[c] for c in targets):
                continue
            name, item = candidates[0]
            columns = [root, "标识", *targets]
            values = [name, str(item.get("id") or item.get("key") or name), *(str(counts[c]) for c in targets)]
            records = [values]
        else:
            scope = " / ".join(str(v)[:120] for v in ctx.values() if str(v) in tokens)
            selected = [
                (name, item, c, key) for key, (c, name, item, _) in nodes.items() if not targets[0] or c == targets[0]
            ]
            if not selected:
                continue
            props = {k.casefold(): k for _, item, _, _ in selected for k in item if k.casefold() in fields}
            # Unknown requested attributes must not silently disappear.
            ignored = {str(v).casefold() for v in ctx.values()} | {str(meta.get("record_column")).casefold()}
            ignored.update(explicit_fields(targets[0]) | explicit_fields(scope))
            if fields - ignored - props.keys():
                return
            attrs = [k for k in sorted(props) if k != "name"]
            columns = ([targets[0]] if targets[0] else ["名称", "类型", "标识"]) + [props[k] for k in attrs]
            records = []
            for name, item, cls, key in selected:
                data = {k.casefold(): v for k, v in item.items()}
                records.append(
                    [
                        str(data.get("name") or ("" if "name" in props else name)),
                        *([] if targets[0] else [cls, str(key)]),
                        *[str(data[k]) if isinstance(data.get(k), (str, int, float)) else "" for k in attrs],
                    ]
                )
        loc = f"{row.filename} · 第{parts[0]['index'] + 1}–{parts[-1]['index'] + 1}段"
        for values in records:
            if len(rows) >= MAX_ROWS or budget < 0:
                omitted += 1
                continue
            expected.append(values)
            budget -= len(json.dumps([values, loc], ensure_ascii=False).encode())
            if budget >= 0:
                rows.append(values.copy())
                locations.append(loc)
    if not expected:
        return
    check = check_rows(expected, rows, issues)
    if omitted:
        check["total"] += omitted
        check["missing"] += omitted
        check["complete"] = False
    title = "同一记录中同时出现" + "、".join(targets) + "的" + root if root else (targets[0] or "节点") + "清单"
    if mode == "value":
        scope = f"名称为「{key_filter}」的节点，按原文字段去重"
    elif mode == "category":
        scope = f"类别为「{key_filter}」的全部节点，按原文字段去重"
    elif mode == "records":
        scope = f"同一节点同时满足类别={key_filter}、类型={field}"
    summary = ""
    if mode in ANALYSIS:
        title = ANALYSIS[mode]
        summary = summarize(mode, columns, rows)
        if len(summary) > 1800:
            summary = "完整分组见附表。" if check["complete"] else "已核对部分见附表。"
            summary += "以下仅供举例：" + "；".join("、".join(str(x)[:60] for x in row) for row in rows[:2])[:900]
        summary += "。"
    elif mode:
        title = {
            "level": "层级对应的对象",
            "categories": "节点类别",
            "records": "符合条件的记录",
            "value": field,
            "category": field,
        }[mode]
        if mode == "level":
            summary = f"原文层级 {key_filter}，核对 {scanned} 条记录。"
            if common_fields and not issues and check["complete"]:
                summary += f"每条记录恰有一个该层级节点，名称均与记录的 {sorted(common_fields)[0]} 一致，代表该记录的主体本身。"
            else:
                summary += "不能据此统一认定为记录主体。"
            summary += "所见类别为" + "、".join(sorted({r[1] for r in rows})[:20]) + "。"
        elif check["complete"] and len(rows) <= 40:
            values = "；".join("、".join(r) for r in rows)
            if len(values) <= 1600:
                summary = "核实取值：" + values + "。"
    if mode == "node_fields" and "直接前驱" not in columns:
        title = "对象属性"
    if mode == "levels":
        scope = f"{key_filter}到{field}" if key_filter else "全部记录"
    subject_verified = bool(mode == "level" and common_fields and check["complete"])
    return dict(
        projection=mode,
        subject_verified=subject_verified,
        summary=summary[:1800],
        title=title,
        scope=scope,
        columns=columns,
        rows=rows,
        locations=locations,
        scanned=scanned,
        cooccurrence=bool(root),
        **check,
    )


def describe(data):
    prefix = "已核对到" if data["issues"] else "共"
    notes = []
    if data["cooccurrence"]:
        notes.append("仅表示同一记录中出现，不证明直接连接。")
    if data["issues"]:
        notes.append(f"有 {data['issues']} 条原始记录未能完整读取。")
    if data["empty"]:
        gaps = [
            f"{field} 缺值 {n} 项"
            for field, values in zip(data["columns"], zip(*data["rows"]))
            if (n := sum(not str(v).strip() for v in values))
        ]
        notes.append("原文" + "、".join(gaps) + "，已保留对应行。")
    if data["missing"]:
        notes.append(f"受明细大小限制，另有 {data['missing']} 项未展示。")
    scope = data["scope"] + " " if data.get("scope") else ""
    return (
        data.get("summary", "")
        + " "
        + f"{scope}{data['title']}，{prefix} {data['total']} 项，已列出 {len(data['rows'])} 项。"
        + "".join(notes)
    )


def evaluate_inventory(data):
    total = data["total"]
    valid = max(0, data["matched"] - data["empty"])
    return dict(
        mode="record_inventory",
        subject_verified=bool(data.get("subject_verified")),
        evidence_basis="原文逐项核对",
        derivation=(
            {
                "premise": f"已核对 {data['scanned']} 条原始记录，命中 {total} 个对象。",
                "rule": "每条记录在指定层级恰有一个对象，且名称与该记录同一主体字段一致。",
                "reasoning": data["summary"],
            }
            if data.get("subject_verified")
            else {
                "premise": f"已核对 {data['scanned']} 条原始记录。",
                "rule": "按起点直接相连的对象分组，按对象标识去重。",
                "reasoning": "只证明直接关联。字段分组不能单独证明用途、归属或因果。",
            }
            if data.get("projection") == "group_fields"
            else None
        ),
        judged=True,
        retrieved=True,
        answerable=data["complete"] and (data.get("projection") != "level" or data.get("subject_verified", False)),
        coverage=round(valid / (total + data["issues"] + data["extra"]), 4) if total else 0,
        source_count=len(data["rows"]),
        answer=describe(data),
        inventory={k: data[k] for k in ("total", "matched", "empty", "issues", "missing", "extra", "scanned")},
        missing="分层值与记录主体未形成一致对应，需核对层级定义"
        if data.get("projection") == "level" and not data.get("subject_verified")
        else ""
        if data["complete"]
        else "；".join(
            f"{label} {data[k]} 项"
            for k, label in (
                ("empty", "原文缺少字段"),
                ("issues", "记录不完整"),
                ("missing", "未匹配"),
                ("extra", "多余或内容不一致"),
            )
            if data[k]
        ),
    )
