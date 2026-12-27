"""Read-only, project-local intersection of rooted evidence paths."""

from __future__ import annotations

import os
import re
import time
from collections import Counter, defaultdict, deque
from ipaddress import ip_address

_SHARED = re.compile(r"共用|共享|共同|共有|相同|同一|横向|跨系统|跨子图|跨文档|交集|重合")
_PAIR = re.compile(r"关系|联系|关联|连接|路径|依赖|调用|链路|拓扑|相连")
_IDS = ("global_id", "uuid", "asset_id", "serial_number", "序列号", "设备序列号", "统一社会信用代码", "全局标识")
_SCOPE = ("tenant_id", "tenant", "environment", "env", "namespace", "cluster", "vpc_id", "租户", "环境", "作用域", "版本", "版本号", "version")


def _flag(name: str, default: str = "1") -> bool:
    """功能开关（指南 §9）：SHARED_*_ENABLED=0/false/off 时关闭。"""
    return str(os.getenv(name, default)).strip().lower() not in ("0", "false", "off", "no")


def shared_intent(question: str) -> bool:
    """问题是否在问"共同/共享"关系（共享检索的意图判定）。"""
    return bool(_SHARED.search(question or ""))


def _value(x):
    if not isinstance(x, (str, int)) or isinstance(x, bool):
        return ""
    s = str(x).strip()
    return "" if s.lower() in ("-", "none", "unknown", "null", "n/a", "未知", "无", "0") else s


def identity(n):
    """Never join on local graph id, label, or address alone."""
    mapped = getattr(n, "mapped_identity", None)
    if mapped is not None:
        return (n.kind, "declared", mapped, "") if mapped else None
    p = n.props
    scope = tuple(_value(p.get(k)) for k in _SCOPE)
    ids = tuple(_value(p.get(k)) for k in _IDS)
    if any(ids):
        return n.kind, scope, ids, ""
    name = _value(p.get("name"))
    try:
        addr = ip_address(_value(p.get("ip")))
    except ValueError:
        return None
    if not name or addr.is_loopback or addr.is_unspecified or addr.is_multicast or addr.is_link_local:
        return None
    return n.kind, scope, name, str(addr)


def _dedupe_peers(graph, peers, paths):
    """同一已确认对象（身份键一致）只保留一个端点代表，路径取最短的见证。"""
    seen = set()
    out = []
    for i in sorted(peers, key=lambda x: (len(paths[x][1]), x)):
        n = graph.nodes[i]
        key = identity(n) or (n.kind, (), (), i)
        if key in seen:
            continue
        seen.add(key)
        out.append(i)
    return out


def _branches(graph, members, stops, hops, *, direction="up", predicate="", deadline=None):
    """从交点出发找端点（指南 P0-3 双向）。

    direction="up"：反向找"指向交点"的端点（交点是共同下游资源，如共用交换机）；
    direction="down"：正向找"从交点可达"的端点（交点是共同上游依赖，如都依赖的服务）。
    两条路径仍保持原始箭头与谓词，只改变遍历顺序；targets 允许端点在任意层级，
    roots 仍然作为停靠点（避免把远端根节点整片展开）。
    """
    found = {}
    members = frozenset(members)
    scanned = materialized = 0
    down = direction == "down"
    adj = graph.down if down else graph.up
    for member in sorted(members):
        queue = deque([(member, 0)])
        parent = {member: None}
        while queue:
            cur, depth = queue.popleft()
            if cur in stops and depth and cur not in members:
                if cur not in found or depth < len(found[cur][1]):
                    materialized += depth
                    if materialized > 50000:
                        return None
                    ids, edges = [cur], []
                    while ids[-1] != member:
                        prev, edge = parent[ids[-1]]
                        ids.append(prev)
                        edges.append(edge)
                    if down:
                        ids.reverse()
                        edges.reverse()
                    found[cur] = tuple(ids), tuple(edges)
                continue
            if depth >= hops:
                continue
            for edge in adj.get(cur, ()):
                scanned += 1
                if scanned > 50000 or (scanned % 128 == 0 and deadline is not None and time.monotonic() >= deadline):
                    return None
                if not depth and predicate and predicate not in edge.predicate:
                    continue
                nxt = edge.dst if down else edge.src
                if nxt not in parent:
                    parent[nxt] = cur, edge
                    queue.append((nxt, depth + 1))
    return found


def shared_sources(
    graph,
    question,
    hops,
    *,
    pair=None,
    targets=None,
    explain=None,
    directions=None,
    candidates_enabled=True,
    full_groups=None,
    parsed=None,
    allow_single=False,
    topology=None,
    plan=None,
    budget_s=None,
):
    from app.adapters.retrieval import RetrievedSource

    st = explain if isinstance(explain, dict) else None

    def _mark(**kw):
        if st is not None:
            st.update(kw)

    explicit_targets = set(targets) if targets is not None else None
    # 方向由问题意图决定（指南 §4.1）：问"上游/依赖/来源"时从交点向前找共同上游；
    # 其余共享问题保持反向（交点是共同下游资源）。CQ 可显式指定 directions。
    upstream = bool(re.search(r"上游|依赖|被依赖|供给|来源|父级|父服务", question)) and _flag("SHARED_UPSTREAM_ENABLED")
    directions = tuple(directions or (("up", "down") if upstream else ("up",)))
    if not _flag("SHARED_UPSTREAM_ENABLED"):
        directions = tuple(d for d in directions if d != "down")
        if not directions:
            _mark(reason="upstream_disabled")
            return []

    if not _flag("SHARED_RETRIEVAL_ENABLED"):
        _mark(reason="disabled_by_flag")
        return []
    if hops < 1 or not (pair or allow_single or _SHARED.search(question) or _PAIR.search(question)):
        _mark(reason="no_shared_intent_or_depth", hops=hops)
        return []
    anchors, kinds, role = parsed or graph._query(question)
    roots = set(pair) if pair else getattr(graph, "root_ids", None)
    if roots is None:
        roots = {i for i, n in graph.nodes.items() if n.props.get("level") == 0 or i not in graph.up}
    selected = set()
    assets = set()
    for group in anchors:
        match = roots & group
        if len(match) == 1:
            selected.update(match)
        elif match:
            _mark(reason="ambiguous_anchor", anchors=[sorted(g) for g in anchors])
            return []  # ambiguous root
        elif len(group) == 1:
            # 中间层锚点（如"共同上游"场景，锚点本身有入边）：直接作为端点，
            # 不再退化成 asset 匹配，否则会与交点成员不相交而被丢掉。
            selected.update(group)
        else:
            assets.update(group)
    _mark(anchors=len(anchors), selected=len(selected), assets=len(assets), roots=len(roots))
    if not selected and not assets and re.search(r"(?:和|与)哪些", question):
        _mark(reason="unknown_anchor")
        return []
    if len(selected) < 2 and not _SHARED.search(question) and not allow_single:
        _mark(reason="single_anchor_not_shared")
        return []
    unmatched = re.sub(r"#\d+", " ", question.lower())
    for i in selected:
        n = graph.nodes[i]
        for value in (n.label, n.props.get("name"), n.props.get("system_name")):
            if value:
                unmatched = unmatched.replace(str(value).lower(), " ")
    tokens = re.findall(r"[a-z0-9_.-]{3,}", unmatched)
    if len(selected) > 6 or (plan is None and any(t not in graph.names and t not in graph.kinds and t not in graph.tags for t in tokens)):
        _mark(reason="unresolved_tokens", tokens=tokens[:8])
        return []
    if not selected and not assets and not re.search(r"共享|共用|共同|相同|同一|跨系统|横向|交集", question):
        _mark(reason="no_anchor")
        return []
    root_types = {graph.nodes[i].kind for i in roots if graph.down.get(i)}
    types = set().union(*kinds) - root_types
    from app.services.query_plan import shared_plan

    plan = plan or shared_plan(graph, question, selected, pair, kinds, role)
    if plan.unresolved:
        _mark(reason="unknown_constraint", constraint=plan.unresolved)
        return []
    target_ids = explicit_targets if explicit_targets is not None else plan.targets
    stops = roots | (target_ids or set()) | selected
    _mark(target_nodes=len(target_ids or ()))

    def meeting_of(direction, ids):
        # up：路径末端是交点；down：路径起点是交点（箭头保持原始方向）。
        return ids[-1] if direction != "down" else ids[0]

    def endpoint_of(direction, ids):
        return ids[0] if direction != "down" else ids[-1]

    # Candidate membership is local to this query. A shared snapshot is never mutated.
    def group_key(i):
        n = graph.nodes[i]
        key = identity(n)
        if key and (candidates_enabled or key[1] == "declared"):
            return key
        return (n.kind, (), (), i)

    possible = None
    if selected:
        possible = set()
        for direction in directions:
            current = {min(selected)}
            visited = set(current)
            for _ in range(hops):
                nxt = set()
                for i in current:
                    if direction == "up":
                        nxt.update(e.dst for e in graph.down.get(i, ()))
                    else:
                        nxt.update(e.src for e in graph.up.get(i, ()))
                nxt -= visited
                possible.update(group_key(i) for i in nxt)
                visited.update(nxt)
                current = nxt - selected
                if not current:
                    break
    groups = defaultdict(list)
    if possible is not None and hasattr(graph, "members_by_identity"):
        for key in sorted(possible, key=str):
            members = graph.members_by_identity.get(key, (key[3],))
            groups[key].extend(i for i in members if plan.meetings is None or i in plan.meetings)
    else:
        for i in graph.nodes:
            if plan.meetings is not None and i not in plan.meetings:
                continue
            key = group_key(i)
            if possible is None or key in possible:
                groups[key].append(i)
    matches = []
    candidates = groups.items()
    dropped = {"meeting_type": 0, "meeting_role": 0, "asset": 0, "no_anchor_path": 0, "target_empty": 0, "budget": 0}
    # 时间预算（指南 §7.2）：大图高扇出时默认 5s 内返回已核验部分；
    # SHARED_SEARCH_BUDGET_S=0 关闭预算（离线回放/CQ 可显式关闭）。
    try:
        _budget_s = float(budget_s) if budget_s is not None else float(os.getenv("SHARED_SEARCH_BUDGET_S", "5"))
    except (TypeError, ValueError):
        _budget_s = 5.0
    _deadline = time.monotonic() + _budget_s if _budget_s > 0 else None
    budget_hit = False
    seen_peer_sets: set = set()
    for key, members in candidates:
        if _deadline is not None and time.monotonic() > _deadline:
            budget_hit = True
            _mark(reason="budget_exceeded")
            break
        if not members or (assets and assets.isdisjoint(members)):
            dropped["asset"] += 1
            continue
        if len(members) == 1 and len(graph.up.get(members[0], ())) < 2:
            # 高扇出且无入边的节点在"共同上游"方向上是合法交点（如共享父服务）。
            if not ("down" in directions and len(graph.down.get(members[0], ())) > 1):
                dropped["asset"] += 1
                continue
        # 双向（指南 P0-3）：up = 交点是共同下游资源（如共用交换机）；
        # down = 交点是共同上游依赖（如都依赖的服务）。两条路径保持原始箭头。
        for direction in directions:
            paths = _branches(graph, members, stops, hops, direction=direction,
                              predicate=plan.predicate, deadline=_deadline)
            if paths is None:
                budget_hit = True
                _mark(reason="budget_exceeded")
                break
            if not selected <= paths.keys() or len(paths) < 2:
                dropped["no_anchor_path"] += 1
                continue
            peers = [
                i
                for i in paths
                if i not in selected
                and (target_ids is None or i in target_ids)
                and not (
                    graph.nodes[i].mapped_identity
                    and any(graph.nodes[i].mapped_identity == graph.nodes[a].mapped_identity for a in selected)
                )
            ]
            peers = _dedupe_peers(graph, peers, paths)
            # 两个锚点本身就共享同一记录时（A 与 B 的共同设备），交点即答案，
            # 不需要再找第三个端点；只有单锚点枚举才要求至少一个 peer。
            if not peers and not (len(selected) >= 2 and selected.issubset(paths.keys())):
                dropped["target_empty"] += 1
                continue
            peer_key = (key, tuple(sorted(peers)))
            if peer_key in seen_peer_sets:
                continue
            endpoints = selected | set(peers)
            paths = {i: paths[i] for i in endpoints if i in paths}
            # 预算分离（指南 §4.1）：两侧路径各自 ≤ hops；身份跳转单独记账（≤1 次）。
            ordered = sorted(paths, key=lambda i: (i not in selected, len(paths[i][1]), i))
            a = ordered[0]
            reachable = [a]
            for b in ordered[1:]:
                depth_ok = max(len(paths[a][1]), len(paths[b][1])) <= hops
                identity_jump = int(meeting_of(direction, paths[a][0]) != meeting_of(direction, paths[b][0]))
                if depth_ok and identity_jump <= 1:
                    reachable.append(b)
            if len(reachable) > 1 and selected.issubset(reachable):
                matches.append((key, direction, [paths[i] for i in reachable]))
                seen_peer_sets.add(peer_key)
            else:
                dropped["budget"] += 1
    _mark(candidate_groups=len(groups), dropped=dropped, matches=len(matches), partial=budget_hit)
    if not matches:
        if not budget_hit:
            _mark(reason="no_qualified_match")
        return []
    matches.sort(key=lambda item: (sum(len(edges) for _, edges in item[2][:2]), str(item[0])))

    # Count confirmed peers across every match, independently of the detail page.
    confirmed = set()
    for key, direction, paths in matches:
        if key[1] == "declared" or len({meeting_of(direction, ids) for ids, _ in paths}) == 1:
            confirmed.update(endpoint_of(direction, ids) for ids, _ in paths)
    confirmed -= selected
    owners = {endpoint_of(direction, ids) for _, direction, paths in matches for ids, _ in paths}
    counts = Counter(key[0] for key, _, _ in matches)

    def name(i):
        n = graph.nodes[i]
        return n.label + (f"({n.props['system_code']})" if n.props.get("system_code") else "")

    def basis_of(key, paths, meeting_fn, direction):
        if len({meeting_fn(direction, p[0]) for p in paths}) == 1:
            return "同一实例"
        if key[1] == "declared":
            return "类身份键及作用域一致"
        if isinstance(key[3], str) and key[3]:
            return f"类别、名称和IP一致 {key[3]}"
        return "标识一致 " + ",".join(f"{k}={v}" for k, v in zip(_IDS, key[2]) if v)

    if topology is not None:
        for key, direction, paths in matches:
            topology.branches(paths, direction, key[1] == "declared",
                              basis_of(key, paths, meeting_of, direction))

    # 结构化事实包（指南 §5.1）：目标、共同对象、两侧路径与身份依据。
    # 模型组织语言、页面证据树、答案校验器共用同一份确定性结论。
    if full_groups is not None:
        for key, direction, paths in matches:
            full_groups.append(
                {
                    "peers": [
                        graph.nodes[endpoint_of(direction, ids)].label
                        for ids, _ in paths
                        if endpoint_of(direction, ids) not in selected
                    ],
                    "meetings": [graph.nodes[meeting_of(direction, ids)].label for ids, _ in paths],
                }
            )
    direct = set()
    claim_groups = []
    # The directory is compact. Only the first page carries detailed paths.
    for gi, (key, direction, paths) in enumerate(matches[:200], 1):
        endpoints = [endpoint_of(direction, ids) for ids, _ in paths]
        peer_ids = sorted(set(endpoints) - selected)
        # 直接关系核对（指南 T02）：共享资源不能替代直接调用证据。
        # 只数两个端点之间的原始有向边（两个方向都算），不经过中间节点。
        group_direct = set()
        for a in selected:
            others = set(endpoints) - {a}
            for e in (*graph.down.get(a, ()), *graph.up.get(a, ())):
                if e.dst in others or e.src in others:
                    group_direct.add((e.src, e.predicate, e.dst))
        direct.update(group_direct)
        direct_edges = len(group_direct)
        claim_groups.append(
            {
                "group": gi,
                "direction": direction or "pair",
                "direction_label": (
                    "共同上游" if direction == "down" else "共同资源" if direction == "up" else "显式双端点"
                ),
                "basis": basis_of(key, paths, meeting_of, direction),
                "meetings": sorted({graph.nodes[meeting_of(direction, ids)].label for ids, _ in paths}),
                "peers": [graph.nodes[i].label for i in peer_ids[:100]],
                "peer_count": len(peer_ids),
                "path_count": len(paths),
                "confirmed": len({meeting_of(direction, ids) for ids, _ in paths}) == 1 or key[1] == "declared",
                "anchors": [graph.nodes[i].label for i in sorted(selected)],
                "direct_edges": int(direct_edges),
                "paths": [
                    {
                        "from": graph.nodes[ids[0]].label,
                        "to": graph.nodes[ids[-1]].label,
                        "length": len(edges),
                        "edges": [e.predicate for e in edges],
                    }
                    for ids, edges in paths[: 8 if gi <= 20 else 0]
                ],
            }
        )
    verified_claims = {
        "operation": "shared_meeting",
        "groups_total": len(matches),
        "meetings_total": len(matches),
        "targets_total": len(owners - selected),
        "confirmed_total": len(confirmed),
        "candidate_total": len(owners - selected - confirmed),
        "endpoints_total": len(owners),
        "paths_total": sum(len(paths) for _, _, paths in matches),
        "groups_truncated": len(matches) > len(claim_groups),
        "partial": budget_hit,
        "groups": claim_groups,
        "direct_relation": {
            "total": len(direct),
            "edges": [
                {"subject": graph.nodes[a].label, "predicate": pred, "object": graph.nodes[b].label}
                for a, pred, b in sorted(direct)
            ],
        },
    }

    title = (
        f"共 {len(matches)} 组资源记录匹配，涉及 {len(owners)} 个起点，按类别统计 "
        + "、".join(f"{k} {v}" for k, v in counts.most_common(15))
        + "。"
    )
    if len(selected) == 1 and owners - selected:
        targets_label = "、".join(f"{graph.nodes[i].kind} {name(i)}" for i in sorted(owners - selected)[:20])
        title += (
            f"目标共 {len(owners - selected)} 个，已核验 {len(confirmed)} 个，"
            f"待核验 {len(owners - selected - confirmed)} 个。按类型列出：{targets_label}。"
        )
        if owners - selected - confirmed:
            title += "不同记录的标识匹配仅为候选，须按匹配依据表述，不能直接认定为同一对象。"
    labels = "、".join(name(i) for i in sorted(owners))
    if len(labels) <= 500:
        title += "起点为" + labels + "。"
    title += "仅列代表路径。箭头表示原始连接。"
    if budget_hit:
        title += "检索在预算内未完成，仅展示已核验部分。"
    lines = defaultdict(list)
    details = defaultdict(list)
    chunks = defaultdict(set)
    for num, (key, direction, paths) in enumerate(matches[:6], 1):
        docs = {graph.nodes[ids[0]].doc for ids, _ in paths[:2]}
        if len(docs | lines.keys()) > 4:
            break
        for ids, edges in paths[:8]:
            doc = graph.nodes[ids[0]].doc
            if len(docs | lines.keys() | {doc}) > 4:
                continue
            basis = basis_of(key, paths, meeting_of, direction)
            dir_label = "共同上游，" if direction == "down" else ""
            line = f"组{num}（{dir_label}{basis}） {graph.nodes[ids[0]].kind} " + name(ids[0])
            for e in edges:
                v = graph.nodes[e.dst]
                line += f" —{e.predicate}→ {v.kind} {v.props.get('name') or v.label}"
            lines[doc].append(line)
            details[doc].append(graph.detail(ids, edges, num, basis))
            chunks[doc].update(graph.nodes[i].chunk for i in ids if graph.nodes[i].doc == doc)
            for e in edges:
                if (e.doc or doc) == doc:
                    chunks[doc].update((e.chunk, *e.extra_chunks))
    return [
        RetrievedSource(
            doc_file=graph.filenames[doc],
            source_document_id=doc,
            chunk_index=min(chunks[doc] - {None}, default=None),
            path_chunks=sorted(chunks[doc] - {None}),
            path_details=details[doc],
            context_labels=(
                [graph.nodes[i].label for i in sorted(selected)]
                or (
                    [str(graph.nodes[min(assets)].props.get("name") or graph.nodes[min(assets)].label)]
                    if assets and len(matches) == 1
                    else []
                )
            ),
            context_types=sorted(types),
            quote=title + "\n" + "\n".join(rows),
            ref_type="graph_edge",
            evidence_kind="inference",
            subject="、".join(name(i) for i in sorted(selected)) or "多个起点",
            predicate="共享资源候选",
            object_count=len(matches),
            object="候选组",
            score=0.75,
            verified_claims=verified_claims,
        )
        for doc, rows in lines.items()
    ]


def identity_snapshot(nodes):
    """Versioned build candidates. Never turn a match into a business edge."""
    from types import SimpleNamespace
    from hashlib import sha256
    import json

    buckets = defaultdict(list)
    for node in nodes:
        d = node.get("data") or {}
        p = d.get("properties") or {}
        if not d.get("source_document_id") or not isinstance(p, dict):
            continue
        kind = p.get("category") or d.get("class_label")
        if not isinstance(kind, str) or not kind:
            continue
        key = identity(SimpleNamespace(kind=kind, props=p))
        if key:
            buckets[key].append(node["id"])
    return {
        "version": 1,
        "groups": [
            {
                "key": sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest(),
                "members": sorted(set(ids)),
                "basis": "name_ip" if key[-1] else "identifier",
            }
            for key, ids in buckets.items()
            if len(set(ids)) > 1
        ],
    }


def conflicting_keys(properties):
    """Missing attributes alone do not establish inequality."""
    fields = set()
    values = {}
    keys = (*_IDS, *_SCOPE, "ip")
    for props in properties:
        if not isinstance(props, dict):
            continue
        for k in props.keys() & keys:
            v = _value(props[k])
            if v and values.setdefault(k, v) != v:
                fields.add(k)
    return sorted(fields)


def separate_conflicts(entities, relations, doc_ids, policies=None):
    """Disambiguate homonyms before label deduplication, retaining original evidence."""
    from hashlib import sha256
    from app.adapters.resolution import normalize_label

    buckets = defaultdict(list)
    for entity in entities:
        buckets[normalize_label(entity.label)].append(entity)
    by_chunk, by_doc = defaultdict(set), defaultdict(set)
    by_evidence = defaultdict(set)
    conflicts = set()
    for label, candidates in buckets.items():
        if len(candidates) < 2:
            continue
        keys = conflicting_keys(e.props for e in candidates)
        declared = {k for e in candidates for fields in (policies or {}).get(e.class_label, ()) for k in fields}
        # Retain source-specific evidence even if two documents agree on a global ID.
        from app.adapters.object_identity import global_key
        scoped = {k for e in candidates for k, _ in global_key(e.props)}
        if declared or scoped:
            keys = sorted(set(keys) | declared | scoped)
        if not keys:
            continue
        conflicts.add(label)
        for entity in candidates:
            doc = doc_ids.get(entity.chunk_index)
            signature = tuple(_value(entity.props.get(k)) for k in keys)
            if declared or scoped or not all(signature):
                signature += (str(doc),)
            suffix = sha256(repr((keys, signature, entity.class_label)).encode()).hexdigest()[:12]
            entity.locator = {**(getattr(entity, "locator", None) or {}), "original_label": entity.label}
            entity.label = f"{entity.label[:235]} [{suffix}]"
            if entity.evidence:
                by_evidence[label, entity.chunk_index, entity.evidence.strip()].add(entity.label)
            by_chunk[label, entity.chunk_index].add(entity.label)
            if doc is not None:
                by_doc[label, doc].add(entity.label)
    if not conflicts:
        return 0, 0
    kept = []
    for relation in relations:
        replacements = {}
        for field in ("subject_label", "object_label"):
            label = normalize_label(getattr(relation, field))
            if label not in conflicts:
                continue
            choices = by_chunk.get((label, relation.chunk_index)) or by_doc.get(
                (label, doc_ids.get(relation.chunk_index)), set()
            )
            if len(choices) > 1 and relation.evidence:
                choices = by_evidence.get((label, relation.chunk_index, relation.evidence.strip()), set())
            if len(choices) != 1:
                break
            replacements[field] = next(iter(choices))
        else:
            for field, value in replacements.items():
                setattr(relation, field, value)
            kept.append(relation)
    skipped = len(relations) - len(kept)
    relations[:] = kept
    return len(conflicts), skipped
