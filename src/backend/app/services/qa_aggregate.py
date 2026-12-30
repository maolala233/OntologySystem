"""Bounded distinct-object counts over a request's existing verified graph."""
from collections import defaultdict, deque
import re
import time

from app.services.qa_cancel import check_cancel
from app.adapters.graph_paths import _norm


RANK = re.compile(r"最[多少](?!\s*[一二三四五六七八九十两0-9]+\s*[跳层步])|排名|排行|前\s*\d+|top\s*\d+|倒数|数量最高|数量最低", re.I)


def rank_args(state):
    """Only preselect a dimension when the question identifies it unambiguously."""
    q = state.query.question
    if (not RANK.search(q) or state.anchors or state.explicit_structured or state.query.previous_scope
            or re.search("推理|推导|为什么|金额|价格|数值|平均|总额|属性|比例|占比|时间|日期", q)):
        return
    kinds = state.parsed[1]
    if not 1 <= len(kinds) <= 2 or any(len(group) != 1 for group in kinds):
        return
    labels = [next(iter(group)) for group in kinds]
    if len(labels) == 1:
        if not re.search(r"分别|各自|对应哪些|涉及哪些|关联哪些", q):
            return
        return dict(kind=labels[0], direction="both")
    # “哪些甲关联的乙最多” vs “关联乙最多的甲”。
    if not re.search(r"关联|连接|使用|包含|负责|涉及|承载|拥有|对应|服务于|管理", q):
        return
    first = q.casefold().find(labels[0].casefold())
    second = q.casefold().find(labels[1].casefold())
    if first < 0 or second <= first:
        return
    rank = RANK.search(q).start()
    if first < rank < second:
        if re.search(r"关联|连接|使用|包含|负责|涉及|承载|拥有|对应|服务于|管理", q[:first]):
            labels.reverse()
        elif not re.search(r"哪些|哪个|哪类|哪家|哪位|哪种|什么", q[:first]):
            return
    return dict(group_kind=labels[0], kind=labels[1], direction="both")


def _identity(n):
    if n.mapped_identity:
        return ("identity", n.kind, n.mapped_identity)
    # Source-local grouping is a comparison of records, never identity fusion.
    raw = n.props.get("id")
    if (n.mapped_identity != "" and n.doc is not None and isinstance(raw, (str, int))
            and str(raw).strip() and isinstance(n.props.get("name"), str) and n.props["name"].strip()):
        return ("record", n.kind, n.doc, str(raw), n.props["name"],
                *(str(n.props.get(k) or "") for k in ("version", "版本", "revision", "ip")))
    return ("node", n.id)


def aggregate(state, args, hops, note):
    graph, q = state.graph, state.query.question
    raw_kind = args.get("kind")
    group = args.get("group_kind") or ""
    direction = args.get("direction", "both")
    predicate = args.get("predicate") or ""
    if not all(isinstance(v, str) for v in (raw_kind, group, predicate)):
        raise ValueError("kind 为需要去重计数的对象类型，group_kind 为排名对象类型")
    counted = graph.kinds.get(_norm(raw_kind))
    groups = graph.kinds.get(_norm(group)) if group else None
    if not counted or (group and not groups):
        raise ValueError("统计类型须使用项目 types 中的准确类名")
    ascending = args.get("order", "asc" if re.search("最少|最低|倒数", q) else "desc")
    if ascending not in ("asc", "desc"):
        raise ValueError("order 仅允许 asc 或 desc")
    match = re.search(r"(?:前|top|倒数)\s*(\d{1,6})", q, re.I)
    limit = int(match[1]) if match else args.get("limit", 1 if re.search("最多|最少|最高|最低", q) else 10)
    if type(limit) is not int or limit < 1:
        raise ValueError("limit 应为正整数")
    hops = 1 if "直接" in q and "间接" not in q else hops
    # Each traversal follows a single orientation. Never pivot at shared neighbors.
    orientations = [(graph.down, False), (graph.up, True)]
    if direction != "both":
        orientations = [orientations[int(direction == "in")]]
    buckets = defaultdict(dict)
    representatives, records = {}, defaultdict(set)
    keys = {}
    stop = min(getattr(state, "deadline", float("inf")), time.monotonic() + 3)
    for i, n in graph.nodes.items():
        if len(keys) % 1024 == 0:
            check_cancel(state.query)
            if time.monotonic() >= stop:
                raise TimeoutError("关联统计准备超时")
        keys[i] = _identity(n)
    if groups:
        for i, n in graph.nodes.items():
            if n.kind in groups:
                representatives.setdefault(keys[i], n)
                records[keys[i]].add(i)
                buckets[keys[i]]
    work = 0
    partial = False
    for start, root in graph.nodes.items():
        if root.kind not in counted:
            continue
        check_cancel(state.query)
        if time.monotonic() >= stop:
            partial = True
            break
        for adj, reverse in orientations:
            seen = {start}
            queue = deque([(start, 0, None)])
            while queue and not partial:
                cur, depth, trail = queue.popleft()
                if depth >= hops:
                    continue
                for edge in adj.get(cur, ()):
                    work += 1
                    if work % 1024 == 0:
                        check_cancel(state.query)
                        if work >= 300000 or time.monotonic() >= stop:
                            partial = True
                            break
                    if not edge.verified or (predicate and edge.predicate != predicate):
                        continue
                    other = edge.src if reverse else edge.dst
                    if other in seen:
                        continue
                    seen.add(other)
                    node = graph.nodes[other]
                    if not groups and node.kind in counted:
                        continue
                    # Persistent predecessor links share the prefix, even on long paths.
                    step = (edge, trail)
                    queue.append((other, depth + 1, step))
                    if (groups and node.kind not in groups) or keys[start] == keys[other]:
                        continue
                    key = keys[other]
                    representatives.setdefault(key, node)
                    records[key].add(other)
                    previous = buckets[key].get(keys[start])
                    if previous is None or previous[1] > depth + 1:
                        buckets[key][keys[start]] = (root, depth + 1, other, step)
        if partial:
            break
    ranked = sorted(buckets, key=lambda k: ((1 if ascending == "asc" else -1) * len(buckets[k]),
                                           representatives[k].label, representatives[k].id))
    shown = ranked[:min(limit, 20)]
    while (shown and len(shown) < min(20, len(ranked))
           and len(buckets[ranked[len(shown)]]) == len(buckets[shown[-1]])):
        shown.append(ranked[len(shown)])
    clipped = len(shown) < min(len(ranked), limit) or (
        len(shown) < len(ranked) and len(buckets[ranked[len(shown)]]) == len(buckets[shown[-1]]))
    scope = group or "有匹配路径的其他各类对象"
    direction_label = {"in": "入边", "out": "出边", "both": "入边或出边（不混向）"}[direction]
    info = (f"按{scope}分组，统计去重关联的{raw_kind}数量，"
            f"从{raw_kind}沿{direction_label}查找，"
            f"最多{hops}跳，{('每步限定' + predicate) if predicate else '不限谓词'}。"
            f"按已映射身份或同文档同类同原始标识、名称及版本等字段分组，未匹配则按节点计。"
            f"共{len(ranked)}组，按数量{'升序' if ascending == 'asc' else '降序'}展示{len(shown)}组。"
            + ("搜索未完成，仅为已查范围内的计数下界，不能确定全局排名。" if partial else "")
            + ("展示上限20组，存在未列出的结果。" if clipped else ""))
    rows, refs = [], [note(info, "关联统计范围")]
    for key in shown:
        node = representatives[key]
        names = sorted(buckets[key].values(), key=lambda item: (item[1], item[0].label, item[0].id))
        label = str(node.props.get("name") or node.label) if key[0] == "record" else node.label
        detail = "、".join(f"{n.label}（{depth}跳）" for n, depth, _, _ in names[:32])
        row = f"{node.kind} {label}（{len(records[key])}条分组记录）关联{len(names)}个{raw_kind}"
        if detail:
            row += "：" + detail
        if len(names) > 32:
            row += f"；另有{len(names)-32}项未列出"
        rows.append(row)
        ref = note(row, "关联分组", node, graph)
        ref.object_count = len(names)
        ref.verified_claims = dict(operation="aggregate", heading=f"{node.kind} {label}",
                                   basis=key[0], group_ids=sorted(records[key])[:32],
                                   count=len(names), partial=partial or len(names) > 32,
                                   members=[dict(id=n.id, name=n.label, hops=d) for n, d, _, _ in names[:32]])
        for _, depth, endpoint, cursor in names[:32]:
            edges = []
            while cursor:
                edge, cursor = cursor
                edges.append(edge)
            state.remember_route(ref, endpoint, edges, "分组成员的实际路径")
        refs.append(ref)
    refs[0].verified_claims = dict(operation="aggregate", partial=partial or clipped,
                                   groups_total=len(ranked), scanned_edges=work, incomplete_scan=partial)
    return refs, len(ranked), rows
