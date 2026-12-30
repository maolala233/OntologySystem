# app/services/instance_quality.py - 实例名质量守卫（平台级，2026-12-05）
# 背景：表格的「序号/流水号/行号」列被选作实例名，会把 1、2、3… 抽成实体
# （386 业务系统、368/379 接口字段、361 输入项）。但纯数字也可能是合法业务码
# （产品码 0101、校验码 101…），不能一刀切删除。本模块给两条抽取通道共用：
#   ① 有名称类属性（字段名/名称/…）→ 改用该值作实例名（序号降为属性）；
#   ② 没有名称、且同类还有命名实例、数字是连续序号 → 判为行号噪音，剔除；
#   ③ 整个类都是数字（产品码/校验码）→ 保留，不动。
# 关系侧：实例改名后同步改写端点；被剔除的端点关系一并删除，避免悬空边。
from __future__ import annotations

import re
from typing import Any

__all__ = [
    "SEQUENCE_LABEL_RE",
    "NAME_PROP_KEYS",
    "LOW_INFO_LABELS",
    "is_sequence_label",
    "is_code_class",
    "name_from_props",
    "clean_sequence_instances",
    "rewrite_relations",
]

SEQUENCE_LABEL_RE = re.compile(r"^\d{1,4}$")

# 名称类属性优先级：命中即用其值替代数字实例名
NAME_PROP_KEYS = (
    "字段名", "名称", "系统名称", "产品名称", "接口名称", "节点名称", "主机名",
    "文件名", "服务名", "应用名", "资源名称", "角色名称", "岗位名称", "标题",
    "姓名", "项目名称", "业务名称", "交易名称", "规则名称", "场景名称",
)

# 类名带这些语义时，数字值更可能是合法编码/端口/版本：不做序号剔除
CODE_CLASS_HINTS = ("编码", "码", "编号", "序号", "端口", "版本", "号", "ID", "id")

# 低信息量取值：表格单元格的布尔/状态词，不是业务对象名。带名称属性时改名，
# 无名称且同类有命名实例时剔除（整类都是 是/否 的"取值类"保留，避免误删）。
LOW_INFO_LABELS = {"是", "否", "有", "无", "不涉及", "其他", "空", "暂无", "未知",
                   "N/A", "NA", "Y", "N", "Y/N", "是/否"}

SEQ_MIN_RUN = 3        # 连续序号至少 3 个才判噪音
SEQ_DENSITY = 0.6      # 数字在 [min,max] 区间的填充密度
SEQ_START_MAX = 2      # 序号通常从 1/2 开始（业务码常从 100/0101 起）


def _txt(v: Any) -> str:
    return str(v or "").strip()


def _get(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _set(obj: Any, key: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[key] = value
    else:
        setattr(obj, key, value)


def is_sequence_label(label: Any) -> bool:
    """1~4 位纯整数（1、2、97、0101）——可能是行号，也可能是业务码。"""
    return bool(SEQUENCE_LABEL_RE.match(_txt(label)))


def name_from_props(props: Any) -> str | None:
    """从实例属性里找可替代数字实例名的名称值。"""
    if not isinstance(props, dict):
        return None
    for key in NAME_PROP_KEYS:
        val = _txt(props.get(key))
        if 2 <= len(val) <= 80 and not is_sequence_label(val) \
                and not val.isdigit():
            return val
    return None


def is_code_class(class_label: str) -> bool:
    """类名带编码/端口/版本语义：数字值大概率是合法业务码。"""
    return any(h in str(class_label or "") for h in CODE_CLASS_HINTS)


def _is_code_class(class_label: str) -> bool:
    return is_code_class(class_label)


def clean_sequence_instances(entities: list) -> tuple[list, dict]:
    """规范/剔除序号型实例（原地修改实体名），返回 (保留列表, 统计)。

    stats = {renamed, removed, deduped, removed_labels, renames}
    renames 仅收录「旧名唯一映射到新名」的条目，供关系端点改写。
    """
    stats = {"renamed": 0, "removed": 0, "deduped": 0,
             "removed_labels": set(), "renames": {}}
    if not entities:
        return entities, stats

    # ① 数字/低信息量实例名 → 名称属性值
    rename_candidates: dict[str, set[str]] = {}
    for e in entities:
        label = _txt(_get(e, "label"))
        cls = _txt(_get(e, "class_label"))
        if _is_code_class(cls):
            continue
        if not (is_sequence_label(label) or label in LOW_INFO_LABELS):
            continue
        name = name_from_props(_get(e, "props"))
        if not name or name == label:
            continue
        _set(e, "label", name)
        rename_candidates.setdefault(label, set()).add(name)
        stats["renamed"] += 1

    # 仅清理同一切片的重复输出，跨来源身份留给同义收敛。
    import json
    by_key: dict[tuple, Any] = {}
    deduped: list = []
    for e in entities:
        label = _txt(_get(e, "label"))
        cls = _txt(_get(e, "class_label"))
        key = (label, cls, _get(e, "chunk_index"),
               json.dumps(_get(e, "props"), sort_keys=True, default=str))
        hit = by_key.get(key)
        if hit is None:
            by_key[key] = e
            deduped.append(e)
            continue
        # 合并属性（后到的补空缺）
        hp = _get(hit, "props")
        ep = _get(e, "props")
        if isinstance(hp, dict) and isinstance(ep, dict):
            for k, v in ep.items():
                if k not in hp or (not hp.get(k) and v):
                    hp[k] = v
        stats["deduped"] += 1
    entities = deduped

    # ③ 剩余噪音：同类有命名实例时，连续序号（行号）与布尔/状态词（是/否）
    #    都不是实体名；整类都是这类取值时保留（可能是"是否必输"这种取值类）
    by_class: dict[str, list[tuple[int, str, Any]]] = {}
    named_count: dict[str, int] = {}
    for e in entities:
        cls = _txt(_get(e, "class_label"))
        label = _txt(_get(e, "label"))
        if is_sequence_label(label):
            by_class.setdefault(cls, []).append((int(label), label, e))
        elif label not in LOW_INFO_LABELS:
            named_count[cls] = named_count.get(cls, 0) + 1
    removed: set[str] = set()
    removed_entities = 0
    keep: list = []
    for e in entities:
        cls = _txt(_get(e, "class_label"))
        label = _txt(_get(e, "label"))
        if label in LOW_INFO_LABELS:
            if named_count.get(cls, 0) > 0:
                removed.add(label)
                removed_entities += 1
                continue
            keep.append(e)
            continue
        nums = by_class.get(cls) or []
        if (is_sequence_label(label) and named_count.get(cls, 0) > 0
                and not _is_code_class(cls) and len({n for n, _l, _e in nums}) >= SEQ_MIN_RUN):
            vals = sorted({n for n, _l, _e in nums})
            span = vals[-1] - vals[0] + 1
            density = len(vals) / span if span else 0
            if vals[0] <= SEQ_START_MAX and density >= SEQ_DENSITY:
                removed.add(label)
                removed_entities += 1
                continue
        keep.append(e)

    # 旧名→新名：仅当该旧名不再被任何保留实体使用且映射唯一，关系才可安全改写
    remaining = {_txt(_get(e, "label")) for e in keep}
    for old, news in rename_candidates.items():
        if old in remaining or len(news) != 1:
            continue
        stats["renames"][old] = next(iter(news))
    stats["removed"] = removed_entities
    stats["removed_labels"] = removed
    return keep, stats


def rewrite_relations(relations: list, renames: dict[str, str],
                      removed_labels: set[str],
                      remaining_labels: set[str]) -> tuple[list, dict]:
    """按改名/剔除结果修正关系端点；旧名仍被其它实体使用时不动。"""
    stats = {"rewritten": 0, "dropped": 0}
    out: list = []
    for rel in relations:
        s = _txt(_get(rel, "subject_label"))
        o = _txt(_get(rel, "object_label"))
        drop = False
        for side, val in (("subject_label", s), ("object_label", o)):
            if val in renames and val not in remaining_labels:
                _set(rel, side, renames[val])
                stats["rewritten"] += 1
            elif val in removed_labels and val not in remaining_labels:
                drop = True
        if drop:
            stats["dropped"] += 1
            continue
        out.append(rel)
    return out, stats
