"""Grounded QA（P0）：后端确定性查询计划，模型只负责读懂证据并组织语言。

确定性拓扑题由程序完成实体定位、关系方向过滤、路径/共同资源/影响范围计算与
证据核验，零生成调用；解释类复合问题最多一次文本生成（改写/判分/重试均计入）。
所有结论都落成 [n] 可定位引用与 verified_claims 结构化事实包。
"""

from __future__ import annotations

import os
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field

from app.adapters import graph_paths
from app.core.logging import logger

# ── 数字与问题词 ────────────────────────────────────────────────────────────

_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
           "七": 7, "八": 8, "九": 9, "十": 10}


def _to_int(text: str) -> int | None:
    t = (text or "").strip()
    if t.isdigit():
        return int(t)
    if t in _CN_NUM:
        return _CN_NUM[t]
    if len(t) == 2 and t[0] == "十" and t[1] in _CN_NUM:
        return 10 + _CN_NUM[t[1]]
    if len(t) == 2 and t[1] == "十" and t[0] in _CN_NUM:
        return _CN_NUM[t[0]] * 10
    return None


def _norm(s) -> str:
    return "".join(str(s or "").lower().split())


_FOLLOWUP_RE = re.compile(r"上述|以上|这些|那些|它们|刚才|上面|前面|其中|这几")
_IMPACT_RE = re.compile(r"影响|故障|上游|下游|波及|受波及|受损|依赖端|被依赖")
_TRANSITIVE_RE = re.compile(r"传递依赖|传递闭包|间接依赖有哪些|所有间接依赖|可达(?:性)?|递归依赖")
_DIRECT_RE = re.compile(r"直接(?:依赖|调用|连接|相连|关联|关系|影响)?|是否直接|直接关系")
_REACH_RE = re.compile(r"(?:能否|能不能|是否可以|可不可以|能).{0,12}(?:到达|到|可达)|"
                       r"沿.{0,8}(?:关系|边|路径).{0,6}(?:到达|到)|可达")
_YESNO_RE = re.compile(r"是否|是不是|有没有|吗[？?]?$|[？?]$")
_PATH_RE = re.compile(r"路径|链路|关系链|通过什么|经过什么|怎么连|如何连|连通|连接关系|之间.{0,6}关系|之间.{0,6}路径")
_SHARED_RE = re.compile(r"共用|共享|共同|共有|交集|重合|横向|跨系统|跨文档|同一")
_RELATION_WORD_RE = re.compile(r"依赖|调用|连接|相连|关联|关系|归属|属于|包含|使用|影响|同步|部署|承载|挂载|管理|负责|访问|对接")
_QUESTION_WORDS = re.compile(
    r"^(?:哪些|哪个|哪几|什么|谁|哪里|哪|所有|全部|其他|其它|多少|几个|上述|这些|那些|它们|其中|"
    r"我们|是否|能否|能|有没有|请|请问)")
_UNRESOLVED_VERBS = re.compile(
    r"^(?:共同|共用|共享|之间|的关系|的路径|是否|有|能否|能到|到|去|是|和|与|依赖|调用|连接|相连|相关|关联|影响|负责|管理|归属|属于|的)")

_HOPS_RE = re.compile(
    r"(?:最多|至多|不超过|限定|只查|只看|查)\s*(?:查|走|经过|范围)?\s*([0-9一二两三四五六七八九十]+)\s*跳")
_HOPS_RE2 = re.compile(r"([0-9一二两三四五六七八九十]+)\s*跳(?:内|以内)")


def _extract_hops(question: str) -> int | None:
    for pattern in (_HOPS_RE, _HOPS_RE2):
        m = pattern.search(question or "")
        if m:
            n = _to_int(m.group(1))
            if n and n >= 1:
                return min(n, 8)
    return None


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


class SearchBudget:
    """搜索预算：访问节点数、边数、超时；超限标记 partial 并给出停止原因。"""

    def __init__(self):
        self.max_visits = max(1, _env_int("GROUNDED_SEARCH_MAX_VISITS", 5000))
        self.max_edges = max(1, _env_int("GROUNDED_SEARCH_MAX_EDGES", 20000))
        self.max_seconds = max(0.01, _env_float("GROUNDED_SEARCH_DEADLINE_S", 3.0))
        self.started = time.monotonic()
        self.visits = 0
        self.edges = 0
        self.partial = False
        self.stop_reason: str | None = None

    def _stop(self, reason: str) -> bool:
        self.partial = True
        self.stop_reason = self.stop_reason or reason
        return False

    def expired(self) -> bool:
        return time.monotonic() - self.started > self.max_seconds

    def visit(self) -> bool:
        if self.partial:
            return False
        if self.visits >= self.max_visits:
            return self._stop("node_budget_exceeded")
        if self.expired():
            return self._stop("time_budget_exceeded")
        self.visits += 1
        return True

    def edge(self) -> bool:
        if self.partial:
            return False
        if self.edges >= self.max_edges:
            return self._stop("edge_budget_exceeded")
        if self.expired():
            return self._stop("time_budget_exceeded")
        self.edges += 1
        return True

    def snapshot(self) -> dict:
        return {
            "visits": self.visits,
            "edges": self.edges,
            "max_visits": self.max_visits,
            "max_edges": self.max_edges,
            "max_seconds": self.max_seconds,
            "partial": self.partial,
            "stop_reason": self.stop_reason,
        }


# ── 问题解析 ────────────────────────────────────────────────────────────────


@dataclass
class Plan:
    kind: str
    question: str
    anchors: list[set[int]]
    kinds: list[set[str]]
    role: set[int] | None
    predicate: str | None
    predicate_ok: object
    direction: str = "out"  # out | in | both
    max_hops: int = 8
    explicit_hops: bool = False
    ambiguous: list[dict] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    previous: list[dict] = field(default_factory=list)
    extra: dict = field(default_factory=dict)


def _string_predicate(question: str) -> str:
    """从问题里抽出一个业务关系词（用于前置实体解析/消歧，不参与硬编码答案）。"""
    m = _RELATION_WORD_RE.search(question or "")
    return m.group(0) if m else ""


def _predicate_matcher(question: str, graph):
    """根据问题中的关系词筛选允许的谓词；未命中则不限制。"""
    q = (question or "").lower()
    preds: set[str] = set()
    for adj in (graph.down, graph.up):
        for group in adj.values():
            for e in group:
                preds.add(e.predicate)
    for e in getattr(graph, "candidates", []) or []:
        preds.add(e.predicate)
    matched: list[str] = []
    for p in sorted(preds):
        pl = str(p or "").strip().lower()
        if not pl:
            continue
        if pl in q:
            matched.append(p)
            continue
        if re.fullmatch(r"[\u4e00-\u9fff]{2,}", pl):
            root = pl[:2]
            if root in q and root not in ("关系", "关联", "联系", "什么", "哪些"):
                matched.append(p)
        elif re.fullmatch(r"[a-z_]{3,}", pl) and pl in q:
            matched.append(p)
    if matched:
        allowed = set(matched)
        label = matched[0] if len(matched) == 1 else "、".join(matched)
        return label, (lambda p: p in allowed)
    return None, (lambda p: True)


def _narrow_anchor(graph, group: set[int], question: str) -> tuple[set[int], list[dict]]:
    """同名节点按类型/所属系统/标识等上下文尝试消歧；仍不唯一则给候选。"""
    if len(group) <= 1:
        return set(group), []
    q = (question or "").lower()
    scored: list[tuple[int, int]] = []
    for i in sorted(group):
        node = graph.nodes[i]
        score = 0
        kind = _norm(node.kind)
        if kind and kind in q:
            score += 3
        for key, value in (node.props or {}).items():
            if key == "level":
                continue
            sv = str(value or "").strip().lower()
            if len(sv) < 2:
                continue
            if sv in q:
                score += 4 if key in ("system_code", "code", "env", "environment",
                                      "version", "ip", "identifier") else 1
        if f"#{i}" in q:
            score += 20
        scored.append((score, i))
    scored.sort(key=lambda item: (-item[0], item[1]))
    if scored and scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return {scored[0][1]}, []
    candidates = []
    for _score, i in scored[:12]:
        node = graph.nodes[i]
        candidates.append({
            "id": i,
            "label": node.label,
            "kind": node.kind,
            "system_code": str((node.props or {}).get("system_code") or ""),
            "doc": node.doc,
        })
    return set(group), candidates


def _unresolved_tokens(question: str, graph, anchors: list[set[int]]) -> list[str]:
    """问题中明确提到但未解析到实体的对象；不得静默删除该条件。"""
    q = (question or "").lower()
    resolved: list[str] = []
    for group in anchors:
        for i in group:
            if i not in graph.nodes:
                continue
            node = graph.nodes[i]
            for name in (node.label, (node.props or {}).get("name")):
                if name and len(str(name)) >= 2:
                    resolved.append(str(name).lower())
    patterns = (
        re.compile(
            r"(?:和|与|跟|及)\s*([^\s，。？?、；;]{2,20}?)\s*"
            r"(?:共同|共用|共享|之间|的关系|的路径|是否|有|能否|能|到|去|是|及|和|与|的|吗|？|\?)"),
        re.compile(
            r"(?:到达|到|至|往)\s*([^\s，。？?、；;]{2,20}?)\s*"
            r"(?:最短|最长|的|路径|是否|有|能|怎么|如何|吗|？|\?)"),
    )
    tokens: list[str] = []
    for pattern in patterns:
        for match in pattern.finditer(q):
            tok = match.group(1).strip("，。？?的 ")
            if not tok or len(tok) < 2:
                continue
            if _QUESTION_WORDS.match(tok):
                continue
            if any(label in tok or tok in label for label in resolved):
                continue
            if _UNRESOLVED_VERBS.match(tok):
                continue
            norm = _norm(tok)
            if norm in getattr(graph, "names", {}) or norm in getattr(graph, "kinds", {}):
                continue
            if norm in getattr(graph, "tags", {}):
                continue
            resolver = getattr(graph, "resolve_role", None)
            if resolver is not None:
                try:
                    if resolver(tok) is not None:
                        continue
                except Exception:  # noqa: BLE001 —— 角色解析失败按未解析处理
                    pass
            if any(norm in key or key in norm for key in getattr(graph, "names", {})):
                continue
            # 保留用户原始大小写（如 X系统 而非 x系统）
            original = re.search(re.escape(tok), question or "", re.I)
            display = original.group(0) if original else tok
            if display not in tokens:
                tokens.append(display)
    return tokens


def _validate_previous(graph, previous_entities: list[dict] | None) -> list[dict] | None:
    """追问范围校验：跨项目/图谱版本变化（ID 或名称对不上）时清空旧范围。"""
    if not previous_entities:
        return None
    out: list[dict] = []
    for item in previous_entities:
        if not isinstance(item, dict):
            return None
        pid = item.get("id")
        if not isinstance(pid, int) or pid not in graph.nodes:
            return None
        node = graph.nodes[pid]
        label = str(item.get("label") or "")
        if label and _norm(label) != _norm(node.label):
            return None
        out.append({"id": pid, "label": node.label, "kind": node.kind})
    return out or None


def build_plan(question: str, graph, query) -> Plan | None:
    """把问题解析为确定性计划；无法确定时返回 None 走检索 + 最多一次生成。"""
    anchors, kinds, role = graph._query(question)
    pred_label, pred_ok = _predicate_matcher(question, graph)
    hops = _extract_hops(question)
    default_hops = min(int(getattr(query, "max_expansion_hops", 8) or 8), 8)
    q = question or ""
    # 复合解释题（原因/条件/例外/制度/时间/步骤）必须补齐原文，不进入纯拓扑确定性模板
    if re.search(r"为什么|为何|原因|条件|例外|制度|规定|条款|依据|时间|何时|多久|频率|周期|"
                 r"步骤|流程|预案|应急|处置|解释|区别|比较|建议", q):
        return None

    previous = None
    if getattr(query, "previous_entities", None) and _FOLLOWUP_RE.search(q):
        previous = _validate_previous(graph, query.previous_entities)

    # 1) 追问筛选（继承上一轮已核验实体集合）
    if previous is not None:
        return Plan(
            kind="followup_filter", question=q, anchors=anchors, kinds=kinds, role=role,
            predicate=pred_label, predicate_ok=pred_ok, direction="in",
            max_hops=min(hops or 1, default_hops), explicit_hops=hops is not None,
            previous=previous,
        )

    if not anchors:
        return None

    # 2) 共同/共享关系（优先于"直接"判断：问的是共同直接依赖而不是两点直连）
    if _SHARED_RE.search(q):
        if len(anchors) >= 2 or kinds or role:
            direction = "in" if re.search(r"共同上游|共同被|被依赖", q) else "out"
            return Plan(
                kind="shared", question=q, anchors=anchors, kinds=kinds, role=role,
                predicate=pred_label, predicate_ok=pred_ok, direction=direction,
                max_hops=min(hops or default_hops, default_hops), explicit_hops=hops is not None,
            )
        return None

    # 3) 影响范围（单锚点 + 故障/影响/上游/下游）
    if len(anchors) == 1 and _IMPACT_RE.search(q):
        if not (_PATH_RE.search(q) and re.search(r"通过|经过|如何|怎么", q)):
            direction = "out" if re.search(r"下游|影响哪些下游|会影响到哪些下游", q) else "in"
            return Plan(
                kind="impact", question=q, anchors=anchors, kinds=kinds, role=role,
                predicate=pred_label, predicate_ok=pred_ok, direction=direction,
                max_hops=min(hops or 2, default_hops), explicit_hops=hops is not None,
            )

    # 4) 传递依赖（单锚点）
    if len(anchors) == 1 and _TRANSITIVE_RE.search(q):
        return Plan(
            kind="transitive", question=q, anchors=anchors, kinds=kinds, role=role,
            predicate=pred_label, predicate_ok=pred_ok, direction="out",
            max_hops=min(hops or default_hops, default_hops), explicit_hops=hops is not None,
        )

    # 5) 双端点关系题
    if len(anchors) >= 2:
        if "最短" in q or (hops is not None and _PATH_RE.search(q)):
            return Plan(
                kind="shortest_path", question=q, anchors=anchors, kinds=kinds, role=role,
                predicate=pred_label, predicate_ok=pred_ok, direction="out",
                max_hops=min(hops or default_hops, default_hops), explicit_hops=hops is not None,
            )
        if _REACH_RE.search(q):
            return Plan(
                kind="reachability", question=q, anchors=anchors, kinds=kinds, role=role,
                predicate=pred_label, predicate_ok=pred_ok, direction="out",
                max_hops=min(hops or default_hops, default_hops), explicit_hops=hops is not None,
            )
        direct_yesno = bool(_DIRECT_RE.search(q)) or (
            bool(_YESNO_RE.search(q)) and bool(_RELATION_WORD_RE.search(q))
        )
        if direct_yesno:
            direction = "in" if "被" in q else (
                "both" if re.search(r"和|与|跟|之间|互相", q) and not re.search(r"依赖|调用|包含|属于", q)
                else "out"
            )
            return Plan(
                kind="direct_relation", question=q, anchors=anchors, kinds=kinds, role=role,
                predicate=pred_label, predicate_ok=pred_ok, direction=direction,
                max_hops=min(hops or min(default_hops, 4), default_hops),
                explicit_hops=hops is not None,
            )
        if _PATH_RE.search(q) or re.search(r"到|至|经过|通过", q):
            return Plan(
                kind="multi_path", question=q, anchors=anchors, kinds=kinds, role=role,
                predicate=pred_label, predicate_ok=pred_ok, direction="out",
                max_hops=min(hops or min(default_hops, 4), default_hops),
                explicit_hops=hops is not None,
            )
        return None

    # 6) 单端点一跳关系列举（例如“B服务依赖谁”）
    if len(anchors) == 1 and _RELATION_WORD_RE.search(q) and not _SHARED_RE.search(q):
        if re.search(r"谁|什么|哪些|哪个|哪几", q):
            direction = "in" if re.search(r"被谁|被哪些|谁依赖|哪些依赖.{0,12}的$", q) else "out"
            return Plan(
                kind="relation_lookup", question=q, anchors=anchors, kinds=kinds, role=role,
                predicate=pred_label, predicate_ok=pred_ok, direction=direction,
                max_hops=1,
            )
    return None


# ── 引用簿 ──────────────────────────────────────────────────────────────────


class SourceBook:
    """按证据去重编号的引用集合（[n] 与模型/前端共用）。"""

    def __init__(self, graph):
        self.graph = graph
        self.sources = []
        self._index: dict[tuple, int] = {}

    def edge(self, e, *, direction: str = "forward", path_details=None) -> int:
        key = (e.doc, e.src, e.predicate, e.dst, e.chunk, e.status, e.fact_id)
        if key in self._index:
            number = self._index[key]
            if path_details and not self.sources[number - 1].path_details:
                self.sources[number - 1].path_details = list(path_details)
            return number
        from app.adapters.retrieval import RetrievedSource

        left = self.graph.nodes.get(e.src)
        right = self.graph.nodes.get(e.dst)
        sub = left.label if left else str(e.src)
        obj = right.label if right else str(e.dst)
        base = f"{sub} —{e.predicate}→ {obj}"
        evidence = str(e.quote or "").strip()
        if evidence and _norm(evidence) not in (_norm(base), _norm(f"{sub}{e.predicate}{obj}")):
            quote = f"{base}（原文依据：{evidence[:300]}）"
        else:
            quote = base
        doc = e.doc if e.doc is not None else (left.doc if left else None)
        filename = self.graph.filenames.get(doc, "") if doc is not None else ""
        source = RetrievedSource(
            doc_file=filename,
            quote=quote,
            ref_type="graph_edge",
            score=0.95,
            source_document_id=doc,
            chunk_index=e.chunk,
            evidence_kind="fact",
            subject=sub,
            predicate=e.predicate,
            object=obj,
            entities=[sub, obj],
            path_details=list(path_details or []),
        )
        self.sources.append(source)
        self._index[key] = len(self.sources)
        return len(self.sources)

    def candidate_edge(self, e) -> int:
        from app.adapters.retrieval import RetrievedSource

        key = ("candidate", e.doc, e.src, e.predicate, e.dst, e.chunk, e.fact_id)
        if key in self._index:
            return self._index[key]
        sub = self.graph.nodes[e.src].label
        obj = self.graph.nodes[e.dst].label
        doc = e.doc if e.doc is not None else self.graph.nodes[e.src].doc
        source = RetrievedSource(
            doc_file=self.graph.filenames.get(doc, ""),
            quote=f"{sub} —{e.predicate}→ {obj}（候选关系，待核验，不能作为肯定依据）",
            ref_type="graph_edge",
            score=0.4,
            source_document_id=doc,
            chunk_index=e.chunk,
            evidence_kind="fact",
            subject=sub,
            predicate=e.predicate,
            object=obj,
            entities=[sub, obj],
        )
        self.sources.append(source)
        self._index[key] = len(self.sources)
        return len(self.sources)

    def notice(self, text: str, *, predicate: str = "关系核对", node=None, claims=None) -> int:
        from app.adapters.retrieval import RetrievedSource

        doc = node.doc if node is not None else None
        if doc is None and getattr(self.graph, "filenames", None):
            doc = next(iter(self.graph.filenames), None)
        source = RetrievedSource(
            doc_file=self.graph.filenames.get(doc, "") if doc is not None else "",
            quote=text,
            ref_type="graph_node",
            score=0.9,
            source_document_id=doc,
            chunk_index=node.chunk if node is not None else None,
            evidence_kind="fact",
            subject=node.label if node is not None else "",
            predicate=predicate,
            verified_claims=claims,
        )
        self.sources.append(source)
        return len(self.sources)

    def attach(self, claim: dict, *, index: int = 0, topology: dict | None = None) -> None:
        if not self.sources:
            return
        self.sources[index].verified_claims = claim
        if topology:
            self.sources[index].topology = topology


def _edge_dict(graph, e, direction: str = "forward") -> dict:
    return {
        "fact_id": e.fact_id,
        "subject": graph.nodes[e.src].label,
        "predicate": e.predicate,
        "object": graph.nodes[e.dst].label,
        "doc": e.doc if e.doc is not None else graph.nodes[e.src].doc,
        "chunk": e.chunk,
        "quote": e.quote,
        "status": e.status,
        "verified": e.verified,
        "direction": direction,
    }


# ── 图搜索原语（有界 BFS / 简单路径，确定性排序）─────────────────────────────


def _edge_sort_key(item):
    nxt, edge, direction = item
    return (str(edge.predicate), nxt, direction, edge.src, edge.dst,
            edge.doc if edge.doc is not None else -1,
            edge.chunk if isinstance(edge.chunk, int) else -1,
            str(edge.quote or ""), edge.fact_id or 0)


def _neighbors(graph, node: int, direction: str, pred_ok) -> list[tuple[int, object, str]]:
    out: list[tuple[int, object, str]] = []
    if direction in ("out", "both"):
        for e in graph.down.get(node, ()):
            if pred_ok(e.predicate):
                out.append((e.dst, e, "forward"))
    if direction in ("in", "both"):
        for e in graph.up.get(node, ()):
            if pred_ok(e.predicate):
                out.append((e.src, e, "reverse"))
    seen = set()
    unique = []
    for item in sorted(out, key=_edge_sort_key):
        nxt, e, _d = item
        key = (nxt, e.src, e.predicate, e.dst, e.doc, e.chunk, e.fact_id)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _bfs_paths(graph, starts: set[int], targets: set[int], pred_ok, direction: str,
               max_hops: int, budget: SearchBudget, *, path_limit: int = 4,
               skip_direct: bool = False) -> tuple[list[dict], set[int]]:
    """有界 BFS：返回最短路径（按谓词序列/节点稳定排序）与已展开节点集合。"""
    starts = {i for i in starts if i in graph.nodes}
    targets = {i for i in targets if i in graph.nodes}
    if not starts or not targets:
        return [], set()
    if starts & targets and not skip_direct:
        start = sorted(starts & targets)[0]
        return [{"ids": (start,), "edges": (), "dirs": ()}], {start}
    visited: set[int] = set(starts)
    queue: deque = deque((s, (s,), (), ()) for s in sorted(starts))
    found_depth: int | None = None
    results: list[dict] = []
    while queue:
        if not budget.visit():
            break
        node, ids, edges, dirs = queue.popleft()
        if found_depth is not None and len(edges) >= found_depth:
            continue
        if len(edges) >= max_hops:
            continue
        for nxt, edge, d in _neighbors(graph, node, direction, pred_ok):
            if not budget.edge():
                break
            if nxt in ids:
                continue
            nids = ids + (nxt,)
            nedges = edges + (edge,)
            ndirs = dirs + (d,)
            if nxt in targets:
                if skip_direct and len(nedges) == 1:
                    continue
                depth = len(nedges)
                if found_depth is None:
                    found_depth = depth
                if depth == found_depth:
                    results.append({"ids": nids, "edges": nedges, "dirs": ndirs})
                continue
            if nxt not in visited:
                visited.add(nxt)
                queue.append((nxt, nids, nedges, ndirs))
        if budget.partial:
            break
    results.sort(key=lambda p: (
        len(p["edges"]),
        tuple(str(e.predicate) for e in p["edges"]),
        tuple(p["ids"]),
    ))
    return results[:path_limit], visited


def _simple_paths(graph, starts: set[int], targets: set[int], pred_ok, direction: str,
                  max_hops: int, budget: SearchBudget, *, path_limit: int = 8
                  ) -> tuple[list[dict], bool, set[int]]:
    """有界简单路径枚举：保留不同谓词与有效平行边，禁止环路重复扩展。"""
    starts = {i for i in starts if i in graph.nodes}
    targets = {i for i in targets if i in graph.nodes}
    if not starts or not targets:
        return [], False, set()
    queue: deque = deque((s, (s,), (), ()) for s in sorted(starts))
    results: list[dict] = []
    keys: set = set()
    truncated = False
    visited: set[int] = set()
    while queue:
        if not budget.visit():
            break
        node, ids, edges, dirs = queue.popleft()
        if len(edges) >= max_hops:
            continue
        for nxt, edge, d in _neighbors(graph, node, direction, pred_ok):
            if not budget.edge():
                break
            if nxt in ids:
                continue
            nids = ids + (nxt,)
            nedges = edges + (edge,)
            ndirs = dirs + (d,)
            if nxt in targets:
                key = (nids, tuple((e.src, e.predicate, e.dst) for e in nedges))
                if key not in keys:
                    keys.add(key)
                    results.append({"ids": nids, "edges": nedges, "dirs": ndirs})
                    if len(results) >= path_limit:
                        truncated = True
                        break
                continue
            visited.add(nxt)
            queue.append((nxt, nids, nedges, ndirs))
        if truncated or budget.partial:
            break
    results.sort(key=lambda p: (
        len(p["edges"]),
        tuple(str(e.predicate) for e in p["edges"]),
        tuple(p["ids"]),
    ))
    return results, truncated, visited


def _reachable(graph, start: int, pred_ok, direction: str, max_hops: int,
               budget: SearchBudget) -> tuple[dict[int, int], dict[int, dict], list[list[int]], bool]:
    """分层可达集合：返回节点→最短深度、节点→见证链、检测到的环路、是否中断。"""
    if start not in graph.nodes:
        return {}, {}, [], False
    depths: dict[int, int] = {}
    chains: dict[int, dict] = {}
    cycles: list[list[int]] = []
    queue: deque = deque([((start,), (), ())])
    expanded: set[int] = {start}
    while queue:
        if not budget.visit():
            break
        ids, edges, dirs = queue.popleft()
        node = ids[-1]
        depth = len(edges)
        if depth >= max_hops:
            continue
        for nxt, edge, d in _neighbors(graph, node, direction, pred_ok):
            if not budget.edge():
                break
            if nxt == start:
                cycles.append(list(ids) + [start])
                continue
            if nxt in depths:
                if depths[nxt] <= depth + 1 and nxt in ids:
                    cycles.append(list(ids) + [nxt])
                continue
            depths[nxt] = depth + 1
            chains[nxt] = {"ids": ids + (nxt,), "edges": edges + (edge,), "dirs": dirs + (d,)}
            if nxt in expanded:
                cycles.append(list(ids) + [nxt])
                continue
            expanded.add(nxt)
            queue.append((ids + (nxt,), edges + (edge,), dirs + (d,)))
        if budget.partial:
            break
    return depths, chains, cycles, budget.partial


def _edges_between(graph, src: int, dst: int, pred_ok) -> list:
    out = [e for e in graph.down.get(src, ())
           if e.dst == dst and pred_ok(e.predicate)]
    return sorted(out, key=lambda e: (str(e.predicate), e.chunk if isinstance(e.chunk, int) else -1,
                                      e.fact_id or 0))


def _candidate_edges(graph, a: int, b: int, pred_ok) -> list:
    out = [e for e in (getattr(graph, "candidates", []) or [])
           if pred_ok(e.predicate) and {e.src, e.dst} == {a, b}]
    return sorted(out, key=lambda e: (e.src, str(e.predicate), e.dst, e.chunk if isinstance(e.chunk, int) else -1))


# ── 确定性执行 ──────────────────────────────────────────────────────────────


def _labels(graph, ids) -> list[str]:
    return [graph.nodes[i].label for i in ids if i in graph.nodes]


def _topology_from_paths(graph, anchor: int, paths: list[dict], *, mode: str = "peers",
                         partial: bool = False) -> dict | None:
    """把已核算路径统一转成前端 topology payload（锚点固定为 anchor）。"""
    from app.adapters import connectivity

    if anchor not in graph.nodes:
        return None
    topo = connectivity.Topology(graph, anchor, mode)
    for p in paths:
        ids = tuple(p.get("ids") or ())
        edges = tuple(p.get("edges") or ())
        if not ids or len(edges) != len(ids) - 1 or not edges:
            continue
        if ids[0] != anchor:
            if ids[-1] == anchor:
                ids = tuple(reversed(ids))
                edges = tuple(reversed(edges))
            else:
                continue
        kind = "direct" if len(edges) == 1 else "chain"
        topo.add(ids, edges, kind)
    topo.partial = bool(partial)
    payload = topo.payload()
    if payload:
        payload["mode"] = mode
    return payload


def _scope_topology(graph, anchor_ids: list[int], target_ids: list[int] | None = None, *,
                    basis: str = "", mode: str = "peers", partial: bool = False) -> dict | None:
    """无符合关系时的范围拓扑：只展示相关节点，不画任何边（由前端标注“范围核对”）。"""
    from app.adapters import connectivity

    valid = [i for i in dict.fromkeys(anchor_ids) if i in graph.nodes]
    if not valid:
        return None
    anchor = valid[0]
    nodes: dict[int, dict] = {}

    def _add(i: int) -> bool:
        if i not in graph.nodes:
            return False
        if i not in nodes:
            nodes[i] = connectivity._node(graph, i)
        return True

    _add(anchor)
    routes: list[dict] = []
    for target in dict.fromkeys(target_ids or []):
        if target == anchor or not _add(target):
            continue
        routes.append({"target": target, "nodes": [anchor, target], "edges": [],
                       "kind": "scope", "via": None, "basis": basis})
    if not routes:
        routes.append({"target": anchor, "nodes": [anchor], "edges": [],
                       "kind": "scope", "via": None, "basis": basis})
    return {
        "mode": mode,
        "anchor": anchor,
        "nodes": list(nodes.values()),
        "edges": [],
        "routes": routes,
        "targets_total": len(routes),
        "candidate_only": 0,
        "partial": bool(partial),
        "truncated": False,
        "historical": False,
    }


def _directed_edges(graph, anchor: int, meeting: int, direction: str, pred_ok) -> list:
    if direction == "in":
        return _edges_between(graph, meeting, anchor, pred_ok)
    return _edges_between(graph, anchor, meeting, pred_ok)


def _shared_topology(graph, anchors: list[int], meetings: list[dict], pred_ok, direction: str,
                     *, partial: bool = False) -> dict | None:
    from app.adapters import connectivity

    if not anchors:
        return None
    anchor = anchors[0]
    if not meetings:
        return _scope_topology(graph, anchors, anchors[1:], basis="未查到共同关系", partial=partial)
    topo = connectivity.Topology(graph, anchor, "peers")
    for meeting in meetings:
        mid = meeting["id"]
        first_edges = _directed_edges(graph, anchor, mid, direction, pred_ok)
        if not first_edges:
            continue
        others = [a for a in anchors[1:] if a != anchor]
        if not others:
            topo.add((anchor, mid), (first_edges[0],), "shared")
            continue
        added = False
        for other in others:
            other_edges = _directed_edges(graph, other, mid, direction, pred_ok)
            if not other_edges:
                continue
            topo.add((anchor, mid, other), (first_edges[0], other_edges[0]), "shared")
            added = True
        if not added:
            topo.add((anchor, mid), (first_edges[0],), "shared")
    topo.partial = bool(partial)
    return topo.payload() or _scope_topology(graph, anchors, anchors[1:], basis="未查到共同关系",
                                             partial=partial)


def _db_session(db):
    if db is None:
        return None
    try:
        from sqlalchemy.orm import Session

        return db if isinstance(db, Session) else None
    except Exception:  # noqa: BLE001
        return None


def _neighborhood_topology_from_db(query, db, sources) -> dict | None:
    """用命中实体（来源三元组或问题中实体名）构造一跳邻域拓扑（真实关系边，不编造连线）。"""
    from sqlalchemy import func, or_

    from app.infrastructure.database import Entity, ProvenanceRecord, Relation, UploadedDocument

    labels: list[str] = []
    for src in (sources or [])[:16]:
        for value in [src.subject, src.object, *(src.entities or [])]:
            if value and len(str(value)) >= 2:
                labels.append(str(value))
    labels = list(dict.fromkeys(labels))[:24]
    entities: list = []
    if labels:
        try:
            entities = (
                db.query(Entity)
                .filter(Entity.project_id == query.project_id,
                        Entity.is_class_node.is_(False),
                        Entity.status != "rejected",
                        Entity.label.in_(labels))
                .limit(12).all()
            )
        except Exception:  # noqa: BLE001
            entities = []
    if not entities and query.question:
        ql = (query.question or "").strip()
        try:
            candidates = (
                db.query(Entity)
                .filter(Entity.project_id == query.project_id,
                        Entity.is_class_node.is_(False),
                        Entity.status != "rejected",
                        func.instr(func.lower(ql), func.lower(Entity.label)) > 0)
                .limit(40).all()
            )
            entities = sorted(
                [e for e in candidates if len(str(e.label or "")) >= 2],
                key=lambda e: (-len(str(e.label)), e.id),
            )[:6]
        except Exception:  # noqa: BLE001
            entities = []
    if not entities:
        return None
    primary = entities[0]
    anchor_ids = [e.id for e in entities]
    try:
        relations = (
            db.query(Relation)
            .filter(Relation.project_id == query.project_id,
                    Relation.status != "rejected",
                    Relation.is_class_edge.is_(False),
                    or_(Relation.subject_id.in_(anchor_ids),
                        Relation.object_id.in_(anchor_ids)))
            .order_by(Relation.id)
            .limit(80).all()
        )
    except Exception:  # noqa: BLE001
        return None
    neighbor_ids = set(anchor_ids)
    for rel in relations:
        neighbor_ids.add(rel.subject_id)
        neighbor_ids.add(rel.object_id)
    try:
        rows = (
            db.query(Entity)
            .filter(Entity.project_id == query.project_id,
                    Entity.id.in_(list(neighbor_ids)[:200]))
            .all()
        )
    except Exception:  # noqa: BLE001
        rows = list(entities)
    by_id = {e.id: e for e in rows}
    for e in entities:
        by_id.setdefault(e.id, e)
    try:
        prov = {}
        if relations:
            for p in (
                db.query(ProvenanceRecord)
                .filter(ProvenanceRecord.project_id == query.project_id,
                        ProvenanceRecord.target_type == "relation",
                        ProvenanceRecord.target_id.in_([r.id for r in relations[:100]]))
                .all()
            ):
                prov.setdefault(p.target_id, p)
        doc_ids = {p.source_document_id for p in prov.values() if p.source_document_id}
        doc_names = {}
        if doc_ids:
            for did, name in (
                db.query(UploadedDocument.id, UploadedDocument.filename)
                .filter(UploadedDocument.project_id == query.project_id,
                        UploadedDocument.id.in_(list(doc_ids)))
                .all()
            ):
                doc_names[did] = name or ""
    except Exception:  # noqa: BLE001 —— 溯源查询失败不阻断邻域展示
        prov, doc_names = {}, {}

    nodes: dict[int, dict] = {}

    def _node(i: int) -> bool:
        ent = by_id.get(i)
        if ent is None or i in nodes:
            return i in nodes
        props = ent.props or {}
        nodes[i] = {
            "id": ent.id,
            "name": ent.label,
            "kind": str(props.get("category") or ent.class_label or ""),
            "doc": 0,
            "chunk": None,
            "code": str(props.get("system_code") or props.get("code") or "")[:90],
            "ip": str(props.get("ip") or "")[:80],
        }
        return True

    _node(primary.id)
    edges: list[dict] = []
    edge_seen: set = set()
    routes: list[dict] = []
    for rel in relations:
        if rel.subject_id == primary.id:
            target = rel.object_id
        elif rel.object_id == primary.id:
            target = rel.subject_id
        else:
            continue
        if not (_node(rel.subject_id) and _node(rel.object_id)):
            continue
        key = (rel.subject_id, rel.predicate, rel.object_id)
        if key in edge_seen:
            continue
        edge_seen.add(key)
        p = prov.get(rel.id)
        doc = p.source_document_id if p else 0
        idx = len(edges)
        edges.append({
            "src": rel.subject_id,
            "dst": rel.object_id,
            "predicate": rel.predicate,
            "doc": doc or 0,
            "file": doc_names.get(doc, "") if doc else "",
            "chunk": p.chunk_index if p else None,
            "parts": [],
            "quote": ((p.evidence_text or "")[:180] if p else ""),
        })
        routes.append({
            "target": target,
            "nodes": [primary.id, target],
            "edges": [idx],
            "kind": "direct",
            "via": None,
            "basis": "图谱一跳关系",
        })
    # 问题里同时提到的其他实体也作为节点展示（无已记录直连时不画边）
    for anchor_ent in entities[1:]:
        if _node(anchor_ent.id):
            routes.append({
                "target": anchor_ent.id,
                "nodes": [primary.id, anchor_ent.id],
                "edges": [],
                "kind": "scope",
                "via": None,
                "basis": "同一问题中命中的实体",
            })
    if not routes:
        routes.append({
            "target": primary.id,
            "nodes": [primary.id],
            "edges": [],
            "kind": "scope",
            "via": None,
            "basis": "已匹配实体，当前范围内未查到一跳关系",
        })
    return {
        "mode": "neighborhood",
        "anchor": primary.id,
        "nodes": list(nodes.values()),
        "edges": edges,
        "routes": routes,
        "targets_total": len(routes),
        "candidate_only": 0,
        "partial": False,
        "truncated": len(relations) >= 80,
        "historical": False,
    }


def attach_evidence_topology(query, db, sources) -> bool:
    """非确定性/文档类回答的拓扑兜底：已有拓扑则保留，否则按命中实体邻域构造。"""
    if not sources:
        return False
    if any(getattr(s, "topology", None) and s.topology.get("routes") for s in sources):
        return True
    session = _db_session(db)
    if session is None:
        return False
    try:
        topology = _neighborhood_topology_from_db(query, session, sources)
    except Exception as exc:  # noqa: BLE001 —— 拓扑补充失败不影响问答
        logger.warning(f"[grounded] evidence topology failed: {type(exc).__name__}")
        return False
    if not topology:
        return False
    sources[0].topology = topology
    return True


def _clarification_result(plan: Plan, graph, query, log, cid: int, start: float):
    from app.adapters import retrieval as _r
    from app.adapters.retrieval import QAResult

    book = SourceBook(graph)
    node = graph.nodes.get(cid)
    label = node.label if node else "该对象"
    candidates = plan.ambiguous
    options = "、".join(
        f"#{c['id']} {c['label']}（{c['kind']}"
        + (f"，{c['system_code']}" if c.get("system_code") else "") + "）"
        for c in candidates
    )
    claim = {"operation": "clarification", "anchor_label": label, "candidates": candidates}
    number = book.notice(
        f"「{label}」对应多个同名记录，无法确定所指对象。请用完整名称、类型或 #编号 指定：{options}",
        predicate="歧义核对", node=graph.nodes.get(candidates[0]["id"]) if candidates else node,
        claims=claim,
    )
    claim["citation"] = number
    answer = (f"「{label}」存在多个同名记录（{len(candidates)} 个），需要先消歧：{options}。"
              f"请指定其中一个 #编号 后再问 [{number}]。")
    cand_ids = [c["id"] for c in candidates if c.get("id") in getattr(graph, "nodes", {})]
    topology = _scope_topology(graph, cand_ids[:1], cand_ids[1:], basis="同名候选，等待指定",
                               mode="peers") if cand_ids else None
    if topology and book.sources:
        book.sources[0].topology = topology
    elapsed = int((time.monotonic() - start) * 1000)
    log["stage_ms"]["total"] = elapsed
    return QAResult(
        answer=answer, sources=book.sources,
        reasoning_path=[f"实体定位：{label} 有 {len(candidates)} 个同名候选，请求澄清"],
        retrieval_trace=[{"stage": "实体定位", "what": "同名对象需要消歧", "state": "done",
                          "count": len(candidates), "refs": [number], "sample": options[:160]}],
        confidence=0.5, latency_ms=elapsed, retrieval_log=log,
    )


def _unresolved_result(plan: Plan, graph, query, log, start: float):
    from app.adapters.retrieval import QAResult

    book = SourceBook(graph)
    missing = "、".join(plan.unresolved)
    claim = {"operation": "unresolved_endpoint", "missing": plan.unresolved}
    number = book.notice(
        f"未能在当前图谱中定位问题指定的对象：{missing}。请核对名称或使用 #编号 指定，"
        "未解析的条件不会被静默忽略。",
        predicate="范围核对", claims=claim,
    )
    claim["citation"] = number
    answer = (f"未能定位问题中的对象「{missing}」，因此无法给出可靠结论 [{number}]。"
              "请核对名称、补充所属类型/系统，或使用 #编号 指定。")
    known = [i for group in plan.anchors for i in sorted(group) if i in graph.nodes]
    topology = _scope_topology(graph, known, known[1:], basis="仅展示已定位的相关节点") if known else None
    if topology and book.sources:
        book.sources[0].topology = topology
    elapsed = int((time.monotonic() - start) * 1000)
    log["stage_ms"]["total"] = elapsed
    return QAResult(
        answer=answer, sources=book.sources,
        reasoning_path=[f"实体定位失败：{missing}"],
        retrieval_trace=[{"stage": "实体定位", "what": "存在未解析对象", "state": "done",
                          "count": 1, "refs": [number], "sample": missing}],
        confidence=0.3, latency_ms=elapsed, retrieval_log=log,
    )


def _new_budget(log: dict) -> SearchBudget:
    budget = SearchBudget()
    log["_budget_obj"] = budget
    return budget


def _finish_deterministic(plan: Plan, graph, query, log, book: SourceBook,
                          claim: dict, answer: str, *, steps: list[dict],
                          topology: dict | None = None, partial: bool = False,
                          start: float | None = None) -> "QAResult":
    from app.adapters import retrieval as _r
    from app.adapters.retrieval import QAResult

    if not book.sources:
        number = book.notice(answer, predicate="关系核对", claims=claim)
        claim["citation"] = number
    book.attach(claim, index=0, topology=topology)
    trace = _r._retrieval_trace(book.sources, query.question, generated=False)
    trace = steps + trace
    if trace:
        trace[-1]["state"] = "partial" if partial else trace[-1].get("state", "done")
        if partial:
            trace[-1]["quality"] = "partial"
    elapsed = int((time.monotonic() - start) * 1000) if start else 0
    log.setdefault("stage_ms", {})
    log.setdefault("channels", [])
    log.setdefault("embedding_requests", 0)
    budget_obj = log.pop("_budget_obj", None)
    if budget_obj is not None:
        log["budget"] = budget_obj.snapshot()
    log["channels"] = list(dict.fromkeys(log.get("channels", []) + ["graph_paths"]))
    log["generations"] = 0
    log["evidence_ids"] = [
        {"source_document_id": s.source_document_id, "chunk_index": s.chunk_index,
         "predicate": s.predicate, "subject": s.subject, "object": s.object}
        for s in book.sources[:64]
    ]
    log["stage_ms"]["total"] = elapsed
    log.setdefault("plan", plan.kind)
    if getattr(query, "previous_entities", None):
        log["previous_scope_used"] = bool(plan.previous)
    return QAResult(
        answer=answer,
        sources=book.sources,
        reasoning_path=[f"{step['stage']} · {step['what']}" for step in trace],
        retrieval_trace=trace,
        confidence=0.55 if partial else 0.92,
        latency_ms=elapsed,
        retrieval_log=log,
    )


def _execute_direct(plan: Plan, graph, query, log, start):
    from app.adapters import connectivity

    book = SourceBook(graph)
    budget = _new_budget(log)
    a = sorted(plan.anchors[0])[0]
    b = sorted(plan.anchors[1])[0]
    a_lab, b_lab = graph.nodes[a].label, graph.nodes[b].label
    pred_text = plan.predicate or "关系"

    if a == b:
        # 零跳可达性与自环分别定义
        self_edges = _edges_between(graph, a, a, plan.predicate_ok)
        claim = {"operation": "direct_relation", "subject": a_lab, "object": b_lab,
                 "predicate": plan.predicate, "verified_edges": [_edge_dict(graph, e) for e in self_edges],
                 "reverse_edges": [], "candidate_edges": [], "indirect_paths": [],
                 "zero_hop": True, "self_loop": len(self_edges), "partial": False, "found": bool(self_edges)}
        for e in self_edges:
            book.edge(e)
        answer = (f"问题两端是同一节点「{a_lab}」（0 跳可达）；自环 {len(self_edges)} 条"
                  + (f" [{1}]。" if not self_edges else "。" + "".join(
                      f"[{i + 1}]" for i in range(len(self_edges))) + "。"))
        return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                     steps=[{"stage": "直接关系核对", "what": "同一节点：0 跳可达 / 自环分别统计",
                                             "state": "done", "count": len(self_edges),
                                             "refs": list(range(1, len(book.sources) + 1)), "sample": a_lab}],
                                     topology=_scope_topology(graph, [a], [],
                                                              basis="两端为同一节点（0 跳可达）",
                                                              mode="pair"),
                                     start=start)

    if plan.direction == "in":
        primary_src, primary_dst = b, a
        reverse_src, reverse_dst = a, b
        primary = _edges_between(graph, primary_src, primary_dst, plan.predicate_ok)
        reverse = _edges_between(graph, reverse_src, reverse_dst, plan.predicate_ok)
    elif plan.direction == "both":
        primary_src, primary_dst = a, b
        primary = (_edges_between(graph, a, b, plan.predicate_ok)
                   + _edges_between(graph, b, a, plan.predicate_ok))
        reverse = []
    else:
        primary_src, primary_dst = a, b
        primary = _edges_between(graph, a, b, plan.predicate_ok)
        reverse = _edges_between(graph, b, a, plan.predicate_ok)

    candidates = _candidate_edges(graph, primary_src, primary_dst, plan.predicate_ok)
    if plan.direction == "both":
        candidates = sorted(
            {id(e): e for e in candidates + _candidate_edges(graph, primary_dst, primary_src, plan.predicate_ok)}.values(),
            key=lambda e: (e.src, str(e.predicate), e.dst, e.chunk if isinstance(e.chunk, int) else -1),
        )
    subj_lab = graph.nodes[primary_src].label
    obj_lab = graph.nodes[primary_dst].label
    claim = {
        "operation": "direct_relation",
        "subject": subj_lab, "object": obj_lab,
        "predicate": plan.predicate,
        "direction": plan.direction,
        "verified_edges": [_edge_dict(graph, e) for e in primary],
        "reverse_edges": [_edge_dict(graph, e) for e in reverse],
        "candidate_edges": [_edge_dict(graph, e) for e in candidates],
        "indirect_paths": [],
        "partial": False,
        "found": bool(primary),
    }

    # 无已核验直连时，查找间接路径作为补充说明（不得当作直连依据）
    indirect_paths: list[dict] = []
    if not primary:
        paths, _seen = _bfs_paths(
            graph, {primary_src}, {primary_dst}, plan.predicate_ok, "out",
            plan.max_hops, budget, path_limit=3,
        )
        for p in paths:
            if len(p["edges"]) <= 1 and not (plan.direction == "both" and len(p["edges"]) == 1):
                continue
            indirect_paths.append({
                "nodes": _labels(graph, p["ids"]),
                "edges": [
                    {"subject": graph.nodes[e.src].label, "predicate": e.predicate,
                     "object": graph.nodes[e.dst].label, "direction": d,
                     "chunk": e.chunk, "doc": e.doc, "fact_id": e.fact_id, "status": e.status}
                    for e, d in zip(p["edges"], p["dirs"])
                ],
                "hops": len(p["edges"]),
                "_paths": p,
            })
    claim["indirect_paths"] = [{k: v for k, v in p.items() if k != "_paths"} for p in indirect_paths]

    # 组织答案与引用
    parts: list[str] = []
    if primary:
        numbers = [book.edge(e, direction="forward") for e in primary]
        chains = "；".join(
            f"{graph.nodes[e.src].label} —{e.predicate}→ {graph.nodes[e.dst].label} [{n}]"
            for e, n in zip(primary, numbers)
        )
        parts.append(f"已核验记录显示直接关系：{chains}。")
        if reverse:
            rev_nums = [book.edge(e) for e in reverse]
            parts.append("同时存在反向关系："
                         + "；".join(
                             f"{graph.nodes[e.src].label} —{e.predicate}→ {graph.nodes[e.dst].label} [{n}]"
                             for e, n in zip(reverse, rev_nums)) + "。")
    else:
        # 直接核对结论（0 条）+ 反向/间接/候选说明
        notice_text = f"直接关系核对：已核验记录中 {subj_lab} → {obj_lab} 的{pred_text}为 0 条"
        if candidates:
            notice_text += f"；另有 {len(candidates)} 条候选关系待核验"
        notice_no = book.notice(notice_text, predicate="直接关系核对",
                                node=graph.nodes[a], claims={})
        lead = f"已核验记录中未查到 {subj_lab} 直接{pred_text} {obj_lab}（0 条）[{notice_no}]。"
        if reverse:
            rev_nums = [book.edge(e) for e in reverse]
            lead += ("仅查到反向关系："
                     + "；".join(
                         f"{graph.nodes[e.src].label} —{e.predicate}→ {graph.nodes[e.dst].label} [{n}]"
                         for e, n in zip(reverse, rev_nums))
                     + "，方向相反，不能倒读。")
        parts.append(lead)
        if indirect_paths:
            p = indirect_paths[0]["_paths"]
            hop_nums = [book.edge(e, direction=d) for e, d in zip(p["edges"], p["dirs"])]
            chain = f"{graph.nodes[p['ids'][0]].label}"
            for i, (e, n, d) in enumerate(zip(p["edges"], hop_nums, p["dirs"])):
                cur = graph.nodes[p["ids"][i]].label
                nxt = graph.nodes[p["ids"][i + 1]].label
                if e.src == p["ids"][i]:
                    chain += f" —{e.predicate}→ {nxt} [{n}]"
                else:
                    chain += f" ←{e.predicate}— {nxt} [{n}]"
            parts.append(f"已核验事实中只有间接路径：{chain}（{len(p['edges'])} 跳，不构成直接关系）。")
        if candidates:
            cand_nums = [book.candidate_edge(e) for e in candidates]
            parts.append("另有待核验候选直连："
                         + "；".join(
                             f"{graph.nodes[e.src].label} —{e.predicate}→ {graph.nodes[e.dst].label} [{n}]"
                             for e, n in zip(candidates, cand_nums))
                         + "，候选关系不能作为肯定依据。")
        # P0.5.4 图谱缺边但原文明确：允许给出带出处的原文结论，路径标记为未核验
        doc_leads = []
        db = plan.extra.get("_db")
        if not primary and db is not None:
            try:
                from sqlalchemy.orm import Session

                if isinstance(db, Session):
                    from app.adapters import retrieval as _r

                    lead_query = _r.RetrievalQuery(
                        project_id=query.project_id,
                        question=f"{subj_lab} {obj_lab} {pred_text}".strip(),
                        top_k=6, use_graph=False, use_inferred=False,
                        knowledge_domain=getattr(query, "knowledge_domain", None),
                    )
                    hits = _r._keyword_sources(lead_query, db) or []
                    if len(hits) < 3:
                        hits = hits + _r._vector_sources(lead_query)
                    seen_leads = set()
                    for hit in hits:
                        quote = str(hit.quote or "")
                        if subj_lab not in quote or obj_lab not in quote:
                            continue
                        key = (hit.source_document_id, hit.chunk_index, quote[:60])
                        if key in seen_leads:
                            continue
                        seen_leads.add(key)
                        lead_source = hit.model_copy(update={
                            "quote": f"原文提及（图谱未记录直接关系，路径未核验）：{quote[:500]}",
                            "evidence_kind": "document",
                        })
                        book.sources.append(lead_source)
                        doc_leads.append({"doc": hit.doc_file, "chunk": hit.chunk_index,
                                          "citation": len(book.sources)})
                        if len(doc_leads) >= 2:
                            break
            except Exception as exc:  # noqa: BLE001 —— 原文补充失败不影响图谱结论
                logger.warning(f"[grounded] document lead lookup failed: {type(exc).__name__}")
        if doc_leads:
            cites = "".join(f"[{d['citation']}]" for d in doc_leads)
            parts.append(f"另据原文线索（未经图谱路径核验，不能作为已核验直连）：{cites}。")
            claim["document_leads"] = doc_leads
        if not reverse and not indirect_paths and not candidates and not doc_leads:
            parts.append("当前范围内没有其他可说明的间接路径或候选关系。")

    answer = "".join(parts)
    # 拓扑对象（用于前端展示 & 追问继承）
    path_dicts = [p["_paths"] for p in indirect_paths]
    for e in primary:
        path_dicts.append({"ids": (a, b), "edges": (e,)})
    topology = _topology_from_paths(graph, a, path_dicts, mode="pair", partial=budget.partial)
    if topology is None:
        topology = _scope_topology(graph, [a], [b], basis="未查到已核验直接关系", mode="pair",
                                   partial=budget.partial)

    steps = [{"stage": "直接关系核对",
              "what": f"核对 {len(primary)} 条已核验直连 / {len(reverse)} 条反向 / {len(candidates)} 条候选",
              "state": "done", "count": len(primary),
              "refs": list(range(1, len(book.sources) + 1)),
              "sample": f"{subj_lab} → {obj_lab}"}]
    return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                 steps=steps, topology=topology, partial=budget.partial, start=start)


def _execute_reachability(plan: Plan, graph, query, log, start):
    book = SourceBook(graph)
    budget = _new_budget(log)
    a = sorted(plan.anchors[0])[0]
    b = sorted(plan.anchors[1])[0]
    a_lab, b_lab = graph.nodes[a].label, graph.nodes[b].label
    pred_text = plan.predicate or "已核验"
    paths, visited = _bfs_paths(
        graph, {a}, {b}, plan.predicate_ok, "out", plan.max_hops, budget, path_limit=3
    )
    claim = {
        "operation": "reachability", "source": a_lab, "target": b_lab,
        "predicate": plan.predicate, "reachable": bool(paths),
        "max_hops": plan.max_hops, "partial": bool(budget.partial),
        "stop_reason": budget.stop_reason, "excluded_edges": [],
    }
    if paths:
        p = paths[0]
        nums = [book.edge(e, direction=d) for e, d in zip(p["edges"], p["dirs"])]
        chain = f"{a_lab}"
        for i, (e, n) in enumerate(zip(p["edges"], nums)):
            nxt = _labels(graph, [p["ids"][i + 1]])[0]
            chain += (f" —{e.predicate}→ {nxt} [{n}]" if e.src == p["ids"][i]
                      else f" ←{e.predicate}— {nxt} [{n}]")
        claim["hops"] = len(p["edges"])
        claim["edges"] = [_edge_dict(graph, e, d) for e, d in zip(p["edges"], p["dirs"])]
        claim["nodes"] = _labels(graph, p["ids"])
        if book.sources:
            book.sources[0].path_details = [graph.detail(list(p["ids"]), list(p["edges"]))]
        answer = f"可以。沿{pred_text}关系，{a_lab} 到 {b_lab} 的路径为 {len(p['edges'])} 跳：{chain}。"
        steps = [{"stage": "可达性核对", "what": f"沿{pred_text}关系 BFS 命中 {len(paths)} 条最短路径",
                  "state": "done", "count": len(p["edges"]),
                  "refs": list(range(1, len(book.sources) + 1)), "sample": chain[:160]}]
        return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                     steps=steps,
                                     topology=_topology_from_paths(graph, a, paths, mode="pair",
                                                                   partial=budget.partial),
                                     partial=budget.partial, start=start)

    # 未找到：找出被关系类型过滤掉的关键边（例如 同步至 不属于依赖）
    excluded = []
    seen_keys = set()
    for e in graph.up.get(b, ()):
        if budget.partial:
            break
        if plan.predicate_ok(e.predicate):
            continue
        if e.src in visited or e.src == a:
            key = (e.src, e.predicate, e.dst, e.chunk)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            excluded.append(e)
    claim["excluded_edges"] = [_edge_dict(graph, e) for e in excluded]

    if budget.partial:
        notice = f"已核对 {a_lab} → {b_lab}：搜索预算已用完，结果不完整（停止原因：{budget.stop_reason}），不能据此断定不可达。"
        number = book.notice(notice, predicate="路径核对", node=graph.nodes[a])
        claim["citation"] = number
        answer = f"{notice} [{number}]"
        steps = [{"stage": "可达性核对", "what": "搜索中断，结果不完整", "state": "partial",
                  "count": 0, "refs": [number], "sample": notice[:160]}]
        return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                     steps=steps,
                                     topology=_scope_topology(graph, [a], [b],
                                                              basis="搜索预算用完，尚未完成核对",
                                                              mode="pair", partial=True),
                                     partial=True, start=start)

    notice_text = f"沿{pred_text}关系在 {plan.max_hops} 跳范围内未查到 {a_lab} 到 {b_lab} 的路径"
    number = book.notice(notice_text, predicate="路径核对", node=graph.nodes[a], claims={})
    extra = ""
    if excluded:
        ex_parts = []
        for e in excluded[:4]:
            ex_no = book.notice(
                f"{graph.nodes[e.src].label} —{e.predicate}→ {graph.nodes[e.dst].label}"
                f"（关系类型为「{e.predicate}」，不属于{pred_text}）",
                predicate="关系核对", node=graph.nodes[e.src],
            )
            ex_parts.append(f"{graph.nodes[e.src].label} —{e.predicate}→ "
                            f"{graph.nodes[e.dst].label} [{ex_no}]")
        extra = ("已查范围内存在关系：" + "；".join(ex_parts) +
                 f"，该关系不属于{pred_text}，未计入路径。")
    answer = (f"沿{pred_text}关系在 {plan.max_hops} 跳范围内未查到 {a_lab} 到 {b_lab} 的路径 [{number}]。"
              + extra)
    steps = [{"stage": "可达性核对", "what": f"按{pred_text}关系筛选后未命中",
              "state": "done", "count": 0,
              "refs": list(range(1, len(book.sources) + 1)), "sample": notice_text[:160]}]
    return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                 steps=steps,
                                 topology=_scope_topology(graph, [a], [b],
                                                          basis=f"限定范围内未查到符合{pred_text}的路径",
                                                          mode="pair"),
                                 start=start)


def _execute_shortest(plan: Plan, graph, query, log, start):
    book = SourceBook(graph)
    budget = _new_budget(log)
    a = sorted(plan.anchors[0])[0]
    b = sorted(plan.anchors[1])[0]
    a_lab, b_lab = graph.nodes[a].label, graph.nodes[b].label
    pred_text = plan.predicate or "已核验关系"
    paths, _visited = _bfs_paths(
        graph, {a}, {b}, plan.predicate_ok, "out", plan.max_hops, budget, path_limit=4
    )
    claim = {
        "operation": "shortest_path", "source": a_lab, "target": b_lab,
        "predicate": plan.predicate, "hops": None, "max_hops": plan.max_hops,
        "found": bool(paths), "edges": [], "nodes": [],
        "partial": bool(budget.partial), "stop_reason": budget.stop_reason,
        "explicit_hops": plan.explicit_hops,
    }
    if paths:
        first = paths[0]
        nums = []
        for e, d in zip(first["edges"], first["dirs"]):
            nums.append(book.edge(e, direction=d))
        # path_details 挂到首个引用，前端可画路径
        book.sources[0].path_details = [graph.detail(list(first["ids"]), list(first["edges"]))]
        chain = f"{a_lab}"
        for i, (e, n) in enumerate(zip(first["edges"], nums)):
            nxt = _labels(graph, [first["ids"][i + 1]])[0]
            chain += (f" —{e.predicate}→ {nxt} [{n}]" if e.src == first["ids"][i]
                      else f" ←{e.predicate}— {nxt} [{n}]")
        claim["hops"] = len(first["edges"])
        claim["nodes"] = _labels(graph, first["ids"])
        claim["edges"] = [_edge_dict(graph, e, d) for e, d in zip(first["edges"], first["dirs"])]
        claim["paths"] = [
            {"nodes": _labels(graph, p["ids"]),
             "edges": [{"subject": graph.nodes[e.src].label, "predicate": e.predicate,
                        "object": graph.nodes[e.dst].label, "direction": d}
                       for e, d in zip(p["edges"], p["dirs"])],
             "hops": len(p["edges"])}
            for p in paths
        ]
        extra = f"（并列最短路径共 {len(paths)} 条，已按谓词与节点稳定排序）" if len(paths) > 1 else ""
        answer = f"最短已核验{pred_text}路径为 {len(first['edges'])} 跳：{chain}。{extra}"
        steps = [{"stage": "最短路径", "what": f"BFS 最短路径 {len(first['edges'])} 跳（逐边引用）",
                  "state": "done", "count": len(first["edges"]),
                  "refs": list(range(1, len(book.sources) + 1)), "sample": chain[:160]}]
        return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                     steps=steps,
                                     topology=_topology_from_paths(graph, a, paths, mode="pair",
                                                                   partial=budget.partial),
                                     partial=budget.partial, start=start)

    notice_text = (f"在限定 {plan.max_hops} 跳的{pred_text}范围内未查到 {a_lab} 到 {b_lab} 的路径"
                   f"（仅限本次查询范围）")
    if budget.partial:
        notice_text += f"；搜索预算已用完，结果不完整（{budget.stop_reason}）"
    number = book.notice(notice_text, predicate="路径核对", node=graph.nodes[a])
    claim["citation"] = number
    answer = f"{notice_text} [{number}]。"
    steps = [{"stage": "最短路径", "what": f"限定 {plan.max_hops} 跳范围内未命中",
              "state": "partial" if budget.partial else "done", "count": 0,
              "refs": [number], "sample": notice_text[:160]}]
    return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                 steps=steps,
                                 topology=_scope_topology(graph, [a], [b],
                                                          basis=f"限定 {plan.max_hops} 跳范围内未查到路径",
                                                          mode="pair", partial=budget.partial),
                                 partial=budget.partial, start=start)


def _execute_multi_path(plan: Plan, graph, query, log, start):
    book = SourceBook(graph)
    budget = _new_budget(log)
    a = sorted(plan.anchors[0])[0]
    b = sorted(plan.anchors[1])[0]
    a_lab, b_lab = graph.nodes[a].label, graph.nodes[b].label
    pred_text = plan.predicate or "关系"
    paths, truncated, _visited = _simple_paths(
        graph, {a}, {b}, plan.predicate_ok, "out", plan.max_hops, budget, path_limit=8
    )
    claim = {
        "operation": "multi_path", "source": a_lab, "target": b_lab,
        "predicate": plan.predicate, "max_hops": plan.max_hops,
        "found": bool(paths), "truncated": truncated,
        "partial": bool(budget.partial), "stop_reason": budget.stop_reason, "paths": [],
    }
    if not paths:
        notice_text = f"在最多 {plan.max_hops} 跳范围内未查到 {a_lab} 到 {b_lab} 的{pred_text}链"
        if budget.partial:
            notice_text += "（搜索中断，结果不完整）"
        number = book.notice(notice_text, predicate="路径核对", node=graph.nodes[a])
        claim["citation"] = number
        answer = f"{notice_text} [{number}]。"
        steps = [{"stage": "多跳路径", "what": "未命中符合条件的关系链", "state": "done",
                  "count": 0, "refs": [number], "sample": notice_text[:160]}]
        return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                     steps=steps,
                                     topology=_scope_topology(graph, [a], [b],
                                                              basis=f"最多 {plan.max_hops} 跳内未查到{pred_text}链",
                                                              mode="pair", partial=budget.partial),
                                     partial=budget.partial, start=start)

    dependency_only = all(
        re.search(r"依赖|调用", str(e.predicate)) for p in paths for e in p["edges"]
    )
    lines = []
    for idx, p in enumerate(paths, 1):
        nums = [book.edge(e, direction=d) for e, d in zip(p["edges"], p["dirs"])]
        chain = f"{a_lab}"
        for i, (e, n) in enumerate(zip(p["edges"], nums)):
            nxt = _labels(graph, [p["ids"][i + 1]])[0]
            chain += (f" —{e.predicate}→ {nxt} [{n}]" if e.src == p["ids"][i]
                      else f" ←{e.predicate}— {nxt} [{n}]")
        lines.append(f"路径 {idx}（{len(p['edges'])} 跳）：{chain}")
        claim["paths"].append({
            "nodes": _labels(graph, p["ids"]),
            "edges": [{"subject": graph.nodes[e.src].label, "predicate": e.predicate,
                       "object": graph.nodes[e.dst].label, "direction": d,
                       "chunk": e.chunk, "doc": e.doc, "fact_id": e.fact_id,
                       "status": e.status}
                      for e, d in zip(p["edges"], p["dirs"])],
            "hops": len(p["edges"]),
        })
    if book.sources:
        book.sources[0].path_details = [graph.detail(list(paths[0]["ids"]), list(paths[0]["edges"]))]
    tail = ""
    if dependency_only:
        tail = "以上关系链仅由依赖类关系构成，属于潜在影响推断，不代表已发生的事实。"
    if truncated or budget.partial:
        tail += "结果可能未穷尽（存在路径条数上限或搜索预算中断）。"
    answer = f"{a_lab} 到 {b_lab} 的有依据{pred_text}链共 {len(paths)} 条：" + "\n".join(lines) + (
        f"\n{tail}" if tail else "")
    steps = [{"stage": "多跳路径", "what": f"有界简单路径搜索命中 {len(paths)} 条（保留不同谓词/平行边）",
              "state": "done", "count": len(paths),
              "refs": list(range(1, len(book.sources) + 1)), "sample": lines[0][:160]}]
    return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                 steps=steps,
                                 topology=_topology_from_paths(graph, a, paths, mode="pair",
                                                               partial=budget.partial),
                                 partial=budget.partial, start=start)


def _common_neighbors(graph, anchor_ids: list[int], pred_ok, direction: str,
                      budget: SearchBudget, *, allowed_meetings: set[int] | None = None):
    per_anchor: dict[int, dict[int, list[tuple[object, str]]]] = {}
    anchors = set(anchor_ids)
    for anchor in anchor_ids:
        bucket: dict[int, list[tuple[object, str]]] = defaultdict(list)
        if not budget.visit():
            break
        for nxt, e, d in _neighbors(graph, anchor, direction, pred_ok):
            if not budget.edge():
                break
            if nxt in anchors:
                continue
            if allowed_meetings is not None and nxt not in allowed_meetings:
                continue
            bucket[nxt].append((e, d))
        per_anchor[anchor] = bucket
    if not per_anchor:
        return [], False
    common = set.intersection(*(set(b.keys()) for b in per_anchor.values())) if per_anchor else set()
    meetings = []
    for mid in sorted(common, key=lambda i: (graph.nodes[i].label, i))[:100]:
        anchor_edges = {}
        for anchor in anchor_ids:
            label = graph.nodes[anchor].label
            edges = []
            for e, d in per_anchor[anchor][mid]:
                edges.append({
                    "fact_id": e.fact_id, "subject": graph.nodes[e.src].label,
                    "predicate": e.predicate, "object": graph.nodes[e.dst].label,
                    "doc": e.doc, "chunk": e.chunk, "quote": e.quote,
                    "status": e.status, "direction": d,
                })
            anchor_edges[label] = edges
        meetings.append({
            "id": mid, "label": graph.nodes[mid].label, "kind": graph.nodes[mid].kind,
            "anchor_edges": anchor_edges,
        })
    truncated = len(common) > len(meetings)
    return meetings, truncated


def _execute_shared(plan: Plan, graph, query, log, start):
    book = SourceBook(graph)
    budget = _new_budget(log)
    # 实体/类型约束：共同依赖的"对象类型"（如 数据库）
    allowed_meetings = None
    if plan.kinds:
        allowed = set().union(*plan.kinds)
        if allowed:
            allowed_meetings = allowed

    anchors: list[int] = []
    for group in plan.anchors[:4]:
        if len(group) == 1:
            anchors.append(next(iter(group)))
        else:
            break
    if len(anchors) < 2:
        return _shared_fallback(plan, graph, query, log, book, start)

    meetings, truncated = _common_neighbors(
        graph, anchors, plan.predicate_ok, plan.direction, budget,
        allowed_meetings=allowed_meetings,
    )
    anchor_labels = [graph.nodes[i].label for i in anchors]
    pred_text = plan.predicate or "关系"
    claim = {
        "operation": "shared_direct",
        "anchors": anchor_labels,
        "direction": plan.direction,
        "predicate": plan.predicate,
        "meetings": meetings,
        "meetings_total": len(meetings),
        "truncated": truncated,
        "partial": bool(budget.partial),
        "stop_reason": budget.stop_reason,
    }
    if not meetings:
        notice_text = (f"已核对：在已核验的{pred_text}记录中，未查到 "
                       f"{'、'.join(anchor_labels)} 共同直接{pred_text}的对象")
        if budget.partial:
            notice_text += "（搜索预算已用完，结果不完整）"
        number = book.notice(notice_text, predicate="共享关系核对",
                             node=graph.nodes[anchors[0]])
        claim["citation"] = number
        answer = f"{notice_text} [{number}]。"
        steps = [{"stage": "共同资源", "what": "集合交集为空", "state": "done",
                  "count": 0, "refs": [number], "sample": notice_text[:160]}]
        return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                     steps=steps,
                                     topology=_scope_topology(graph, anchors, anchors[1:],
                                                              basis=f"未查到共同{pred_text}的对象",
                                                              partial=budget.partial),
                                     partial=budget.partial, start=start)

    rendered = []
    refs_used: list[int] = []
    for meeting in meetings[:20]:
        mid = meeting["id"]
        parts = []
        for anchor, anchor_label in zip(anchors, anchor_labels):
            edges = [e for e in (graph.down.get(anchor, ()) if plan.direction == "out"
                                 else graph.up.get(anchor, ()))
                     if (e.dst == mid if plan.direction == "out" else e.src == mid)
                     and plan.predicate_ok(e.predicate)]
            edges = sorted(edges, key=lambda e: (str(e.predicate), e.chunk if isinstance(e.chunk, int) else -1))
            # 去重平行边保留全部有效边
            nums = []
            for e in edges:
                nums.append(book.edge(e, direction="forward" if e.src == anchor else "reverse"))
            refs_used.extend(nums)
            parts.append(f"{anchor_label} —{edges[0].predicate if edges else pred_text}→ "
                         f"{meeting['label']} "
                         + "".join(f"[{n}]" for n in nums))
        rendered.append(f"- {meeting['label']}（{meeting['kind']}）：" + "；".join(parts))
    body = "\n".join(rendered)
    extra = ""
    if truncated or budget.partial:
        extra = "（结果可能未穷尽：路径条数/搜索预算已截断）"
    answer = (f"按已核验的{pred_text}记录计算集合交集，"
              f"{'、'.join(anchor_labels)} 共同直接{pred_text}的对象共 {len(meetings)} 个{extra}：\n{body}")
    steps = [{"stage": "共同资源",
              "what": f"对 {len(anchors)} 个锚点分别取合格邻居后求交集，命中 {len(meetings)} 个",
              "state": "done", "count": len(meetings),
              "refs": sorted(set(refs_used)) or list(range(1, len(book.sources) + 1)),
              "sample": meetings[0]["label"] if meetings else ""}]
    return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                 steps=steps,
                                 topology=_shared_topology(graph, anchors, meetings,
                                                           plan.predicate_ok, plan.direction,
                                                           partial=budget.partial),
                                 partial=budget.partial, start=start)


def _shared_fallback(plan: Plan, graph, query, log, book: SourceBook, start):
    """多跳共享/单锚点枚举复用既有 shared_paths 结论，但仍以确定性模板输出。"""
    from app.adapters.retrieval import QAResult

    log.pop("_budget_obj", None)
    log.setdefault("stage_ms", {})
    log.setdefault("channels", [])
    log.setdefault("entities_hit", [])
    log.setdefault("evidence_ids", [])
    log.setdefault("embedding_requests", 0)
    log.setdefault("generations", 0)
    max_hops = min(plan.max_hops, 8)
    try:
        refs = graph.sources(
            plan.question, max_hops,
            include_candidates=getattr(query, "include_candidates", True),
            use_inferred=False,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[grounded] shared fallback failed: {type(exc).__name__}")
        refs = []
    shared = next((r for r in refs if isinstance(r.verified_claims, dict)
                   and r.verified_claims.get("operation") == "shared_meeting"), None)
    if shared is not None:
        claims = dict(shared.verified_claims)
        claims["operation"] = "shared"
        sources = list(refs)
        sources[0].verified_claims = claims
        if not any(s.topology and s.topology.get("routes") for s in sources):
            known = [next(iter(g)) for g in plan.anchors if len(g) == 1 and next(iter(g)) in graph.nodes]
            topo = _scope_topology(graph, known, known[1:], basis="已核验共享路径（拓扑明细见路径证据）")
            if topo:
                sources[0].topology = topo
        groups = claims.get("groups") or []
        lines = []
        for g in groups[:20]:
            meetings = "、".join(g.get("meetings") or [])
            peers = "、".join((g.get("peers") or [])[:20])
            lines.append(f"- 共同对象：{meetings}；相关对象：{peers}（{g.get('basis') or ''}）")
        answer = (f"共 {claims.get('groups_total', len(groups))} 组资源匹配，按已核验路径去重：\n"
                  + "\n".join(lines) + " [1]")
        claim = claims
        refs_used = [1]
        trace = [{"stage": "共享关系", "what": "多跳共享路径/共同资源",
                  "state": "done", "count": len(groups), "refs": refs_used,
                  "sample": (lines[0] if lines else "")[:160]}]
        log["channels"] = ["graph_paths"]
        log["generations"] = 0
        elapsed = int((time.monotonic() - start) * 1000)
        log["stage_ms"]["total"] = elapsed
        return QAResult(answer=answer, sources=sources,
                        reasoning_path=[f"{t['stage']} · {t['what']}" for t in trace],
                        retrieval_trace=trace, confidence=0.8 if not claims.get("partial") else 0.55,
                        latency_ms=elapsed, retrieval_log=log)
    # 空状态：明确说明核验范围
    from app.adapters.retrieval import RetrievedSource

    text = ""
    if refs:
        text = str(refs[0].quote or "")
    if not text:
        text = "已核对：当前可见资料未记录符合条件的共享关系（范围限于本项目已入库且有原文证据的事实）"
    notice = RetrievedSource(
        doc_file=(refs[0].doc_file if refs else ""),
        quote=text, ref_type="graph_node", evidence_kind="fact",
        predicate="共享关系核对", score=0.6,
        verified_claims={"operation": "shared_direct", "anchors": [],
                         "meetings": [], "meetings_total": 0, "partial": False},
    )
    sources = [notice] + [r for r in refs if r is not notice]
    known = [next(iter(g)) for g in plan.anchors if len(g) == 1 and next(iter(g)) in graph.nodes]
    topo = _scope_topology(graph, known, known[1:], basis="未查到符合条件的关系")
    if topo:
        sources[0].topology = topo
    answer = text + " [1]"
    elapsed = int((time.monotonic() - start) * 1000)
    log["stage_ms"]["total"] = elapsed
    log["generations"] = 0
    trace = [{"stage": "共享关系", "what": "未命中共同对象（已核对范围）", "state": "done",
              "count": 0, "refs": [1], "sample": text[:160]}]
    return QAResult(answer=answer, sources=sources,
                    reasoning_path=[f"{t['stage']} · {t['what']}" for t in trace],
                    retrieval_trace=trace, confidence=0.5, latency_ms=elapsed, retrieval_log=log)


def _execute_impact(plan: Plan, graph, query, log, start):
    from app.adapters import connectivity

    book = SourceBook(graph)
    budget = _new_budget(log)
    anchor = sorted(plan.anchors[0])[0]
    anchor_label = graph.nodes[anchor].label
    depths, chains, cycles, partial = _reachable(
        graph, anchor, plan.predicate_ok, plan.direction, plan.max_hops, budget
    )
    direction_label = "upstream" if plan.direction == "in" else "downstream"
    direct_ids = sorted([i for i, d in depths.items() if d == 1],
                        key=lambda i: (graph.nodes[i].label, i))
    indirect_ids = sorted([i for i, d in depths.items() if d > 1],
                          key=lambda i: (depths[i], graph.nodes[i].label, i))
    claim = {
        "operation": "impact_scope",
        "anchor": anchor_label,
        "direction": direction_label,
        "predicate": plan.predicate,
        "depth": plan.max_hops,
        "direct": _labels(graph, direct_ids),
        "indirect": _labels(graph, indirect_ids),
        "layers": [],
        "partial": bool(partial),
        "stop_reason": budget.stop_reason,
        "nodes_total": None if partial else len(depths),
        "cycles": [_labels(graph, c) for c in cycles],
    }

    # 引用与拓扑
    topo = connectivity.Topology(graph, anchor, "peers")
    rendered_nums: dict[int, int] = {}
    for node_id in direct_ids + indirect_ids:
        chain = chains[node_id]
        ids = list(chain["ids"])
        edges = list(chain["edges"])
        dirs = list(chain["dirs"])
        nums = []
        for e, d in zip(edges, dirs):
            key = (e.src, e.predicate, e.dst, e.chunk, e.fact_id)
            if key not in rendered_nums:
                rendered_nums[key] = book.edge(e, direction=d)
            nums.append(rendered_nums[key])
        claim["layers"].append({
            "id": node_id, "label": graph.nodes[node_id].label,
            "kind": graph.nodes[node_id].kind, "depth": depths[node_id],
            "edges": [{"subject": graph.nodes[e.src].label, "predicate": e.predicate,
                       "object": graph.nodes[e.dst].label, "direction": d,
                       "chunk": e.chunk, "doc": e.doc, "fact_id": e.fact_id}
                      for e, d in zip(edges, dirs)],
            "refs": nums,
        })
        try:
            topo.add(tuple(ids), tuple(edges), "direct" if depths[node_id] == 1 else "chain")
        except Exception:  # noqa: BLE001
            pass
    topo.partial = bool(partial)
    topology = topo.payload() or _scope_topology(
        graph, [anchor], [], basis="当前范围内未查到影响对象",
        mode="peers", partial=bool(partial),
    )

    if partial:
        lead = (f"搜索预算已用完（{budget.stop_reason}），结果不完整，以下仅列已核查到的部分，"
                f"不能当作完整影响范围或否定结论。")
    else:
        lead = ""

    if not depths:
        notice_text = (f"基于已核验的{pred_text(plan)}关系，在最多 {plan.max_hops} 跳范围内"
                       f"未查到{anchor_label} {'上游' if plan.direction == 'in' else '下游'}对象"
                       f"（潜在影响：无已记录对象）")
        number = book.notice(notice_text, predicate="影响范围", node=graph.nodes[anchor])
        claim["citation"] = number
        answer = (lead + " " if lead else "") + f"{notice_text} [{number}]。"
        steps = [{"stage": "影响范围", "what": "反向/正向遍历未命中", "state": "done",
                  "count": 0, "refs": [number], "sample": notice_text[:160]}]
        return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                     steps=steps, topology=topology, partial=partial, start=start)

    def _labels_with_refs(node_ids):
        out = []
        for i in node_ids:
            layer = next((l for l in claim["layers"] if l["id"] == i), None)
            refs = layer["refs"] if layer else []
            cite = "".join(f"[{n}]" for n in refs[-1:])
            out.append(f"{graph.nodes[i].label}{cite}")
        return "、".join(out)

    hop_word = "潜在影响" if plan.direction == "in" else "可能影响"
    parts = []
    if lead:
        parts.append(lead)
    parts.append(f"基于已核验关系的{hop_word}（不代表实际故障）：")
    if direct_nums := _labels_with_refs(direct_ids):
        parts.append(f"1 跳：{direct_nums}；")
    if indirect_nums := _labels_with_refs(indirect_ids):
        parts.append(f"2 跳及以上：{indirect_nums}；")
    parts.append(f"共覆盖 {len(depths)} 个对象，深度上限 {plan.max_hops} 跳。")
    answer = "".join(parts)
    steps = [{"stage": "影响范围",
              "what": f"按{'反向' if plan.direction == 'in' else '正向'}遍历 {plan.max_hops} 跳并分层去重",
              "state": "partial" if partial else "done", "count": len(depths),
              "refs": sorted(set(n for l in claim["layers"] for n in l["refs"])),
              "sample": f"1 跳 {len(direct_ids)} 个 / 2 跳 {len(indirect_ids)} 个"}]
    return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                 steps=steps, topology=topology, partial=bool(partial), start=start)


def pred_text(plan: Plan) -> str:
    return plan.predicate or "关系"


def _execute_transitive(plan: Plan, graph, query, log, start):
    book = SourceBook(graph)
    budget = _new_budget(log)
    anchor = sorted(plan.anchors[0])[0]
    anchor_label = graph.nodes[anchor].label
    depths, chains, cycles, partial = _reachable(
        graph, anchor, plan.predicate_ok, "out", plan.max_hops, budget
    )
    deps = [{"id": i, "label": graph.nodes[i].label, "kind": graph.nodes[i].kind,
             "depth": depths[i]} for i in sorted(depths, key=lambda i: (depths[i], graph.nodes[i].label, i))]
    claim = {
        "operation": "transitive_dependencies",
        "anchor": anchor_label,
        "predicate": plan.predicate,
        "max_hops": plan.max_hops,
        "dependencies": deps,
        "cycles": [_labels(graph, c) for c in cycles],
        "partial": bool(partial),
        "stop_reason": budget.stop_reason,
    }
    if not deps:
        notice_text = (f"沿{pred_text(plan)}关系在 {plan.max_hops} 跳范围内未查到 "
                       f"{anchor_label} 的传递依赖")
        number = book.notice(notice_text, predicate="传递依赖", node=graph.nodes[anchor])
        claim["citation"] = number
        answer = f"{notice_text} [{number}]。"
        steps = [{"stage": "传递依赖", "what": "未命中", "state": "done", "count": 0,
                  "refs": [number], "sample": notice_text[:160]}]
        return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                     steps=steps,
                                     topology=_topology_from_paths(graph, anchor, [], mode="peers")
                                     or _scope_topology(graph, [anchor], [],
                                                        basis=f"未查到{pred_text(plan)}传递依赖",
                                                        mode="peers", partial=partial),
                                     partial=partial, start=start)

    chain_list = [chains[i] for i in sorted(depths, key=lambda i: (depths[i], graph.nodes[i].label, i))]
    topology = _topology_from_paths(graph, anchor, chain_list, mode="peers",
                                    partial=partial) or _scope_topology(
        graph, [anchor], [], basis=f"未查到{pred_text(plan)}传递依赖",
        mode="peers", partial=partial,
    )
    rendered = []
    for item in deps:
        chain = chains[item["id"]]
        nums = [book.edge(e, direction=d) for e, d in zip(chain["edges"], chain["dirs"])]
        rendered.append(f"{item['label']}（{item['depth']} 跳）"
                        + "".join(f"[{n}]" for n in nums[-1:]))
    text = (f"{anchor_label} 的传递依赖（沿{pred_text(plan)}关系，{len(deps)} 个）："
            + "、".join(rendered) + "。起点不计入，环路不重复计数")
    if cycles:
        cycle_text = "；".join("→".join(_labels(graph, c)) for c in cycles[:3])
        text += f"（已排除环路：{cycle_text}）"
    if partial:
        text += f"；搜索预算中断，结果不完整（{budget.stop_reason}）"
    text += "。"
    steps = [{"stage": "传递依赖", "what": "BFS 传递闭包（排除起点与环路）",
              "state": "partial" if partial else "done", "count": len(deps),
              "refs": list(range(1, len(book.sources) + 1)),
              "sample": rendered[0][:160]}]
    return _finish_deterministic(plan, graph, query, log, book, claim, text,
                                 steps=steps, topology=topology, partial=partial, start=start)


def _execute_followup(plan: Plan, graph, query, log, start):
    book = SourceBook(graph)
    scope = plan.previous
    scope_ids = [item["id"] for item in scope]
    filter_ids = [i for group in plan.anchors for i in group]
    if not filter_ids:
        return None
    filter_id = sorted(filter_ids)[0]
    filter_label = graph.nodes[filter_id].label
    # 方向：由X负责 / 归X / 属于X → 候选指向 X；X负责的 → X 指向候选
    q = plan.question
    reverse = bool(re.search(rf"(?:由|归|属于|隶属|被)\s*{re.escape(filter_label)}", q)) or bool(
        re.search(rf"(?:由|归|属于|隶属|被).{{0,6}}{re.escape(filter_label)}", q)
    )
    forward = bool(re.search(rf"{re.escape(filter_label)}\s*(?:负责|管理|管辖|下辖|包含)", q))
    if not reverse and not forward:
        reverse = True
    matched = []
    matched_edges: dict[int, object] = {}
    for item in scope:
        cid = item["id"]
        if cid == filter_id or cid not in graph.nodes:
            continue
        edges = []
        if reverse:
            edges.extend(_edges_between(graph, cid, filter_id, plan.predicate_ok))
        if forward:
            edges.extend(_edges_between(graph, filter_id, cid, plan.predicate_ok))
        if not edges and not plan.predicate:
            # 同义关系（负责/管理/归属…）：任何已核验连接均作为依据
            edges = _edges_between(graph, cid, filter_id, lambda p: True) + \
                _edges_between(graph, filter_id, cid, lambda p: True)
        if edges:
            matched_edges[cid] = edges[0]
            matched.append({"id": cid, "label": graph.nodes[cid].label, "kind": graph.nodes[cid].kind,
                            "edge": _edge_dict(graph, edges[0])})
            book.edge(edges[0])
    claim = {
        "operation": "followup_filter",
        "scope_size": len(scope),
        "source_scope": [item["label"] for item in scope],
        "filter_entity": filter_label,
        "matched": matched,
        "total": len(matched),
        "partial": False,
    }
    if matched:
        citations = "".join(f"[{i}]" for i in range(1, len(book.sources) + 1))
        names = "、".join(f"{m['label']}[{idx}]" for idx, m in enumerate(matched, 1))
        answer = (f"上述 {len(scope)} 个已核验对象中，与{filter_label}相关的共 {len(matched)} 个："
                  f"{names}{citations}。")
    else:
        text = f"上述 {len(scope)} 个已核验对象中，未查到与{filter_label}相关的对象。"
        number = book.notice(text, predicate="追问筛选", node=graph.nodes[filter_id])
        claim["citation"] = number
        answer = f"{text} [{number}]"
    follow_paths = [{"ids": (filter_id, cid), "edges": (edge,)}
                    for cid, edge in matched_edges.items()]
    topology = _topology_from_paths(graph, filter_id, follow_paths, mode="peers") or _scope_topology(
        graph, [filter_id], [m["id"] for m in matched] or [],
        basis=f"按「{filter_label}」条件筛选上轮结果", mode="peers",
    )
    steps = [{"stage": "追问筛选",
              "what": f"继承上轮 {len(scope)} 个已核验实体并按「{filter_label}」条件重查",
              "state": "done", "count": len(matched),
              "refs": list(range(1, len(book.sources) + 1)),
              "sample": "、".join(m["label"] for m in matched[:8])}]
    return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                 steps=steps, topology=topology, start=start)


def _execute_relation_lookup(plan: Plan, graph, query, log, start):
    book = SourceBook(graph)
    budget = _new_budget(log)
    anchor = sorted(plan.anchors[0])[0]
    anchor_label = graph.nodes[anchor].label
    rows = []
    if budget.visit():
        for nxt, edge, d in _neighbors(graph, anchor, plan.direction, plan.predicate_ok):
            if not budget.edge():
                break
            rows.append((nxt, edge, d))
    pred = plan.predicate or "关系"
    claim = {
        "operation": "relation_lookup", "anchor": anchor_label,
        "direction": plan.direction, "predicate": plan.predicate,
        "found": bool(rows), "relations": [],
        "partial": bool(budget.partial), "stop_reason": budget.stop_reason,
    }
    if not rows:
        notice_text = (f"已核对：未查到 {anchor_label} "
                       f"{'被依赖/指向关系' if plan.direction == 'in' else pred + '关系'}")
        number = book.notice(notice_text, predicate="关系核对", node=graph.nodes[anchor])
        claim["citation"] = number
        answer = f"{notice_text} [{number}]。"
        steps = [{"stage": "关系列举", "what": "未命中", "state": "done", "count": 0,
                  "refs": [number], "sample": notice_text[:160]}]
        return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                     steps=steps,
                                     topology=_scope_topology(graph, [anchor], [],
                                                              basis=f"未查到{pred}关系",
                                                              mode="peers", partial=budget.partial),
                                     partial=budget.partial, start=start)
    lookup_paths = [{"ids": (anchor, nxt), "edges": (edge,)} for nxt, edge, _d in rows]
    topology = _topology_from_paths(graph, anchor, lookup_paths, mode="peers",
                                    partial=budget.partial) or _scope_topology(
        graph, [anchor], [nxt for nxt, _e, _d in rows], basis=f"检索到的{pred}对象",
        mode="peers", partial=budget.partial,
    )
    parts = []
    for nxt, edge, d in rows[:50]:
        number = book.edge(edge, direction=d)
        claim["relations"].append(_edge_dict(graph, edge, d))
        if d == "forward":
            parts.append(f"{graph.nodes[edge.src].label} —{edge.predicate}→ "
                         f"{graph.nodes[edge.dst].label} [{number}]")
        else:
            parts.append(f"{graph.nodes[edge.dst].label} ←{edge.predicate}— "
                         f"{graph.nodes[edge.src].label} [{number}]")
    ask = "依赖的对象" if plan.direction == "out" else "被依赖"
    answer = f"{anchor_label} {ask}（{len(rows)} 条）：" + "；".join(parts) + "。"
    if budget.partial:
        answer += "（搜索预算中断，结果不完整）"
    steps = [{"stage": "关系列举", "what": f"一跳{pred}关系核对", "state": "done",
              "count": len(rows), "refs": list(range(1, len(book.sources) + 1)),
              "sample": parts[0][:160]}]
    return _finish_deterministic(plan, graph, query, log, book, claim, answer,
                                 steps=steps, topology=topology, partial=budget.partial, start=start)


# ── 主入口 ──────────────────────────────────────────────────────────────────


def _prepare_plan(query, graph) -> Plan | None:
    plan = build_plan(query.question, graph, query)
    if plan is None:
        return None
    # 实体消歧
    narrowed_groups: list[set[int]] = []
    ambiguous: list[dict] = []
    for group in plan.anchors:
        chosen, candidates = _narrow_anchor(graph, group, query.question)
        if candidates:
            ambiguous = candidates
            narrowed_groups.append(chosen)
        else:
            narrowed_groups.append(chosen)
    plan.anchors = narrowed_groups
    if ambiguous:
        plan.ambiguous = ambiguous
        plan.extra["clarify_id"] = sorted(plan.anchors[0])[0] if plan.anchors else ambiguous[0]["id"]
        return plan
    if plan.kind != "followup_filter":
        plan.unresolved = _unresolved_tokens(query.question, graph, plan.anchors)
        if plan.unresolved:
            return plan
    return plan


def _new_log() -> dict:
    return {
        "mode": "grounded", "qa_mode": "grounded", "channels": [], "generations": 0,
        "entities_hit": [], "evidence_ids": [], "degradation": None,
        "stage_ms": {}, "budget": {}, "embedding_requests": 0,
    }


def _plan_handlers() -> dict:
    return {
        "direct_relation": _execute_direct,
        "reachability": _execute_reachability,
        "shortest_path": _execute_shortest,
        "multi_path": _execute_multi_path,
        "shared": _execute_shared,
        "impact": _execute_impact,
        "transitive": _execute_transitive,
        "followup_filter": _execute_followup,
        "relation_lookup": _execute_relation_lookup,
    }


def _deterministic_answer(query, db, log: dict, start: float):
    """尝试用确定性计划回答；不适用时返回 None（走检索 + 最多一次生成）。"""
    graph = None
    if db is not None and query.use_graph:
        try:
            graph = graph_paths.project_path_index(db, query)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[grounded] path index unavailable: {type(exc).__name__}")
            log["degradation"] = "graph_index_error"
    if graph is None or not getattr(graph, "nodes", None):
        return None
    parse_start = time.monotonic()
    plan = _prepare_plan(query, graph)
    log["stage_ms"]["parse"] = int((time.monotonic() - parse_start) * 1000)
    if plan is None:
        return None
    log["plan"] = plan.kind
    plan.extra["_db"] = db
    log["entities_hit"] = [
        {"id": i, "label": graph.nodes[i].label, "kind": graph.nodes[i].kind}
        for group in plan.anchors for i in sorted(group) if i in graph.nodes
    ][:16]
    if plan.unresolved:
        return _unresolved_result(plan, graph, query, log, start)
    if plan.ambiguous:
        return _clarification_result(plan, graph, query, log, plan.extra.get("clarify_id", 0), start)
    handler = _plan_handlers().get(plan.kind)
    if handler is None:
        return None
    return handler(plan, graph, query, log, start)


def answer(query, db, llm=None, *, system_prompt: str | None = None,
           temperature: float | None = None):
    """Grounded 同步入口：确定性计划优先，否则检索 + 最多一次生成。"""
    from app.adapters import retrieval as _r

    start = time.monotonic()
    log = _new_log()
    result = _deterministic_answer(query, db, log, start)
    if result is not None:
        return result
    return _r._grounded_fallback(query, db, llm, system_prompt=system_prompt,
                                 temperature=temperature, base_log=log)


def deterministic_sources(query, db) -> tuple[list | None, dict | None]:
    """供 retrieve_structured/MCP 复用同口径证据（零生成）。返回 (sources, log) 或 (None, None)。"""
    if db is None or not query.use_graph:
        return None, None
    try:
        graph = graph_paths.project_path_index(db, query)
    except Exception:  # noqa: BLE001
        return None, None
    if graph is None or not getattr(graph, "nodes", None):
        return None, None
    plan = _prepare_plan(query, graph)
    if plan is None or plan.unresolved or plan.ambiguous:
        return None, None
    handlers = {
        "direct_relation": _execute_direct,
        "reachability": _execute_reachability,
        "shortest_path": _execute_shortest,
        "multi_path": _execute_multi_path,
        "shared": _execute_shared,
        "impact": _execute_impact,
        "transitive": _execute_transitive,
        "followup_filter": _execute_followup,
        "relation_lookup": _execute_relation_lookup,
    }
    handler = handlers.get(plan.kind)
    if handler is None:
        return None, None
    log = _new_log()
    log["plan"] = plan.kind
    result = handler(plan, graph, query, log, time.monotonic())
    if result is None:
        return None, None
    return result.sources, result.retrieval_log


def iter_answer(query, db, llm=None):
    """Grounded 流式入口：先推送进度/引用，结论校验后再发 token（meta→trace→[sources]→token→done）。"""
    from app.adapters import retrieval as _r

    start = time.monotonic()
    log = _new_log()
    result = _deterministic_answer(query, db, log, start)
    if result is None:
        # 非确定性题：先检索并推送进度，事实结论经校验后再发送，避免先显示错误答案
        t_retrieve = time.monotonic()
        prefetched = _r.retrieve(query, db=db, path_only=True) if db is not None else _r.retrieve(query, db=db)
        log["stage_ms"]["retrieve"] = int((time.monotonic() - t_retrieve) * 1000)
        log["channels"] = list(dict.fromkeys(log.get("channels", []) + _r._channels_of(prefetched)))
        attach_evidence_topology(query, db, prefetched)
        early_trace = _r._retrieval_trace(prefetched, query.question, generated=False)
        early_trace.append({
            "stage": "证据整理", "what": "已检索证据，正在生成并校验结论", "state": "running",
            "count": len(prefetched), "refs": list(range(1, len(prefetched) + 1)), "sample": "",
        })
        yield "meta", {"source_count": len(prefetched)}
        yield "trace", early_trace
        if any(s.topology for s in prefetched):
            yield "sources", prefetched
        result = _r._grounded_fallback(query, db, llm, base_log=log, prefetched_sources=prefetched)
        if result.answer:
            yield "token", result.answer
        yield "done", result
        return
    yield "meta", {"source_count": len(result.sources)}
    trace = result.retrieval_trace or []
    yield "trace", trace
    if any(s.topology for s in result.sources):
        yield "sources", result.sources
    if result.answer:
        yield "token", result.answer
    yield "done", result
