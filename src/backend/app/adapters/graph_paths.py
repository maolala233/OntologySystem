"""Directed evidence paths from imported graphs. No inferred edges or label joins."""

from __future__ import annotations

import os
import re
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.core.logging import logger
from app.infrastructure.database import Entity, ProvenanceRecord, Relation, UploadedDocument

# These are role words, not instance names. Only match complete tokens in tag
# fields, never a site code such as the DB in "X:DB:SCFW:IMD:REDIS".
_ENGINES = {
    "mysql",
    "postgresql",
    "postgres",
    "db2",
    "oracle",
    "mariadb",
    "sqlserver",
    "mongodb",
    "tidb",
    "oceanbase",
    "gaussdb",
    "opengauss",
    "数据库",
}
_TAGS = ("role", "roles", "ip_label", "tag", "tags", "engine", "component", "角色", "标签")
_PATH = re.compile(
    r"拓扑|连通|联通|关系图|画图|相关|相连|路径|链路|上下游|上游|下游|下沉|关联|联系|连接|关系|依赖|部署|承载|运行|挂载|归属|属于|经过|定位|对应|映射|在哪|涉及|包含|参与|需要|用到"
)
_LIMIT = 50000

# 跨请求图索引缓存（指南 P1-2）：每次 QA 重建 14.7k 节点/41k 边索引约 1s。
# 按项目、文档版本及行表变化复用。强制验收仅读取当前事务，不发布未提交的索引。
_INDEX_CACHE: dict = {}
_INDEX_LOCK = threading.Lock()
_INDEX_TTL = float(os.getenv("PATH_INDEX_CACHE_TTL", "300"))
_INDEX_MAX = int(os.getenv("PATH_INDEX_CACHE_MAX", "3"))


def _depth(question, hops):
    return min(hops, 1 if "直接" in question and "间接" not in question else _LIMIT)


def _norm(s):
    return "".join(str(s or "").lower().split())


def _contains(q, word):
    if len(word) < 2 or word not in q:
        return False
    # Do not let CMDBMD match CMDBMDDB, nor 10.0.0.1 match 10.0.0.11.
    if word.isascii():
        return re.search(r"(?<![a-z0-9_.-])" + re.escape(word) + r"(?![a-z0-9_.-])", q) is not None
    return True


@dataclass(slots=True)
class Vertex:
    id: int
    label: str
    kind: str
    props: dict
    doc: int
    chunk: int
    ontology_class: str = ""
    mapped_identity: str | None = None
    aliases: tuple = ()

    def describe(self, question):
        attrs = []
        for k in ("ip", "cluster", *_TAGS, "type", "system_code"):
            if k == "system_code" and self.props.get("level") != 0:
                continue
            v = self.props.get(k)
            if k == "type" and "类型" not in question and _norm(v) not in question:
                continue
            if v and v != self.kind:
                attrs.append(f"{k}={str(v)[:110]}")
        name = self.props.get("name") or self.label
        return f"{self.kind} {str(name)[:255]}" + (f"（{'，'.join(attrs)}）" if attrs else "")


@dataclass(slots=True, frozen=True)
class Edge:
    src: int
    predicate: str
    dst: int
    chunk: int
    doc: int | None = None
    extra_chunks: tuple = ()
    quote: str = ""
    # 事实状态：auto/approved 为已核验；pending_review 等为候选（不得作为肯定依据）。
    status: str = "auto"
    fact_id: int | None = None

    @property
    def verified(self) -> bool:
        return str(self.status or "auto").lower() not in (
            "pending_review", "candidate", "rejected", "merged", "disabled")


class PathIndex:
    def __init__(self, nodes, edges, filenames):
        self.nodes = {n.id: n for n in nodes}
        self.filenames = filenames
        self.down, self.up = defaultdict(list), defaultdict(list)
        self.names = defaultdict(set)
        self.roots = defaultdict(set)
        self.codes = defaultdict(set)
        self.kinds = defaultdict(set)
        self.tags = defaultdict(set)
        self.engines = set()
        # 候选事实单独存放：不参与确定性路径/共享/影响查询的已核验结论。
        self.candidates = []
        for e in edges:
            a, b = self.nodes.get(e.src), self.nodes.get(e.dst)
            if not (a and b and (a.doc == b.doc or e.doc in filenames)):
                continue
            if not e.verified:
                self.candidates.append(e)
                continue
            self.down[e.src].append(e)
            self.up[e.dst].append(e)
        self.name_roles = defaultdict(set)
        for n in self.nodes.values():
            p = n.props
            names = [n.label, p.get("name"), p.get("id"), p.get("key"), p.get("ip"),
                     *tuple(getattr(n, "aliases", ()) or ())]
            if p.get("level") is None:
                for k, v in p.items():
                    if k.lower().endswith(("_code", "编码")):
                        self.codes[_norm(v)].add(n.id)
                        names.append(v)
            if n.id not in self.up or p.get("level") == 0:
                for k, v in p.items():
                    if k.lower().endswith(("_code", "_name", "编码", "编号")) or k.lower() == "code":
                        self.roots[_norm(v)].add(n.id)
                        names.append(v)
            for name in names:
                key = _norm(name)
                if 2 <= len(key) <= 255:
                    self.names[key].add(n.id)
            kind = _norm(n.kind)
            self.kinds[kind].add(n.kind)
            short = re.split("[（(]", kind)[0]
            if len(short) >= 2:
                self.kinds[short].add(n.kind)
            for alias in re.findall("[a-z]{3,}", short) if short.startswith("容器") else ():
                self.kinds[alias].add(n.kind)
            # A component name is weaker evidence than an explicit role tag.
            # Use it only when that token is actually requested, never to infer an engine.
            if not any(p.get(k) for k in _TAGS):
                for token in re.findall(r"[a-z0-9]+", _norm(p.get("name") or n.label)):
                    if token in (_ENGINES - {"db2"}) | {"redis", "memcached"}:
                        self.name_roles[token].add(n.id)
            for k in _TAGS:
                if not p.get(k):
                    continue
                value = _norm(p[k])
                tokens = set(re.findall("[a-z0-9]+|[一-鿿]+", value))
                if tokens & _ENGINES or re.search(r"(?:^|:)dbs:db(?:-?\d+)?$", value):
                    self.engines.add(n.id)
                for token in tokens:
                    if len(token) >= 3 and not token.isnumeric():
                        self.tags[token].add(n.id)

    def freeze(self):
        """Precompute memberships before publishing the snapshot to concurrent readers."""
        from app.adapters.shared_paths import identity

        groups = defaultdict(list)
        for i, node in self.nodes.items():
            key = identity(node)
            if key:
                groups[key].append(i)
        self.members_by_identity = {k: tuple(v) for k, v in groups.items()}
        self.root_ids = frozenset(i for i, n in self.nodes.items()
                                  if n.props.get("level") == 0 or i not in self.up)
        # Bounded and local to this snapshot. Resolved sets are immutable.
        from functools import lru_cache, partial
        from app.services.query_plan import _resolve

        self.resolve_term = lru_cache(maxsize=24)(partial(_resolve, self))
        from app.services.role_rules import RoleResolver
        self.resolve_role = RoleResolver(self).resolve
        self._snapshot = True

    def detail(self, ids, edges, group=None, basis=""):
        return dict(
            group=group,
            basis=basis,
            nodes=[
                dict(
                    id=i,
                    name=self.nodes[i].label,
                    kind=self.nodes[i].kind,
                    ontology_class=self.nodes[i].ontology_class or self.nodes[i].kind,
                    doc=self.nodes[i].doc,
                    chunk=self.nodes[i].chunk,
                )
                for i in ids
            ],
            edges=[
                dict(
                    predicate=e.predicate,
                    reverse=e.src != i,
                    doc=e.doc or self.nodes[e.src].doc,
                    file=self.filenames[e.doc or self.nodes[e.src].doc],
                    chunk=e.chunk,
                    parts=list(e.extra_chunks),
                    quote=e.quote,
                    # 逐跳事实元数据（P0.4）：源/目标、实际遍历方向、事实 ID、状态。
                    src=e.src,
                    dst=e.dst,
                    direction="forward" if e.src == i else "reverse",
                    fact_id=e.fact_id,
                    status=e.status,
                )
                for i, e in zip(ids, edges)
            ],
        )

    def _query(self, question):
        # Consume longer names before their substrings. A record code anchors
        # the root, not eight arbitrarily ranked descendants sharing that code.
        q = question.lower().strip()
        # Keep bracketed qualifiers attached to their base label so an exact
        # qualified name (e.g. "SW-01 [APP-D]") wins over the shorter alias.
        q = re.sub(r"\s+(?=[\[\(【（])", "", q)
        anchors = []
        offsets = []
        for match in re.finditer(r"(?:「[^」]{1,255}」\()?#([0-9]{1,18})(?![0-9])\)?", q):
            key = int(match[1])
            if key in self.nodes:
                anchors.append({key})
                offsets.append(match.start())
                q = q[:match.start()] + " " * len(match[0]) + q[match.end():]
        matches = sorted((k for k in self.names if k in q), key=lambda k: (-len(k), k))
        for key in matches:
            if _contains(q, key):
                candidates = self.roots.get(key) or self.codes.get(key) or self.names[key]
                if candidates not in anchors:
                    anchors.append(candidates)
                    offsets.append(q.index(key))
                q = q.replace(key, " " * len(key))
        anchors = [anchors[i] for i in sorted(range(len(anchors)), key=offsets.__getitem__)]
        kinds = []
        q = re.sub(r"(?<=[一-鿿])\s+(?=[a-z])|(?<=[a-z])\s+(?=[一-鿿])", "", q)
        for word in sorted(self.kinds, key=len, reverse=True):
            if _contains(q, word):
                kinds.append((q.index(word), self.kinds[word]))
                q = q.replace(word, " " * len(word))
        kinds.sort(key=lambda t: t[0])
        tags = [ids for mapping in (self.tags, self.name_roles) for key, ids in mapping.items() if _contains(q, key)]
        role = set.union(*tags) if tags else None
        if role is None and "数据库" in q and "数据库" not in self.kinds:
            role = self.engines
        if (
            anchors
            and "服务数据库" in q
            and "微服务" in self.kinds
            and not any(self.nodes[i].kind == "微服务" for i in anchors[0])
        ):
            kinds.append((len(q), self.kinds["微服务"]))
        return anchors, [v for _, v in kinds], role

    def _walk(self, seed, required, role, targets, hops):
        # Each walk follows only outgoing OR only incoming edges. Switching at
        # a shared parent would create a false association between siblings.
        for adj in (self.down, self.up):
            queue = deque([((seed,), (), 0, role is None)])
            seen = set()
            while queue:
                ids, edges, mask, tagged = queue.popleft()
                cur = ids[-1]
                kind = self.nodes[cur].kind
                for j, group in enumerate(required):
                    if kind in group:
                        mask |= 1 << j
                tagged = tagged or (role is not None and cur in role)
                if (
                    mask == (1 << len(required)) - 1
                    and tagged
                    and (targets is None or cur in targets)
                    and (edges or (role is not None and targets is None))
                ):
                    yield ids, edges
                    if required or role is not None or targets:
                        continue
                state = (cur, mask, tagged)
                if len(edges) >= min(hops, _LIMIT) or state in seen:
                    continue
                seen.add(state)
                for e in adj.get(cur, ()):
                    other = e.src if adj is self.up else e.dst
                    if other not in ids:
                        queue.append((ids + (other,), edges + (e,), mask, tagged))

    def paths(self, question, hops):
        if hops < 1:
            return []
        anchors, kinds, role = self._query(question)
        hops = _depth(question, hops)
        if not anchors:
            # A project-wide role listing must not substitute for a missing code.
            tokens = re.findall(r"[a-z0-9_.-]{2,}", question.lower())
            if not kinds or any(t not in self.tags and t not in self.kinds for t in tokens):
                return []
            if role is None and len(kinds) == 2:
                # No named seed: report only direct, evidenced type pairs.
                pairs = []
                for a, links in self.down.items():
                    for edge in links:
                        b = edge.dst
                        if self.nodes[a].kind in kinds[0] and self.nodes[b].kind in kinds[1]:
                            pairs.append(((a, b), (edge,), b))
                        elif self.nodes[a].kind in kinds[1] and self.nodes[b].kind in kinds[0]:
                            pairs.append(((a, b), (edge,), a))
                return pairs
            if role is None and len(kinds) == 1:
                # 类名当锚点（如「职场切换预案」）：枚举该类实例的邻接关系，
                # 供"X 涉及哪些岗位/系统"这类目录式问题触发图谱核对。
                seeds = {i for i, n in self.nodes.items() if n.kind in kinds[0]}
                if 0 < len(seeds) <= 16:
                    results = {}
                    for seed in sorted(seeds):
                        for ids, edges in self._walk(seed, [], None, None, min(hops, 2)):
                            key = (seed, ids[-2] if edges else None, ids[-1])
                            results.setdefault(key, (ids, edges, ids[-1]))
                    return list(results.values())
                return []
            if role is None:
                return []
            found = []
            for i in sorted(role):
                if self.nodes[i].kind not in kinds[-1]:
                    continue
                parent = next((e for e in self.up.get(i, ()) if e.src not in self.up), None)
                found.append(((parent.src, i), (parent,), i) if parent else ((i,), (), i))
            return found
        if len(anchors) == 1 and not kinds and role is None and not _PATH.search(question):
            return []
        if len(kinds) > 5 or len(anchors) > 2:
            return []
        seeds = anchors[0]
        targets = anchors[1] if len(anchors) > 1 else None
        if targets and len(targets) < len(seeds):
            seeds, targets = targets, seeds
        if len(seeds) > 64:
            return []
        results = {}
        for seed in sorted(seeds):
            required = [k for k in kinds if self.nodes[seed].kind not in k]
            for ids, edges in self._walk(seed, required, role, targets, hops):
                # The requested object can precede a qualifying node, for
                # example "which namespace contains these pods?".
                target = ids[-1]
                if required and not targets:
                    target = next(i for i in reversed(ids) if self.nodes[i].kind in required[-1])
                key = (seed, ids[-2] if edges else None, ids[-1])
                results.setdefault(key, (ids, edges, target))
        return list(results.values())

    def _class_gap(self, question, kinds):
        """类/主题未入图时的图谱核对空状态（不把文本检索伪装成图谱事实）。"""
        from app.adapters.retrieval import RetrievedSource

        m = re.match(r"^(.{1,30}?)(?:涉及|相关|和|与|及)",
                     (question or "").strip())
        subject = m.group(1).strip() if m else (question or "")[:30]
        labels = []
        for group in kinds[:2]:
            labels.extend(sorted({str(k) for k in group})[:2])
        scope = subject or "、".join(dict.fromkeys(labels))
        doc = next(iter(self.filenames), 0)
        return RetrievedSource(
            doc_file=self.filenames.get(doc, ""),
            source_document_id=doc,
            chunk_index=None,
            quote=(f"已核对图谱：当前可见资料未记录「{scope}」与所问对象之间的关系"
                   f"（该类实例未入图，或图中没有相关关系边）。文档原文不替代图谱事实。"),
            ref_type="graph_node",
            evidence_kind="fact",
            subject=scope,
            predicate="关系核对",
            score=0.5,
        )

    def _gap(self, question, hops):
        """Report where an identified branch stops, without switching to a sibling."""
        from app.adapters.retrieval import RetrievedSource

        hops = _depth(question, hops)
        anchors, kinds, role = self._query(question)
        if len(anchors) != 1 or len(anchors[0]) != 1 or not (kinds or role is not None):
            return []
        seed = next(iter(anchors[0]))
        root = self.nodes[seed]
        if seed in self.up and seed in self.down:
            return []
        adj = self.up if seed in self.up else self.down
        seen = {seed}
        incoming = {}
        queue = deque([(seed,)])
        example = ()
        while queue:
            ids = queue.popleft()
            node = ids[-1]
            if len(ids) > 1 and (role is None or any(i in role for i in ids)) and not adj.get(node):
                if len(ids) > len(example):
                    example = ids
            if len(ids) > hops:
                continue
            for e in adj.get(node, ()):
                other = e.dst if adj is self.down else e.src
                if other not in seen:
                    seen.add(other)
                    incoming[other] = e.chunk
                    queue.append((*ids, other))
        summary = f"从{root.kind}「{root.label}」出发，当前图谱在 {hops} 跳内未找到符合条件的连接。"
        if example:
            arrow = " → " if adj is self.down else " ← "
            summary += (
                "已记录的一条路径止于"
                + self.nodes[example[-1]].kind
                + "。"
                + arrow.join(self.nodes[i].kind + " " + self.nodes[i].label for i in example)
            )
        else:
            categories = sorted({self.nodes[i].kind for i in seen if i != seed})
            if categories:
                summary += "当前可达的节点类别有 " + "、".join(categories[:16]) + "。"
        chunks = {self.nodes[i].chunk for i in example or (seed,)}
        chunks.update(incoming[i] for i in example[1:])
        return [
            RetrievedSource(
                doc_file=self.filenames[root.doc],
                source_document_id=root.doc,
                chunk_index=root.chunk,
                path_chunks=sorted(c for c in chunks if c is not None),
                quote=summary,
                ref_type="graph_node",
                evidence_kind="fact",
                score=0.6,
                subject=root.label,
                predicate="路径核对",
            )
        ]

    def _shared_gap(self, question, anchors, stats=None):
        """共享问题未命中时的空状态证据（指南 §4.2 empty）。

        普通单跳路径不能替代共享关系答案：这里明确给出"已核对、未记录"的结论，
        并保留范围与原文入口，避免模型把"连到一台虚拟机"误当成共同关系。
        """
        from app.adapters.retrieval import RetrievedSource

        ids = [i for i in anchors if i in self.nodes]
        labels = [self.nodes[i].label for i in ids][:4]
        scope = "、".join(labels) if labels else "问题中的对象"
        reason = (stats or {}).get("reason")
        if reason and reason != "no_qualified_match":
            return RetrievedSource(doc_file="", quote="共享关系未完成核验，请确认查询范围或条件：" +
                                   str(stats.get("constraint") or reason), ref_type="graph_node",
                                   predicate="共享关系核对", subject=scope, score=0.5)
        node = self.nodes[ids[0]] if ids else None
        doc = node.doc if node else (next(iter(self.filenames), 0))
        return RetrievedSource(
            doc_file=self.filenames.get(doc, ""),
            source_document_id=doc,
            chunk_index=node.chunk if node else None,
            quote=(f"已核对对象：{scope}。当前可见资料未记录符合条件的共享关系"
                   f"（共享节点与交叉路径 0 条；范围限于本项目已入库且有原文证据的事实，"
                   f"未记录不等于不存在）。"),
            ref_type="graph_node",
            evidence_kind="fact",
            score=0.55,
            subject=scope,
            predicate="共享关系核对",
        )

    def sources(self, question, hops, *, explain_gap=False, use_inferred=True, include_candidates=True,
                parsed=None, mode=None, direct=None, predicate=None, target_types=None, budget_s=None):
        from app.adapters.retrieval import RetrievedSource

        from app.adapters.shared_paths import shared_intent, shared_sources

        structured = parsed is not None or mode is not None or direct is not None or predicate
        if parsed is not None:
            anchors, kinds, role = parsed
        else:
            anchors, kinds, role = self._query(question)
        pair = len(anchors) == 2 and all(len(group) == 1 for group in anchors)
        if structured:
            strict = False
            direct = bool(direct)
            parsed = anchors, kinds, role
            mode = mode or (connectivity.intent(question, parsed) if hops > 0 and not direct else "")
            from app.adapters import connectivity as _connectivity
            connectivity = _connectivity
        else:
            strict = bool(
                re.search(
                    r"(?:仅|只|单独)(?:需|要|看|查|列出|考虑|回答|查询|显示|返回|核对|分析|判断|确认|展示)*直接|不(?:要|含|考虑|展示|显示)间接",
                    question,
                )
            )
            direct = strict or ("直接" in question and "间接" not in question)
            from app.adapters import connectivity
            parsed = anchors, kinds, role
            mode = connectivity.intent(question, parsed) if hops > 0 and not direct else ""
        if any(not all(type(i) is int and i in self.nodes for i in group) for group in anchors):
            return [connectivity.unknown_endpoint(self)]
        if not structured and any(int(i) not in self.nodes for i in re.findall(r"#([0-9]{1,18})(?![0-9])", question)) and _PATH.search(question):
            return [connectivity.unknown_endpoint(self)]
        if mode and any(len(g) > 1 for g in anchors):
            return [connectivity.ambiguity(self, anchors)]
        if mode == "neighborhood" and not kinds and connectivity.missing_endpoint(question):
            return [connectivity.unknown_endpoint(self)]
        if mode in ("peers", "neighborhood") and not shared_intent(question) and role is None:
            return connectivity.overview(self, question, parsed, hops, mode, include_candidates)
        if pair and hops > 0 and (not direct or explain_gap):
            a, b = (self.nodes[next(iter(group))] for group in anchors)
            # Preserve all parallel predicates and both directions. A single
            # neighbour may represent several unrelated kinds of relationship.
            one = [
                ((a.id, b.id), (e,), b.id)
                for e in (*self.down.get(a.id, ()), *self.up.get(a.id, ()))
                if (e.dst == b.id and e.src == a.id) or (e.src == b.id and e.dst == a.id)
            ]
            call_check = direct and "调用" in question
            if call_check:
                between = question.partition(a.label)[2].partition(b.label)[0]
                symmetric = bool(re.search("和|与|之间|互相", between or question))
                one = [path for path in one if "调用" in path[1][0].predicate and
                       (symmetric or path[1][0].src == (b.id if "被" in between else a.id))]
            route = connectivity.Topology(self, a.id, "pair") if mode == "pair" else None
            refs = self._path_refs(question, one, topology=route)
            if direct and not one:
                scope = f"{a.describe(question)} 与 {b.describe(question)}"
                refs = [
                    RetrievedSource(
                        doc_file=self.filenames[doc],
                        source_document_id=doc,
                        chunk_index=n.chunk,
                        path_chunks=sorted({v.chunk for v in (a, b) if v.doc == doc and v.chunk is not None}),
                        quote=(f"核对对象：{scope}。符合所问方向的直接调用记录为 0 条。" if call_check
                               else f"核对对象：{scope}。图谱中两个方向的直接关系均为 0 条。"),
                        ref_type="graph_node",
                        evidence_kind="fact",
                        subject=scope,
                        predicate="直接关系核对",
                        score=0.6,
                    )
                    for doc, n in {v.doc: v for v in (a, b)}.items()
                ]
            if (hops > 1 or (hops == 1 and shared_intent(question))) and not strict:
                required = [k for k in kinds if a.kind not in k and b.kind not in k]
                if route and not required and role is None and not direct and hops > 8 and len(self.nodes) > 1000:
                    # Dedicated single-predecessor BFS for unconstrained deep pairs on large graphs.
                    chains = (path for path in connectivity._walk(route, {b.id}, hops) if len(path[1]) > 1)
                    refs.extend(self._path_refs(question, chains, indirect=True))
                elif len(required) <= 5:
                    chains = (
                        (ids, edges, b.id)
                        for ids, edges in self._walk(a.id, required, role, {b.id}, hops)
                        if len(edges) > 1
                    )
                    refs.extend(self._path_refs(question, chains, indirect=True, topology=route))
                if not direct or explain_gap:
                    stats: dict = {}
                    from app.services.query_plan import SharedPlan
                    _plan = SharedPlan(None, None, predicate=predicate or "") if (structured and predicate) else None
                    shared_refs = shared_sources(self, question, hops,
                                                 pair=(a.id, b.id), explain=stats, candidates_enabled=include_candidates,
                                                 parsed=parsed, topology=route,
                                                 plan=_plan, budget_s=budget_s,
                                                 directions=("up", "down") if route else None)
                    if route:
                        route.partial |= bool(stats.get("partial"))
                    if explain_gap:
                        logger.info(f"[shared] pair={a.id},{b.id} {stats}")
                    if shared_intent(question) and not shared_refs:
                        return [self._shared_gap(question, [a.id, b.id], stats)]
                    if shared_intent(question) and not direct:
                        if route:
                            shared_refs[0].topology = route.payload()
                        return shared_refs
                    refs.extend(shared_refs)
            if route:
                refs = connectivity.complete_pair(route, refs, b.id, question, hops, explain_gap, kinds, role)
            if not refs and explain_gap:
                doc = a.doc if a.doc in self.filenames else next(iter(self.filenames), 0)
                refs = [
                    RetrievedSource(
                        doc_file=self.filenames.get(doc, ""),
                        source_document_id=doc,
                        chunk_index=a.chunk,
                        quote=(f"已核对对象：{a.label} 到 {b.label}。在最多 {hops} 跳的检索范围内"
                               f"未找到连接路径（检索正常结束，未发生预算耗尽）。"),
                        ref_type="graph_node",
                        evidence_kind="fact",
                        subject=f"{a.label} 到 {b.label}",
                        predicate="路径核对",
                        score=0.55,
                    )
                ]
            for ref in refs:
                ref.context_labels = [a.label, b.label]
            return refs

        stats = {}
        shared = []
        if hops >= 1 and not direct:
            stats: dict = {}
            route = (connectivity.Topology(self, next(iter(anchors[0])), "peers")
                     if len(anchors) == 1 and len(anchors[0]) == 1 and shared_intent(question) else None)
            shared = shared_sources(self, question, hops, explain=stats,
                                    candidates_enabled=include_candidates, parsed=parsed, topology=route,
                                    budget_s=budget_s)
            if route and shared:
                route.partial = bool(stats.get("partial"))
                shared[0].topology = route.payload()
            if explain_gap:
                logger.info(f"[shared] {stats}")
        if shared:
            return shared
        if shared_intent(question):
            # 共享意图未命中：不把普通单跳路径当共享关系答案（指南 §4.2 / P0-2）。
            return [self._shared_gap(
                question, [i for group in anchors for i in sorted(group)], stats)]
        refs = self._path_refs(question, self.paths(question, hops))
        if not refs and not anchors and kinds:
            return [self._class_gap(question, kinds)]
        return refs or (self._gap(question, hops) if explain_gap else [])

    def _path_refs(self, question, paths, *, indirect=False, topology=None):
        from app.adapters.retrieval import RetrievedSource

        groups = defaultdict(list)
        for ids, edges, target in paths:
            if topology:
                topology.add(ids, edges, "direct" if len(edges) == 1 else "chain")
            doc = self.nodes[ids[0]].doc
            if len(edges) == 1 and edges[0].doc in self.filenames:
                doc = edges[0].doc
            groups[doc].append((ids, edges, target))
        out = []
        for doc, items in list(groups.items())[:4]:
            # One representative per endpoint before spending space on further
            # parents. Count before presentation limits, including high fan-out.
            unique = {}
            more = []
            for ids, edges, target in items:
                if target in unique:
                    more.append((ids, edges))
                else:
                    unique[target] = (ids, edges)
            items = [*unique.values(), *more]
            count = len(unique)
            categories = sorted({self.nodes[t].kind for t in unique})
            kind = categories[0] if len(categories) == 1 else "关联节点"
            title = f"按原始记录去重，共找到 {count} 个{kind}。"
            if any(len(edges) > 1 for _, edges in items):
                title += "箭头表示直接连接，隔着中间节点的两端为间接关联。"
            if "数据库" in question and any(self.nodes[i].props.get("ip_label") for i in unique):
                title += "数据库角色按节点标签统计。"
            if any(_contains(question.lower(), name) for name in self.name_roles):
                title += "按组件名称匹配。"
            if len(groups) > 4:
                title += "按文档统计，仅展示部分文档。"
            lines = []
            chunks = set()
            details = []
            size = 0
            for ids, edges in items:
                line = self.nodes[ids[0]].describe(question)
                if len(edges) > 1:
                    line = f"{len(edges)} 跳路径  " + line
                for a, b, e in zip(ids, ids[1:], edges):
                    arrow = "→" if e.src == a else "←"
                    link = (
                        arrow
                        if e.predicate in ("连接", f"{self.nodes[e.src].kind}连接{self.nodes[e.dst].kind}")
                        else f" {e.predicate} {arrow}"
                    )
                    line += f" {link} {self.nodes[b].describe(question)}"
                if size + len(line) > 1900 and lines:
                    break
                if edges:
                    line += "（边所在切片 " + "/".join(str(e.chunk) for e in edges) + "）"
                details.append(self.detail(ids, edges))
                chunks.update(self.nodes[i].chunk for i in ids if self.nodes[i].doc == doc)
                for edge in edges:
                    if (edge.doc or doc) == doc:
                        chunks.update((edge.chunk, *edge.extra_chunks))
                lines.append(line)
                size += len(line) + 1
            if len(lines) < len(items):
                names = (
                    "、".join(str(self.nodes[t].props.get("name") or self.nodes[t].label) for t in unique)
                    if count <= 60
                    else ""
                )
                if names and len(names) <= 320:
                    title += f"匹配名单为 {names}。"

                title += f"仅展示 {len(lines)} 条代表路径。"
            ids, edges = items[0]
            first = self.nodes[ids[0]]
            out.append(
                RetrievedSource(
                    doc_file=self.filenames[doc],
                    source_document_id=doc,
                    chunk_index=next((e.chunk for e in reversed(edges) if (e.doc or doc) == doc), first.chunk),
                    path_details=details,
                    context_labels=[first.label] if len({path[0] for path, _ in items}) == 1 else [],
                    quote=title + "\n" + "\n".join(lines),
                    ref_type="graph_edge",
                    score=1.0,
                    evidence_kind="fact",
                    subject=first.label if len({ids[0] for ids, _ in items}) == 1 else "多个起点",
                    path_chunks=sorted(c for c in chunks if c is not None),
                    object=kind,
                    predicate="间接路径" if indirect else "关联路径",
                    object_count=count,
                    entities=[self.nodes[i].label for i in ids],
                )
            )
        return out


def path_sources(db, query, *, explain_gap=False):
    index = project_path_index(db, query)
    if index is None:
        return []
    return index.sources(
        query.question, query.max_expansion_hops, explain_gap=explain_gap, use_inferred=query.use_inferred,
        include_candidates=getattr(query, "include_candidates", True)
    )


def project_path_index(db, query, *, force=False, required=False):
    """Load only validated, current, project-scoped graph facts. Reuse per read transaction."""
    if not isinstance(db, Session) or query.max_expansion_hops < 1:
        return None
    pid = query.project_id
    cached = db.info.get("explicit_paths")
    if cached and cached[:2] == (pid, db.get_transaction()):
        index = cached[2]
    else:
        # Skip the full path index for unrelated conversational requests.
        if not force and not required and not (
            _PATH.search(query.question)
            or re.search(
                r"哪些|哪个|多少|共享|共用|共同|同一|涉及|影响|故障|经过|查询|包含|几个|谁|对应|交集|横向|跨系统|数据库",
                query.question,
            )
        ):
            return None
        # A document can be withdrawn without updating the project timestamp.
        from app.infrastructure.database import Project

        from app.infrastructure.database import DocumentChunk

        docs = (db.query(UploadedDocument.id, UploadedDocument.filename, UploadedDocument.updated_at,
                         UploadedDocument.sha256).filter(UploadedDocument.project_id == pid,
                         UploadedDocument.deleted_at.is_(None)).order_by(UploadedDocument.id).all())
        names = {r.id: r.filename for r in docs}
        cache_key = None
        from app.services.graph_revision import can_share_graph_cache
        if not force and can_share_graph_cache(db) and _INDEX_TTL > 0:
            # Generation + public/private visibility tuple; invalidated atomically
            # whenever any write transaction bumps projects.graph_version.
            version_row = db.query(
                Project.graph_version, Project.status, Project.is_published
            ).filter(Project.id == pid).first()
            version = tuple(version_row) if version_row is not None else None
            if version is not None:
                # Include active row generations, status changes and source retirements.
                def generation(table, *filters):
                    return tuple(
                        db.query(func.count(table.id), func.max(table.id), func.sum(table.id))
                        .filter(*filters).one())

                cache_key = (db.get_bind().engine, pid, version, tuple(map(tuple, docs)),
                             generation(Entity, Entity.project_id == pid, Entity.status.notin_(("merged", "rejected"))),
                             generation(Relation, Relation.project_id == pid, Relation.status != "rejected"),
                             generation(ProvenanceRecord, ProvenanceRecord.project_id == pid),
                             generation(DocumentChunk, DocumentChunk.document_id.in_(list(names))))
        if cache_key is not None:
            with _INDEX_LOCK:
                hit = _INDEX_CACHE.get(cache_key)
            if hit and time.monotonic() - hit[0] <= _INDEX_TTL:
                index = hit[1]
                db.info["explicit_paths"] = (pid, db.get_transaction(), index)
                return index
        p = ProvenanceRecord

        def rows(table, kind, *columns):
            return (
                db.query(*columns, p.source_document_id, p.chunk_index)
                .select_from(table)
                .join(p, p.target_id == table.id)
                .join(DocumentChunk, (DocumentChunk.document_id == p.source_document_id)
                      & (DocumentChunk.chunk_index == p.chunk_index))
                .filter(
                    table.project_id == pid,
                    table.status != "rejected",
                    p.project_id == pid,
                    p.target_type == kind,
                    p.extraction_method.in_(("json", "llm_ner", "llm_re")),
                    p.chunk_index.isnot(None),
                    p.evidence_text.isnot(None),
                    p.evidence_text != "",
                    p.source_document_id.in_(list(names)),
                )
            )

        from app.infrastructure.database import Project
        from app.services.graph_rows import entity_uri

        snapshot = db.query(Project.graph_data["identity_map"]).filter(Project.id == pid).scalar() or {}
        mapped = {entity_uri(pid, member): obj["key"] for obj in snapshot.get("objects", [])
                  for member in obj["members"]}
        for block in snapshot.get("conflicts", []):
            for member in block["members"]:
                mapped[entity_uri(pid, member)] = ""
        for member in snapshot.get("missing", []):
            mapped[entity_uri(pid, member)] = ""
        vertices = (
            Vertex(i, label, str((props or {}).get("category") or cls), props or {}, doc, chunk, cls,
                   mapped.get(uri), tuple(str(a) for a in (aliases or []) if a))
            for i, label, cls, props, uri, aliases, doc, chunk in rows(
                Entity, "entity", Entity.id, Entity.label, Entity.class_label, Entity.props,
                Entity.uri, Entity.aliases,
            ).filter(Entity.is_class_node.is_(False), Entity.status != "merged")
        )
        edges = (
            Edge(
                a,
                pred,
                b,
                chunk,
                doc,
                tuple(
                    part["chunk_no"]
                    for part in ((locator or {}).get("parts") or [])
                    if isinstance(part, dict) and isinstance(part.get("chunk_no"), int)
                ),
                ""
                if method == "json"
                else (
                    "".join(
                        str(part.get("quote") or "")
                        for part in ((locator or {}).get("parts") or [])
                        if isinstance(part, dict)
                    )
                    or evidence
                )[:550],
                status=str(rel_status or "auto"),
                fact_id=rel_id,
            )
            for a, pred, b, method, locator, evidence, rel_status, rel_id, doc, chunk in rows(
                Relation,
                "relation",
                Relation.subject_id,
                Relation.predicate,
                Relation.object_id,
                p.extraction_method,
                case((p.extraction_method != "json", p.locator)),
                case((p.extraction_method != "json", p.evidence_text)),
                Relation.status,
                Relation.id,
            ).filter(Relation.is_class_edge.is_(False))
        )
        index = PathIndex(vertices, edges, names)
        from app.services.identity_discovery import merged_paths
        paths = db.query(Project.graph_data["identity_discovery"]["paths"],
                         Project.graph_data["reasoning_v2_discovery"]["patterns"]).filter(Project.id == pid).first()
        index.path_templates = merged_paths(*paths) if paths else []
        # Fingerprint the actual cache generation, excluding the local engine and raw metadata.
        if cache_key is not None:
            import hashlib
            index.generation_id = hashlib.sha256(repr(cache_key[1:]).encode()).hexdigest()[:20]
        index.freeze()
        db.info["explicit_paths"] = (pid, db.get_transaction(), index)
        if cache_key is not None:
            with _INDEX_LOCK:
                _INDEX_CACHE[cache_key] = (time.monotonic(), index)
                if len(_INDEX_CACHE) > _INDEX_MAX:
                    oldest = min(_INDEX_CACHE.items(), key=lambda kv: kv[1][0])[0]
                    _INDEX_CACHE.pop(oldest, None)
    return index
