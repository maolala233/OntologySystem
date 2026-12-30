# app/services/pipeline_selfcheck.py - 本体质量自检修复环（新手简化管线 2026-11）
# 准出标准 = TBox 机检无 error（类层次环/悬空父类/自父/不可满足类）。
# 循环：run_schema_checks → 有 error 则把问题清单喂给 LLM 定向修复 → 重跑机检，
# 最多 rounds 轮；轮次耗尽仍有硬伤 → 物化 critical 审核项（conflict_axiom），
# 发布门禁自然拦下——自动修复永不把坏结果静默放行。
#
# 修复动作约束（尊重原文档，最小干预）：只允许 删除肇事类 / 断开坏 is-a 边 /
# 撤销引发矛盾的互斥或基数 / 把重复概念并为已有类别名——禁止改写类定义、
# 禁止发明新类新关系、禁止批量改动。LLM 只在「哪条最小动作能消掉哪些硬伤」上做判断。
from __future__ import annotations

from collections.abc import Callable
from typing import Optional

from app.core.logging import logger

from sqlalchemy.orm import Session

# 修复 prompt 素材预算（对齐 axiom_llm 口径：LLM 不做全量输入）
MAX_CLASSES_IN_PROMPT = 150
MAX_PROMPT_CHARS = 12000
MAX_ROUNDS_CAP = 5

REPAIR_ACTIONS = ("remove_class", "remove_parent", "merge_alias",
                  "remove_disjoint", "remove_cardinality")

_REPAIR_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": list(REPAIR_ACTIONS)},
                    "label": {"type": "string"},
                    "parent": {"type": "string"},
                    "into": {"type": "string"},
                    "a": {"type": "string"},
                    "b": {"type": "string"},
                    "predicate": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    "required": ["actions"],
}

SYSTEM_PROMPT = (
    "你是本体质量修复器。给定 TBox 机检发现的硬伤问题清单（类层次环/悬空父类/自父引用/"
    "不可满足类）和当前类层次，请输出**最小修复动作**消除问题。"
    "硬性约束：只允许 remove_class（删肇事类）、remove_parent（断开某类的某条 is-a）、"
    "merge_alias（把概念并为已有类别名，删该类）、remove_disjoint（撤销互斥声明）、"
    "remove_cardinality（撤销 min>max 基数）；禁止发明新类/新关系，禁止改写类定义，"
    "动作数量尽量少（宁少勿多，拿不准就不动）。输出 {\"actions\": [...]}。"
)


def _build_llm(db: Session, project_id: int, model_config_id: Optional[int] = None):
    """修复用 LLM：与公理扫描同源（extract 配置；缺配置返回 None → 跳过修复）。"""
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


def _repair_material(schema: dict, issues: list[dict]) -> str:
    """修复素材：硬伤问题清单 + 相关类的层次/互斥/基数声明（预算内截断）。"""
    involved: set[str] = set()
    for it in issues:
        involved.update(it.get("classes") or [])
    rows = []
    chars = 0
    for c in schema.get("classes") or []:
        label = str((c or {}).get("label") or "")
        if not label:
            continue
        if involved and label not in involved and len(rows) >= 30:
            continue  # 无关类只带前 30 个占位，保预算
        entry = {"label": label}
        for k in ("parent_classes", "disjoint_with", "equivalent_to", "aliases"):
            if c.get(k):
                entry[k] = c[k]
        line = str(entry)
        if chars + len(line) > MAX_PROMPT_CHARS or len(rows) >= MAX_CLASSES_IN_PROMPT:
            rows.append({"note": "（素材截断）"})
            break
        rows.append(entry)
        chars += len(line)
    cards = []
    for op in schema.get("object_properties") or []:
        for i, r in enumerate((op or {}).get("cardinality_restrictions") or []):
            if (r or {}).get("min") is not None and (r or {}).get("max") is not None \
                    and r["min"] > r["max"]:
                cards.append({"predicate": op.get("label"), "min": r["min"],
                              "max": r["max"], "index": i})
    return "【机检硬伤问题】\n" + "\n".join(
        f"- [{it['rule']}] {it['message']}" for it in issues
    ) + "\n\n【相关类声明】\n" + "\n".join(str(r) for r in rows) + \
        (("\n\n【min>max 基数】\n" + "\n".join(str(c) for c in cards)) if cards else "")


def _apply_action(schema: dict, act: dict) -> Optional[str]:
    """校验并应用单条修复动作（最小干预；返回人话描述，非法返回 None）。"""
    action = str(act.get("action") or "")
    classes_by_label = {str(c.get("label") or ""): c
                        for c in schema.get("classes") or [] if isinstance(c, dict)}

    def _drop_class(label: str, redirect: str | None = None) -> bool:
        """删类并清理/改指引用（redirect 用于合并别名：保留层级而不是丢边）。"""
        c = classes_by_label.get(label)
        if c is None:
            return False
        schema["classes"] = [x for x in schema["classes"] if x is not c]

        def _map(p) -> str:
            p = str(p or "")
            return (redirect or "") if p == label else p

        for x in schema["classes"]:
            x_label = str(x.get("label") or "")
            for field in ("parent_classes", "disjoint_with", "equivalent_to"):
                if field not in x:
                    continue
                vals = [_map(p) for p in (x.get(field) or [])]
                vals = list(dict.fromkeys(v for v in vals if v and v != x_label))
                if vals:
                    x[field] = vals
                else:
                    x.pop(field, None)
            for field in ("parent", "sub_class_of"):
                if str(x.get(field) or "") == label:
                    if redirect and redirect != x_label:
                        x[field] = redirect
                    else:
                        x.pop(field, None)
        for op in schema.get("object_properties") or []:
            if not isinstance(op, dict):
                continue
            for side in ("domain", "range"):
                if str(op.get(side) or "") == label:
                    if redirect:
                        op[side] = redirect
                    else:
                        op.pop(side, None)
            restrictions = op.get("cardinality_restrictions") or []
            for restr in list(restrictions):
                if isinstance(restr, dict) and str(restr.get("class") or "") == label:
                    if redirect:
                        restr["class"] = redirect
                    else:
                        restrictions.remove(restr)
        return True

    if action == "remove_class":
        label = str(act.get("label") or "").strip()
        return f"删除类「{label}」" if label and _drop_class(label) else None
    if action == "merge_alias":
        into = str(act.get("into") or "").strip()
        label = str(act.get("label") or "").strip()
        target = classes_by_label.get(into)
        if target is None or not label or label == into or classes_by_label.get(label) is None:
            return None
        if not _drop_class(label, redirect=into):
            return None
        aliases = target.setdefault("aliases", [])
        if label not in aliases:
            aliases.append(label)
        return f"把「{label}」并入「{into}」作别名"
    if action == "remove_parent":
        c = classes_by_label.get(str(act.get("label") or "").strip())
        parent = str(act.get("parent") or "").strip()
        if c is None or not parent or parent not in (c.get("parent_classes") or []):
            return None
        c["parent_classes"] = [p for p in c["parent_classes"] if p != parent]
        return f"断开「{c.get('label')}」→「{parent}」的 is-a"
    if action == "remove_disjoint":
        a = str(act.get("a") or "").strip()
        b = str(act.get("b") or "").strip()
        removed = 0
        for lbl, peer in ((a, b), (b, a)):
            c = classes_by_label.get(lbl)
            if c is not None and peer in (c.get("disjoint_with") or []):
                c["disjoint_with"].remove(peer)
                if not c["disjoint_with"]:
                    c.pop("disjoint_with", None)
                removed += 1
        return f"撤销互斥「{a}⊥{b}」" if removed else None
    if action == "remove_cardinality":
        op = next((o for o in schema.get("object_properties") or []
                   if isinstance(o, dict) and str(o.get("label") or "") == str(act.get("predicate") or "")), None)
        if op is None:
            return None
        restrs = op.get("cardinality_restrictions") or []
        bad = [i for i, r in enumerate(restrs)
               if (r or {}).get("min") is not None and (r or {}).get("max") is not None
               and r["min"] > r["max"]]
        if not bad:
            return None
        for i in reversed(bad):
            restrs.pop(i)
        return f"撤销「{op.get('label')}」的 min>max 基数"
    return None


def _materialize_remaining_errors(db: Session, project_id: int,
                                  issues: list[dict]) -> None:
    """修复轮次耗尽仍有硬伤问题 → critical 审核项（发布门禁拦下；同规则 pending 去重）。"""
    from sqlalchemy.orm.attributes import flag_modified  # noqa: F401

    from app.infrastructure.database import ReviewItem

    existing = db.query(ReviewItem).filter(
        ReviewItem.project_id == project_id,
        ReviewItem.item_type == "conflict_axiom",
        ReviewItem.status == "pending").all()
    have = {(r.payload or {}).get("rule") for r in existing}
    for it in issues:
        if it["rule"] in have:
            continue
        db.add(ReviewItem(
            project_id=project_id, item_type="conflict_axiom",
            payload={"rule": it["rule"], "message": it["message"],
                     "classes": it.get("classes") or [], "source": "pipeline_selfcheck"},
            reason=f"自检未修掉的结构问题：{it['message'][:200]}",
            priority="critical", status="pending"))


def run_selfcheck_repair(project_id: int, db: Optional[Session] = None,
                         rounds: int = 2, model_config_id: Optional[int] = None,
                         progress_cb: Optional[Callable[[str, float], None]] = None,
                         cancel_fn: Optional[Callable[[], bool]] = None,
                         apply_repairs: bool = True) -> dict:
    """自检修复环主入口：机检 → LLM 最小修复 → 重跑，直至无问题或轮次耗尽。

    apply_repairs=False：只检查、不落地任何修改（锁定骨架用，保证类集合不变）。
    """
    own = db is None
    if own:
        from app.infrastructure.database import SessionLocal

        db = SessionLocal()
    try:
        from sqlalchemy.orm.attributes import flag_modified

        from app.adapters.schema_checks import run_schema_checks
        from app.infrastructure.database import Project

        _prog = progress_cb or (lambda m, f, s=None: None)

        def _cancelled() -> bool:
            try:
                return bool(cancel_fn and cancel_fn())
            except Exception:  # noqa: BLE001
                return False

        proj = db.query(Project).filter(Project.id == project_id).first()

        # 确定性死类清理（346 修复，先于 LLM 轮次）：类既无实例挂靠、又不出现在
        # 任何关系声明/层次/结构映射引用中 → 零信息死类，从 TBox 与画布移除。
        # 这些类在图谱视图上表现为零度孤岛（346 实测 107 个），且多为属性值/
        # 字段名被误抽成类（摘要/错误原因/合同状态/郎酒合同等）。
        try:
            gd0 = proj.graph_data if isinstance(proj.graph_data, dict) else {}
            _cls0 = [c for c in (gd0.get("schema") or {}).get("classes") or [] if isinstance(c, dict)]
            _inst_cls = set()
            _ref = set()
            for n in gd0.get("nodes") or []:
                d = n.get("data") or {}
                if d.get("type") == "owl:NamedIndividual":
                    _inst_cls.add(str(d.get("class_label") or ""))
            for o in (gd0.get("schema") or {}).get("object_properties") or []:
                if isinstance(o, dict):
                    _ref.add(str(o.get("domain") or ""))
                    _ref.add(str(o.get("range") or ""))
            for c in _cls0:
                _ref.update(str(p) for p in (c.get("parent_classes") or []))
            for m in (gd0.get("schema") or {}).get("structure_maps") or []:
                if isinstance(m, dict):
                    _ref.add(str(m.get("subject_class") or ""))
                    for cc in m.get("columns") or []:
                        if isinstance(cc, dict) and cc.get("target_class"):
                            _ref.add(str(cc["target_class"]))
            _dead = [c for c in _cls0
                     if c.get("label") and c["label"] not in _inst_cls
                     and c["label"] not in _ref]
            if _dead and apply_repairs and any(
                    not c.get("isolated") or not c.get("zero_reference") for c in _dead):
                # 2026-11-19 用户要求“构建结果与前端图谱不能丢类”：不再从
                # TBox/画布删除零引用类，改为标记 isolated/zero_reference，
                # 让它们继续在 schema、graph_data.nodes 中可见；前端可自行
                # 用该标记做弱化展示，但绝不静默消失。
                _dead_labels = {c["label"] for c in _dead}
                for c in _cls0:
                    if c.get("label") in _dead_labels:
                        c["isolated"] = True
                        c["zero_reference"] = True
                for n in gd0.get("nodes") or []:
                    d = n.get("data") or {}
                    if (d.get("type") in ("Class", "owl:Class")
                            and d.get("label") in _dead_labels):
                        d["isolated"] = True
                        d["zero_reference"] = True
                        n["data"] = d
                proj.graph_data = gd0
                flag_modified(proj, "graph_data")
                try:
                    db.commit()  # 标记也要落盘（否则后续无提交点时标记丢失）
                except Exception:  # noqa: BLE001
                    db.rollback()
                logger.info(f"[自检] 零引用类保留并标记 {len(_dead)} 个 "
                            f"（{', '.join(sorted(_dead_labels)[:8])}…）")
        except Exception as e:
            logger.warning(f"[自检] 死类清理失败（跳过）: {e}")
        if proj is None:
            return {"rounds": 0, "fixed": 0, "remaining": 0, "skipped": "project_not_found"}
        rounds = max(1, min(int(rounds or 1), MAX_ROUNDS_CAP))

        def _schema() -> dict:
            gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
            s = gd.get("schema")
            return s if isinstance(s, dict) else {}

        report = run_schema_checks(_schema())
        errors = [i.model_dump() for i in report.issues if i.severity == "error"]
        initial_errors = list(errors)
        _prog("检查完成", 0.30, {"selfcheck_initial": len(initial_errors)})
        if not errors:
            return {"rounds": 0, "fixed": 0, "remaining": 0,
                    "initial_errors": [], "fixed_actions": []}
        if not apply_repairs:
            # 锁定骨架：只出检查结论，不执行 remove_class/merge_alias 等破坏性动作
            _prog("检查完成（骨架已锁定，不自动修改）", 1.0, {
                "selfcheck_initial": len(initial_errors),
                "selfcheck_fixed": 0,
                "selfcheck_remaining": len(initial_errors),
            })
            return {"rounds": 0, "fixed": 0, "remaining": len(initial_errors),
                    "initial_errors": initial_errors[:50],
                    "remaining_errors": initial_errors[:20],
                    "fixed_actions": [], "skipped": "schema_locked"}
        llm = _build_llm(db, project_id, model_config_id)

        fixed_total = 0
        fixed_actions: list[str] = []
        used_rounds = 0
        for r in range(rounds):
            if _cancelled():
                break
            used_rounds += 1
            _prog(f"第 {r + 1} 轮修复中（{len(errors)} 处结构问题）…",
                  r / max(rounds, 1),
                  {"selfcheck_initial": len(initial_errors),
                   "selfcheck_fixed": fixed_total})
            actions: list[dict] = []
            if llm is not None:
                try:
                    resp = llm.call_llm(system_prompt=SYSTEM_PROMPT,
                                        user_prompt=_repair_material(_schema(), errors),
                                        json_schema=_REPAIR_JSON_SCHEMA)
                    actions = (resp or {}).get("actions") or [] \
                        if isinstance(resp, dict) else []
                except Exception:  # noqa: BLE001 —— LLM 失败本轮跳过修复只重检
                    actions = []
            if not actions:
                # 无动作可施（LLM 缺席/拒答）：重检一次确认状态，防死循环
                report = run_schema_checks(_schema())
                errors = [i.model_dump() for i in report.issues if i.severity == "error"]
                if not errors:
                    break
                continue
            schema = _schema()
            applied = 0
            for act in actions[:20]:  # 单轮动作上限：最小干预
                if _cancelled():
                    break
                desc = _apply_action(schema, act)
                if desc:
                    applied += 1
                    fixed_actions.append(desc)
            if applied:
                fixed_total += applied
                # 修复动作后的引用归一兜底（别名→正式名；防残留悬空引用）
                try:
                    from app.services.schema_reference_repair import repair_schema_references

                    repair_schema_references(schema, lift_archived=False)
                except Exception:  # noqa: BLE001 —— 归一失败不阻塞本轮修复
                    pass
                gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
                gd["schema"] = schema
                proj.graph_data = gd
                flag_modified(proj, "graph_data")
                db.commit()
            report = run_schema_checks(_schema())
            errors = [i.model_dump() for i in report.issues if i.severity == "error"]
            if not errors:
                break

        _prog("修复完成", 0.90, {"selfcheck_initial": len(initial_errors),
                                 "selfcheck_fixed": fixed_total})
        if errors:
            _materialize_remaining_errors(db, project_id, errors)
            db.commit()
        _prog("复核完成", 1.0, {"selfcheck_initial": len(initial_errors),
                                "selfcheck_fixed": fixed_total,
                                "selfcheck_remaining": len(errors)})
        return {"rounds": used_rounds, "fixed": fixed_total, "remaining": len(errors),
                "initial_errors": initial_errors[:50],
                "fixed_actions": fixed_actions[:50],
                "remaining_errors": errors[:20]}
    finally:
        if own:
            db.close()


__all__ = ["run_selfcheck_repair", "REPAIR_ACTIONS", "MAX_ROUNDS_CAP"]
