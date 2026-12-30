# app/services/schema_warning_repair.py - 建议级警告的 AI 清理（2026-12-05）
# 与 pipeline_selfcheck 的分工：
#   · pipeline_selfcheck 只处理硬伤（环/悬空/自父/不可满足），动作是破坏性最小集；
#   · 本模块处理"建议级警告"（孤岛类/单子类链/兄弟层级/命名风格/超宽父类），
#     属于构造性修改——全部交给 AI 判断，但只在证据充分且置信度过阈值时才自动落地。
#
# 安全口径（用户 2026-12-05 定）：全部警告都让 AI 判断；高风险动作阈值更高，
# 并把"高风险 AI 代处理"的结果写入 schema.warning_repairs，供质量卡展示复核。
#   · 有实例 / 表格主体类：不允许 merge_alias（合并会让实例失去归属）；
#   · 只允许 set_parent / merge_alias / remove_parent / keep，禁止发明类名、禁止改名；
#   · 落地后复跑机检，出现任何硬伤 → 整轮回滚，绝不静默放行。
from __future__ import annotations

import copy
from datetime import datetime
from typing import Any, Callable, Optional

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.logging import logger

__all__ = [
    "WARNING_ACTIONS",
    "CONFIDENCE_THRESHOLDS",
    "collect_warning_material",
    "plan_warning_actions",
    "apply_warning_actions",
    "run_warning_repair",
]

WARNING_ACTIONS = ("set_parent", "merge_alias", "remove_parent", "keep")
# 风险档 → 自动落地所需最低置信度（用户要求"阈值相对高一些"）
# low：0 实例类补父类/去重边，纯附加；medium：1-4 实例类补父类、合并零实例子类；
# high：≥5 实例类改层级——必须接近确定才动，且结果在质量卡标红供复核。
CONFIDENCE_THRESHOLDS = {"low": 0.70, "medium": 0.75, "high": 0.90}
MAX_ACTIONS = 20
MAX_WARNINGS_IN_PROMPT = 40
MAX_PROMPT_CHARS = 12000
MAX_CLASS_LABELS = 260
AUDIT_LIMIT = 60

_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": list(WARNING_ACTIONS)},
                    "label": {"type": "string"},
                    "parent": {"type": "string"},
                    "into": {"type": "string"},
                    "confidence": {"type": "number"},
                    "reason": {"type": "string"},
                },
                "required": ["action", "confidence", "reason"],
            },
        },
    },
    "required": ["actions"],
}

SYSTEM_PROMPT = (
    "你是本体结构整理器。给定 TBox 机检产生的**建议级警告**（不是硬伤问题）和类清单，"
    "请判断哪些可以安全地自动修正。允许动作只有四种：\n"
    "1. set_parent：给类补一个已存在的父类（用于孤岛类、层次缺失）；\n"
    "2. merge_alias：把一个类并入更通用的已有类作别名（用于零实例子类收敛）；\n"
    "3. remove_parent：断开某类到某父类的 is-a（用于兄弟层级没对齐时去掉多余的上层边）；\n"
    "4. keep：保留现状（警告不成立、证据不足、或修改会丢数据）。\n"
    "硬性规则：\n"
    "· 有实例的类、表格主体类禁止 merge_alias（实例会失去归属）；\n"
    "· 禁止发明新类名、禁止改名、禁止创造不在类清单里的父类；\n"
    "· 单子类链若父子都有实例，通常是真实层级，选择 keep；\n"
    "· 拿不准就 keep——宁少勿多；\n"
    "· confidence 取 0~1，只有证据明确才给高分（≥0.85）；给每条动作用一句话说明依据。\n"
    "只输出一个 JSON 对象，结构严格遵循给定 JSON Schema。"
)


def _txt(v: Any) -> str:
    return str(v or "").strip()


def _labels(v: Any) -> list[str]:
    if isinstance(v, (list, tuple, set)):
        return [_txt(x) for x in v if _txt(x)]
    label = _txt(v)
    return [label] if label else []


def _class_parents(c: dict) -> list[str]:
    return _labels(c.get("parent_classes")
                   or ([c.get("parent")] if c.get("parent") else []))


def _active_labels(schema: dict) -> set[str]:
    archived = {_txt(a.get("label")) for a in (schema.get("archived_classes") or [])
                if isinstance(a, dict) and _txt(a.get("label"))}
    return {_txt(c.get("label")) for c in (schema.get("classes") or [])
            if isinstance(c, dict) and _txt(c.get("label"))} - archived


# ── 素材 ──────────────────────────────────────────────────────────────────────

def collect_warning_material(schema: dict, warnings: list[dict],
                             counts: dict[str, int],
                             table_subjects: set[str],
                             max_items: int = MAX_WARNINGS_IN_PROMPT
                             ) -> tuple[str, list[dict]]:
    """把警告整理成 LLM 素材（预算内截断）。返回 (material, 参与判断的警告)。"""
    active = _active_labels(schema)
    by_label = {_txt(c.get("label")): c for c in (schema.get("classes") or [])
                if isinstance(c, dict) and _txt(c.get("label"))}
    picked: list[dict] = []
    lines: list[str] = []
    chars = 0
    for w in warnings:
        rule = _txt(w.get("rule"))
        orig_classes = _labels(w.get("classes"))
        classes = [c for c in orig_classes if c in active]
        if not classes:
            continue  # 只涉及归档类的警告不处理（活跃视图看不到）
        # 层级类警告必须两端都活跃：一端已归档时信息不完整，交给 AI 容易误判
        if rule != "isolated_class" and len(classes) != len(orig_classes):
            continue
        message = _txt(w.get("message"))
        if len(classes) != len(orig_classes):
            message = f"{len(classes)} 个活跃类是孤岛（已排除归档类）"
        ev = []
        for c in classes[:8]:
            node = by_label.get(c) or {}
            bits = [f"实例 {int(counts.get(c, 0) or 0)}"]
            if c in table_subjects:
                bits.append("表格主体")
            ps = _class_parents(node)
            if ps:
                bits.append("父类 " + "/".join(ps[:3]))
            definition = _txt(node.get("definition"))[:60]
            if definition:
                bits.append("定义「" + definition + "」")
            ev.append(f"{c}（{'，'.join(bits)}）")
        line = f"- [{rule}] {message[:180]}\n  涉及：" + "；".join(ev)
        if chars + len(line) > MAX_PROMPT_CHARS or len(picked) >= max_items:
            lines.append("- （素材超出预算，其余警告本轮不处理）")
            break
        picked.append({**w, "classes": classes})
        lines.append(line)
        chars += len(line)
    labels = sorted(active)[:MAX_CLASS_LABELS]
    material = ("【建议级警告】\n" + "\n".join(lines)
                + "\n\n【现有活跃类名（只能从这里选父类/并入目标）】\n"
                + "、".join(labels))
    return material, picked


# ── 计划与守卫 ────────────────────────────────────────────────────────────────

def _risk_of(action: str, label: str, counts: dict[str, int],
             table_subjects: set[str]) -> str:
    if action == "remove_parent":
        return "low"
    n = int(counts.get(label, 0) or 0)
    if action == "set_parent":
        return "high" if n >= 5 else ("medium" if n > 0 else "low")
    if action == "merge_alias":
        return "medium"  # 有实例/表格主体在守卫里直接拒绝
    if action == "keep":
        return "low"
    return "high"


def _would_cycle(by_label: dict[str, dict], child: str, parent: str) -> bool:
    """把 child 挂到 parent 下是否成环（沿 parent 向上能走到 child）。"""
    seen: set[str] = set()
    cur = parent
    while cur and cur not in seen:
        if cur == child:
            return True
        seen.add(cur)
        node = by_label.get(cur)
        if node is None:
            return False
        parents = _class_parents(node)
        cur = parents[0] if parents else ""
    return False


def plan_warning_actions(schema: dict, warnings: list[dict],
                         counts: dict[str, int], table_subjects: set[str],
                         llm_call: Optional[Callable[..., Any]] = None
                         ) -> tuple[list[dict], dict]:
    """调 LLM 产出动作，并做确定性预校验（不修改 schema）。

    返回 (可进入落地的动作, 统计)。动作已带 risk/confidence/有效标记。
    """
    stats = {"warnings": len(warnings), "proposed": 0, "kept": 0,
             "rejected": 0, "skipped_low_confidence": 0}
    if not warnings or llm_call is None:
        return [], stats
    material, picked = collect_warning_material(
        schema, warnings, counts, table_subjects)
    if not picked:
        return [], stats
    try:
        resp = llm_call(system_prompt=SYSTEM_PROMPT, user_prompt=material,
                        json_schema=_JSON_SCHEMA)
        actions = (resp or {}).get("actions") if isinstance(resp, dict) else []
    except Exception as e:  # noqa: BLE001 —— 建议级清理失败不阻塞构建
        logger.warning(f"[warning_repair] LLM 调用失败（跳过）: {e}")
        return [], stats
    if not isinstance(actions, list):
        return [], stats

    active = _active_labels(schema)
    by_label = {_txt(c.get("label")): c for c in (schema.get("classes") or [])
                if isinstance(c, dict) and _txt(c.get("label"))}
    planned: list[dict] = []
    for raw in actions[:MAX_ACTIONS]:
        if not isinstance(raw, dict):
            continue
        action = _txt(raw.get("action"))
        label = _txt(raw.get("label"))
        conf = raw.get("confidence")
        try:
            conf = float(conf)
        except (TypeError, ValueError):
            conf = 0.0
        conf = max(0.0, min(1.0, conf))
        reason = _txt(raw.get("reason"))[:300]
        item = {"action": action, "label": label, "confidence": round(conf, 3),
                "reason": reason}
        stats["proposed"] += 1
        if action not in WARNING_ACTIONS:
            item.update(applied=False, skipped_reason="不支持的动作")
            stats["rejected"] += 1
            planned.append(item)
            continue
        if action == "keep":
            item.update(applied=False, skipped_reason="AI 判断保留现状")
            stats["kept"] += 1
            planned.append(item)
            continue
        if label not in active or label not in by_label:
            item.update(applied=False, skipped_reason="类名不在活跃类清单")
            stats["rejected"] += 1
            planned.append(item)
            continue
        if action == "set_parent":
            parent = _txt(raw.get("parent"))
            item["parent"] = parent
            if parent not in active or parent == label:
                item.update(applied=False, skipped_reason="父类不合法")
            elif parent in _class_parents(by_label[label]):
                item.update(applied=False, skipped_reason="父类已存在")
            elif _would_cycle(by_label, label, parent):
                item.update(applied=False, skipped_reason="会形成层级环")
        elif action == "merge_alias":
            into = _txt(raw.get("into"))
            item["into"] = into
            if int(counts.get(label, 0) or 0) > 0:
                item.update(applied=False, skipped_reason="源类有实例，禁止合并")
            elif label in table_subjects:
                item.update(applied=False, skipped_reason="源类是表格主体，禁止合并")
            elif into not in active or into == label or into not in by_label:
                item.update(applied=False, skipped_reason="并入目标不合法")
            elif int(counts.get(into, 0) or 0) == 0 and into in table_subjects:
                item.update(applied=False, skipped_reason="并入目标是零实例表格主体")
        elif action == "remove_parent":
            parent = _txt(raw.get("parent"))
            item["parent"] = parent
            if parent not in _class_parents(by_label[label]):
                item.update(applied=False, skipped_reason="该父类关系不存在")
        if "applied" not in item:
            risk = _risk_of(action, label, counts, table_subjects)
            item["risk"] = risk
            threshold = CONFIDENCE_THRESHOLDS[risk]
            if conf < threshold:
                item.update(applied=False, skipped_reason=(
                    f"置信度 {conf:.2f} 低于 {risk} 风险阈值 {threshold:.2f}"))
                stats["skipped_low_confidence"] += 1
            else:
                item["applied"] = True
        else:
            stats["rejected"] += 1
        planned.append(item)
    return planned, stats


def _redirect_refs(schema: dict, old: str, new: str) -> None:
    """merge_alias 后其余引用改指新类（保留层级/关系语义）。"""
    for c in schema.get("classes") or []:
        if not isinstance(c, dict):
            continue
        label = _txt(c.get("label"))
        for field in ("parent_classes", "disjoint_with", "equivalent_to"):
            if field in c:
                vals = [new if _txt(x) == old else _txt(x)
                        for x in _labels(c.get(field))]
                vals = list(dict.fromkeys(v for v in vals if v and v != label))
                if vals:
                    c[field] = vals
                else:
                    c.pop(field, None)
        for field in ("parent", "sub_class_of"):
            if _txt(c.get(field)) == old:
                c[field] = new
    for op in schema.get("object_properties") or []:
        if not isinstance(op, dict):
            continue
        for side in ("domain", "range"):
            if _txt(op.get(side)) == old:
                op[side] = new
        for restr in (op.get("cardinality_restrictions") or []):
            if isinstance(restr, dict) and _txt(restr.get("class")) == old:
                restr["class"] = new
    for m in schema.get("structure_maps") or []:
        if not isinstance(m, dict):
            continue
        if _txt(m.get("subject_class")) == old:
            m["subject_class"] = new
        for col in (m.get("columns") or []):
            if isinstance(col, dict) and _txt(col.get("target_class")) == old:
                col["target_class"] = new


def apply_warning_actions(schema: dict, actions: list[dict],
                          counts: dict[str, int],
                          table_subjects: set[str]) -> list[dict]:
    """落地已通过预校验的动作（原地修改 schema），返回最终动作清单。"""
    by_label = {_txt(c.get("label")): c for c in (schema.get("classes") or [])
                if isinstance(c, dict) and _txt(c.get("label"))}
    out: list[dict] = []
    for item in actions:
        entry = dict(item)
        if not entry.get("applied"):
            out.append(entry)
            continue
        action, label = entry["action"], entry["label"]
        node = by_label.get(label)
        if node is None:
            entry.update(applied=False, skipped_reason="类已不存在")
            out.append(entry)
            continue
        if action == "set_parent":
            parents = _class_parents(node)
            node["parent_classes"] = list(dict.fromkeys(parents + [entry["parent"]]))
            node.pop("parent", None)
            node.pop("sub_class_of", None)
        elif action == "merge_alias":
            into = entry["into"]
            target = by_label.get(into)
            if target is None:
                entry.update(applied=False, skipped_reason="并入目标已不存在")
                out.append(entry)
                continue
            aliases = list(target.get("aliases") or [])
            for a in [label] + list(node.get("aliases") or []):
                if a and a != into and a not in aliases:
                    aliases.append(a)
            if aliases:
                target["aliases"] = aliases
            if not _txt(target.get("definition")) and _txt(node.get("definition")):
                target["definition"] = node["definition"]
            schema["classes"] = [c for c in schema["classes"] if c is not node]
            _redirect_refs(schema, label, into)
            by_label.pop(label, None)
        elif action == "remove_parent":
            parent = entry["parent"]
            parents = [p for p in _class_parents(node) if p != parent]
            if parents:
                node["parent_classes"] = parents
            else:
                node.pop("parent_classes", None)
            node.pop("parent", None)
            node.pop("sub_class_of", None)
        out.append(entry)
    return out


def _llm_from_project(db: Session, project_id: int,
                      model_config_id: Optional[int] = None):
    """与自检/公理同源的抽取模型；缺配置返回 None（本轮跳过）。"""
    try:
        from app.adapters.provider import build_legacy_llm_config
        from app.infrastructure.llm_client import LLMClient

        cfg = build_legacy_llm_config(db, project_id)
        return LLMClient(api_key=cfg.get("api_key"), base_url=cfg.get("base_url"),
                         model=cfg.get("model"),
                         think_mode="disabled" if cfg.get("disable_think") else None,
                         streaming_enabled=cfg.get("streaming_enabled"))
    except Exception:  # noqa: BLE001
        return None


def run_warning_repair(project_id: int, db: Session, *,
                       model_config_id: Optional[int] = None,
                       llm: Any = None,
                       cancel_fn: Optional[Callable[[], bool]] = None) -> dict:
    """警告清理主入口：读 schema → AI 判断 → 守卫落地 → 复检/回滚 → 落库审计。"""
    from app.adapters.schema_checks import run_schema_checks
    from app.infrastructure.database import Project
    from app.services.class_membership import class_distribution

    result = {"warnings": 0, "proposed": 0, "applied": 0, "kept": 0,
              "rejected": 0, "skipped_low_confidence": 0,
              "high_risk": 0, "rolled_back": False, "actions": []}
    db.expire_all()
    proj = db.query(Project.graph_data["schema"], Project.graph_version).filter(Project.id == project_id).first()
    if proj is None:
        return {**result, "skipped": "project_not_found"}
    gd = {"schema": proj[0]}
    schema = gd.get("schema") if isinstance(gd.get("schema"), dict) else None
    if schema is None:
        return {**result, "skipped": "no_schema"}

    report = run_schema_checks(schema)
    before_errors = int(report.error_count or 0)
    warnings = [i.model_dump() for i in report.issues if i.severity == "warning"]
    result["warnings"] = len(warnings)
    if not warnings:
        return {**result, "skipped": "no_warnings"}

    counts = class_distribution(db, project_id)
    table_subjects = {_txt(m.get("subject_class"))
                      for m in (schema.get("structure_maps") or [])
                      if isinstance(m, dict) and _txt(m.get("subject_class"))}
    if llm is None:
        llm = _llm_from_project(db, project_id, model_config_id)
    if llm is None:
        return {**result, "skipped": "no_llm"}

    def _call(**kwargs):
        return llm.call_llm(**kwargs)

    planned, plan_stats = plan_warning_actions(
        schema, warnings, counts, table_subjects, llm_call=_call)
    for k in ("proposed", "kept", "rejected", "skipped_low_confidence"):
        result[k] = int(plan_stats.get(k, 0))
    if cancel_fn is not None and cancel_fn():
        return {**result, "skipped": "cancelled"}
    to_apply = [a for a in planned if a.get("applied")]
    if not to_apply:
        return {**result, "skipped": "nothing_to_apply"}

    snapshot = copy.deepcopy(schema)
    from app.services.graph_metadata import patch_metadata
    current = db.query(Project.graph_version).filter_by(id=project_id).with_for_update().scalar()
    if current != proj[1]:
        raise RuntimeError("建议项处理期间图谱已变更，停止覆盖")
    applied = apply_warning_actions(schema, planned, counts, table_subjects)
    after = run_schema_checks(schema)
    if after.error_count > before_errors:
        # 绝不静默放行：整轮回滚，审计里留痕（完整 schema 里归档定义可能本就带
        # 悬空引用，所以按"新增硬伤"判定，而不是要求错误数归零）
        gd["schema"] = snapshot
        _stamp(gd["schema"], [
            {**a, "applied": False, "skipped_reason": "回滚：落地后出现硬伤问题"}
            for a in applied if a.get("applied")])
        patch_metadata(db, project_id, existing_object=True, schema=gd["schema"])
        from app.services.graph_revision import bump_graph_version
        bump_graph_version(db, project_id)
        db.commit()
        result.update(applied=0, rolled_back=True,
                      actions=[{**a, "applied": False} for a in applied][:MAX_ACTIONS])
        return result

    ok = [a for a in applied if a.get("applied")]
    _stamp(schema, ok)
    changes = {"schema": schema}
    if ok:
        canvas = db.query(Project.graph_data).filter_by(id=project_id).scalar() or {}
        gd.update(nodes=copy.deepcopy(canvas.get("nodes", [])), edges=copy.deepcopy(canvas.get("edges", [])))
        _sync_canvas(gd, ok)
        for field in ("nodes", "edges"):
            if gd[field] != canvas.get(field, []):
                changes[field] = gd[field]
    patch_metadata(db, project_id, existing_object=True, **changes)
    from app.services.graph_revision import bump_graph_version
    bump_graph_version(db, project_id)
    db.commit()
    result.update(
        applied=len(ok),
        high_risk=sum(1 for a in ok if a.get("risk") == "high"),
        actions=applied[:MAX_ACTIONS],
    )
    logger.info(f"[warning_repair] project={project_id} 应用 {len(ok)} 条"
                f"（高风险 {result['high_risk']}），警告 {len(warnings)} → "
                f"{after.warning_count}")
    return result


_CLASS_NODE_TYPES = ("owl:Class", "Class")


def _sync_canvas(gd: dict, applied: list[dict]) -> None:
    """把落地动作同步到画布 nodes/edges（类节点 + subclass_of 层级边）。"""
    nodes = gd.get("nodes") or []
    edges = gd.get("edges") or []
    label_id = {str((n.get("data") or {}).get("label")): str(n.get("id"))
                for n in nodes
                if str((n.get("data") or {}).get("type")) in _CLASS_NODE_TYPES}

    def _is_sub(e: dict) -> bool:
        return str((e.get("data") or {}).get("relation")) == "subclass_of"

    for a in applied:
        if not a.get("applied"):
            continue
        action, label = a.get("action"), _txt(a.get("label"))
        if action == "merge_alias":
            into = _txt(a.get("into"))
            if not into:
                continue
            nodes = [n for n in nodes if not (
                str((n.get("data") or {}).get("label")) == label
                and str((n.get("data") or {}).get("type")) in _CLASS_NODE_TYPES)]
            # 先删被并类自己的层级边（domain==label），再改指其余引用
            edges = [e for e in edges
                     if not (_is_sub(e)
                             and str((e.get("data") or {}).get("domain")) == label)]
            for e in edges:
                d = e.get("data") or {}
                if str(d.get("domain")) == label:
                    d["domain"] = into
                if str(d.get("range")) == label:
                    d["range"] = into
            label_id.pop(label, None)
        elif action == "set_parent":
            parent = _txt(a.get("parent"))
            cid, pid = label_id.get(label), label_id.get(parent)
            if not cid or not pid or cid == pid:
                continue
            exists = any(_is_sub(e)
                         and str((e.get("data") or {}).get("domain")) == label
                         and str((e.get("data") or {}).get("range")) == parent
                         for e in edges)
            if not exists:
                edges.append({
                    "id": f"esub_w{len(edges)}", "source": cid, "target": pid,
                    "type": "smoothstep", "label": "subClassOf",
                    "data": {"label": "subClassOf", "relation": "subclass_of",
                             "type": "Hierarchy", "domain": label,
                             "range": parent}})
        elif action == "remove_parent":
            parent = _txt(a.get("parent"))
            edges = [e for e in edges if not (
                _is_sub(e)
                and str((e.get("data") or {}).get("domain")) == label
                and str((e.get("data") or {}).get("range")) == parent)]
    gd["nodes"] = nodes
    gd["edges"] = edges


def _stamp(schema: dict, actions: list[dict]) -> None:
    """把 AI 判断结果写入 schema.warning_repairs（质量卡展示/审计）。"""
    now = datetime.now().isoformat(timespec="seconds")
    rows = list(schema.get("warning_repairs") or [])
    for a in actions:
        rows.append({
            "action": a.get("action"), "label": a.get("label"),
            "parent": a.get("parent"), "into": a.get("into"),
            "risk": a.get("risk"), "confidence": a.get("confidence"),
            "reason": a.get("reason"), "applied": bool(a.get("applied")),
            "skipped_reason": a.get("skipped_reason"),
            "at": now,
        })
    schema["warning_repairs"] = rows[-AUDIT_LIMIT:]
