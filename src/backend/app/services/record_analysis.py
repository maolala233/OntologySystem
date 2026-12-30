"""Bounded, record-local projections over original directed graphs."""

from collections import Counter, defaultdict, deque
import re


def analysis_plan(question):
    q = question.strip(" ？?。")
    if re.search("排除|不包含|最多|最少|或者|是否|反向|上游|不含|没有|排名", q):
        return
    m = re.search(r"([a-zA-Z_][\w.-]*)\s*开头的节点", q)
    if m and re.search("每个|所有|各个", q):
        attrs = re.findall(r"[A-Za-z_][A-Za-z_0-9]*", q[m.end() :].split("的")[-1])
        if attrs:
            return "prefix_fields", m[1], tuple(dict.fromkeys(attrs))
    m = re.search(r"(?:依据|根据|按)节点的?\s*([A-Za-z_]\w*?)\s*字段.*?各(.+?)(?:承载|关联|连接|对应)", q)
    if m:
        return "group_fields", m[2], m[1]
    if re.search(r"(?:level|层级|depth)\s*(?:数值|值)?", q, re.I) and re.search("层级顺序|层次顺序|层级分布", q):
        span = re.search(r"从([^，,]+?)到([^，,]+?)的层[级次]", q)
        if span:
            return "levels", span[1], span[2]
        if "从" not in q and "层级分布" in q:
            return "levels", "", ""
        return
    m = re.search(r"的\s*([A-Za-z_][A-Za-z_0-9]*)\s*分别是(?:什么|多少)$", q)
    if m and re.search("与|和|、", q[: m.start()]):
        return "context_field", "", m[1]
    if re.search(r"出现了?哪些\s*category", q, re.I):
        return "distribution", "", ""
    m = re.search(r"的([^\s，,（）]+)\s+([\w./#@-]+)\s*(.*)", q)
    if m and re.search(r"关联|其下|下游|取值|分别是", m[3]):
        return "node_fields", m[1], (m[2], m[3])
    # Keep ambiguous and free-form questions on the normal agent path.


def render(item, keys):
    return [str(item[k]) if isinstance(item.get(k), (str, int, float)) else "" for k in keys]


def analyze(spec, nodes, links, ctx, classes):
    mode, key, field = spec
    if mode == "prefix_fields":
        return ["标识", *field], [
            [uid, *render(item, field)] for uid, (_, _, item, _) in nodes.items() if uid.startswith(key)
        ]
    if mode == "distribution":
        counts = Counter(item.get("category") for _, _, item, _ in nodes.values())
        return ["category", "数量"], [[str(k or ""), str(v)] for k, v in counts.items()]
    if mode == "context_field":
        names = [str(v) for k, v in ctx.items() if k.lower().endswith(("code", "编码")) and v]
        if len(names) != 1 or field not in ctx:
            return
        return ["记录标识", field], [[names[0], *render(ctx, [field])]]
    if mode == "levels":

        def tag(uid):
            cls, _, item, _ = nodes[uid]
            return str(item.get("level", item.get("depth", ""))), cls

        # Intersect forward/backward reachability within each record.
        # Equal class labels in different records never become a path.
        if key:
            targets = {field} if field in classes else set()
            if not targets:
                stem = re.sub(r"(?:资源|对象|节点|实例)$", "", field)
                if len(stem) < 2 or stem == field:
                    return
                targets = {c for c in classes if c and stem in c}
            if key not in classes or not targets:
                return
            forward, reverse = defaultdict(set), defaultdict(set)
            for a, _, b, *_ in links:
                forward[a].add(b)
                reverse[b].add(a)

            def reach(adj, labels):
                seen = {uid for uid, (cls, *_) in nodes.items() if cls in labels}
                todo = list(seen)
                while todo:
                    for child in adj.get(todo.pop(), ()):
                        if child not in seen:
                            seen.add(child)
                            todo.append(child)
                return seen

            start = reach(forward, {key})
            end = reach(reverse, targets)
            links = (edge for edge in links if edge[0] in start and edge[2] in end)
        pairs = Counter((*tag(a), *tag(b)) for a, _, b, *_ in links)
        return ["起点层级", "起点类别", "终点层级", "终点类别", "边数"], [[*pair, str(n)] for pair, n in pairs.items()]
    if mode == "group_fields":
        roots = {uid: {} for uid, (cls, *_) in nodes.items() if cls == key}
        if not roots:
            return
        for a, _, b, *_ in links:
            if a in roots:
                roots[a][b] = render(nodes[b][2], [field])[0]
        out = []
        for uid, children in roots.items():
            out.extend([uid, typ, str(n)] for typ, n in Counter(children.values()).items())
            if not children:
                out.append([uid, "", "0"])
        return ["起点", "直接下游 " + field, "不同节点数"], out
    if mode != "node_fields":
        return
    name, tail = field
    starts = [uid for uid, (cls, label, *_) in nodes.items() if cls == key and label == name]
    if not starts or len(starts) > 128:
        return
    names = sorted({c for c in classes if c}, key=lambda c: -len(c))
    if not names or len(names) > 5000:
        return
    targets = set(re.findall("|".join(map(re.escape, names)), tail))
    before, _, after = tail.partition("其下")

    def attrs(t):
        return list(dict.fromkeys(re.findall(r"[A-Za-z_]\w*", t)))

    if not targets:
        fields = attrs(before)
        if not fields or after or "关联" in tail or not all(any(k in nodes[a][2] for a in starts) for k in fields):
            return
        return ["对象", *fields], [[nodes[a][1], *render(nodes[a][2], fields)] for a in starts]
    src = attrs(before) if after else []
    dest = [k for k in attrs(after) if k != "name"]
    # This query asks for objects. Preserve branches but collapse repeated
    # edges between the same source and destination identifiers.
    adj = defaultdict(dict)
    for a, _, b, *_ in links:
        adj[a][b] = None
    out = []
    found = set()
    # Retain each distinct incoming edge to a requested target, including
    # convergent branches. Never join names between records.
    work = 0
    for start in starts:
        queue = deque([start])
        visited = {start}
        matched = False
        while queue:
            a = queue.popleft()
            work += len(adj[a])
            if work > 2_000_000:
                return
            for b in adj[a]:
                cls, label, item, _ = nodes[b]
                if cls in targets:
                    found.add(cls)
                    matched = True
                    # Preserve the actual edge endpoints and identifying attributes.
                    identity = " ".join(
                        f"{k}={v}"
                        for k, v in item.items()
                        if k.lower() in ("code", "ip", "编号", "编码") and v and k not in dest
                    )
                    out.append(
                        [
                            start,
                            *render(nodes[start][2], src),
                            nodes[a][1],
                            cls,
                            label,
                            *render(item, dest),
                            identity or b,
                        ]
                    )
                    if len(out) > 5000:
                        return
                if not after and "直接" not in tail and b not in visited:
                    visited.add(b)
                    queue.append(b)
        if not matched:
            return
    if found != targets:
        return
    return ["起点标识", *src, "直接前驱", "类别", "名称", *dest, "目标标识"], out


def summarize(mode, columns, rows):
    if mode == "levels":
        pairs = sorted({(a, b, c, d) for a, b, c, d, _ in rows})
        grouped = defaultdict(list)
        for a, b, c, d in pairs:
            grouped[f"{b}({a})"].append(f"{d}({c})")
        return "下列是分支汇总，不能拼成单一顺序或推断未列出的边。括号内为原文层级标签。" + "；".join(
            start + "→" + "、".join(targets) for start, targets in grouped.items()
        )
    if mode == "group_fields":
        groups = defaultdict(list)
        for uid, t, _ in rows:
            groups[t].append(uid)
        return "按各起点直接下游字段分组，同一起点可有多类，不能将所有连接都认定为承载。" + "；".join(
            t + "：" + "、".join(sorted(set(ids))) for t, ids in groups.items()
        )
    if mode == "prefix_fields":
        groups = Counter(tuple(r[1:]) for r in rows)
        return (
            "所核对标识："
            + "、".join(r[0] for r in rows)
            + "。按标识前缀筛选，"
            + "；".join(
                "、".join(f"{k}={v}" for k, v in zip(columns[1:], vs)) + f" 共{n}条" for vs, n in groups.items()
            )
        )
    return "；".join("，".join(f"{k}={v}" for k, v in zip(columns, r)) for r in rows)
