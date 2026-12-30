"""Deterministic inference engine over a fixed graph snapshot.

The engine never writes derived edges into the source graph. Every derived fact has
a proof DAG that resolves back to source facts and rule evidence. Structural paths,
shared targets and upstream reachability are kept separate from rule derivations.
"""
from __future__ import annotations

import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from app.services.reasoning_v2.rules import (
    RuleV2, SchemaContext, build_schema_context, prepare_rules,
)


class Cancelled(Exception):
    pass


@dataclass(frozen=True)
class Node:
    id: int
    label: str
    kind: str
    props: dict = field(default_factory=dict)
    ontology_class: str = ""


@dataclass(frozen=True)
class Fact:
    id: int
    src: int
    predicate: str
    dst: int
    doc: int | None = None
    chunk: int | None = None
    quote: str = ""
    raw_id: int | None = None
    status: str = "approved"
    parts: tuple = field(default_factory=tuple)

    @property
    def key(self) -> tuple[int, str, int]:
        return (self.src, self.predicate, self.dst)


@dataclass
class GraphSnapshot:
    nodes: dict[int, Node]
    facts: list[Fact]
    filenames: dict[int, str] = field(default_factory=dict)
    generation: str = ""
    snapshot: str = ""
    path_templates: list = field(default_factory=list)

    def fact_map(self) -> dict[int, Fact]:
        return {f.id: f for f in self.facts}


@dataclass
class Limits:
    max_facts: int = 250_000
    max_derived: int = 10_000
    max_entries: int = 150_000
    max_work: int = 120_000
    max_structure_work: int = 2_000_000
    max_depth: int = 128
    deadline: float | None = None
    cancel: Callable[[], None] | None = None


class _Budget(Exception):
    pass


def scoped_index(index, anchors, rules, deadline, cancel):
    """Exact neighbourhood for finite chains. Recursive plans use their connected component."""
    from types import SimpleNamespace
    predicates = set()
    radius = 0
    recursive = False
    heads = set()
    for rule in rules:
        if rule.kind == "implication":
            steps = [s["p"] for s in rule.body if isinstance(s, dict) and s.get("p")]
            predicates.update(steps)
            heads.add((rule.head or {}).get("p"))
            radius += len(steps)
        elif rule.kind in ("symmetric", "transitive", "inverse", "subproperty"):
            predicates.update([rule.meta.get("predicate"), rule.meta.get("child"), rule.meta.get("parent")])
            predicates.update(rule.meta.get("predicates") or ())
            recursive = True
    recursive |= bool(heads & predicates)
    seen, frontier = set(anchors), set(anchors)
    down = defaultdict(list)
    visited, scanned = set(), 0
    while frontier and (recursive or radius > 0):
        radius -= 1
        following = set()
        for nid in frontier:
            for links in (index.down.get(nid, ()), index.up.get(nid, ())):
                for edge in links:
                    scanned += 1
                    if scanned % 512 == 0:
                        cancel()
                        if time.monotonic() >= deadline:
                            raise TimeoutError("局部推理预算已用尽")
                    if edge.predicate not in predicates or id(edge) in visited or not edge.verified:
                        continue
                    visited.add(id(edge))
                    down[edge.src].append(edge)
                    following.update((edge.src, edge.dst))
        frontier = following - seen
        seen.update(frontier)
    return SimpleNamespace(nodes={i: index.nodes[i] for i in seen if i in index.nodes},
                           down=down, filenames=index.filenames)


def from_path_index(index: Any, *, snapshot: str = "", generation: str = "") -> GraphSnapshot:
    nodes: dict[int, Node] = {}
    for i, v in index.nodes.items():
        props = dict(getattr(v, "props", {}) or {})
        nodes[i] = Node(id=i, label=str(getattr(v, "label", "") or i),
                        kind=str(getattr(v, "kind", "") or ""),
                        props=props, ontology_class=str(getattr(v, "ontology_class", "") or ""))
    raw_edges = []
    seen = set()
    for src, edges in getattr(index, "down", {}).items():
        for e in edges:
            if not getattr(e, "verified", True):
                continue
            if str(getattr(e, "status", "auto")) not in ("auto", "approved"):
                continue
            key = (e.src, e.predicate, e.dst)
            if e.src == e.dst or key in seen or e.src not in nodes or e.dst not in nodes:
                continue
            seen.add(key)
            raw_edges.append(e)
    raw_edges.sort(key=lambda e: (e.src, e.predicate, e.dst, getattr(e, "fact_id", 0) or 0))
    filenames = dict(getattr(index, "filenames", {}) or {})
    facts = []
    for idx, e in enumerate(raw_edges, 1):
        facts.append(Fact(
            id=idx, src=e.src, predicate=e.predicate, dst=e.dst,
            doc=getattr(e, "doc", None) or nodes[e.src].props.get("_doc_id"),
            chunk=getattr(e, "chunk", None),
            quote=str(getattr(e, "quote", "") or "")[:500],
            raw_id=getattr(e, "fact_id", None),
            status=str(getattr(e, "status", "approved") or "approved"),
            parts=tuple(getattr(e, "extra_chunks", ()) or ()),
        ))
    templates = getattr(index, "path_templates", None)
    return GraphSnapshot(nodes=nodes, facts=facts, filenames=filenames,
                         generation=generation, snapshot=snapshot,
                         path_templates=list(templates) if isinstance(templates, list) else [])


def from_graph_data(graph_data: dict, *, snapshot: str = "") -> GraphSnapshot:
    """Build from project.graph_data (tests and isolated snapshots)."""
    gd = graph_data if isinstance(graph_data, dict) else {}
    raw_nodes = gd.get("nodes") or []
    id_map: dict[str, int] = {}
    nodes: dict[int, Node] = {}
    for idx, item in enumerate(raw_nodes, 1):
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        if raw_id is None:
            raw_id = f"n{idx}"
        if str(raw_id) in id_map:
            continue
        nid = idx
        id_map[str(raw_id)] = nid
        data = item.get("data") if isinstance(item.get("data"), dict) else item
        if (data.get("archived") or data.get("deleted") or data.get("is_class_node")
                or data.get("type") in ("Class", "owl:Class")
                or data.get("status") in ("merged", "rejected", "pending_review")):
            continue
        props = dict(data.get("properties") or data.get("props") or {})
        for k, v in data.items():
            if k not in ("properties", "props", "label", "type", "axioms"):
                props.setdefault(k, v)
        kind = str(data.get("class_label") or data.get("category") or data.get("kind") or
                   data.get("type") or "对象")
        label = str(data.get("label") or data.get("name") or raw_id)
        nodes[nid] = Node(id=nid, label=label, kind=kind, props=props,
                          ontology_class=str(data.get("ontology_class") or data.get("class_label") or ""))
    facts: list[Fact] = []
    seen: set[tuple[int, str, int]] = set()
    filenames: dict[int, str] = {}
    for idx, edge in enumerate(gd.get("edges") or [], 1):
        if not isinstance(edge, dict):
            continue
        data = edge.get("data") if isinstance(edge.get("data"), dict) else edge
        if (data.get("inferred") or data.get("archived") or data.get("deleted")
                or data.get("is_class_edge") or data.get("type") in ("Type", "rdf:type", "SubClassOf")):
            continue
        if data.get("status") not in (None, "auto", "approved"):
            continue
        src = id_map.get(str(edge.get("source")))
        dst = id_map.get(str(edge.get("target")))
        pred = str(data.get("relation") or data.get("predicate") or edge.get("label") or "")
        if pred.casefold().replace("_", "") in ("instanceof", "rdf:type", "subclassof", "rdfs:subclassof"):
            continue
        if not (src and dst and pred) or src == dst or src not in nodes or dst not in nodes:
            continue
        if (src, pred, dst) in seen:
            continue
        seen.add((src, pred, dst))
        doc = data.get("doc") or data.get("document_id")
        if doc is not None:
            try:
                doc = int(doc)
            except (TypeError, ValueError):
                doc = None
        chunk = data.get("chunk")
        if chunk is not None:
            try:
                chunk = int(chunk)
            except (TypeError, ValueError):
                chunk = None
        raw_fact_id = edge.get("id")
        if isinstance(raw_fact_id, str) and raw_fact_id.isdigit():
            raw_fact_id = int(raw_fact_id)
        elif not isinstance(raw_fact_id, int):
            raw_fact_id = None
        facts.append(Fact(id=len(facts) + 1, src=src, predicate=pred, dst=dst,
                          doc=doc, chunk=chunk, quote=str(data.get("quote") or "")[:500],
                          raw_id=raw_fact_id, status=str(data.get("status") or "approved")))
        if doc is not None:
            filenames.setdefault(doc, str(data.get("file") or ""))
    return GraphSnapshot(nodes=nodes, facts=facts, filenames=filenames, snapshot=snapshot)


def _empty_result(snapshot: GraphSnapshot, ctx: SchemaContext) -> dict:
    return {
        "snapshot": snapshot.snapshot or snapshot.generation,
        "facts": 0, "nodes": len(snapshot.nodes),
        "rules_total": 0, "rules_active": 0, "rules_executable": 0,
        "rules_executed": 0, "rules_hit": 0, "bindings": 0,
        "derived_new": 0, "derived_existing": 0,
        "type_derivations": 0, "constraint_checks": 0, "constraint_subjects": 0, "templates": 0,
        "constraint_violations": 0,
        "counts": {"type": 0, "relation": 0, "constraint": 0, "template": 0,
                   "path": 0, "shared": 0, "impact": 0, "statistics": 0},
        "complete": True, "limits": [], "elapsed_ms": 0,
    }


def _num(value):
    from decimal import Decimal, InvalidOperation
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value).strip().replace(",", ""))
        return number if number.is_finite() else None
    except InvalidOperation:
        return None


def _match_condition(node: Node, step: dict) -> bool:
    attr = step.get("attr") or step.get("attribute")
    op = step.get("op")
    expected = step.get("value")
    props = node.props or {}
    present = attr in props and props.get(attr) not in (None, "")
    value = props.get(attr)
    if op == "exists":
        return present
    if op == "is_null":
        return not present
    if not present:
        return False
    if op == "in":
        return value in expected if isinstance(expected, list) else False
    if op in ("==", "!=", ">=", "<=", ">", "<"):
        if (step.get("data_type") or step.get("type")) in ("datetime", "timestamp"):
            from datetime import datetime
            try:
                left, right = (datetime.fromisoformat(str(v).replace("Z", "+00:00")) for v in (value, expected))
                if left.utcoffset() is None or right.utcoffset() is None:
                    return False
                return {"==": left == right, "!=": left != right, ">=": left >= right,
                        "<=": left <= right, ">": left > right, "<": left < right}[op]
            except (ValueError, OverflowError):
                return False
        nv, ne = _num(value), _num(expected)
        if isinstance(expected, (int, float)) and not isinstance(expected, bool):
            if nv is None or ne is None:
                return False
            result = {"==": nv == ne, "!=": nv != ne, ">=": nv >= ne,
                      "<=": nv <= ne, ">": nv > ne, "<": nv < ne}[op]
            return result
        sv, se = str(value), str(expected)
        if op == "==":
            return sv == se
        if op == "!=":
            return sv != se
        return False
    return False


def _evidence_list(rule: RuleV2) -> list[dict]:
    out = []
    for item in rule.evidence or []:
        if isinstance(item, dict):
            out.append({k: item.get(k) for k in
                        ("document_id", "chunk", "locator", "quote", "doc_file", "file")
                        if item.get(k) is not None})
    return out


def relation_profiles(graph, predicates):
    """Stable across row-id remapping. No entity IDs or labels are sent in the digest."""
    import hashlib
    import json
    rows = {}
    for f in graph.facts:
        if f.predicate in predicates and f.src in graph.nodes and f.dst in graph.nodes:
            rows.setdefault(f.predicate, set()).add((f.src, f.dst))
    result = {}
    for p, pairs in rows.items():
        labels = sorted((graph.nodes[a].label, graph.nodes[b].label) for a,b in pairs)
        digest = hashlib.sha256(json.dumps([p, labels], ensure_ascii=False).encode()).hexdigest()
        result[p] = dict(snapshot=digest, pairs=len(pairs), sources=len({a for a,b in pairs}),
                         targets=len({b for a,b in pairs}), examples=labels[:3])
    return result


def run_engine(graph: GraphSnapshot, rules: Iterable[RuleV2], *,
               schema: dict | None = None,
               limits: Limits | None = None,
               scope: dict | None = None,
               include_structure: bool = True, path_sink=None,
               path_templates: list | None = None, trial_compositions: bool = False) -> dict:
    """Execute deterministic inference on one immutable snapshot."""
    started = time.monotonic()
    limits = limits or Limits()
    ctx = build_schema_context(schema)
    rules = list(rules)
    summary = _empty_result(graph, ctx)
    summary["rules_total"] = len(rules)
    entries: list[dict] = []
    proofs: dict[str, dict] = {}
    facts: dict[str, dict] = {}
    proof_seq = 0
    work = 0
    struct_work = 0

    def _checkpoint() -> None:
        if limits.cancel:
            try:
                limits.cancel()
            except Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                raise Cancelled(str(exc)) from exc
        if limits.deadline is not None and time.monotonic() >= limits.deadline:
            raise _Budget("计算时间达到保护上限")

    trial_work_stop = None
    def tick() -> None:
        nonlocal work
        work += 1
        if trial_work_stop is not None and work >= trial_work_stop:
            raise _Budget("单条路径遍历达到上限")
        if work >= limits.max_work:
            raise _Budget("推理工作量达到保护上限")
        if work == 1 or work % 256 == 0:
            _checkpoint()

    def tick_struct() -> None:
        nonlocal struct_work
        struct_work += 1
        if struct_work >= limits.max_structure_work:
            raise _Budget("结构遍历工作量达到保护上限")
        if struct_work == 1 or struct_work % 2048 == 0:
            _checkpoint()

    def add_entry(category: str, a: int | None, b: int | None, subject: str,
                  predicate: str, obj: str, reason: str, proof_ids: list[str],
                  qty: int = 1, **extra) -> dict | None:
        if len(entries) >= limits.max_entries:
            raise _Budget("结果数量达到保护上限")
        summary["counts"][category] += 1
        item = dict(category=category, subject_id=a, object_id=b, subject=subject,
                    predicate=predicate, object=obj, reason=reason, qty=qty,
                    proof=list(proof_ids), proof_count=len(proof_ids), **extra)
        if category == "path" and path_sink is not None:
            path_sink(item)
        else:
            entries.append(item)
        return item

    try:
        # ---- source facts ----
        edge_by_id: dict[int, Fact] = {}
        known: dict[tuple[int, str, int], int] = {}
        outgoing: dict[tuple[str, int], list[tuple[int, Fact, str]]] = defaultdict(list)
        incoming: dict[tuple[str, int], list[tuple[int, Fact, str]]] = defaultdict(list)
        by_pred: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
        adj: dict[int, list[Fact]] = defaultdict(list)
        node_facts: dict[int, set[int]] = defaultdict(set)
        loaded = 0
        for fact in graph.facts:
            loaded += 1
            if loaded % 2048 == 0:
                if limits.cancel:
                    limits.cancel()
                if limits.deadline is not None and time.monotonic() >= limits.deadline:
                    raise _Budget("计算时间达到保护上限")
            if fact.src not in graph.nodes or fact.dst not in graph.nodes:
                continue
            if fact.src == fact.dst:
                continue
            if fact.status not in ("auto", "approved"):
                continue
            if len(edge_by_id) >= limits.max_facts:
                raise _Budget("事实索引达到保护上限")
            if fact.key in known:
                # Keep the first fact but preserve additional locator chunks.
                first = edge_by_id[known[fact.key]]
                if fact.doc and fact.doc != first.doc:
                    edge_by_id[known[fact.key]] = Fact(
                        **{**first.__dict__, "parts": tuple(first.parts) + (fact.doc,)})
                continue
            fid = fact.id if fact.id not in edge_by_id else len(edge_by_id) + 1
            fact = Fact(**{**fact.__dict__, "id": fid})
            edge_by_id[fid] = fact
            key = fact.key
            known[key] = fid
            token = f"fact:{fid}"
            if trial_compositions:
                outgoing[fact.predicate, fact.src].append((fid, fact, token))
                incoming[fact.predicate, fact.dst].append((fid, fact, token))
                by_pred[fact.predicate].append((fact.src, fact.dst, token))
                summary["facts"] += 1
                continue
            facts[token] = {
                "id": token, "kind": "fact", "fact_id": fid, "src": fact.src,
                "dst": fact.dst, "predicate": fact.predicate,
                "doc": fact.doc, "chunk": fact.chunk,
                "quote": fact.quote, "raw_id": fact.raw_id,
                "file": graph.filenames.get(fact.doc, "") if fact.doc is not None else "",
                "status": fact.status,
            }
            outgoing[fact.predicate, fact.src].append((fid, fact, token))
            incoming[fact.predicate, fact.dst].append((fid, fact, token))
            by_pred[fact.predicate].append((fact.src, fact.dst, token))
            adj[fact.src].append(fact)
            node_facts[fact.src].add(fid)
            node_facts[fact.dst].add(fid)
            summary["facts"] += 1

        # ---- prepare rules ----
        # Only the effective plan can supply inheritance, including for domain checks.
        ctx.parents = {}
        for r in rules:
            if r.kind == "subclass" and r.state == "active" and r.meta.get("child") in ctx.classes and r.meta.get("parent") in ctx.classes:
                ctx.parents.setdefault(r.meta["child"], set()).add(r.meta["parent"])
        scoped = [r for r in rules if r.state == "active" and r.meta.get("relation_snapshot")]
        if scoped:
            from dataclasses import replace
            profiles = relation_profiles(graph, {r.meta["predicate"] for r in scoped})
            invalid = set()
            changed = set()
            for r in scoped:
                profile = profiles.get(r.meta["predicate"], {})
                if profile.get("snapshot") != r.meta["relation_snapshot"]:
                    changed.add(r.id)
                    # Keep the old constraint in diagnostic mode for this check:
                    # a violation is a discrepancy with the previous snapshot.
                    if not profile:
                        invalid.add(r.id)
            rules = [replace(r, state="stale", reason="关系样本已变化，快照约束已暂停")
                     if r.id in invalid else r for r in rules]
        executable, inactive = prepare_rules(rules, ctx)
        summary["rules_active"] = sum(1 for r in rules if r.state == "active")
        summary["rules_declared"] = len(rules)
        executed_ids: set[str] = set()
        summary["rules_executable"] = len(executable)
        summary["implications_executable"] = sum(r.kind == "implication" for r in executable)
        summary["governance"] = {
            "concepts": sum(r.kind == "subclass" and any(
                isinstance(ev, dict) and ev.get("tier") == "concept" for ev in r.evidence or [])
                for r in executable),
            "snapshots": sum(bool(r.meta.get("relation_snapshot")) for r in executable),
            "paused": len(invalid) if scoped else 0,
            "drift_checks": len(changed - invalid) if scoped else 0,
            "drift_violations": 0,
        }
        summary["inactive_rules"] = inactive
        summary["quarantined_rules"] = [
            {"id": r.id, "kind": r.kind, "reason": r.reason, "name": r.name,
             "origin": r.origin, "evidence_level": (r.meta or {}).get("evidence_level")}
            for r in rules if r.state == "quarantined"
        ]
        summary["rule_breakdown"] = {}
        for r in rules:
            summary["rule_breakdown"].setdefault(r.kind, {}).setdefault(r.state, 0)
            summary["rule_breakdown"][r.kind][r.state] += 1

        rule_hits: dict[str, int] = defaultdict(int)
        # ---- declared type closure (subclass rules) ----
        parents: dict[str, set[str]] = {}
        subclass_rules: dict[tuple[str, str], RuleV2] = {}
        cycle_issues: list[dict] = []
        for rule in executable:
            if rule.kind == "subclass":
                child, parent = rule.meta.get("child"), rule.meta.get("parent")
                if not (isinstance(child, str) and isinstance(parent, str)) or child == parent:
                    continue
                # Adding this edge would form a cycle: terminate and report.
                if child == parent or _reaches(parent, child, parents):
                    cycle_issues.append({"rule_id": rule.id, "reason": f"{child} ⊑ {parent} 形成继承环"})
                    continue
                parents.setdefault(child, set()).add(parent)
                subclass_rules[(child, parent)] = rule
                executed_ids.add(rule.id)
        ctx.parents = parents
        if cycle_issues or any(issue.get("code") == "CYCLE"
                               for item in inactive for issue in item.get("issues", [])):
            summary["limits"].append("忽略会形成继承环的子类声明" if cycle_issues or any(
                "⊑" in item.get("reason", "") or "子类" in item.get("reason", "") for item in inactive)
                else "忽略会形成继承环的声明")

        node_class: dict[int, str] = {}
        class_closure_cache: dict[str, list[str]] = {}

        def class_chain(cls: str) -> list[str]:
            if cls not in class_closure_cache:
                seen: list[str] = []
                todo = deque([(cls, [])])
                visited = set()
                while todo:
                    cur, chain = todo.popleft()
                    if cur in visited:
                        continue
                    visited.add(cur)
                    seen.append(cur)
                    for par in sorted(parents.get(cur, ())):
                        todo.append((par, chain + [cur]))
                class_closure_cache[cls] = seen
            return class_closure_cache[cls]

        for ordinal, nid in enumerate(sorted(graph.nodes)):
            if ordinal % 512 == 0:
                _checkpoint()
            node = graph.nodes[nid]
            cls = node.ontology_class or node.kind
            node_class[nid] = cls
            if trial_compositions or not cls:
                continue
            for ancestor in class_chain(cls):
                if ancestor == cls:
                    continue
                # Find a concrete subclass path for proof provenance.
                chain_proof = _subclass_proof(cls, ancestor, parents, subclass_rules)
                if not chain_proof:
                    continue
                chain_evidence = [ev for link in chain_proof for ev in _evidence_list(link)]
                type_chain = " → ".join([cls, *(link.meta["parent"] for link in chain_proof)])
                proof_id = _new_proof(proofs, {
                    "kind": "subclass", "rule_id": chain_proof[-1].id,
                    "rule_revision": chain_proof[-1].revision,
                    "premises": [], "conclusion": {"type_of": nid, "class": ancestor},
                    "evidence": chain_evidence,
                    "reason": f"{cls} ⊑ … ⊑ {ancestor}",
                })
                for link in chain_proof:
                    rule_hits[link.id] += 1
                summary["type_derivations"] += 1
                add_entry("type", nid, None, node.label, "属于类型", ancestor,
                          f"类型继承：{type_chain}", [proof_id], node_id=nid,
                          rule_ids=[link.id for link in chain_proof], evidence=chain_evidence)

        # ---- implication rule index ----
        implications: list[RuleV2] = [r for r in executable if r.kind == "implication"]
        imp_by_pred: dict[str, list[RuleV2]] = defaultdict(list)
        for rule in implications:
            anchors = list(dict.fromkeys(step["p"] for step in rule.body if step.get("p")))
            # Compositions consume immutable facts only. A single selective anchor
            # covers the full join, without re-enumerating it from every step.
            if anchors and rule.meta.get("composition"):
                anchors = [min(anchors, key=lambda p: len(by_pred.get(p, ())))]
            for pred in anchors:
                imp_by_pred[pred].append(rule)
        axiom_by_kind: dict[str, list[RuleV2]] = defaultdict(list)
        for rule in executable:
            if rule.kind in ("symmetric", "inverse", "transitive", "subproperty"):
                axiom_by_kind[rule.kind].append(rule)
        attribute_rules: list[RuleV2] = []
        for rule in implications:
            rels = [st for st in rule.body if isinstance(st, dict)
                    and not (st.get("attr") or st.get("attribute"))]
            if not rels:
                attribute_rules.append(rule)

        derived_keys: set[tuple[int, str, int]] = set()
        derived_proofs: dict[tuple[int, str, int], list[str]] = defaultdict(list)
        binding_seen: set[tuple] = set()
        token_by_fid: dict[int, str] = {fid: f"fact:{fid}" for fid in edge_by_id}
        source_by_pred: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
        for pred_name, pairs in by_pred.items():
            for s_id, o_id, tok in pairs:
                fid = known.get((s_id, pred_name, o_id))
                if fid in edge_by_id and edge_by_id[fid].status != "derived":
                    source_by_pred[pred_name].append((s_id, o_id, tok))

        def new_proof(data: dict) -> str:
            return _new_proof(proofs, data)

        next_fid = max(edge_by_id, default=0) + 1
        unary_derived: set[tuple[int, str]] = set()

        def emit(s: int, pred: str, o: int | None, rule: RuleV2, premise_tokens: list[str],
                 bindings: dict, kind: str = "rule") -> None:
            nonlocal next_fid
            tick()
            if s not in graph.nodes or not pred or len(pred) > 128:
                return
            if o is not None and (s == o or o not in graph.nodes):
                return
            # Check declaration compatibility when schema declares this predicate.
            cls_s = node_class.get(s) or ""
            if o is None:
                decls = ctx.declarations.get(pred)
                if ctx.classes and decls and not any(
                        not dom or any(ctx.compatible(cls_s, c) for c in dom) for dom, _ in decls):
                    return
                ukey = (s, pred)
                if ukey in unary_derived:
                    summary["derived_existing"] += 1
                    return
                if len(derived_keys) + len(unary_derived) >= limits.max_derived:
                    raise _Budget("派生结果达到保护上限")
                unary_derived.add(ukey)
                proof_id = new_proof({
                    "kind": kind, "rule_id": rule.id, "rule_revision": rule.revision,
                    "bindings": bindings, "premises": list(premise_tokens),
                    "conclusion": {"s": s, "p": pred, "o": None},
                    "evidence": _evidence_list(rule), "reason": rule.name or _rule_label(rule),
                })
                summary["derived_new"] += 1
                add_entry("relation", s, None, graph.nodes[s].label, pred, "（成立）",
                          rule.name or _rule_label(rule), [proof_id],
                          rule_id=rule.id, rule_revision=rule.revision,
                          evidence=_evidence_list(rule))
                return
            cls_o = node_class.get(o) or ""
            if ctx.classes and not ctx.predicate_matches(pred, cls_s, cls_o):
                return
            key = (s, pred, o)
            existing = known.get(key)
            if existing is not None:
                if key in derived_keys:
                    summary["derived_existing"] += 1
                else:
                    summary["derived_existing"] += 1
                return
            if len(derived_keys) >= limits.max_derived:
                raise _Budget("派生结果达到保护上限")
            proof_id = new_proof({
                "kind": kind, "rule_id": rule.id, "rule_revision": rule.revision,
                "bindings": bindings, "premises": list(premise_tokens),
                "conclusion": {"s": s, "p": pred, "o": o},
                "evidence": _evidence_list(rule), "reason": rule.name or _rule_label(rule),
            })
            fid = next_fid
            next_fid += 1
            fact = Fact(id=fid, src=s, predicate=pred, dst=o, status="derived",
                        raw_id=None, quote="")
            edge_by_id[fid] = fact
            known[key] = fid
            token_by_fid[fid] = proof_id
            facts[proof_id] = {
                "id": proof_id, "kind": "rule", "fact_id": fid, "src": s, "dst": o,
                "predicate": pred, "doc": None, "chunk": None, "quote": "",
                "rule_id": rule.id, "rule_revision": rule.revision,
                "evidence": _evidence_list(rule), "reason": rule.name or "",
            }
            derived_keys.add(key)
            derived_proofs[key].append(proof_id)
            if rule.meta.get("composition"):
                summary["derived_new"] += 1
                summary["composed"] = summary.get("composed", 0) + 1
                add_entry("relation", s, o, graph.nodes[s].label, pred, graph.nodes[o].label,
                          rule.name, [proof_id], rule_id=rule.id, rule_revision=rule.revision,
                          composition=True, shared_target=bool(rule.meta.get("shared_target")),
                          meaning=rule.meta.get("meaning"))
                return
            outgoing[pred, s].append((fid, fact, proof_id))
            incoming[pred, o].append((fid, fact, proof_id))
            by_pred[pred].append((s, o, proof_id))
            derivation_queue.append((s, pred, o, proof_id, rule))
            summary["derived_new"] += 1
            add_entry("relation", s, o, graph.nodes[s].label, pred, graph.nodes[o].label,
                      rule.name or _rule_label(rule), [proof_id],
                      rule_id=rule.id, rule_revision=rule.revision,
                      evidence=_evidence_list(rule))

        def bindings(rule, anchor=None):
            """Stream connected joins from a bound endpoint; never truncate a join silently."""
            links = [st for st in rule.body if st.get("p")]
            attrs = [st for st in rule.body if not st.get("p")]

            def join(rest, binding):
                tick()
                if not rest:
                    if all(_match_condition(graph.nodes[binding[st.get("var") or st.get("s") or st.get("subject")]], st)
                           for st in attrs):
                        yield binding
                    return
                step = min(rest, key=lambda st: (-(int(st["s"] in binding) + int(st["o"] in binding)),
                                                 len(by_pred.get(st["p"], ()))))
                sv, ov, pred = step["s"], step["o"], step["p"]
                tail = [st for st in rest if st is not step]
                if sv in binding and ov in binding:
                    if (binding[sv], pred, binding[ov]) in known:
                        yield from join(tail, binding)
                    return
                if sv in binding:
                    pairs = ((f.src, f.dst) for _, f, _ in outgoing.get((pred, binding[sv]), ()))
                elif ov in binding:
                    pairs = ((f.src, f.dst) for _, f, _ in incoming.get((pred, binding[ov]), ()))
                elif binding:
                    raise _Budget("规则前提未连通，已停止计算")
                else:
                    pairs = ((a, b) for a, b, _ in by_pred.get(pred, ()))
                for a, b in pairs:
                    tick()
                    nb = dict(binding)
                    if _bind(sv, a, nb) and _bind(ov, b, nb):
                        if all(rule.variables[v] in class_chain(node_class.get(n, "")) for v, n in ((sv, a), (ov, b))):
                            yield from join(tail, nb)

            if anchor is None:
                yield from join(links, {})
                return
            pred, a, b = anchor
            for step in links:
                if step["p"] != pred:
                    continue
                bound = {}
                if _bind(step["s"], a, bound) and _bind(step["o"], b, bound) and all(
                        rule.variables[v] in class_chain(node_class.get(n, "")) for v, n in bound.items()):
                    yield from join([st for st in links if st is not step], bound)

        def _bind(var: Any, node_id: int, binding: dict) -> bool:
            if not isinstance(var, str):
                return False
            if var in binding:
                return binding[var] == node_id
            if node_id not in graph.nodes:
                return False
            binding[var] = node_id
            return True

        def premise_tokens(rule: RuleV2, binding: dict) -> list[str]:
            tokens = []
            for step in rule.body:
                if not isinstance(step, dict) or step.get("attr") or step.get("attribute"):
                    continue
                s_id = binding.get(step.get("s"))
                o_id = binding.get(step.get("o"))
                if s_id is None or o_id is None:
                    continue
                tok = known.get((s_id, step.get("p"), o_id))
                if tok is not None:
                    tokens.append(token_by_fid.get(tok, f"fact:{tok}"))
            return tokens

        def make_proof_binding(binding: dict) -> dict:
            return {k: v for k, v in binding.items()}

        derivation_queue: deque = deque()
        initial_queue = deque()
        for fact in (() if trial_compositions else edge_by_id.values()):
            if fact.status == "derived":
                continue
            token = known.get(fact.key)
            if token is not None:
                initial_queue.append((fact.src, fact.predicate, fact.dst, f"fact:{fact.id}", None))
        processed: set[tuple[int, str, int]] = set()

        def handle_new(s: int, pred: str, o: int, token: str, rule: RuleV2 | None) -> None:
            nonlocal proof_seq
            # axiom closure
            for ax in axiom_by_kind.get("symmetric", ()):
                if ax.meta.get("predicate") == pred:
                    executed_ids.add(ax.id)
                    rule_hits[ax.id] += 1
                    emit(o, pred, s, ax, [token], {"x": s, "y": o}, kind="symmetric")
            for ax in axiom_by_kind.get("inverse", ()):
                pair = ax.meta.get("predicates") or []
                if pred in pair and len(pair) == 2:
                    other = pair[0] if pair[1] == pred else pair[1]
                    executed_ids.add(ax.id)
                    rule_hits[ax.id] += 1
                    emit(o, other, s, ax, [token], {"x": s, "y": o}, kind="inverse")
            for ax in axiom_by_kind.get("subproperty", ()):
                if ax.meta.get("child") == pred:
                    executed_ids.add(ax.id)
                    rule_hits[ax.id] += 1
                    emit(s, ax.meta.get("parent"), o, ax, [token], {"x": s, "y": o}, kind="subproperty")
            for ax in axiom_by_kind.get("transitive", ()):
                if ax.meta.get("predicate") != pred:
                    continue
                executed_ids.add(ax.id)
                for _, fact, in_tok in incoming[pred, s]:
                    if fact.src == o:
                        continue
                    rule_hits[ax.id] += 1
                    emit(fact.src, pred, o, ax, [in_tok, token], {"x": fact.src, "y": o}, kind="transitive")
                for _, fact, out_tok in outgoing[pred, o]:
                    if fact.dst == s:
                        continue
                    rule_hits[ax.id] += 1
                    emit(s, pred, fact.dst, ax, [token, out_tok], {"x": s, "y": fact.dst}, kind="transitive")
            # implications anchored at this fact
            for rule in imp_by_pred.get(pred, ()):
                executed_ids.add(rule.id)
                hit = False
                for binding in bindings(rule, (pred, s, o)):
                    key = (rule.id, tuple(sorted(binding.items())))
                    if key in binding_seen:
                        continue
                    binding_seen.add(key)
                    hit = True
                    summary["bindings"] += 1
                    executed_ids.add(rule.id)
                    hs = binding.get((rule.head or {}).get("s"))
                    ho = binding.get((rule.head or {}).get("o"))
                    hp = (rule.head or {}).get("p")
                    if hs is None or ((rule.head or {}).get("o") is not None and ho is None) or not isinstance(hp, str):
                        continue
                    tokens = premise_tokens(rule, binding)
                    if rule.meta.get("shared_target") and (ho is None or hs >= ho):
                        continue
                    if rule.meta.get("composition") and (
                            len(set(binding.values())) != len(binding)
                            or len(tokens) != len(rule.body)
                            or not all(t.startswith("fact:") for t in tokens)):
                        continue
                    # The anchor fact token is the current token (not yet in facts map for derived).
                    if token not in tokens:
                        tokens.append(token)
                    emit(hs, hp, ho, rule, tokens, make_proof_binding(binding))
                if hit:
                    rule_hits[rule.id] += 1

        if trial_compositions:
            # Terminal paths only consume source facts. Use the same typed join,
            # with isolated result budgets and no per-result proof allocation.
            trials = {}
            for candidate in implications:
                if not candidate.meta.get("composition"):
                    continue
                distinct = set()
                reason = ""
                trial_work_stop = work + 500_000
                try:
                    _checkpoint()
                    head = candidate.head
                    for binding in bindings(candidate):
                        if len(set(binding.values())) != len(binding):
                            continue
                        a, b = binding[head["s"]], binding[head["o"]]
                        if candidate.meta.get("shared_target") and a >= b:
                            continue
                        if (a, head["p"], b) in known:
                            continue
                        if not ctx.predicate_matches(head["p"], node_class[a], node_class[b]):
                            continue
                        distinct.add((a, b))
                        if len(distinct) > limits.max_derived:
                            raise _Budget(f"单条路径推导超过 {limits.max_derived} 对对象")
                except _Budget as exc:
                    reason = str(exc)
                trials[candidate.id] = {"count": len(distinct), "reason": reason}
            summary["trials"] = trials
            summary["complete"] = not summary["limits"] and not any(x["reason"] for x in trials.values())
            return {"summary": summary}

        # Process initial facts + derived queue until fixed point.
        for s, pred, o, token, rule in initial_queue:
            tick()
            if (s, pred, o) in processed:
                continue
            processed.add((s, pred, o))
            handle_new(s, pred, o, token, None)
        # Rules whose premises are purely typed attribute conditions are evaluated
        # over the scoped node class, with empty/missing values never treated as zero.
        for rule in attribute_rules:
            executed_ids.add(rule.id)
            attrs = [st for st in rule.body if isinstance(st, dict)]
            for var in rule.variables:
                cls = rule.variables[var]
                for nid in sorted(graph.nodes):
                    tick()
                    node = graph.nodes[nid]
                    if ctx.classes and cls not in class_chain(node_class.get(nid, "")):
                        continue
                    binding = {var: nid}
                    if not all(_match_condition(node, st) for st in attrs
                               if (st.get("var") or st.get("s") or st.get("subject")) == var):
                        continue
                    head = rule.head or {}
                    if head.get("s") != var and head.get("o") != var:
                        continue
                    hs = binding.get(head.get("s"))
                    ho = binding.get(head.get("o")) if head.get("o") is not None else None
                    if hs is None or (head.get("o") is not None and ho is None):
                        continue
                    rule_hits[rule.id] += 1
                    summary["bindings"] += 1
                    executed_ids.add(rule.id)
                    emit(hs, head.get("p"), ho, rule, [], binding)
        while derivation_queue:
            tick()
            s, pred, o, token, rule = derivation_queue.popleft()
            if (s, pred, o) in processed:
                continue
            processed.add((s, pred, o))
            handle_new(s, pred, o, token, rule)

        summary["rules_executed"] = len(executed_ids)
        summary["rules_hit"] = len([rid for rid, n in rule_hits.items() if n])

        # ---- constraints (checks only; never merge identities) ----
        checks = 0
        subjects: set[tuple] = set()
        violations = 0
        for rule in executable:
            if rule.kind not in ("functional", "inverse_functional", "cardinality", "disjoint"):
                continue
            checks += 1
            if scoped and rule.id in changed:
                rule.name = "与上次快照对比（不作为当前规定）· " + rule.name
            executed_ids.add(rule.id)
            _subjects_before = len(subjects)
            if rule.kind in ("functional", "inverse_functional"):
                pred = rule.meta.get("predicate")
                grouped: dict[int, list[tuple[int, int]]] = defaultdict(list)
                for s, o, token in source_by_pred.get(pred, ()):
                    tick()
                    key_id = s if rule.kind == "functional" else o
                    grouped[key_id].append((s, o) if rule.kind == "functional" else (o, s))
                for subject_id, pairs in grouped.items():
                    if rule.kind == "functional":
                        distinct = {o for _, o in pairs}
                        if len(distinct) > 1:
                            violations += 1
                            if scoped and rule.id in changed:
                                summary["governance"]["drift_violations"] += 1
                            subjects.add((rule.id, subject_id))
                            label_s = graph.nodes.get(subject_id).label if subject_id in graph.nodes else str(subject_id)
                            objects = "、".join(sorted(graph.nodes[o].label if o in graph.nodes else str(o) for o in distinct))
                            add_entry("constraint", subject_id, None, label_s,
                                      f"{rule.kind}:{pred}", objects,
                                      f"约束「{rule.name or rule.id}」核查：同一主体对应多个不同客体"
                                      "（仅数据校验核查，不合并身份）", [], rule_id=rule.id)
                    else:
                        distinct = {s for _, s in pairs}
                        if len(distinct) > 1:
                            violations += 1
                            if scoped and rule.id in changed:
                                summary["governance"]["drift_violations"] += 1
                            subjects.add((rule.id, subject_id))
                            label_o = graph.nodes.get(subject_id).label if subject_id in graph.nodes else str(subject_id)
                            subjects_s = "、".join(sorted(graph.nodes[s].label if s in graph.nodes else str(s) for s in distinct))
                            add_entry("constraint", None, subject_id,
                                      subjects_s, f"{rule.kind}:{pred}", label_o,
                                      f"约束「{rule.name or rule.id}」核查：同一客体对应多个不同主体"
                                      "（仅数据校验核查，不合并身份）", [], rule_id=rule.id)
            elif rule.kind == "cardinality":
                pred = rule.meta.get("predicate")
                scope_cls = rule.meta.get("class") or ""
                mn, mx = rule.meta.get("min"), rule.meta.get("max")
                counts: dict[int, set[int]] = defaultdict(set)
                for s, o, _ in source_by_pred.get(pred, ()):
                    tick()
                    if scope_cls and scope_cls not in class_chain(node_class.get(s, "")):
                        continue
                    counts[s].add(o)
                if mn and (scope_cls or ctx.declarations.get(pred)):
                    domains = {scope_cls} if scope_cls else {
                        d for dom, _ in ctx.declarations[pred] for d in dom}
                    for n, cls in node_class.items():
                        tick()
                        if domains.intersection(class_chain(cls)):
                            counts.setdefault(n, set())
                for subject_id, objs in counts.items():
                    if scope_cls and scope_cls not in class_chain(node_class.get(subject_id, "")):
                        continue
                    n = len(objs)
                    bad = (isinstance(mx, int) and n > mx) or (isinstance(mn, int) and n < mn)
                    if bad:
                        violations += 1
                        subjects.add((rule.id, subject_id))
                        node = graph.nodes.get(subject_id)
                        add_entry("constraint", subject_id, None,
                                  node.label if node else str(subject_id),
                                  f"cardinality:{pred}",
                                  f"{n} 个客体（min={mn}, max={mx}）",
                                  f"基数约束「{rule.name or rule.id}」需核查：主体关联 {n} 个不同客体", [],
                                  rule_id=rule.id)
            elif rule.kind == "disjoint":
                a, b = rule.meta.get("classes") or ["", ""]
                for nid, node in graph.nodes.items():
                    tick()
                    classes = set(class_chain(node_class.get(nid, "")))
                    if a in classes and b in classes:
                        violations += 1
                        subjects.add((rule.id, nid))
                        add_entry("constraint", nid, None, node.label, "互斥类",
                                  f"{a} ⊥ {b}",
                                  f"节点同时属于互斥类「{a}」与「{b}」（数据校验核查）", [],
                                  rule_id=rule.id)
            # A constraint rule is "hit" once it evaluated at least one subject.
            if len(subjects) > _subjects_before or (
                    rule.kind == "cardinality" and source_by_pred.get(rule.meta.get("predicate"), ())):
                rule_hits[rule.id] += 1
        summary["constraint_checks"] = checks
        summary["rules_executed"] = len(executed_ids)
        summary["rules_hit"] = len([rid for rid, n in rule_hits.items() if n])
        summary["constraint_subjects"] = len(subjects)
        summary["constraint_violations"] = violations

        summary["rules_complete"] = not summary["limits"]
        # ---- structural categories over verified source facts ----
        if include_structure:
            # shared targets: >=2 distinct direct predecessors
            src_by_dst: dict[int, set[int]] = defaultdict(set)
            for fid, fact in edge_by_id.items():
                if fact.status == "derived":
                    continue
                tick_struct()
                src_by_dst[fact.dst].add(fact.src)
            for dst, srcs in sorted(src_by_dst.items()):
                if len(srcs) > 1:
                    node = graph.nodes.get(dst)
                    add_entry("shared", None, dst,
                              f"{len(srcs)} 个直接上游对象", "共同指向",
                              node.label if node else str(dst), "按同一目标节点去重",
                              [], qty=len(srcs), members=sorted(srcs))

            # indirect paths (one representative shortest path per ordered pair, depth>=2)
            # upstream/impact reachability counts.
            reachable_count: dict[int, int] = defaultdict(int)
            # adjacency using source facts only, deterministic order
            out_edges: dict[int, list[Fact]] = defaultdict(list)
            for fact in sorted(edge_by_id.values(), key=lambda f: (f.src, f.dst, f.predicate)):
                if fact.status == "derived":
                    continue
                out_edges[fact.src].append(fact)
            incoming_count = {dst: len(srcs) for dst, srcs in src_by_dst.items()}
            for a in sorted(out_edges):
                seen = {a}
                todo = deque([(a, ())])
                while todo:
                    cur, path = todo.popleft()
                    for fact in out_edges.get(cur, ()):
                        tick_struct()
                        b = fact.dst
                        if b in seen:
                            continue
                        seen.add(b)
                        extended = path + (fact.id,)
                        if len(extended) > limits.max_depth:
                            raise _Budget("路径超过 128 步")
                        todo.append((b, extended))
                        if len(extended) >= 2:
                            reachable_count[b] += 1
                            add_entry("path", a, b,
                                      graph.nodes[a].label if a in graph.nodes else str(a),
                                      f"经 {len(extended)} 跳关联",
                                      graph.nodes[b].label if b in graph.nodes else str(b),
                                      "最短有向路径", [],
                                      path_fact_ids=list(extended))
            # all reachable upstream including direct (for impact summary)
            # Forward BFS already counted each source once per target. Reuse it
            # rather than scanning the entire reverse graph for every vertex.
            for b, direct_count in sorted(incoming_count.items()):
                count = direct_count + reachable_count.get(b, 0)
                if count:
                    node = graph.nodes[b]
                    add_entry("impact", None, b, f"{count} 个可达上游对象", "关联至",
                              node.label, "按有向路径去重，未断言实际影响",
                              [], qty=count)

        # ---- declared structural path templates (connectivity only, no stronger semantics) ----
        if include_structure and path_templates:
            templates_seen: set[tuple] = set()
            starts_by_type = defaultdict(list)
            for start in sorted(adj):
                starts_by_type[node_class.get(start, "")].append(start)
            for raw in path_templates:
                if not (isinstance(raw, list) and 2 <= len(raw) <= 5 and all(
                        isinstance(step, (list, tuple)) and len(step) == 3 and all(
                            isinstance(x, str) and x for x in step) for step in raw)):
                    continue
                chain = tuple(map(tuple, raw))
                if chain in templates_seen:
                    continue
                templates_seen.add(chain)
                found = False
                for a in starts_by_type.get(chain[0][0], ()):
                    tick_struct()
                    frontier: dict[int, tuple[int, ...]] = {a: ()}
                    for left, rel, right in chain:
                        new_frontier: dict[int, tuple[int, ...]] = {}
                        for cur, path_ids in frontier.items():
                            if node_class.get(cur, "") != left:
                                continue
                            for _, fact, _token in outgoing.get((rel, cur), ()):
                                if fact.status == "derived":
                                    continue
                                tick_struct()
                                if node_class.get(fact.dst, "") == right:
                                    new_frontier.setdefault(fact.dst, path_ids + (fact.id,))
                        frontier = new_frontier
                        if not frontier:
                            break
                    for b, path_ids in sorted(frontier.items()):
                        if a == b or not path_ids:
                            continue
                        found = True
                        add_entry("template", a, b,
                                  graph.nodes[a].label if a in graph.nodes else str(a),
                                  "经指定路径关联",
                                  graph.nodes[b].label if b in graph.nodes else str(b),
                                  " → ".join(step[1] for step in chain), [],
                                  path_fact_ids=list(path_ids))
                if found:
                    summary["templates"] += 1

        # ---- aggregate rules (group distinct count) ----
        for rule in executable:
            if rule.kind != "aggregate":
                continue
            group_vars = [v for v in (rule.meta.get("group_by") or []) if isinstance(v, str)]
            if not group_vars:
                continue
            groups = defaultdict(set)
            for binding in bindings(rule):
                key = tuple(binding[v] for v in group_vars)
                groups[key].add(binding[rule.meta["count_var"]])
            summary["rules_executed"] += 1
            summary["rules_hit"] += int(bool(groups))
            for key, values in sorted(groups.items(), key=lambda pair: (-len(pair[1]), pair[0])):
                tick()
                label = "、".join(graph.nodes[i].label for i in key)
                add_entry("statistics", key[0], None, label, rule.name or "分组去重计数",
                          str(len(values)), f"按不同对象计数 · {rule.id}", [],
                          rule_id=rule.id, group_ids=list(key), members=sorted(values), qty=len(values))

        summary["complete"] = not summary["limits"]
        summary["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        summary["work"] = work
        summary["work_rules"] = work
        summary["work_structure"] = struct_work
        result = {
            "summary": summary,
            "entries": entries,
            "proofs": proofs,
            "facts": facts,
            "rules": [r.to_dict() for r in rules],
            "executed_rule_ids": [r.id for r in executable],
            "inactive_rules": inactive,
            "ctx": {"classes": sorted(ctx.classes),
                    "predicates": sorted(ctx.predicates)},
        }
        return result
    except _Budget as exc:
        summary["limits"].append(str(exc))
        summary["complete"] = False
        summary["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        summary["work"] = work
        summary["work_rules"] = work
        summary["work_structure"] = struct_work
        return {"summary": summary, "entries": entries, "proofs": proofs, "facts": facts,
                "rules": [r.to_dict() for r in rules], "executed_rule_ids": [],
                "inactive_rules": [], "ctx": {"classes": sorted(ctx.classes),
                                              "predicates": sorted(ctx.predicates)}}


def _new_proof(proofs: dict, data: dict) -> str:
    pid = f"proof:{len(proofs) + 1}"
    proofs[pid] = {"id": pid, **data}
    return pid


def _reaches(src: str, dst: str, parents: dict[str, set[str]]) -> bool:
    seen, todo = set(), [src]
    while todo:
        cur = todo.pop()
        if cur == dst:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        todo.extend(parents.get(cur, ()))
    return False


def _subclass_proof(cls: str, ancestor: str, parents: dict[str, set[str]],
                    rules: dict[tuple[str, str], RuleV2]) -> list[RuleV2] | None:
    if cls == ancestor:
        return []
    todo = deque([(cls, [])])
    seen = {cls}
    while todo:
        cur, chain = todo.popleft()
        for par in sorted(parents.get(cur, ())):
            if par in seen:
                continue
            rule = rules.get((cur, par)) or RuleV2(id=f"declared:{cur}|{par}", kind="subclass",
                                                    origin="axiom", state="active",
                                                    meta={"child": cur, "parent": par})
            new_chain = chain + [rule]
            if par == ancestor:
                return new_chain
            seen.add(par)
            todo.append((par, new_chain))
    return None


def expand_proof(result: dict, proof_id: str) -> dict:
    """Recursively expand a proof DAG to source facts and rule evidence."""
    proofs = result.get("proofs") or {}
    facts = result.get("facts") or {}
    seen: set[str] = set()
    source_facts: list[dict] = []
    steps: list[dict] = []

    def walk(pid: str) -> None:
        if pid in seen:
            return
        seen.add(pid)
        if pid.startswith("fact:"):
            token = pid
            fact = facts.get(token)
            if not fact:
                fid = int(pid.split(":", 1)[1]) if pid.split(":", 1)[1].isdigit() else None
                fact = next((f for f in facts.values() if f.get("fact_id") == fid), None)
            if fact:
                source_facts.append(fact)
            return
        node = proofs.get(pid) or facts.get(pid)
        if not node:
            return
        steps.append({k: node.get(k) for k in
                      ("id", "kind", "rule_id", "rule_revision", "bindings", "conclusion",
                       "reason", "evidence") if k in node})
        for premise in node.get("premises") or []:
            walk(premise)

    # resolve entries that stored proof ids in the proofs map
    walk(proof_id)
    return {"steps": steps, "source_facts": source_facts, "proof_id": proof_id}


def _rule_label(rule: RuleV2) -> str:
    h = rule.head or {}
    return f"{h.get('s', 'x')} {h.get('p', '')} {h.get('o', 'y')}"
