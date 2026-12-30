"""Unified topology.v1 output contract for QA, history and read-only MCP.

The contract is derived from the same verified sources / topology payloads that
were displayed to the user. It never invents edges or joins identity matches.
"""
from __future__ import annotations

import re
from typing import Any

CONTRACT_VERSION = "topology.v1"

_DIRECT_TOOLS = {"direct"}
_SHARED_TOOLS = {"common", "multi_common"}
_PATH_TOOLS = {"paths"}
_RULE_TOOLS = {"apply_rules"}
_NEIGHBOR_TOOLS = {"neighbors", "related"}


def _v(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _norm(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _trace(result: Any) -> list[dict]:
    trace = _v(result, "retrieval_trace", None) or []
    return [t for t in trace if isinstance(t, dict)]


def _sources(result: Any) -> list[Any]:
    return list(_v(result, "sources", None) or [])


def _quality(result: Any, trace: list[dict], failed: bool) -> str:
    if failed:
        return "failed"
    if trace:
        last = trace[-1]
        if last.get("quality") in ("partial", "fallback", "failed", "complete"):
            return str(last["quality"])
        if last.get("stage") == "按已检索证据作答":
            return "fallback"
        return "partial" if last.get("state") == "partial" else "complete"
    return "failed" if _v(result, "failed", False) else "complete"


_SPEC_INTENTS = {
    "shared": "shared_resource",
    "paths": "path", "path": "path",
    "neighbors": "neighbors", "related": "neighbors",
    "direct": "direct_relation",
    "rule_inference": "rule_inference", "rules": "rule_list",
    "type_overview": "type_overview", "role_chains": "role_chain",
    "lookup": "lookup",
}


def _spec_mode(spec: Any) -> str:
    if not isinstance(spec, dict):
        return ""
    return str(spec.get("mode") or "").strip().lower()


def _intent(trace: list[dict], sources: list[Any], question: str = "",
            spec: Any = None) -> str:
    mapped = _SPEC_INTENTS.get(_spec_mode(spec))
    if mapped:
        return mapped
    tools = [str(t.get("tool") or "") for t in trace if t.get("tool")]
    predicates = {str(_v(s, "predicate", "") or "") for s in sources}
    shared_q = bool(re.search(r"共用|共享|共同|共有|交集|重合|横向|跨系统", question or ""))
    if _SHARED_TOOLS.intersection(tools) or "共享关系核对" in predicates or (
        shared_q and "共享资源候选" in predicates
    ):
        return "shared_resource"
    if (_PATH_TOOLS.intersection(tools) or "路径核对" in predicates) and re.search(
        r"跳|路径|链路|到", question or ""
    ):
        return "path"
    if _DIRECT_TOOLS.intersection(tools) or "直接关系核对" in predicates:
        return "direct_relation"
    if re.search(r"直接.{0,8}(?:调用|关系|连接)|是否直接|直接调用", question or ""):
        return "direct_relation"
    if _PATH_TOOLS.intersection(tools) or "路径核对" in predicates or (
        re.search(r"跳|路径|链路", question or "") and re.search(r"到", question or "")
    ):
        return "path"
    if "type_overview" in tools:
        return "type_overview"
    if "role_chains" in tools:
        return "role_chain"
    if "rules" in tools or "规则定义" in predicates:
        return "rule_list"
    if _RULE_TOOLS.intersection(tools) or any(
        _v(s, "ref_type", "") == "inference" for s in sources
    ):
        return "rule_inference"
    if _NEIGHBOR_TOOLS.intersection(tools) or "连通范围核对" in predicates:
        return "neighbors"
    if re.search(r"共用|共享|共同|交集", question or ""):
        return "shared_resource"
    if re.search(r"推出|推导|推理|规则", question or ""):
        return "rule_inference"
    return "lookup"


def _hops_from_question(question: str) -> int | None:
    cn = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
          "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    m = re.search(r"(?:最多|至多|不超过|允许|放宽到|扩大到|改为|走|经过)?\s*([0-9一二两三四五六七八九十]+)\s*跳", question or "")
    if not m:
        return None
    raw = m.group(1)
    if raw.isdigit():
        n = int(raw)
    elif raw in cn:
        n = cn[raw]
    elif len(raw) == 2 and raw[0] == "十" and raw[1] in cn:
        n = 10 + cn[raw[1]]
    else:
        return None
    return n if n >= 1 else None


def _collect_nodes(sources: list[Any]) -> dict[int, dict]:
    nodes: dict[int, dict] = {}
    for src in sources:
        topo = _v(src, "topology", None)
        if isinstance(topo, dict):
            for n in topo.get("nodes") or []:
                if isinstance(n, dict) and isinstance(n.get("id"), int):
                    nodes.setdefault(n["id"], n)
        for row in _v(src, "path_details", None) or []:
            if not isinstance(row, dict):
                continue
            for n in row.get("nodes") or []:
                if isinstance(n, dict) and isinstance(n.get("id"), int):
                    nodes.setdefault(n["id"], n)
    return nodes


def _node_name(nodes: dict[int, dict], i: Any, fallback: str = "") -> str:
    n = nodes.get(i) if isinstance(i, int) else None
    return str((n or {}).get("name") or fallback or ("" if i is None else i))


def _route_contract(data: dict, route: dict, ref: int, nodes: dict[int, dict]) -> dict:
    ids = list(route.get("nodes") or [])
    edge_indexes = list(route.get("edges") or [])
    topo_edges = list(data.get("edges") or [])
    contract_edges = []
    for pos, (a, b) in enumerate(zip(ids, ids[1:])):
        idx = edge_indexes[pos] if pos < len(edge_indexes) else None
        a_id, b_id = str(a), str(b)
        a_name, b_name = _node_name(nodes, a), _node_name(nodes, b)
        if idx is None:
            contract_edges.append({
                "src": a_name, "dst": b_name,
                "src_id": a_id, "dst_id": b_id,
                "predicate": None,
                "kind": "identity_match",
                "non_factual": True,
                "basis": route.get("basis") or "记录字段匹配",
                "refs": [ref],
            })
            continue
        if not isinstance(idx, int) or idx >= len(topo_edges):
            continue
        edge = topo_edges[idx] if isinstance(topo_edges[idx], dict) else {}
        src_i, dst_i = edge.get("src"), edge.get("dst")
        contract_edges.append({
            "src": _node_name(nodes, src_i, a_name),
            "dst": _node_name(nodes, dst_i, b_name),
            "src_id": str(src_i if src_i is not None else a_id),
            "dst_id": str(dst_i if dst_i is not None else b_id),
            "predicate": edge.get("predicate"),
            "doc": edge.get("doc"),
            "file": edge.get("file") or "",
            "chunk": edge.get("chunk"),
            "fact_id": edge.get("fact_id"),
            "status": edge.get("status"),
            "refs": [ref],
        })
    target = route.get("target")
    via = route.get("via")
    return {
        "kind": route.get("kind") or "chain",
        "basis": route.get("basis") or "",
        "target": _node_name(nodes, target),
        "target_id": str(target) if target is not None else None,
        "via": _node_name(nodes, via) if via is not None else None,
        "via_id": str(via) if via is not None else None,
        "nodes": [_node_name(nodes, i) for i in ids],
        "node_ids": [str(i) for i in ids],
        "edges": contract_edges,
        "refs": [ref],
    }


def _inferences(sources: list[Any], nodes: dict[int, dict]) -> list[dict]:
    out = []
    for idx, src in enumerate(sources, 1):
        claims = _v(src, "verified_claims", None) or {}
        if not isinstance(claims, dict):
            continue
        if _v(src, "ref_type", "") != "inference" and claims.get("operation") != "rule_proof":
            continue
        premises = []
        for p in claims.get("premises") or []:
            if isinstance(p, dict):
                premises.append(p.get("fact_id") or f"{p.get('src')}:{p.get('predicate')}:{p.get('dst')}")
        src_i, dst_i = claims.get("src"), claims.get("dst")
        conclusion = claims.get("conclusion") or _v(src, "predicate", "") or ""
        item = {
            "rule_id": claims.get("rule_id"),
            "rule": claims.get("rule") or "",
            "premise_ids": [x for x in premises if x is not None],
            "premises": claims.get("premises") or [],
            "conclusion": {
                "src": _node_name(nodes, src_i, str(_v(src, "subject", "") or "")),
                "dst": _node_name(nodes, dst_i, str(_v(src, "object", "") or "")),
                "src_id": str(src_i) if src_i is not None else None,
                "dst_id": str(dst_i) if dst_i is not None else None,
                "predicate": conclusion,
            },
            "refs": [idx],
        }
        if item not in out:
            out.append(item)
    return out


def _diagnostics(result: Any, trace: list[dict]) -> dict:
    if trace and isinstance(trace[0].get("diagnostics"), dict):
        return trace[0]["diagnostics"]
    return {}


def _confirmed_miss(result, sources, trace):
    steps = [r for r in trace if r.get("tool")]
    return (any(r.get("tool") == "find" for r in steps)
            and all(r.get("state") == "done" and (r["tool"] == "search"
                    or (r["tool"] == "find" and r.get("count") == 0)) for r in steps)
            and not any(_v(s, "topology", None) or _v(s, "ref_type", "") == "inference" for s in sources)
            and bool(re.search(r"没有找到名为|未找到名为|未检索到名为|查无此对象", _v(result, "answer", "") or "")))


def _infer_status(result: Any, sources: list[Any], trace: list[dict], quality: str) -> str:
    if _v(result, "failed", False) or quality == "failed":
        return "unavailable"
    quotes = [str(_v(s, "quote", "") or "") for s in sources]
    if any("同名记录需要消歧" in q or "请用带作用域的完整名称" in q for q in quotes):
        return "ambiguous"
    if any("未能在当前图谱中定位指定端点" in q for q in quotes):
        return "object_not_found"
    observed = [r for r in _trace(result) if r.get("tool")]
    answer = str(_v(result, "answer", "") or "")
    answer_not_found = bool(re.search(
        r"没有找到名为|不存在(?:编号|该对象|所问|名为)|项目中?不存在|没有名为|不存在名为|未找到名为|"
        r"未检索到名为|查不到|找不到|未找到(?:该|指定)?(?:系统|对象)|"
        r"未检索到(?:该|指定)?(?:系统|对象)|未能在当前图谱定位",
        answer,
    ))
    if (answer_not_found and not any((_v(s, "topology", None) or {}).get("routes") for s in sources)) or (
        not any(_v(s, "topology", None) for s in sources)
        and observed and all(r.get("tool") == "find" and int(r.get("count") or 0) == 0 for r in observed)
    ):
        return "object_not_found"
    quotes = [str(_v(s, "quote", "") or "") for s in sources]
    if not any((_v(s, "topology", None) or {}).get("routes") for s in sources) and any(re.search(r"在(?:最多\s*\d+\s*跳的检索范围|本次范围)内未找到连接路径", q) for q in quotes) and not any(
        (_v(s, "topology", None) or {}).get("partial") or (_v(s, "topology", None) or {}).get("truncated")
        for s in sources
    ):
        return "no_match_in_scope"
    if quality == "fallback":
        return "unavailable"
    partial = any(
        (_v(s, "topology", None) or {}).get("partial") or (_v(s, "topology", None) or {}).get("truncated")
        or (_v(s, "verified_claims", None) or {}).get("partial")
        for s in sources
    )
    diag_reason = str(_diagnostics(result, trace).get("reason") or "")
    if partial or quality == "partial" or any(
        k in diag_reason for k in ("超时", "预算", "截断", "部分")
    ):
        return "partial"
    if not any(_v(s, "topology", None) for s in sources) and not any(
        _v(s, "ref_type", "") == "inference" for s in sources
    ):
        gap = any(
            _v(s, "predicate", "") in ("连通范围核对", "路径核对", "共享关系核对", "直接关系核对", "关系核对")
            for s in sources
        )
        if gap:
            return "no_match_in_scope"
    return "ok"


def _structured_status(mode: str, result: Any, sources: list[Any], trace: list[dict],
                       quality: str, routes: list[dict], partial: bool,
                       routes_truncated: bool, stop_reason: str | None,
                       target_count: int = 0) -> str:
    if _v(result, "failed", False) or quality == "failed":
        return "unavailable"
    quotes = [str(_v(s, "quote", "") or "") for s in sources]
    if any("同名记录需要消歧" in q or "请用带作用域的完整名称" in q for q in quotes):
        return "ambiguous"
    if any("未能在当前图谱中定位指定端点" in q for q in quotes):
        return "object_not_found"
    if _confirmed_miss(result, sources, trace):
        return "object_not_found"
    if quality == "fallback":
        return "unavailable"
    if partial or routes_truncated or quality == "partial" or stop_reason:
        return "partial"
    inferences = [s for s in sources if _v(s, "ref_type", "") == "inference"
                   or (_v(s, "verified_claims", None) or {}).get("operation") == "rule_proof"]
    if mode in ("shared", "paths", "neighbors", "related", "direct") and not routes and not inferences and not target_count:
        return "no_match_in_scope"
    return "ok"


def build_topology_result(result: Any, *, question: str | None = None,
                          query: Any = None, snapshot_id: str | None = None,
                          trace_id: str | None = None, status: str | None = None,
                          stop_reason: str | None = None, spec: dict | None = None) -> dict:
    """Build the topology.v1 contract from a QAResult-like object.

    When ``spec`` (or ``query.structured_spec``) is provided, intent, targets,
    status and scope are derived from structured anchors/predicates/types/
    direction/budget rather than parsing Chinese question wording.
    """
    trace = _trace(result)
    sources = _sources(result)
    if spec is None and query is not None:
        candidate = getattr(query, "structured_spec", None)
        if isinstance(candidate, dict):
            spec = candidate
    structured = bool(_spec_mode(spec))
    spec_target_types = []
    spec_target_ids = []
    spec_anchor_ids = []
    if structured:
        raw_types = spec.get("target_types")
        if isinstance(raw_types, str):
            raw_types = [raw_types]
        if not isinstance(raw_types, list):
            raw_types = []
        if spec.get("target_type"):
            raw_types = [*raw_types, spec["target_type"]]
        spec_target_types = list(dict.fromkeys(str(x) for x in raw_types if isinstance(x, str) and x))
        for raw in (spec.get("target_ids") or []):
            if raw is not None and str(raw) not in spec_target_ids:
                spec_target_ids.append(str(raw))
        for raw in (spec.get("anchor_ids") or []):
            if raw is not None and str(raw) not in spec_anchor_ids:
                spec_anchor_ids.append(str(raw))
    failed = bool(_v(result, "failed", False))
    quality = _quality(result, trace, failed)
    question = str(question or _v(query, "question", "") or "")
    nodes = _collect_nodes(sources)
    routes: list[dict] = []
    targets: list[str] = []
    target_ids: list[str] = []
    targets_total = 0
    routes_truncated = False
    partial = False
    anchors: list[str] = []
    anchor_ids: list[str] = []
    route_groups: list[tuple[dict, dict, int, int]] = []
    for idx, src in enumerate(sources, 1):
        _claims = _v(src, "verified_claims", None) or {}
        if isinstance(_claims, dict) and _claims.get("partial"):
            partial = True
        topo = _v(src, "topology", None)
        if isinstance(topo, dict) and topo.get("context_only"):
            continue
        if not isinstance(topo, dict):
            # Pair/direct evidence may carry path_details without a Topology
            # payload; project those verified rows into contract routes too.
            rows = _v(src, "path_details", None) or []
            if rows:
                file_name = str(_v(src, "doc_file", "") or "")
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    row_nodes = row.get("nodes") or []
                    if not row_nodes:
                        continue
                    nodes_map = {n.get("id"): {"id": n.get("id"), "name": n.get("name"),
                                               "kind": n.get("kind")}
                                 for n in row_nodes if isinstance(n, dict)}
                    nodes.update({k: v for k, v in nodes_map.items() if k not in nodes})
                    route_edges = row.get("edges") or []
                    topo_edges = []
                    route_edge_idx = []
                    for e in route_edges:
                        if not isinstance(e, dict):
                            route_edge_idx.append(None)
                            continue
                        src_id = e.get("src")
                        dst_id = e.get("dst")
                        if src_id is None or dst_id is None:
                            # detail rows only have reverse flag; derive from order
                            pos = len(route_edge_idx)
                            a_n = row_nodes[pos] if pos < len(row_nodes) else {}
                            b_n = row_nodes[pos + 1] if pos + 1 < len(row_nodes) else {}
                            src_id, dst_id = a_n.get("id"), b_n.get("id")
                            if e.get("reverse"):
                                src_id, dst_id = dst_id, src_id
                        topo_edges.append({
                            "src": src_id, "dst": dst_id, "predicate": e.get("predicate"),
                            "doc": e.get("doc"), "file": e.get("file") or file_name,
                            "chunk": e.get("chunk"), "fact_id": e.get("fact_id"),
                            "status": e.get("status"),
                        })
                        route_edge_idx.append(len(topo_edges) - 1)
                    ids = [n.get("id") for n in row_nodes]
                    target_id = ids[-1] if ids else None
                    fake_topo = {"edges": topo_edges}
                    fake_route = {"nodes": ids, "edges": route_edge_idx, "target": target_id,
                                  "via": None, "kind": "direct" if len(ids) == 2 else "chain",
                                  "basis": row.get("basis") or _v(src, "predicate", "") or ""}
                    item = _route_contract(fake_topo, fake_route, idx, nodes)
                    if item.get("edges"):
                        route_groups.append((item, fake_topo, idx, target_id))
            continue
        targets_total = max(targets_total, int(topo.get("targets_total") or 0))
        partial |= bool(topo.get("partial"))
        routes_truncated |= bool(topo.get("truncated"))
        anchor = topo.get("anchor")
        if anchor is not None:
            name = _node_name(nodes, anchor)
            if name and str(anchor) not in anchor_ids:
                anchors.append(name)
                anchor_ids.append(str(anchor))
        for route in topo.get("routes") or []:
            if not isinstance(route, dict):
                continue
            if topo.get("evidence_only") and route.get("nodes"):
                origin = route["nodes"][0]
                if str(origin) not in anchor_ids:
                    anchors.append(_node_name(nodes, origin))
                    anchor_ids.append(str(origin))
            item = _route_contract(topo, route, idx, nodes)
            route_groups.append((item, topo, idx, route.get("target")))
    mode = _spec_mode(spec)
    if structured:
        if spec_target_types:
            allowed_kinds = set(spec_target_types)
            route_groups = [
                row for row in route_groups
                if str((nodes.get(row[3]) or {}).get("kind") or "") in allowed_kinds
            ]
        if spec_target_ids:
            allowed_ids = set(spec_target_ids)
            route_groups = [row for row in route_groups if str(row[3]) in allowed_ids]
        pred_filter = str(spec.get("predicate") or "").strip()
        if pred_filter and mode in ("neighbors", "direct"):
            route_groups = [
                row for row in route_groups
                if any(str(e.get("predicate") or "") == pred_filter for e in row[0].get("edges") or [])
            ]

    # Determine answer targets from semantic constraints when available:
    # shared facts (peers/meetings), requested target kind, or asked predicate.
    kinds_in_graph = {str(n.get("kind")) for n in nodes.values() if n.get("kind")}
    shared_q = (mode == "shared") if structured else bool(re.search(r"共用|共享|共同|共有|交集|重合|横向|跨系统", question or ""))
    direct_q = (mode == "direct") if structured else bool(re.search(r"直接.{0,8}(?:调用|关系|连接)|是否直接|直接调用", question or ""))
    target_names: list[str] = []
    target_ids_out: list[str] = []
    if shared_q and not direct_q:
        for src in sources:
            claims = _v(src, "verified_claims", None) or {}
            if not isinstance(claims, dict):
                continue
            for group in claims.get("groups") or []:
                if not isinstance(group, dict):
                    continue
                names_for_group = list(group.get("peers") or []) or list(group.get("meetings") or [])
                for name in names_for_group:
                    if structured and spec_target_types:
                        kinds_for_name = {
                            str(n.get("kind") or "") for n in nodes.values()
                            if str(n.get("name") or "") == str(name)
                        }
                        if kinds_for_name and not (kinds_for_name & set(spec_target_types)):
                            continue
                    if name and name not in target_names:
                        target_names.append(str(name))
                        target_ids_out.append("")
    target_kind = None
    if not structured:
        for kind in sorted(kinds_in_graph, key=len, reverse=True):
            if kind and re.search(
                rf"(?:哪些|哪个|哪台|哪几|什么|哪种|何种|所有|全部)\s*(?:的)?[^，。？?\n]{{0,4}}{re.escape(kind)}",
                question or "",
            ):
                target_kind = kind
                break
    pred_tokens = [] if structured else [
        t for t in ("调用", "使用", "运行", "托管", "属于", "连接", "部署", "依赖", "访问", "包含")
        if t in (question or "")
    ]
    filtered = [
        (item, topo, idx, target) for item, topo, idx, target in route_groups
        if not direct_q or item.get("kind") in ("direct", "chain", "shared", "identity", "upstream")
    ]
    if target_kind:
        by_kind = [
            row for row in filtered
            if str((nodes.get(row[3]) or {}).get("kind") or "") == target_kind
        ]
        if by_kind:
            filtered = by_kind
    m_to = None if structured else (
        re.search(r"(?:到|至)\s*([^\s，。？?]{1,40})", question or "")
        or re.search(r"查\s*([^\s，。？?]{1,40})", question or "")
    )
    if m_to and not shared_q:
        token = _norm(m_to.group(1)).casefold()
        names_in_routes = {_norm(item.get("target")).casefold() for item, _t, _i, _x in filtered}
        by_name = [
            row for row in filtered
            if _norm(row[0].get("target")).casefold() in token
            or token.startswith(_norm(row[0].get("target")).casefold())
        ]
        if by_name:
            filtered = by_name
    if pred_tokens and not shared_q:
        by_pred = []
        for item, topo, idx, target in filtered:
            preds = " ".join(str(e.get("predicate") or "") for e in item.get("edges") or [])
            if any(tok in preds for tok in pred_tokens):
                by_pred.append((item, topo, idx, target))
        if by_pred:
            filtered = by_pred
    # Labels may be identical across domains. Count endpoints by ID and use
    # names only for claims that have no corresponding materialized route.
    by_name = {}
    for item, _, _, _ in route_groups:
        if item.get("target") and item.get("target_id"):
            by_name.setdefault(item["target"], {})[str(item["target_id"])] = None
    globally_truncated = routes_truncated or targets_total > sum(map(len, by_name.values()))
    if target_names:
        routes = [item for item, _topo, _idx, _target in route_groups]
        pairs = []
        for name in target_names:
            identifiers = list(by_name.get(name) or [""])
            for identifier in identifiers:
                if spec_target_ids and identifier and identifier not in set(spec_target_ids):
                    continue
                pairs.append((name, identifier or next(iter(identifiers), "")))
        # Stable dedupe of exact (name, id) pairs while keeping same-name IDs.
        seen_pairs = set()
        pairs = [
            (name, ident) for name, ident in pairs
            if not ((name, ident) in seen_pairs or seen_pairs.add((name, ident)))
        ]
        target_names = [name for name, _ in pairs]
        target_ids_out = [identifier for _, identifier in pairs]
        if spec_target_ids:
            routes = [
                item for item in routes
                if not item.get("target_id") or str(item.get("target_id")) in set(spec_target_ids)
            ]
        narrowed = True
    else:
        routes = [item for item, _topo, _idx, _target in filtered]
        seen_targets = set()
        for item in routes:
            target = item.get("target")
            identifier = str(item.get("target_id") or "")
            key = ("id", identifier) if identifier else ("name", target)
            if target and key not in seen_targets:
                seen_targets.add(key)
                target_names.append(target)
                target_ids_out.append(identifier)
        narrowed = bool(target_kind or pred_tokens)
    diag = _diagnostics(result, trace)
    if status:
        inferred_status = status
    elif structured:
        route_count = len([r for r in route_groups if r[0].get("routes") is not None])
        inferred_status = _structured_status(
            mode, result, sources, trace, quality,
            [item for item, _topo, _idx, _target in route_groups],
            partial, routes_truncated, stop_reason, len(target_names),
        )
    else:
        inferred_status = _infer_status(result, sources, trace, quality)
    # A graph miss and a cited document answer are different scopes.
    if inferred_status == "no_match_in_scope" and any(
        _v(src, "predicate", "") in ("共同关系原文", "对象原文", "身份定义")
        and f"[{i}]" in str(_v(result, "answer", ""))
        for i, src in enumerate(sources, 1)
    ):
        inferred_status = "partial"
    if inferred_status == "no_match_in_scope":
        targets, target_ids = [], []
        routes = []
        target_count = 0
        total = 0
        routes_truncated = False
    else:
        targets, target_ids = target_names, target_ids_out
        target_count = len(targets)
        if globally_truncated:
            total = max(targets_total, target_count)
        else:
            total = target_count if narrowed else (targets_total or target_count)
    aggregates = [(_v(src, "verified_claims") or {}) for src in sources
                  if (_v(src, "verified_claims") or {}).get("operation") == "aggregate"]
    if aggregates:
        targets = [item["heading"] for item in aggregates if item.get("heading")]
        target_ids = [str(item["group_ids"][0]) for item in aggregates if item.get("group_ids")]
        total = target_count = len(targets)
    routes_complete = not routes_truncated and len(routes) >= target_count
    complete = (
        not partial and not routes_truncated and target_count >= total
        and inferred_status in ("ok", "no_match_in_scope") and not stop_reason
        and quality == "complete"
    )
    reasons = []
    if partial:
        reasons.append("partial_evidence")
    if routes_truncated or target_count < total:
        reasons.append("route_or_target_limit")
    if quality == "fallback":
        reasons.append("model_unavailable")
    if len(sources) >= 40:
        reasons.append("source_budget")
    if stop_reason:
        reasons.append(stop_reason)
    diag_reason = str(diag.get("reason") or "")
    if "超时" in diag_reason:
        reasons.append("time_budget")
    if not reasons and inferred_status not in ("ok", "no_match_in_scope"):
        reasons.append(inferred_status)
    truncated_reason = stop_reason or (reasons[0] if reasons else None)

    snapshot = diag.get("graph_generation")
    pid = _v(query, "project_id", None) if query is not None else None
    if snapshot_id or _v(query, "retrieval_snapshot"):
        snapshot = snapshot_id or _v(query, "retrieval_snapshot")
    elif pid is None:
        src_doc = next((_v(s, "source_document_id", None) for s in sources if _v(s, "source_document_id", None)), None)
        snapshot = snapshot or (f"document-{src_doc}" if src_doc is not None else "current")
    else:
        snapshot = f"project-{pid}-{snapshot}" if snapshot else f"project-{pid}"
    kinds_in_graph = {str(n.get("kind")) for n in nodes.values() if n.get("kind")}
    resource_type = None
    if structured:
        cond = spec.get("shared_condition")
        if isinstance(cond, dict):
            resource_type = str(cond.get("meeting_type") or cond.get("type") or cond.get("meeting") or "") or None
        elif isinstance(cond, str) and cond.strip():
            resource_type = cond.strip()
        if not resource_type:
            resource_type = str(spec.get("resource_type") or spec.get("meeting_type") or "") or None
    else:
        shared_match = re.search(r"(?:共用|共享|共同)\s*([^\s，。？?]{1,20})", question or "")
        if shared_match:
            token = shared_match.group(1)
            resource_type = next((k for k in kinds_in_graph if k and k in token), None)
        if resource_type is None:
            resource_type = next(
                (k for k in kinds_in_graph if k and k in (question or "")), None
            )
    max_hops = None
    if structured:
        try:
            max_hops = int(spec.get("hops") or spec.get("max_hops") or 0) or None
        except (TypeError, ValueError):
            max_hops = None
    if max_hops is None:
        max_hops = _hops_from_question(question)
    if max_hops is None and query is not None:
        max_hops = int(_v(query, "max_expansion_hops", 0) or 0) or None
    if structured and spec_anchor_ids:
        anchor_ids = list(spec_anchor_ids)
        anchors = [_node_name(nodes, int(x) if str(x).isdigit() else x, str(x)) for x in spec_anchor_ids]
    scope = {
        "anchor": anchors[0] if anchors else None,
        "anchor_id": anchor_ids[0] if anchor_ids else None,
        "anchors": anchors,
        "anchor_ids": anchor_ids,
        "resource_type": resource_type,
        "max_hops": max_hops,
    }
    if structured:
        scope.update({
            "mode": mode,
            "direction": spec.get("direction") or "both",
            "predicate": spec.get("predicate"),
            "predicate_id": spec.get("predicate_id"),
            "target_types": spec_target_types,
            "target_ids": spec_target_ids,
            "budget_ms": spec.get("budget_ms"),
            "shared_condition": spec.get("shared_condition"),
            "query_spec": spec,
        })
    return {
        "schema_version": CONTRACT_VERSION,
        "snapshot_id": str(snapshot),
        "status": inferred_status,
        "intent": "aggregate" if aggregates else _intent(trace, sources, question, spec),
        "scope": scope,
        "targets": targets,
        "target_ids": target_ids,
        "total": int(total),
        "complete": bool(complete),
        "routes_complete": bool(routes_complete),
        "next_cursor": None,
        "truncated_reason": truncated_reason,
        "routes": routes,
        "inferences": _inferences(sources, nodes),
        "quality": quality,
        "trace_id": trace_id or (_v(query, "trace_id", None) if query is not None else None),
        "evidence_count": len(sources),
    }


def ensure_result_contract(result: Any, *, question: str | None = None,
                           query: Any = None, snapshot_id: str | None = None,
                           trace_id: str | None = None, reuse: bool = False) -> dict:
    """Attach/reuse the contract on a QAResult-like object and return it."""
    current = _v(result, "result", None)
    if reuse and isinstance(current, dict) and current.get("schema_version") == CONTRACT_VERSION:
        return current
    # Rebuild when answer/status may have changed (streaming or history replay).
    contract = build_topology_result(
        result, question=question, query=query, snapshot_id=snapshot_id, trace_id=trace_id
    )
    try:
        if isinstance(result, dict):
            result["result"] = contract
        else:
            setattr(result, "result", contract)
    except Exception:
        pass
    return contract


def serialize_qa_result(result: Any, *, question: str | None = None, query: Any = None,
                        quality: str | None = None, snapshot_id: str | None = None) -> dict:
    """One serializer for non-stream HTTP, SSE done and history responses."""
    trace = _trace(result)
    sources = _sources(result)
    failed = bool(_v(result, "failed", False))
    contract = ensure_result_contract(result, question=question, query=query, snapshot_id=snapshot_id)
    q = quality or _quality(result, trace, failed)
    payload = {
        "answer": _v(result, "answer", "") or "",
        "sources": [s.model_dump() if hasattr(s, "model_dump") else s for s in sources],
        "confidence": float(_v(result, "confidence", 0.0) or 0.0),
        "reasoning_path": list(_v(result, "reasoning_path", None) or []),
        "retrieval_trace": trace,
        "model": _v(result, "model", None),
        "latency_ms": int(_v(result, "latency_ms", 0) or 0),
        "repair_rounds": int(_v(result, "repair_rounds", 0) or 0),
        "failed": failed,
        "retrieval_log": _v(result, "retrieval_log", None) or {},
        "quality": q,
        "result": contract,
    }
    return payload
