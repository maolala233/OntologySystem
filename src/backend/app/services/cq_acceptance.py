"""Optional structured CQ criteria over directed, source-backed paths.

支持两类验收条件（answer_criteria JSON）：

1. expected_path（旧口径，保持兼容）
   {"expected_path": {"subject": "...", "predicates": ["..."], "targets": ["..."], "count": 1}}

2. expected_shared（双分支交点，指南 P1-1）
   {"expected_shared": {"anchor": "...", "targets": ["..."],
                        "meetings": ["..."], "min_targets": 1, "hops": 4}}
   断言 anchor 与每个预期目标分别经由（可身份等价的）共同对象相连，
   目标可位于任意层级；meetings 校验共同对象集合（名称后缀容忍）。

失败时给出 gap/action/needs_rebuild 分流（指南 §6），便于决定"补抽"还是
"只重算身份/查查询逻辑"。
"""

import json
import re

_GAP = {
    "invalid_spec": ("invalid_spec", "验收条件格式错误：请按模板填写起点/端点/谓词", False),
    "anchor_missing": ("anchor_missing", "起点对象未入库：先核对原文是否出现；有原文则定向补抽实体", True),
    "edge_missing": ("edge_missing", "缺少有向关系边：按原文切片定向补抽并复验方向", True),
    "target_missing": ("target_missing", "预期目标对象未入库：核对原文与实体抽取，做定向补抽", True),
    "targets_mismatch": ("targets_mismatch", "图中有路径但目标集合不符：核对身份映射、排除条件与分页", False),
    "count_mismatch": ("count_mismatch", "目标数量不符：先核对身份归并与目标口径", False),
    "meeting_mismatch": ("meeting_mismatch", "共享交点与预期不符：核对关系方向、身份匹配与过滤条件", False),
    "no_shared_fact": ("no_shared_fact", "未检索到共享事实：核对原文是否记录；有原文再查实体/边/身份", None),
}


def _result(answerable, coverage, missing, source_count, answer="", gap=None):
    out = dict(answerable=answerable, coverage=coverage, missing=missing, source_count=source_count, answer=answer)
    if gap:
        code, action, rebuild = _GAP.get(gap, (gap, "", None))
        out.update(gap=code, action=action, needs_rebuild=rebuild)
    return out


def criterion(text):
    """解析 answer_criteria；expected_shared 返回整个 spec，旧 expected_path 返回其内容。"""
    try:
        data = json.loads(text or "")
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if "expected_shared" in data:
        return data
    if "expected_path" in data:
        return data["expected_path"] or {}
    return None


def _norm(s):
    return "".join(str(s or "").lower().split())


def repair_plan(index, spec, result):
    """缺口 → 定向补抽计划（指南 P1-1）。

    只生成确定性计划，不执行重建：列出需要核对的实体与原文锚点，
    交给抽取/补抽执行器；调用方按"无新增事实即停止"的规则收尾。
    """
    if not isinstance(result, dict) or not result.get("gap"):
        return None
    if result.get("gap") in ("budget_exceeded", "invalid_spec"):
        return None
    if result.get("needs_rebuild") is not True and result.get("needs_rebuild") is not None:
        return None
    names: list[str] = []
    if isinstance(spec, dict) and "expected_shared" in spec:
        shared = spec["expected_shared"] or {}
        names = [shared.get("anchor")] if isinstance(shared, dict) else []
    elif isinstance(spec, dict):
        names = [spec.get("subject")]
    entities = []
    seen = set()
    for name in names:
        if not isinstance(name, str) or not name.strip():
            continue
        for i in sorted(index.names.get(_norm(name), set()))[:2]:
            if i in seen:
                continue
            seen.add(i)
            node = index.nodes[i]
            entities.append({"id": i, "name": node.label, "kind": node.kind, "doc": node.doc, "chunk": node.chunk})
    return {
        "gap": result.get("gap"),
        "action": result.get("action") or "按缺口定向补抽并复验",
        "entities": entities[:8],
        "execute": "rerun_extraction",
        "note": "只对涉及上述实体的切片补抽；每轮记录新增有效事实与成本，无新增即停止。",
    }


def assess(index, spec, *, question=None):
    """按 spec 类型分派：expected_shared 走双分支交点；其余保持旧有向路径口径。"""
    if isinstance(spec, dict) and "expected_shared" in spec:
        return assess_shared(index, spec["expected_shared"], question=question)
    return _assess_path(index, spec)


def _assess_path(index, spec):
    def fail(reason, gap):
        return _result(False, 0.0, reason, 0, gap=gap)

    if not isinstance(spec, dict):
        return fail("验收条件格式错误", "invalid_spec")
    subject = spec.get("subject")
    steps = spec.get("predicates")
    targets = spec.get("targets")
    count = spec.get("count")
    if not (
        isinstance(subject, str)
        and subject.strip()
        and isinstance(steps, list)
        and 1 <= len(steps) <= 128
        and all(isinstance(s, str) and s.strip() for s in steps)
        and (targets is not None or count is not None)
        and (
            targets is None
            or (isinstance(targets, list) and targets and all(isinstance(t, str) and t.strip() for t in targets))
        )
        and (count is None or (type(count) is int and count > 0))
    ):
        return fail("请指定起点、1 至 128 个有向谓词及预期目标集合或正整数数量", "invalid_spec")
    seeds = index.names.get(_norm(subject), set())
    if len(seeds) != 1:
        return fail("起点缺失或同名，请核对唯一标识", "anchor_missing")
    frontier = {next(iter(seeds))}
    remaining = 50000
    for step in steps:
        remaining -= sum(len(index.down.get(i, ())) for i in frontier)
        if remaining < 0:
            return fail("路径搜索已达到计算预算，尚未完整核对", "budget_exceeded")
        frontier = {edge.dst for i in frontier for edge in index.down.get(i, ()) if edge.predicate == step}
        if not frontier:
            return fail(f"缺少可定位的有向关系 {step}", "edge_missing")
    groups = {}
    for i in frontier:
        node = index.nodes[i]
        groups.setdefault(node.mapped_identity or i, set()).add(node.label)
    labels = set().union(*groups.values())
    labels_match = targets is None or (set(targets) == labels and len(groups) == len(labels))
    count_match = count is None or count == len(groups)
    ok = labels_match and count_match
    if ok:
        return _result(
            True, 1.0, "", len(groups), answer=f"命中 {len(groups)} 个目标，" + "、".join(sorted(labels)[:20])
        )
    gap = "count_mismatch" if labels_match else "targets_mismatch"
    return _result(False, 0.0, "目标集合或数量不匹配，请核对关系方向、来源及对象身份", len(groups), gap=gap)


def assess_shared(index, spec, *, question=None):
    """expected_shared：anchor 与预期目标经共同对象（含身份等价记录）相连。"""

    def fail(reason, gap, coverage=0.0):
        return _result(False, coverage, reason, 0, gap=gap)

    if not isinstance(spec, dict):
        return fail("验收条件格式错误", "invalid_spec")
    anchor = spec.get("anchor")
    mode = spec.get("mode", "contains")
    pairs = spec.get("pairs", [])
    targets = spec.get("targets", [])
    meetings = spec.get("meetings") or []
    hops = spec.get("hops", 4)
    min_targets = spec.get("min_targets")
    direction = str(spec.get("direction") or "downstream")
    valid = (
        isinstance(anchor, str)
        and anchor.strip()
        and mode in ("contains", "exact", "min_count")
        and isinstance(targets, list)
        and (targets or mode != "contains")
        and (mode != "min_count" or min_targets is not None)
        and isinstance(pairs, list)
        and all(isinstance(p, list) and len(p) == 2 and all(isinstance(v, str) and v.strip() for v in p) for p in pairs)
        and all(isinstance(t, str) and t.strip() for t in targets)
        and isinstance(meetings, list)
        and all(isinstance(m, str) and m.strip() for m in meetings)
        and type(hops) is int
        and 2 <= hops <= 8
        and direction in ("downstream", "upstream", "both")
        and (min_targets is None or (type(min_targets) is int and min_targets > 0))
    )
    if not valid:
        return fail(
            "请指定起点、预期目标集合、共同对象列表、2 至 8 跳预算（direction 可选 downstream/upstream/both）",
            "invalid_spec",
        )

    seeds = index.names.get(_norm(anchor), set())
    if len(seeds) != 1:
        return fail("起点缺失或同名，请核对唯一标识", "anchor_missing")

    from app.adapters.shared_paths import shared_sources

    # Legacy calls with no natural-language question use the anchor class.
    # No target label, meeting or expected pair is given to the retriever.
    query = question or f"{anchor}和哪些{index.nodes[next(iter(seeds))].kind}有共同关系"
    groups, trace = [], {}
    shared_sources(
        index,
        query,
        hops,
        full_groups=groups,
        explain=trace,
        directions={"upstream": ("down",), "both": ("up", "down")}.get(direction),
    )
    if trace.get("reason") not in (None, "no_qualified_match") or trace.get("selected") != 1:
        return fail("查询约束或起点未解析，无法完成验收", "invalid_spec")

    def label(value):
        return re.sub(r"\s+\[[^\]]+\]$", "", value).strip()

    actual = {(peer, label(meeting)) for g in groups for peer in g["peers"] for meeting in g["meetings"]}
    peers = {a for a, _ in actual}
    common = {b for _, b in actual}
    expected = set(targets)
    unresolved = {t for t in expected if not index.names.get(_norm(t))}
    checks = [("目标", expected, peers)]
    if "meetings" in spec:
        checks.append(("共同对象", set(meetings), common))
    if "pairs" in spec:
        checks.append(("配对", {tuple(p) for p in pairs}, actual))
    issues = []
    scores = [1.0]
    for field, wanted, found in checks:
        missing = wanted - found
        extra = found - wanted if mode == "exact" else set()
        if missing or extra:
            scores.append(len(wanted & found) / max(1, len(wanted | extra)))
            for prefix, diff in (("未命中", missing), ("多出", extra)):
                if diff:
                    issues.append(prefix + field + "：" + "、".join(map(str, sorted(diff)[:10])))
    if min_targets and len(peers) < min_targets:
        scores.append(len(peers) / min_targets)
        issues.append(f"目标数 {len(peers)} < {min_targets}")
    gap = None
    if issues:
        if unresolved:
            gap = "target_missing"
        elif not groups:
            gap = "no_shared_fact"
        elif any("共同对象" in issue for issue in issues):
            gap = "meeting_mismatch"
        else:
            gap = "targets_mismatch"
    answer = (
        f"共享检索命中 {len(groups)} 组；目标："
        + "、".join(sorted(peers)[:20])
        + "；共同对象："
        + "、".join(sorted(common)[:20])
    )
    return _result(not issues, round(min(scores), 3), "；".join(issues), len(peers), answer=answer, gap=gap)
