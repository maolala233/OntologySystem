"""Bounded, evidence-backed routes for QA and agents. Never add graph edges for matches."""

from __future__ import annotations

import re
import time
from collections import defaultdict, deque

_DRAW = re.compile(r"拓扑|连通|联通|关系图|连接图|链路图|路径图|画出|画图|怎么连|如何连")
_PEERS = re.compile(
    r"(?:哪些|哪个|什么|其他|其它)(?:业务)?(?:系统|项目|对象|业务|服务|节点)|"
    r"(?:相关|关联)(?:的)?(?:业务)?(?:系统|项目|对象|业务|服务|节点)|系统到系统|节点到节点"
)
_LINK = re.compile(r"相关|有关|关联|联系|连接|关系|相连|路径|链路|相通")
_MAX_TARGETS = 128
_MAX_ROUTES = 256
_MAX_EDGES = 50000


def intent(question, parsed):
    """Explicit connectivity is distinct from a direct predicate or a sharing constraint."""
    anchors, kinds, _ = parsed
    if not anchors or "直接" in question:
        return ""
    if len(anchors) == 2 and (_DRAW.search(question) or _LINK.search(question)):
        return "pair"
    if len(anchors) == 1:
        if re.search(r"调用|影响|故障|风险|谁负责|何时|签署|原因|多少|为什么", question):
            return ""
        peers = _PEERS.search(question) and (
            _LINK.search(question) or _DRAW.search(question) or re.search("系统到系统|节点到节点", question)
        )
        if peers or (kinds and re.search(r"哪些.*(?:相关|有关|关联|相连)", question)):
            return "peers"
        if _DRAW.search(question):
            return "neighborhood"
    return ""


def _node(graph, i):
    n = graph.nodes[i]
    return {
        "id": i,
        "name": n.label,
        "kind": n.kind,
        "doc": n.doc,
        "chunk": n.chunk,
        "code": str(n.props.get("system_code") or n.props.get("code") or "")[:90],
        "ip": str(n.props.get("ip") or "")[:80],
    }


class Topology:
    """Keep one route per target before additional alternatives, without cloning subgraphs."""

    def __init__(self, graph, anchor, mode):
        self.graph = graph
        self.anchor = anchor
        self.mode = mode
        self.partial = False
        self.by_target = defaultdict(dict)
        self.truncated = False

    def add(self, ids, edges, kind, via=None, basis=""):
        if ids[0] != self.anchor or ids[-1] == self.anchor or len(set(ids)) != len(ids):
            return
        if len(ids) != len(edges) + 1:
            return
        target = ids[-1]
        key = (ids, tuple(e.predicate if e else None for e in edges))
        rank = (kind == "candidate", len(edges), target, ids)
        options = self.by_target[target]
        if key not in options and len(options) >= 12:
            self.truncated = True
            worst = max(options, key=lambda k: options[k][0])
            if rank >= options[worst][0]:
                return
            del options[worst]
        options.setdefault(key, (rank, ids, edges, kind, via, basis))

    def branches(self, paths, direction, declared, basis):
        # Traverse from the anchor to the meeting and back out, retaining every original arrow.
        def inward(path):
            ids, edges = path
            return (ids[::-1], edges[::-1]) if direction == "down" else (ids, edges)

        sides = [inward(p) for p in paths]
        anchor_side = next((p for p in sides if p[0][0] == self.anchor), None)
        if not anchor_side:
            return
        left, le = anchor_side
        for right, re_ in sides:
            if right[0] == self.anchor:
                continue
            same = left[-1] == right[-1]
            via = left[-1]
            if same:
                # Two branches can share a tail before the named meeting
                # (e.g. two DBs -> same host -> same switch). Collapse the
                # shared tail to its last common node so the route stays simple.
                k = 0
                while k < min(len(left), len(right)) and left[-1 - k] == right[-1 - k]:
                    k += 1
                cut_left = len(left) - k
                cut_right = len(right) - k
                if 0 < k and cut_right > 0:
                    via = left[-k]
                    ids = left[:cut_left + 1] + right[:cut_right][::-1]
                    edges = le[:cut_left] + re_[:cut_right][::-1]
                elif 0 < k:
                    continue
                else:
                    ids = left + right[::-1]
                    edges = le + (None,) + re_[::-1]
            else:
                ids = left + right[::-1]
                edges = le + (None,) + re_[::-1]
            kind = (
                ("upstream" if direction == "down" else "shared") if same else ("identity" if declared else "candidate")
            )
            self.add(ids, edges, kind, via, basis if not same else "同一实例")

    def payload(self):
        if not self.by_target:
            return None
        ranked = [sorted(rows.values(), key=lambda v: v[0]) for rows in self.by_target.values()]
        ranked.sort(key=lambda rows: rows[0][0])
        nodes, links, lookup, routes = {}, [], {}, []
        selected = ranked[:_MAX_TARGETS]
        for k in range(max(map(len, selected))):
            for rows in selected:
                if k >= len(rows) or len(routes) >= _MAX_ROUTES:
                    continue
                _, ids, edges, kind, via, basis = rows[k]
                refs = []
                for i in ids:
                    if i not in nodes:
                        nodes[i] = _node(self.graph, i)
                for edge in edges:
                    if edge is None:
                        refs.append(None)
                        continue
                    if edge not in lookup:
                        doc = edge.doc or self.graph.nodes[edge.src].doc
                        lookup[edge] = len(links)
                        links.append(
                            dict(
                                src=edge.src,
                                dst=edge.dst,
                                predicate=edge.predicate,
                                doc=doc,
                                file=self.graph.filenames.get(doc, ""),
                                chunk=edge.chunk,
                                parts=list(edge.extra_chunks)[:12],
                                quote=edge.quote[:180],
                                fact_id=getattr(edge, "fact_id", None),
                                status=getattr(edge, "status", None),
                            )
                        )
                    refs.append(lookup[edge])
                routes.append(dict(target=ids[-1], nodes=ids, edges=refs, kind=kind, via=via, basis=basis))
        return dict(
            mode=self.mode,
            anchor=self.anchor,
            nodes=list(nodes.values()),
            edges=links,
            routes=routes,
            targets_total=len(ranked),
            candidate_only=sum(rows[0][3] == "candidate" for rows in ranked),
            partial=self.partial,
            truncated=self.truncated or len(routes) < sum(map(len, ranked)),
        )


def _walk(topology, targets, hops, *, mixed=False, budget_s=None):
    """Store one predecessor per visited vertex; materialize only requested routes."""
    graph, start = topology.graph, topology.anchor
    count = 0
    materialized = 0
    deadline = None
    if budget_s is not None:
        try:
            deadline = time.monotonic() + max(0.001, float(budget_s))
        except (TypeError, ValueError):
            deadline = None
    for direction in ("both",) if mixed else ("out", "in"):
        parents = {start: None}
        queue = deque([(start, 0)])
        while queue:
            cur, depth = queue.popleft()
            if depth >= hops:
                continue
            forward = graph.down.get(cur, ()) if direction != "in" else ()
            reverse = graph.up.get(cur, ()) if direction != "out" else ()
            for group in (forward, reverse):
                for edge in group:
                    count += 1
                    if count > _MAX_EDGES or (deadline is not None and count % 128 == 0 and time.monotonic() >= deadline):
                        topology.partial = True
                        return
                    nxt = edge.dst if cur == edge.src else edge.src
                    if nxt in parents and (mixed or depth or nxt == start):
                        continue
                    if nxt not in parents:
                        parents[nxt] = cur, edge
                        queue.append((nxt, depth + 1))
                    if targets is not None and nxt not in targets:
                        continue
                    materialized += depth + 1
                    if materialized > _MAX_EDGES:
                        topology.partial = True
                        return
                    ids, edges = [nxt, cur], [edge]
                    while ids[-1] != start:
                        previous, link = parents[ids[-1]]
                        ids.append(previous)
                        edges.append(link)
                    path, links = tuple(reversed(ids)), tuple(reversed(edges))
                    kind = "mixed" if mixed else ("direct" if not depth else "chain")
                    topology.add(path, links, kind)
                    yield path, links, nxt
                    if mixed:
                        return


def _targets(graph, question, parsed, anchor, mode):
    if mode == "neighborhood":
        return None
    _, kinds, _ = parsed
    node = graph.nodes[anchor]
    if kinds:
        return {i for i, n in graph.nodes.items() if n.kind in kinds[-1]}
    if re.search("哪些节点|其他节点|关联节点|相关节点|节点到节点", question):
        return None
    roots = getattr(graph, "root_ids", None)
    if roots is None:
        roots = {i for i, n in graph.nodes.items() if n.props.get("level") == 0 or i not in graph.up}
    # A root-level peer can itself have incoming relationships. Never limit it to zero indegree.
    explicit = {i for i in roots if graph.nodes[i].props.get("level") == 0}
    if explicit:
        return explicit
    if anchor in roots or any(i in roots and graph.nodes[i].kind == node.kind for i in graph.nodes):
        return {i for i, n in graph.nodes.items() if n.kind == node.kind}
    return set(roots)


def _notice(graph, anchor, text):
    from app.adapters.retrieval import RetrievedSource

    n = graph.nodes[anchor] if anchor else None
    return RetrievedSource(
        doc_file=graph.filenames.get(n.doc, "") if n else "",
        source_document_id=n.doc if n else None,
        chunk_index=n.chunk if n else None,
        quote=text,
        ref_type="graph_node",
        predicate="连通范围核对",
        context_labels=[n.label] if n else [],
    )


def overview(graph, question, parsed, hops, mode, include_candidates, *, targets=None, budget_s=None):
    from app.adapters.shared_paths import shared_sources

    anchor = next(iter(parsed[0][0]))
    topology = Topology(graph, anchor, mode)
    from app.services.query_plan import SharedPlan

    if targets is None:
        targets = _targets(graph, question, parsed, anchor, mode)
    direct = list(_walk(topology, targets, hops, budget_s=budget_s))
    shared = []
    if mode == "peers" and targets:
        stats = {}
        shared = shared_sources(
            graph,
            question,
            hops,
            targets=targets,
            parsed=parsed,
            allow_single=True,
            directions=("up", "down"),
            explain=stats,
            plan=SharedPlan(None, None),
            candidates_enabled=include_candidates,
            topology=topology,
            budget_s=budget_s,
        )
        topology.partial |= bool(stats.get("partial"))
    data = topology.payload()
    if not data:
        label = graph.nodes[anchor].label
        note = (
            "搜索预算已用完，尚未完成核对。"
            if topology.partial
            else (f"在每侧最多 {hops} 跳的检索范围内，未找到符合条件的对端路径。")
        )
        return [_notice(graph, anchor, f"已核对 {label}。{note}")]
    # Keep the anchor branch independently inspectable without presenting it as a peer.
    if not direct and shared:
        direct = [
            (ids[: k + 1], edges[:k], ids[k])
            for rows in topology.by_target.values()
            for _, ids, edges, _, via, _ in rows.values()
            if via is not None and (k := ids.index(via)) > 0
        ]
        direct = list({ids: (ids, edges, target) for ids, edges, target in direct}.values())
    refs = graph._path_refs(question, direct) + shared
    refs[0].topology = data
    return refs


def missing_endpoint(question):
    return bool(
        re.search(
            r"(?:到|至|和|与)\s*(?!哪些|哪个|什么|其他|其它|所有|各个)[^，。？,]{2,30}(?:之间|怎么连|如何连|的路径|的连通|的连接)",
            question,
        )
    )


def unknown_endpoint(graph):
    return _notice(graph, None, "未能在当前图谱中定位指定端点，请核对节点名称或 #编号。")


def ambiguity(graph, groups):
    rows = []
    for group in groups:
        if len(group) > 1:
            rows.extend(f"{graph.nodes[i].label}（{graph.nodes[i].kind}，#{i}）" for i in sorted(group)[:8])
    return _notice(
        graph, None, "同名记录需要消歧。请用带作用域的完整名称或 #编号 指定端点。可选记录为" + "、".join(rows)
    )


def complete_pair(topology, refs, target, question, hops, explain_gap, kinds, role):
    graph = topology.graph
    restricted = role is not None or any(
        graph.nodes[topology.anchor].kind not in kinds_ and graph.nodes[target].kind not in kinds_ for kinds_ in kinds
    )
    if (
        not restricted
        and not topology.by_target
        and (_DRAW.search(question) or "路径" in question or "连接" in question)
    ):
        refs.extend(graph._path_refs(question, _walk(topology, {target}, hops, mixed=True), indirect=True))
    if refs:
        refs[0].topology = topology.payload()
    elif explain_gap:
        a, b = (graph.nodes[i].label for i in (topology.anchor, target))
        note = ("搜索预算已用完，尚未完成核对。" if topology.partial
                else f"在最多 {hops} 跳的检索范围内未找到连接路径（检索正常结束）。")
        return [_notice(graph, topology.anchor, f"已核对 {a} 和 {b}。{note}")]
    return refs


def render_context(data, reference, *, instructions=True):
    """List endpoints before route samples so the model does not mistake branches for answers."""
    nodes = {n["id"]: n for n in data["nodes"]}
    targets = list(dict.fromkeys(r["target"] for r in data["routes"]))
    total = data["targets_total"]
    count = "已找到" if data["partial"] else "共"
    lines = [
        f"[{reference}] 端到端拓扑。起点 {nodes[data['anchor']]['name']}。{count} {total} 个对端，"
        f"其中 {data['candidate_only']} 个仅有跨记录匹配。中间节点不计入对端。",
        "对端名单" + ("（节选）" if total > 20 else "") + "：" + "、".join(nodes[t]["name"] for t in targets[:20]),
    ]
    if data["partial"] or data["truncated"]:
        lines.append("当前展示部分结果，不得声称列全。")
    for route in data["routes"][:24]:
        path = route["nodes"]
        text = nodes[path[0]]["name"]
        for a, b, idx in zip(path, path[1:], route["edges"]):
            if idx is None:
                text += f" ⋯〔{route['basis']}，非原文边〕⋯ "
            else:
                edge = data["edges"][idx]
                pred = edge["predicate"]
                text += f" —{pred}→ " if edge["src"] == a else f" ←{pred}— "
            text += nodes[b]["name"]
        if sum(map(len, lines)) + len(text) > 3600:
            break
        lines.append(text)
    if not instructions:
        return "\n".join(lines)
    lines.append(
        "页面根据这些证据自动绘制拓扑，正文只需解释拓扑。先直接列明对端和连接依据，"
        "不超过 8 个对端时逐一写出完整名称。说明一条代表路线的中间对象及方向，标注拓扑引用。"
        "无直接边也能展示间接路径或两侧记录的匹配，不得回答无法画图，不输出绘图代码。"
        "只有记录匹配时，使用‘两侧分别连接到名称和 IP 一致的记录’等客观措辞。"
        "严禁说共享、共用同一实物、网络可达、直接调用或业务依赖。不要把两条记录画成一个节点。"
        "页面负责画图，正文用简短自然语言描述，无需复述箭头串和代码。"
        "若箭头有转向，按原箭头描述两段，不得写成单向流转。"
    )
    return "\n".join(lines)


def answer_violation(data, answer, citations, reference):
    if re.search(r"画不出|(?:无法|不能|没法|不支持|没有办法).{0,12}(?:画|绘制|输出.{0,5}图|展示.{0,5}拓扑)", answer):
        return "页面已有端到端拓扑。请用现有路径说明对端和中间对象，勿否认可以画图。"
    if reference not in citations:
        return f"请引用端到端拓扑证据 [{reference}]。"
    nodes = {n["id"]: n for n in data["nodes"]}
    targets = list(dict.fromkeys(r["target"] for r in data["routes"]))
    if len(targets) <= 8:
        missing = [nodes[t]["name"] for t in targets if nodes[t]["name"].lower() not in answer.lower()]
        if missing:
            return "请写出以下对端的完整名称并说明匹配依据：" + "、".join(missing)
    if data["candidate_only"] == data["targets_total"]:
        if not re.search(r"一致|相同|匹配|同名|同址|同名同址", answer):
            return "本次仅有跨记录字段匹配，请写明字段一致的事实。"
        # Naming the evidence channel itself ("共享资源记录/候选") is not a shared-identity claim.
        scan = re.sub(r"共享(?:资源)?(?:记录|候选|路径|关系候选)", "", answer)
        # 以整句判断：同一句后半的“候选/字段一致/非原文边”限定词也应覆盖前半的描述，
        # 避免逗号切分把带免责说明的合法回答误杀。
        for sentence in re.split(r"[。；！!\n]", scan):
            if re.search(r"没有|未|无法|不能|不等于|不代表|不表示|不构成|不说明|不意味|不证明|并非|而非|非原文|非直接|不是|不算|不应|不属于|无直接|候选|仅.{0,8}(?:字段|记录)?(?:一致|匹配)", sentence):
                continue
            if re.search(r"共用|共享|共同使用|共连|同一(?:台|个|套|批)|直接(?:业务)?调用|确认.{0,5}可达", sentence):
                return "仅写出两端记录和一致字段，删除所有‘共享’‘共用’‘共同使用’‘同一台’等物理身份、调用和可达结论。"
    return ""



def evidence_topology(rows, *, historical=False):
    """Project saved evidence, preserving independent starts and original arrows."""
    nodes, edges, routes, seen = {}, [], [], set()
    clipped = False
    for row in rows:
        ns, es = row.get("nodes") or [], row.get("edges") or []
        if not es or len(ns) != len(es) + 1:
            continue
        if len(routes) >= 48 or len(edges) + len(es) > 256:
            clipped = True
            break
        ids = [n.get("id") for n in ns]
        if any(type(i) is not int for i in ids) or len(set(ids)) != len(ids):
            continue
        path = []
        for a, b, e in zip(ids, ids[1:], es):
            if not e or not e.get("predicate") or e.get("status") not in (None, "approved", "auto"):
                break
            src, dst = (b, a) if e.get("reverse") else (a, b)
            src, dst = e.get("src", src), e.get("dst", dst)
            if {src, dst} != {a, b}:
                break
            path.append(dict(src=src, dst=dst, predicate=e["predicate"], doc=e.get("doc"),
                             file=e.get("file") or "", chunk=e.get("chunk"), parts=(e.get("parts") or [])[:12],
                             quote=(e.get("quote") or "")[:180], status=e.get("status"), fact_id=e.get("fact_id")))
        if len(path) != len(es):
            continue
        signature = tuple((e["src"], e["predicate"], e["dst"]) for e in path)
        if signature in seen:
            continue
        seen.add(signature)
        for n in ns:
            nodes.setdefault(n["id"], dict(id=n["id"], name=n.get("name") or str(n["id"]),
                kind=n.get("kind") or "", code=n.get("code") or "", ip=n.get("ip") or "",
                doc=n.get("doc"), chunk=n.get("chunk")))
        routes.append(dict(nodes=ids, edges=list(range(len(edges), len(edges) + len(path))),
                           target=ids[-1], kind="direct" if len(es) == 1 else "chain",
                           via=None, basis=row.get("basis") or "已核实关系"))
        edges.extend(path)
    if not routes:
        return None
    return dict(mode="neighborhood", anchor=routes[0]["nodes"][0], nodes=list(nodes.values()), edges=edges,
                routes=routes, targets_total=len({r["target"] for r in routes}), candidate_only=0,
                partial=False, truncated=clipped, historical=historical, evidence_only=True)


def attach_evidence_maps(state, sources):
    """Attach after generation so a visual aid cannot change agent planning or answer scope."""
    changed = False
    context_only = not any(s.topology or s.path_details or state.visuals.get(id(s)) for s in sources)
    for ref in sources:
        if ref.topology:
            continue
        # For an attribute-only answer, show the inspected object's immediate
        # context separately. It does not prove a relationship asked elsewhere.
        inspected = state.inspected.get(id(ref))
        if context_only and inspected and len(state.anchors) == 1 and inspected in state.anchors[0]:
            from itertools import chain, islice
            edges = chain(state.graph.down.get(inspected, ()), state.graph.up.get(inspected, ()))
            for edge in islice(edges, 24):
                state.remember_route(ref, inspected, (edge,), "对象周边关系")
        rows = state.visuals.get(id(ref)) or ref.path_details or []
        if not rows:
            continue
        try:
            data = evidence_topology(rows)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if data:
            data["schema_only"] = bool(rows[0].get("schema_only"))
            data["context_only"] = context_only
            if ref.verified_claims and ref.verified_claims.get("partial"):
                data["partial"] = True
            ref.topology = data
            changed = True
    return changed


def history_sources(sources):
    """Replay saved paths without consulting today's graph or parsing answer prose."""
    if not sources or any(not isinstance(s, dict) for s in sources):
        return sources or []
    saved = [s for s in sources if s.get("predicate") == "共享资源候选" and s.get("path_details")]
    needs = any(
        (not s.get("topology") and s.get("path_details"))
        for s in sources if isinstance(s, dict)
    )
    if not needs:
        return sources
    result = list(sources)
    changed = False
    if saved and not any(s.get("topology") for s in saved):
        try:
            data = _saved_topology(saved)
            if data:
                result[sources.index(saved[0])] = dict(saved[0], topology=data)
                changed = True
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            pass
    for i, src in enumerate(result):
        if src.get("topology") or not src.get("path_details") or src.get("predicate") == "共享资源候选":
            continue
        try:
            data = evidence_topology(src["path_details"], historical=True)
            if data:
                result[i] = dict(src, topology=data)
                changed = True
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            continue
    return result if changed else sources


def _saved_topology(saved):
    from app.adapters.graph_paths import Edge, PathIndex, Vertex

    claims = saved[0]["verified_claims"]
    if claims["operation"] != "shared_meeting":
        return None
    groups = {g["group"]: g for g in claims["groups"]}
    nodes, files, paths = {}, {}, defaultdict(list)
    for src in saved:
        for row in src["path_details"]:
            ids = tuple(n["id"] for n in row["nodes"])
            if len(ids) != len(row["edges"]) + 1 or not row["edges"]:
                continue
            for n in row["nodes"]:
                nodes[n["id"]] = Vertex(n["id"], n["name"], n["kind"], {}, n["doc"], n["chunk"])
            edges = []
            for a, b, e in zip(ids, ids[1:], row["edges"]):
                if e["reverse"]:
                    return None
                files[e["doc"]] = e["file"]
                edges.append(Edge(a, e["predicate"], b, e["chunk"], e["doc"], tuple(e["parts"]), e["quote"]))
            paths[row["group"]].append((ids, tuple(edges)))
    anchors = saved[0]["context_labels"]
    if len(anchors) != 1:
        return None
    matches = [i for i, n in nodes.items() if n.label == anchors[0]]
    if len(matches) != 1:
        return None
    topology = Topology(PathIndex(nodes.values(), [], files), matches[0], "peers")
    topology.partial = bool(claims.get("partial") or len(paths) < claims["groups_total"])
    for key, pairs in paths.items():
        group = groups[key]
        if len(pairs) < group["path_count"]:
            topology.partial = True
        if group["direction"] in ("up", "down") and group["anchors"] == anchors:
            declared = group["confirmed"] and group["basis"] == "类身份键及作用域一致"
            topology.branches(pairs, group["direction"], declared, group["basis"])
    data = topology.payload()
    if data:
        data["historical"] = True
    return data
