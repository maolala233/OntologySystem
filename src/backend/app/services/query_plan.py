"""Resolve peer and common-object constraints separately against the project ontology."""

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class SharedPlan:
    targets: frozenset[int] | None
    meetings: frozenset[int] | None
    unresolved: str = ""
    predicate: str = ""


def _resolve(graph, term):
    if not term or term in {"对象", "其他对象", "资源", "关系", "关联", "节点", "系统", "项目", "业务"}:
        return None
    # 角色解析器（规则驱动，快照内缓存）：已知角色返回成员（可能为空=计划缺口），
    # 未知术语返回 None，回落到 kind/tag/名称解析。
    resolver = getattr(graph, "resolve_role", None)
    if resolver is not None:
        role_ids = resolver(term)
        if role_ids is not None:
            return role_ids
    kinds = graph.kinds.get(term, ())
    if kinds:
        return frozenset(i for i, n in graph.nodes.items() if n.kind in kinds or n.props.get("category") in kinds)
    ids = graph.tags.get(term, set()) | graph.name_roles.get(term, set())
    # Name matching is only a recall signal for a role, never an identity key.
    resolved = frozenset(
        ids
        | {
            i
            for i, n in graph.nodes.items()
            if any(
                term in str(v).lower()
                for v in (n.label, n.props.get("name"), n.props.get("role"), n.props.get("category"))
                if v
            )
        }
    )
    return resolved


def shared_plan(graph, question, selected, pair, kinds, role):
    q = question.lower().strip(" 。？?")
    for i in selected:
        q = q.replace(graph.nodes[i].label.lower(), " ")
    match = re.search(r"哪些(.+?)(?:有|共同|共享|共有|共用|使用同一|存在)", q)
    target = match.group(1).strip() if match and not pair else ""
    noun = re.search(
        r"(共用|共享|共同使用|共同委托|共同依赖|使用同一)(?:了|的|哪些|同一|同一个|同一台)*([^，。？?]+)$", q
    )
    meeting = noun.group(2).strip() if noun else ""
    if meeting.startswith(("资源具体", "资源分别")) or meeting.endswith(("关系", "联系", "关联", "吗")):
        meeting = ""
    predicate = noun.group(1)[2:] if noun and noun.group(1).startswith("共同") else ""
    resolve = getattr(graph, "resolve_term", None)
    targets = resolve(target) if resolve else _resolve(graph, target)
    meetings = resolve(meeting) if resolve else _resolve(graph, meeting)
    if targets == frozenset() or meetings == frozenset():
        return SharedPlan(targets, meetings, target if targets == frozenset() else meeting)
    if not target and not meeting and kinds:
        allowed = set().union(*kinds)
        ids = frozenset(i for i, n in graph.nodes.items() if n.kind in allowed)
        if pair:
            meetings = ids
        else:
            targets = ids
    if not target and not meeting and not kinds and role:
        if pair:
            meetings = frozenset(role)
        else:
            targets = frozenset(role)
    return SharedPlan(targets, meetings, predicate=predicate)
