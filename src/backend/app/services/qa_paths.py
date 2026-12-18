"""Conversation path scope. Stored routes select what to recheck, never prove a fact."""

import re

from app.adapters import connectivity

DETAIL = re.compile(
    r"每一项|每个|逐个|逐一|逐项|分别|明细|详细|介绍|说明|展开|目录|概述|概览|比较|对比|整体|汇总|路径|拓扑"
)
NEW_TASK = re.compile(r"直接|调用|规则|推导|原因|为什么|故障|影响|责任|属性|原文|文档|增加|排除|只看|筛选")


def previous_scope(question, sources):
    if not DETAIL.search(question) or NEW_TASK.search(question):
        return None
    for source in sources or []:
        data = source.get("topology") if isinstance(source, dict) else None
        if not isinstance(data, dict) or data.get("mode") not in ("peers", "pair", "neighborhood"):
            continue
        try:
            labels = {n["id"]: n["name"] for n in data["nodes"]}
            root = data["anchor"]
            routes = data["routes"]
            if not routes or len(routes) > 256 or len(labels) > 5000:
                continue
            if any(
                not isinstance(r, dict)
                or not isinstance(r.get("nodes"), (list, tuple))
                or not 2 <= len(r["nodes"]) <= 32
                or r["nodes"][0] != root
                or r["nodes"][-1] != r["target"]
                or any(type(i) is not int or i not in labels for i in r["nodes"])
                for r in routes
            ):
                continue
            targets = list(dict.fromkeys(r["target"] for r in routes))
            if len(targets) > 128 or any(type(i) is not int or i not in labels for i in [root, *targets]):
                continue
            return dict(
                mode=data["mode"],
                anchor=root,
                label=labels[root],
                targets=targets,
                paths=[r["nodes"] for r in routes],
                partial=bool(data.get("partial") or data.get("truncated")),
            )
        except (KeyError, TypeError):
            continue
    return None


def recheck(state):
    scope = state.query.previous_scope
    if not scope or state.ambiguous:
        return None
    root = scope["anchor"]
    targets = set(scope["targets"])
    graph = state.graph
    if root not in state.known or graph.nodes[root].label != scope["label"] or not targets.issubset(graph.nodes):
        return None
    if state.topics - {root} - targets:
        return None
    selected = state.topics & targets
    if selected:
        targets = selected
    if scope["mode"] == "pair":
        if len(targets) != 1:
            return None
        target = next(iter(targets))
        state.node_row(target)
        obs = state.execute("paths", dict(source=root, target=target))
    else:
        refs = connectivity.overview(
            graph,
            state.query.question,
            ([{root}], [], None),
            min(8, state.query.max_expansion_hops),
            scope["mode"],
            state.query.include_candidates,
            targets=targets,
        )
        obs = state._paths(refs)
    if not obs.sources or not obs.sources[0].topology:
        return None
    data = obs.sources[0].topology
    current = {tuple(r["nodes"]) for r in data["routes"]}
    previous = {tuple(ids) for ids in scope["paths"] if ids and ids[-1] in targets}
    if scope["partial"] or previous != current:
        data["partial"] = True
    return obs


def route_text(data, route, names):
    ids = route["nodes"]
    out = names[ids[0]]
    for a, b, k in zip(ids, ids[1:], route["edges"]):
        if k is None:
            out += f" ⋯〔{route['basis']}，记录匹配〕⋯ "
        else:
            edge = data["edges"][k]
            pred = edge["predicate"]
            out += f" —{pred}→ " if edge["src"] == a else f" ←{pred}— "
        out += names[b]
    return out


def path_digest(data, ref, *, limit=12):
    names = {n["id"]: n["name"] for n in data["nodes"]}
    groups = {}
    for r in data["routes"]:
        groups.setdefault(r["target"], []).append(r)
    limited = data.get("partial") or data.get("truncated") or len(groups) > limit
    scope = "仅展示本次核实的部分路径" if limited else "按对端各展示一条代表路径"
    lines = [
        f"「{names[data['anchor']]}」本次核实了 {len(groups)} 个对端、{len(data['routes'])} 条路径，{scope} [{ref}]。"
    ]
    if data["candidate_only"]:
        lines.append(
            f"其中 {data['candidate_only']} 个对端仅有字段匹配。虚线表示记录匹配，实线箭头表示图谱原始方向 [{ref}]。"
        )
    if len(groups) > 1:
        by_target = [
            {r["basis"] for r in rows if r.get("basis") and r["kind"] == "candidate"} for rows in groups.values()
        ]
        shared = sorted(set.intersection(*by_target))
        if shared:
            lines.append("各对端均有以下字段匹配依据：" + "、".join(shared[:4]) + f" [{ref}]。")
    for target, rows in list(groups.items())[:limit]:
        path = route_text(data, rows[0], names)
        bases = list(
            dict.fromkeys(r["basis"] for r in rows[1:] if r.get("basis") and r["basis"] != rows[0].get("basis"))
        )
        extra = "。其他匹配依据包括" + "、".join(bases[:4]) if bases else ""
        lines.append(f"- **{names[target]}**（{len(rows)} 条） {path}{extra} [{ref}]")
    return "\n\n".join(lines)
