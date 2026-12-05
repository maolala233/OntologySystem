# app/services/schema_reference_repair.py - TBox 引用归一（2026-12-05）
# 背景：类合并/治理归档会把旧类名降级为别名或移入 archived_classes，但其它类里
# 已经写下的 parent_classes / domain / range 仍指向旧名，形成"别名悬空"。
# 典型：项目 386 的「服务系统」把「接入系统」收作别名，而「业务系统」的父类仍是
# 「接入系统」→ 机检报 dangling_parent_ref → 质量卡结构检查误判"需关注"。
#
# 本模块做纯内存、确定性、幂等的引用归一（不做语义判断、不发明类）：
#   ① 别名 → 正式类名；
#   ② 已归档类 → 其存活父类（逐级上溯；无存活父类则断开并留审计）；
#   ③ 归一后产生的自父/重复引用就地清理。
# 改写范围：类的 parent_classes / parent / sub_class_of / disjoint_with /
# equivalent_to，对象属性的 domain / range 与基数约束，结构映射的 subject_class /
# target_class。archived_classes 里的定义保持原样（审计用，不改写）。
from __future__ import annotations

from typing import Any

__all__ = ["repair_schema_references"]

_LIST_FIELDS = ("parent_classes", "disjoint_with", "equivalent_to")
_PARENT_SINGULAR = ("parent", "sub_class_of")
_DROP_ACTIONS = ("dropped_self", "dropped_archived", "dropped_unknown")


def _txt(v: Any) -> str:
    return str(v or "").strip()


def _as_labels(v: Any) -> list[str]:
    if isinstance(v, (list, tuple, set)):
        return [_txt(x) for x in v if _txt(x)]
    label = _txt(v)
    return [label] if label else []


def repair_schema_references(schema: dict, *, lift_archived: bool = True,
                             drop_unknown: bool = False,
                             audit_limit: int = 200) -> dict:
    """把 schema 内的类引用归一到存活类标签（原地修改）。

    lift_archived：为 True 时把指向已归档类的引用提升到其存活父类（活跃视图用）；
    为 False 时保留对归档类的引用（完整视图用，归档类仍在 schema.classes 中）。
    drop_unknown：为 True 时删除解析不到的引用；默认保留，交给自检/LLM 处置。

    返回 {"alias_fixed", "archived_lifted", "self_removed", "dropped",
          "unknown_kept", "changed", "renames"}，供调用方同步画布边/统计。
    """
    stats = {"alias_fixed": 0, "archived_lifted": 0, "self_removed": 0,
             "dropped": 0, "unknown_kept": 0, "changed": False, "renames": {}}
    if not isinstance(schema, dict):
        return stats

    classes = [c for c in (schema.get("classes") or [])
               if isinstance(c, dict) and _txt(c.get("label"))]
    labels = {_txt(c["label"]) for c in classes}
    archived_rows = [a for a in (schema.get("archived_classes") or [])
                     if isinstance(a, dict) and _txt(a.get("label"))]
    archived_by_label = {_txt(a["label"]): a for a in archived_rows}
    archived_labels = set(archived_by_label)
    active = labels - archived_labels

    # 别名表：正式类名优先；同名别名出现多次时按 schema 顺序取第一个，保证确定性。
    alias_to: dict[str, str] = {}
    for c in classes:
        target = _txt(c["label"])
        for a in _as_labels(c.get("aliases")):
            if not a or a in active or a == target:
                continue
            alias_to.setdefault(a, target)

    audit: list[dict] = []

    def _rec(key: str, old: str, new: str, action: str, klass: str = "") -> None:
        stats["changed"] = True
        if action == "alias":
            stats["alias_fixed"] += 1
        elif action == "archived_lifted":
            stats["archived_lifted"] += 1
        elif action == "dropped_self":
            stats["self_removed"] += 1
        elif action in _DROP_ACTIONS:
            stats["dropped"] += 1
        if old and new and old != new:
            stats["renames"].setdefault(old, new)
        if len(audit) < audit_limit:
            audit.append({"scope": key, "class": klass, "from": old,
                          "to": new, "action": action})

    def _resolve(ref: str, seen: frozenset[str] = frozenset(),
                 allow_archived_lift: bool = True) -> tuple[str | None, str]:
        """引用 → (存活类名 | None, 处置标签)；带环保护。

        allow_archived_lift=False 用于互斥/等价声明：这类断言不能沿归档父类上溯
        （把「A⊥B」放缩成「A⊥B的父类」会加强约束、制造假矛盾），只能按别名归并，
        归档目标直接断开。
        """
        ref = _txt(ref)
        if not ref:
            return None, "empty"
        if ref in active:
            return ref, "ok"
        if ref in alias_to and ref not in seen:
            new, status = _resolve(alias_to[ref], seen | {ref},
                                   allow_archived_lift)
            return new, ("alias" if status not in ("empty",) else status)
        if lift_archived and allow_archived_lift and ref in archived_labels \
                and ref not in seen:
            row = archived_by_label.get(ref) or {}
            for p in _as_labels(row.get("parent_classes") or row.get("parent")):
                new, status = _resolve(p, seen | {ref}, allow_archived_lift)
                if new:
                    return new, "archived_lifted"
            return None, "dropped_archived"
        if lift_archived and ref in archived_labels:
            # 活跃视图里归档类不可见：互斥/等价只能断开，不能上溯放大
            return None, "dropped_archived"
        if ref in archived_labels:
            # 完整视图：归档类仍在 schema.classes 中，引用有效
            return ref, "ok"
        if drop_unknown:
            return None, "dropped_unknown"
        return ref, "unknown_kept"

    def _rewrite_list(holder: dict, field: str, klass: str, key: str,
                      allow_archived_lift: bool = True) -> None:
        if field not in holder:
            return
        raw_vals = _as_labels(holder.get(field))
        out: list[str] = []
        changed = False
        for raw in raw_vals:
            new, status = _resolve(raw, allow_archived_lift=allow_archived_lift)
            if new is None:
                _rec(key, raw, "", status if status in _DROP_ACTIONS
                     else "dropped_unknown", klass)
                changed = True
                continue
            if new == klass:
                _rec(key, raw, "", "dropped_self", klass)
                changed = True
                continue
            if new != raw:
                _rec(key, raw, new, status, klass)
                changed = True
            if new in out:
                changed = True  # 归一后重复
                continue
            out.append(new)
        if changed or out != raw_vals:
            holder[field] = out
            stats["changed"] = True
        if not out:
            holder.pop(field, None)

    def _rewrite_singular(holder: dict, field: str, klass: str, key: str) -> None:
        if field not in holder:
            return
        raw = _txt(holder.get(field))
        if not raw:
            holder.pop(field, None)  # 空值静默清理
            return
        new, status = _resolve(raw)
        if new is None:
            _rec(key, raw, "", status if status in _DROP_ACTIONS
                 else "dropped_unknown", klass)
            holder.pop(field, None)
            return
        if new == klass:
            _rec(key, raw, "", "dropped_self", klass)
            holder.pop(field, None)
            return
        if new != raw:
            _rec(key, raw, new, status, klass)
            holder[field] = new
            stats["changed"] = True

    # ① 活跃类自身的层级/约束引用
    for c in classes:
        label = _txt(c["label"])
        if label in archived_labels:
            continue  # 归档定义保持原样供审计
        for field in _LIST_FIELDS:
            # 互斥/等价只做别名归并，不沿归档父类上溯（避免放大约束造假矛盾）
            _rewrite_list(c, field, label, f"class.{field}",
                          allow_archived_lift=(field == "parent_classes"))
        for field in _PARENT_SINGULAR:
            _rewrite_singular(c, field, label, f"class.{field}")
        # 单值 parent 归一后需与 parent_classes 对齐，避免两处不一致
        if "parent" in c and "parent_classes" in c:
            if _txt(c["parent"]) not in (c.get("parent_classes") or []):
                c.pop("parent", None)
        if "sub_class_of" in c and "parent_classes" in c:
            if _txt(c["sub_class_of"]) not in (c.get("parent_classes") or []):
                c.pop("sub_class_of", None)

    # ② 对象属性两端 + 基数约束宿主类（统一走别名/归档提升）
    for op in (schema.get("object_properties") or []):
        if not isinstance(op, dict):
            continue
        op_label = _txt(op.get("label"))
        for side in ("domain", "range"):
            if not _txt(op.get(side)):
                continue
            raw_vals = _as_labels(op.get(side))
            new_vals: list[str] = []
            changed = False
            for raw in raw_vals:
                new, status = _resolve(raw)
                if new is None:
                    _rec(f"op.{side}", raw, "", status if status in _DROP_ACTIONS
                         else "dropped_unknown", op_label)
                    changed = True
                    continue
                if new != raw:
                    _rec(f"op.{side}", raw, new, status, op_label)
                    changed = True
                if new not in new_vals:
                    new_vals.append(new)
            if changed:
                if len(new_vals) == 1 and not isinstance(op.get(side), (list, tuple)):
                    op[side] = new_vals[0]
                else:
                    op[side] = new_vals
                stats["changed"] = True
        for restr in (op.get("cardinality_restrictions") or []):
            if not isinstance(restr, dict) or not _txt(restr.get("class")):
                continue
            raw = _txt(restr.get("class"))
            new, status = _resolve(raw)
            if new is None:
                continue
            if new != raw:
                _rec("op.cardinality", raw, new, status, op_label)
                restr["class"] = new
                stats["changed"] = True

    # ③ 结构映射的主体类/列目标类（表格口径，旧名同理会拖垮数据落地覆盖）
    for m in (schema.get("structure_maps") or []):
        if not isinstance(m, dict):
            continue
        if _txt(m.get("subject_class")):
            raw = _txt(m.get("subject_class"))
            new, status = _resolve(raw)
            if new and new != raw:
                _rec("structure_map.subject_class", raw, new, status)
                m["subject_class"] = new
                stats["changed"] = True
        for col in (m.get("columns") or []):
            if not isinstance(col, dict) or not _txt(col.get("target_class")):
                continue
            raw = _txt(col.get("target_class"))
            new, status = _resolve(raw)
            if new and new != raw:
                _rec("structure_map.target_class", raw, new, status)
                col["target_class"] = new
                stats["changed"] = True

    if audit:
        rows = list(schema.get("reference_repairs") or []) + audit
        schema["reference_repairs"] = rows[-audit_limit:]
    return stats
