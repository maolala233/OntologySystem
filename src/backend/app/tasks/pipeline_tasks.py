# app/tasks/pipeline_tasks.py - 一键构建管线（新手简化，2026-11）
# 编排：解析(待解析文档, backend=auto) → 骨架抽取(已有骨架跳过, guidance 从领域描述生成)
#       → 实例抽取(promote_policy=review) → 实体消解 → 冲突检测 → AI 公理扫描(llm 通道)
#       → AI 自动裁决(含公理自动申报+一致性复验撤回)。
#
# 执行模型：本任务体自身跑在 extract 队列（或无 worker 时 inline 线程），各阶段经
# task.apply(task_id=子id) 就地同步执行——子任务照常写各自的 progress:{task_id} 键，
# 管线任务把阶段清单聚合写进自己的 progress stats.stages；前端轮询
# GET /pipeline/status 聚合展示，切页/刷新不丢（任务 id 存 Redis 锁，不再依赖组件 state）。
#
# 幂等：Redis 锁 pipeline:running:{project_id}（SET NX EX 6h）；重复 run 返回进行中
# task_id 而非再起一条（StrictMode 双发安全）。
#
# LLM 硬约束：所有 LLM 调用点均复用既有分批/素材预算链路（骨架/实例按切片分批、
# 公理素材 12000 字符预算降采样），管线自身不新增任何全量输入调用。

from __future__ import annotations

import json
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from app.core.logging import logger
from app.tasks.celery_app import celery_app
from app.tasks.progress import finish_task_progress, get_task_progress, set_task_progress
from app.services.pipeline_profiler import (
    begin_pipeline_profile,
    finish_pipeline_profile,
    profile_metric,
    profile_metrics,
    profile_stage_begin,
    profile_stage_end,
)

_RUNNING_KEY = "pipeline:running:{project_id}"
_RUNNING_TTL = 6 * 3600
# 最近一次构建登记（dispatch 时写；锁释放后 status 端点回落查它——
# 否则失败/完成后一刷新页面就只剩前端 localStorage 猜测，跨设备/清缓存即丢）
_LAST_KEY = "pipeline:last:{project_id}"
_LAST_TTL = 7 * 24 * 3600
_SCHEDULE_KEY = "pipeline:schedule:{project_id}"   # 定时构建登记（未开跑）
_SCHEDULE_TTL = 7 * 24 * 3600
# 「停止中」：点停止后先保留运行锁，等 worker 退出；超时未退出则强制收尾。
# 停止走 revoke(terminate=True) 直接 SIGTERM，worker 基本不会执行 finally 写终态；
# 原先等 60s 才强制收尾，界面会一直停在「停止中」一分钟。10s 已足够覆盖信号传播。
_CANCEL_KEY = "pipeline:cancelling:{task_id}"
PIPELINE_CANCEL_TIMEOUT_SECONDS = int(
    os.environ.get("PIPELINE_CANCEL_TIMEOUT_SECONDS", "10"))
# 进度多久没更新视为 worker 已死：心跳每 60s 刷新一次，留 2 次容错。
# 旧值 900s 会让服务重启后的项目在列表里继续显示「构建中」最多 15 分钟。
PIPELINE_STALE_SECONDS = int(os.environ.get("PIPELINE_STALE_SECONDS", "180"))
PIPELINE_STALE_MESSAGE = "构建已中断：超过 3 分钟没有进度（服务重启或 worker 掉线）"

STAGE_DEFS: list[tuple[str, str]] = [
    ("parse", "资料归集"),
    ("schema", "语义提炼"),
    ("instances", "角色识别"),
    ("resolution", "同义收敛"),
    ("conflicts", "分歧调和"),
    ("selfcheck", "语义编排"),
    ("axioms", "逻辑增补"),
    ("adjudicate", "结果核检"),
]


def _stage_label(stage_key: str) -> str:
    """内部阶段键 → 用户可见的中文名（"schema" → "骨架抽取"）。

    报错文案里绝不能出现内部键：用户看到「schema 阶段失败」不知道说的是哪一步
    （2026-11-18 反馈）。
    """
    return next((lbl for k, lbl in STAGE_DEFS if k == stage_key), stage_key)


# 构建深度档位（用户新建项目时可选）：自检修复轮数 + 是否跑公理扫描
DEPTH_PROFILES: dict[str, dict] = {
    "fast":     {"selfcheck_rounds": 1, "include_axioms": False, "label": "快速"},
    "standard": {"selfcheck_rounds": 2, "include_axioms": True,  "label": "标准"},
    "deep":     {"selfcheck_rounds": 3, "include_axioms": True,  "label": "深度"},
}
DEFAULT_DEPTH = "standard"


class _PipelineCancelled(Exception):
    """管线级取消（cancel:extract:{task_id} 键，阶段边界生效）。"""


def _stages_reset() -> list[dict]:
    return [{"key": k, "label": lbl, "status": "pending", "detail": "", "task_id": None,
             "started_at": None, "finished_at": None, "duration_seconds": None}
            for k, lbl in STAGE_DEFS]


def _stage(stages: list[dict], key: str) -> dict:
    return next(s for s in stages if s["key"] == key)


# 阶段内子步骤（前端「阶段时间线 + 单一详情区」逐条渲染进度条，2026-11-16 原型）。
# 只描述「子任务自己写进度键」的阶段：区间是该子步骤在阶段内占的百分比范围，
# 与 extract_tasks 里 _progress/_phase_progress 的落点一一对应；不一致时最多
# 显示偏一点，不影响阶段主状态。
_SUB_STEP_RANGES: dict[str, list[tuple[str, str, int, int]]] = {
    "schema": [
        ("read", "读资料", 0, 5),
        ("extract", "识别对象与关系", 5, 55),
        ("assemble", "整理框架", 55, 65),
        ("structure", "识别数据表", 65, 82),
        ("stitch", "补全跨段落关系", 82, 92),
        ("write", "保存结果", 92, 100),
    ],
    "instances": [
        ("read", "读资料", 0, 5),
        ("extract", "识别具体数据", 5, 80),
        ("enrich", "整理数据归属", 80, 85),
        ("write", "保存原始抽取结果", 85, 100),
    ],
    "resolution": [
        ("identity", "核对实体身份", 0, 59),
        ("fusion", "融合身份与关系", 59, 65),
        ("load", "收集剩余对象", 65, 70),
        ("detect", "判断同义称呼", 70, 88),
        ("merge", "合并重复对象", 88, 100),
    ],
    "conflicts": [
        ("scan", "检查资料间矛盾", 0, 55),
        ("materialize", "AI 判断处理", 55, 100),
    ],
    "selfcheck": [
        ("inspect", "检查框架结构", 0, 30),
        ("repair", "自动修正", 30, 90),
        ("verify", "复核修正结果", 90, 100),
    ],
}
# 静默段（无子任务、由管线自己写子进度键）：业务规则挖掘 / 能力问题评测。
# 四元组末两位是阶段内权重区间：子步骤自己的 percent 是「段内百分比」，
# 阶段整体进度必须按区间折算——否则第一段跑到 50% 时阶段总进度也显示 50%，
# 而第二段还一点没开始（2026-11-17 用户反馈）。
_SILENT_STEPS: dict[str, list[tuple[str, str, int, int]]] = {
    "axioms": [("scan", "检查公理规则", 0, 25),
               ("data_rules", "数据规则校验", 25, 40),
               ("business_rules", "业务规则生成", 40, 100)],
    "adjudicate": [("adjudicate", "复核结果", 0, 40),
                   ("cq_eval", "能力问题评测（CQ）", 40, 100)],
}


def _step(key: str, label: str, state: str, percent: int) -> dict:
    return {"key": key, "label": label, "state": state,
            "percent": max(0, min(100, int(percent)))}


def _phase_steps(stage_key: str, current: str, state: str = "running",
                 percent: int = 0) -> list[dict]:
    """静默段子步骤清单：current 之前的 done，之后的 pending。

    percent 是当前步骤的**段内**百分比（0-100），折算阶段整体用 _silent_overall。
    """
    out: list[dict] = []
    seen = False
    for key, label, _lo, _hi in _SILENT_STEPS.get(stage_key) or []:
        if key == current:
            out.append(_step(key, label, state, percent))
            seen = True
        elif not seen:
            out.append(_step(key, label, "done", 100))
        else:
            out.append(_step(key, label, "pending", 0))
    return out


def _silent_overall(stage_key: str, current: str, seg_pct: int) -> int:
    """静默段：把当前步骤的段内百分比折算成阶段整体百分比。"""
    pct = max(0, min(100, int(seg_pct)))
    for key, _label, lo, hi in _SILENT_STEPS.get(stage_key) or []:
        if key == current:
            return max(0, min(100, int(lo + (hi - lo) * pct / 100)))
    return pct


def display_sub_percent(stage_key: str, sub: Optional[dict]) -> Optional[int]:
    """子进度键 percent 的展示值（API/SSE 共用）。

    静默段有两条写入路径：子任务只写段内 percent（公理扫描），管线写显式
    steps + 整体 percent（业务规则/CQ）。前者需要在这里折算成阶段整体，
    否则详情区阶段主进度会与第一个子步骤完全相等。
    """
    if not isinstance(sub, dict):
        return None
    try:
        pct = int(sub.get("percent"))
    except (TypeError, ValueError):
        return None
    stats = sub.get("stats") if isinstance(sub.get("stats"), dict) else {}
    if stats.get("steps"):
        return pct
    steps = _SILENT_STEPS.get(stage_key)
    if steps:
        return _silent_overall(stage_key, steps[0][0], pct)
    return pct


def build_stage_subs(task_id: str, stages: Optional[list[dict]]) -> dict[str, dict]:
    """按阶段回放子步骤明细（status 首屏用）。

    前端只缓存「在线期间收到过」的帧；定时构建晚进入/刷新/换浏览器时，
    早期阶段永远收不到 → 详情区显示「后端未下发该阶段的分步明细」。
    status 接口一次性把每个阶段的子进度键读出来，前端可直接回放。
    """
    out: dict[str, dict] = {}
    if not task_id:
        return out
    for st in stages or []:
        key = st.get("key") if isinstance(st, dict) else None
        if not key:
            continue
        try:
            sub = get_task_progress(f"{task_id}:{key}")
        except Exception:  # noqa: BLE001 —— 单阶段读取失败不影响整个 status
            continue
        if not isinstance(sub, dict):
            continue
        steps = build_sub_steps(key, sub)
        if not steps:
            continue
        stage_status = str(st.get("status") or "")
        # 阶段已终态但子进度键还停在 running（如能力问题评测收尾、解析复用）：
        # 把 running 归一到终态，否则已完成阶段的小步一直转圈（2026-12-03 反馈）。
        if stage_status in ("done", "skipped"):
            for sp in steps:
                if sp.get("state") == "running":
                    sp["state"] = "done"
                    sp["percent"] = 100
        elif stage_status == "cancelled":
            for sp in steps:
                if sp.get("state") == "running":
                    sp["state"] = "cancelled"
        out[key] = {
            "percent": display_sub_percent(key, sub),
            "status": stage_status or sub.get("status"),
            "message": sub.get("message"),
            "steps": steps,
        }
    return out


def _sub_step_result(stage_key: str, step_key: str,
                     stats: dict) -> Optional[str]:
    """每个小步完成后的结果摘要（R30，2026-12-03）：全部来自任务 stats，确定性生成。"""
    def _n(key: str):
        v = stats.get(key)
        return int(v) if isinstance(v, (int, float)) else None

    if stage_key == "schema":
        if step_key == "read":
            n = _n("chunks_processed")
            if n is None:
                return None
            return f"读完了 {n} 段资料" if n else "没有读到可用资料"
        if step_key == "extract":
            c, o = _n("classes"), _n("object_properties")
            if c is None:
                return None
            return (f"认出 {c} 个业务对象 / {o} 种关系" if c
                    else "没有认出业务对象")
        if step_key == "assemble":
            c = _n("classes")
            if c is None:
                return None
            return f"整理了 {c} 个业务对象" if c else "没有需要整理的对象"
        if step_key == "structure":
            n = _n("structure_maps")
            if n is None:
                return None
            return f"识别出 {n} 张数据表" if n else "没有识别到表格结构"
        if step_key == "stitch":
            n = _n("stitched_relations")
            # 这一轮补的是「同一份资料不同切片/段落之间」的类间关系（单文档也会发生），
            # 不是跨资料；此前统一叫「跨资料关联」，单文档项目看会以为串了别的文档。
            return (f"补全了 {n} 条跨段落关系" if n
                    else "未新增跨段落关系" if n == 0 else "跨段落关系检查完成")
        if step_key == "write":
            return "已保存语义框架"
    if stage_key == "instances":
        if step_key == "read":
            n = _n("chunks_processed")
            if n is None:
                return None
            return f"读完了 {n} 段资料" if n else "没有读到可用资料"
        if step_key == "extract":
            e, r = _n("instances"), _n("relations")
            if e is None:
                return None
            final = _n("final_instances")
            if e and final is not None and final != e:
                if final < e:
                    return (f"整理后保留 {final} 条具体数据 / {r} 条关联"
                            f"（识别 {e} 条，合并 {e - final} 条重复）")
                return (f"整理后共 {final} 条具体数据 / {r} 条关联"
                        f"（识别 {e} 条，补充 {final - e} 条）")
            return (f"找到 {e} 条具体数据 / {r} 条关联" if e
                    else "没有找到可归位的具体数据")
        if step_key == "enrich":
            # 统计未写入时不下结论（2026-12-07）：以前 stats 里还没有 expansion 就
            # 直接返回「不需要补充数据」，小步刚到 85% 就挂上去、阶段收尾还可能翻转
            if "expansion" not in stats:
                return None
            exp = stats.get("expansion")
            added = int((exp or {}).get("entities_added") or 0) if isinstance(exp, dict) else 0
            return f"补充了 {added} 条数据" if added else "不需要补充数据"
        if step_key == "write":
            return "已保存业务数据"
    if stage_key == "resolution":
        if step_key in ("identity", "fusion"):
            data = stats.get("identity_fusion") or stats.get("identity_progress") or {}
            if step_key == "fusion":
                n = data.get("merged", stats.get("identity_merged"))
                return f"合并 {n} 个重复对象" if n is not None else None
            if data.get("groups") is not None:
                return (f"已分析 {data.get('reviewed',0)}/{data['groups']} 组，"
                        f"模型调用 {data.get('calls',0)} 次，调度峰值 {data.get('parallel_peak',0)} 路")
        groups = _n("fusion_groups") or 0
        if groups and step_key == "detect":
            return f"身份候选 {groups} 组，另有相似叫法 {_n('clusters_total') or 0} 组"
        if groups and step_key == "merge":
            other = (_n("auto_merged") or 0) + (_n("ai_merged") or 0)
            return (f"融合重复记录 {_n('fusion_merged') or 0} 条，保留待定 {_n('fusion_pending') or 0} 组"
                    + (f"，另合并 {other} 组相似叫法" if other else ""))
        if step_key == "load":
            n = _n("entities_scanned")
            if n is None:
                return None
            final = _n("final_entities")
            if final is not None and final != n:
                return f"检查了 {final} 个对象的叫法（合并前 {n} 个）"
            return f"检查了 {n} 个对象的叫法" if n else "没有可检查的对象"
        if step_key == "detect":
            n = _n("clusters_total")
            if n is None:
                return None
            review = _n("review_created") or 0
            return (f"发现 {n} 组相似叫法（{review} 组需判断）" if n
                    else "没有发现重复叫法")
        if step_key == "merge":
            auto = _n("auto_merged")
            if auto is None:
                return None
            ai_merged = _n("ai_merged") or 0
            kept = _n("ai_kept_separate") or 0
            merged = auto + ai_merged
            if merged and kept:
                return f"合并了 {merged} 组重复叫法（另有 {kept} 组确认是不同对象）"
            if merged:
                return f"合并了 {merged} 组重复叫法"
            if kept:
                return f"检查了 {kept} 组相似叫法，确认都是不同对象"
            return "没有需要合并的重复对象"
    if stage_key == "conflicts":
        if step_key == "scan":
            n = _n("detected")
            if n is None:
                return None
            return f"发现 {n} 处说法不一致" if n else "资料之间没有发现矛盾"
        if step_key == "materialize":
            n = _n("conflict_ai_processed")
            if n is None:
                return None
            kept = _n("conflict_ai_kept") or 0
            if n and kept:
                return f"AI 判断处理了 {n} 处（{kept} 处留待结果核检）"
            if n:
                return f"AI 判断处理了 {n} 处"
            return "没有需要 AI 判断的矛盾"
    if stage_key == "axioms":
        if step_key == "scan":
            n = _n("candidates")
            if n is None:
                return None
            approved = _n("axiom_approved")
            if approved is not None:
                return f"本轮扫描 {n} 条候选，批准声明 {approved} 条"
            return f"发现 {n} 条公理候选" if n else "公理规则没有变化"
        if step_key == "data_rules":
            _dr = _n("data_rules_total")
            if _dr is None:
                return None
            return f"校验了 {_dr} 条列级数据规则" if _dr else "没有列级数据规则"
        if step_key == "business_rules":
            _or = _n("business_rules_total")
            n = _n("business_rules_added")
            if n is None:
                n = _n("rules_added")
            rejected = _n("business_rules_rejected") or 0
            if n is None and _or is None:
                return None
            msg = f"生成业务规则 {_or if _or is not None else (n or 0)} 条"
            if n:
                msg += f"（本轮新增 {n} 条）"
            if rejected:
                msg += f"，过滤候选 {rejected} 条"
            ch = stats.get("business_rules_channels") if isinstance(stats, dict) else None
            if isinstance(ch, dict) and ch:
                parts = []
                for key, name in (("document_rules", "原文"), ("axioms", "公理通道通过"),
                                  ("structural_paths", "结构启用"), ("statistical_patterns", "统计候选")):
                    c = ch.get(key) or {}
                    if not isinstance(c, dict):
                        continue
                    count = (c.get("candidates") if key == "statistical_patterns" else c.get("accepted")) or 0
                    status = str(c.get("status") or "")
                    if status == "not_run":
                        parts.append(f"{name}未运行")
                    elif status == "failed":
                        parts.append(f"{name}失败")
                    else:
                        parts.append(f"{name} {count}")
                if parts:
                    msg += "；各通道独立统计：" + " / ".join(parts)
            return msg
    if stage_key == "selfcheck":
        if step_key == "inspect":
            n = _n("selfcheck_initial")
            if n is None:
                return "检查了框架结构"
            return ("检查了框架结构，没有发现问题" if not n
                    else f"检查了框架结构，发现 {n} 个问题")
        if step_key == "repair":
            fixed = _n("selfcheck_fixed")
            if fixed is None:
                return None
            return "无需自动修正" if not fixed else f"AI 修正了 {fixed} 处问题"
        if step_key == "verify":
            rem = _n("selfcheck_remaining")
            if rem is None:
                return None
            return ("复核通过，结构问题已清零" if not rem
                    else f"结构复核后仍有 {rem} 处未解决")
    if stage_key == "adjudicate":
        if step_key == "adjudicate":
            n = _n("adjudicate_high_reviewed")
            if n is None:
                n = _n("auto_approved")
            if n is None:
                return None
            kept = _n("adjudicate_high_pending") or 0
            if n and kept:
                return f"重检了 {n} 项影响较大的结果（项目累计 {kept} 项未决）"
            if n:
                return f"重检了 {n} 项影响较大的结果，均已确认"
            return "没有影响较大的结果需要重检"
    return None


# 只有这些业务小步会产出可查看的明细（读资料/保存数据这类中间无产物的步骤不挂"详情"）
_DETAIL_STEPS: dict[str, set[str]] = {
    "parse": {"inspect"},
    "schema": {"extract", "structure", "stitch"},
    "instances": {"extract", "enrich"},
    "resolution": {"load", "detect", "merge"},
    "conflicts": {"scan", "materialize"},
    "selfcheck": {"inspect", "repair", "verify"},
    "axioms": {"scan", "data_rules", "business_rules"},
    "adjudicate": {"adjudicate", "cq_eval"},
}


def _attach_step_results(stage_key: str, steps: list[dict], stats: dict) -> list[dict]:
    out: list[dict] = []
    for st in steps:
        item = dict(st)
        if item.get("state") == "done":
            text = _sub_step_result(stage_key, str(item.get("key") or ""), stats)
            if text:
                item["result"] = text
        _key = str(item.get("key") or "")
        if stage_key == "resolution" and _key == "identity" and item.get("state") == "running":
            live = stats.get("identity_progress") or {}
            if live.get("groups"):
                item["percent"] = min(99, int(100 * live["reviewed"] / live["groups"]))
        _detail = item.get("state") == "done" and _key in _DETAIL_STEPS.get(stage_key, set())
        # 有产物才挂详情：结构表/跨资料关联/展开数据为 0 时不挂
        if _detail and stage_key == "schema" and _key == "extract":
            _detail = bool(int(stats.get("classes") or 0)
                           or int(stats.get("object_properties") or 0))
        if _detail and stage_key == "schema" and _key == "structure":
            _detail = bool(stats.get("structure_maps"))
        if _detail and stage_key == "schema" and _key == "stitch":
            _detail = bool(stats.get("stitched_relations"))
        if _detail and stage_key == "selfcheck":
            _n0 = int(stats.get("selfcheck_initial") or 0)
            if _key == "inspect":
                _detail = _n0 > 0
            elif _key == "repair":
                _detail = int(stats.get("selfcheck_fixed") or 0) > 0
            elif _key == "verify":
                # 复核结果即使“没有发现问题”也值得可点：明细里会写“结构复核通过”，
                # 否则用户看到复核步骤却没有结果可查（394 反馈）。
                _detail = True
        if _detail and stage_key == "resolution":
            if _key in ("detect", "merge") and stats.get("fusion_groups"):
                _detail = True
            elif _key == "load":
                _detail = int(stats.get("entities_scanned") or 0) > 0
            elif _key == "detect":
                _detail = int(stats.get("clusters_total") or 0) > 0
            elif _key == "merge":
                _detail = bool(int(stats.get("auto_merged") or 0)
                               or int(stats.get("ai_merge_reviewed") or 0))
        if _detail and stage_key == "conflicts":
            if _key == "scan":
                _detail = int(stats.get("detected") or 0) > 0
            elif _key == "materialize":
                _detail = int(stats.get("conflict_ai_processed") or 0) > 0
        if _detail and stage_key == "axioms":
            if _key == "scan":
                _detail = int(stats.get("candidates") or 0) > 0
            elif _key == "data_rules":
                _detail = int(stats.get("data_rules_total") or 0) > 0
            elif _key == "business_rules":
                _detail = bool(int(stats.get("data_rules_total") or 0)
                               + int(stats.get("business_rules_total") or 0)
                               or int(stats.get("rules_added") or 0) > 0)
        if _detail and stage_key == "adjudicate" and _key == "adjudicate":
            _detail = int(stats.get("adjudicate_high_reviewed") or 0) > 0
        if _detail and stage_key == "instances" and _key == "extract":
            _detail = bool(stats.get("instances"))
        if _detail and stage_key == "instances" and _key == "enrich":
            _exp = stats.get("expansion") or {}
            _detail = bool(isinstance(_exp, dict) and _exp.get("entities_added"))
        if _detail:
            item["detail_available"] = True
        out.append(item)
    return out


def build_sub_steps(stage_key: str, sub: Optional[dict]) -> list[dict]:
    """把子任务进度摊平成阶段内子步骤（API/SSE 共用，前端详情区直接渲染）。

    优先用进度键里显式写的 stats.steps（静默段）；否则按阶段定义的范围
    从 percent 反推每步状态——子任务本身不需要知道时间线长什么样。
    """
    sub = sub or {}
    stats = sub.get("stats") if isinstance(sub.get("stats"), dict) else {}
    explicit = stats.get("steps") if isinstance(stats, dict) else None
    if isinstance(explicit, list) and explicit:
        return _attach_step_results(stage_key, explicit, stats)
    try:
        pct = int(sub.get("percent"))
    except (TypeError, ValueError):
        pct = 0
    status = str(sub.get("status") or "running")
    defs = _SUB_STEP_RANGES.get(stage_key)
    if not defs:
        silent = _SILENT_STEPS.get(stage_key)
        if silent:
            # 静默段子任务只写 percent、不带 steps（如公理扫描 35%）：按第一阶段
            # 合成「当前进行中 + 后续待开始」，避免前端退化成静态清单全 pending。
            # 进入后段时管线会写显式 steps，这里的合成结果随即被覆盖。
            state = {"completed": "done", "failed": "failed",
                     "cancelled": "cancelled"}.get(status, "running")
            return _attach_step_results(
                stage_key,
                _phase_steps(stage_key, silent[0][0], state,
                             100 if state == "done" else pct), stats)
        label = _stage_label(stage_key)
        state = {"completed": "done", "failed": "failed",
                 "cancelled": "cancelled"}.get(status, "running")
        return [_step(stage_key, label, state, 100 if state == "done" else pct)]
    steps: list[dict] = []
    for key, label, lo, hi in defs:
        if status == "completed" or pct >= hi:
            steps.append(_step(key, label, "done", 100))
        elif pct < lo:
            # 严格小于：pct == lo 表示该步骤刚开始（如缝合 0/3 → 82%），
            # 应显示 running 0%，而不是还停在「待开始」（2026-11-16 实测）
            steps.append(_step(key, label, "pending", 0))
        else:
            state = {"failed": "failed", "cancelled": "cancelled"}.get(status, "running")
            steps.append(_step(key, label, state,
                               int((pct - lo) * 100 / max(1, hi - lo))))
    if status in ("failed", "cancelled") and not any(
            s["state"] == status for s in steps):
        # 百分比正好落在边界（如 5%）时没有「进行中」步：把第一个未开始的标成失败/取消
        for s in steps:
            if s["state"] == "pending":
                s["state"] = status
                break
    return _attach_step_results(stage_key, steps, stats)


def _sync_stage_times(stages: list[dict], current: Optional[str] = None) -> None:
    """补齐每阶段 started_at/finished_at/duration_seconds（UTC ISO）。

    只在进度快照前按当前 status 补一次，不要求每个状态赋值点都记得写时间：
    running → 起跑时间；done/failed/cancelled → 收尾时间与耗时；
    skipped/pending 没有实际执行，保持为空（前端显示「—」）。

    current：管线当前阶段。有的阶段先置 done 再做收尾（公理扫描后的业务规则
    挖掘、裁决后的能力问题评测）——只对 current 刷新收尾时间，后续阶段推进后
    即冻结，既不丢收尾耗时也不会被心跳无限拉长。
    """
    # 毫秒精度：冲突检测/结构自检常不足 1 秒，秒级时间戳会算成 0 秒
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    for st in stages:
        status = st.get("status")
        if status == "running":
            if not st.get("started_at"):
                st["started_at"] = now
            st["finished_at"] = None
            st["duration_seconds"] = None
        elif status in ("done", "failed", "cancelled"):
            if not st.get("started_at"):
                st["started_at"] = now
            if not st.get("finished_at") or st.get("key") == current:
                st["finished_at"] = now
            if st.get("duration_seconds") is None or st.get("key") == current:
                try:
                    t0 = datetime.fromisoformat(str(st["started_at"]))
                    t1 = datetime.fromisoformat(str(st["finished_at"]))
                    st["duration_seconds"] = round(
                        max(0.0, (t1 - t0).total_seconds()), 2)
                except (TypeError, ValueError):
                    pass


def _init_stage_sub(task_id: str, stage_key: str, message: str = "") -> None:
    """阶段一开始就把子步骤清单写进子进度键。

    子任务启动前可能先做准备工作（如骨架抽取前的 CQ 生成，数秒到数十秒），
    这段时间子键不存在，前端只能显示「等待本阶段子步骤进度…」（2026-11-16 实测）。
    """
    label = _stage_label(stage_key)
    _sub_stage_progress(
        task_id, stage_key, 0, message or f"{label}准备中…",
        steps=build_sub_steps(stage_key, {"percent": 0, "status": "running"}))


def _sub_stage_progress(task_id: str, stage_key: str, percent: int,
                        message: str, steps: Optional[list[dict]] = None) -> None:
    """把静默段写进当前阶段的子进度键（前端「当前阶段」区域直接展示）。

    业务规则挖掘/能力问题评测没有独立阶段，但也不能让用户看着阶段完成文案
    干等；写完后 SSE 会把消息带进现有子进度区，不改前端也能看到消息。
    steps：阶段内子步骤清单（时间线详情区逐条进度条），由 _phase_steps 生成；
    目前前端尚未消费，仅随进度键下发（2026-11-16 按原型预留）。
    """
    try:
        sub_id = f"{task_id}:{stage_key}"
        prev = get_task_progress(sub_id) or {}
        stats = dict(prev.get("stats") or {}) if isinstance(prev.get("stats"), dict) else {}
        if steps:
            stats["steps"] = steps
        set_task_progress(sub_id, stage_key, percent, message, stats, queue="extract")
    except Exception:  # noqa: BLE001 —— 进度写入失败不影响管线
        pass


def _patch_sub_stats(task_id: str, stage_key: str, extra: dict) -> None:
    """把阶段收尾才确定的统计补进已有子进度键（如合并后的实例数）。"""
    try:
        sub_id = f"{task_id}:{stage_key}"
        sub = get_task_progress(sub_id) or {}
        stats = dict(sub.get("stats") or {}) if isinstance(sub.get("stats"), dict) else {}
        stats.update(extra)
        set_task_progress(sub_id, stage_key, int(sub.get("percent") or 100),
                          str(sub.get("message") or ""), stats,
                          queue="extract")
    except Exception:  # noqa: BLE001 —— 补写失败不影响主流程
        pass


def _sync_instance_props_to_classes(db, project_id: int) -> int:
    """让实例属性成为其框架类属性的子集（用户口径 2026-12-03）。

    框架类的 properties 是权威属性清单：
    - 类已声明属性时，实例里多出来的属性从 graph_data（blob 为准）剔除；
    - 类一个属性都没声明时，用实例属性反推该类的属性清单（按值推断类型），
      避免整个类的实例属性被清空。
    返回处理数（剔除 + 空类补齐）。
    """
    try:
        from sqlalchemy.orm.attributes import flag_modified

        from app.infrastructure.database import Project

        proj = db.query(Project).filter(Project.id == project_id).first()
        if proj is None:
            return 0
        gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
        schema = gd.get("schema") if isinstance(gd.get("schema"), dict) else {}
        by_label = {str(c.get("label") or ""): c
                    for c in (schema.get("classes") or []) if isinstance(c, dict)}
        if not by_label:
            return 0

        def _type_of(v) -> str:
            if isinstance(v, bool):
                return "boolean"
            if isinstance(v, (int, float)):
                return "number"
            if isinstance(v, (list, tuple)):
                return "array"
            sv = str(v or "").strip()
            if sv.replace(".", "", 1).replace("-", "", 1).isdigit():
                return "number"
            return "string"

        # 先按类聚合实例属性：空类用实例属性补齐声明
        inst_props: dict[str, dict[str, list]] = {}
        for node in (gd.get("nodes") or []):
            data = node.get("data") if isinstance(node.get("data"), dict) else {}
            ntype = str(data.get("type") or "")
            if ntype in ("owl:Class", "Class") or not data.get("class_label"):
                continue
            cls_label = str(data.get("class_label") or "")
            if cls_label not in by_label:
                continue
            props = data.get("properties") if isinstance(data.get("properties"), dict) else {}
            bucket = inst_props.setdefault(cls_label, {})
            for k, v in props.items():
                bucket.setdefault(str(k), []).append(v)

        def _effective_declared(label: str, stack: set[str]) -> list[dict]:
            """类+祖先链声明的属性（subclass_of 继承；子类同名覆盖）。"""
            if label in stack:
                return []
            stack = stack | {label}
            cls = by_label.get(label) or {}
            merged: dict[str, dict] = {}
            for parent in (cls.get("parent_classes") or []):
                parent = str(parent or "")
                if parent and parent in by_label:
                    for prop in _effective_declared(parent, stack):
                        merged[str(prop.get("name"))] = prop
            for prop in (cls.get("properties") or []):
                if isinstance(prop, dict) and prop.get("name"):
                    merged[str(prop.get("name"))] = prop
            return list(merged.values())

        changed = False
        for cls_label, cls in by_label.items():
            declared = _effective_declared(cls_label, set())
            if not declared and inst_props.get(cls_label):
                cls["properties"] = [{
                    "name": name[:80],
                    "data_type": _type_of(values[0]),
                    "description": "来自实例抽取的数据属性",
                } for name, values in sorted(inst_props[cls_label].items())[:40]]
                changed = True

        removed = 0
        for node in (gd.get("nodes") or []):
            data = node.get("data") if isinstance(node.get("data"), dict) else {}
            ntype = str(data.get("type") or "")
            if ntype in ("owl:Class", "Class") or not data.get("class_label"):
                continue
            cls_label = str(data.get("class_label") or "")
            cls = by_label.get(cls_label)
            if cls is None:
                continue
            allowed = {str(p.get("name")) for p in _effective_declared(cls_label, set())
                       if isinstance(p, dict) and p.get("name")}
            props = data.get("properties") if isinstance(data.get("properties"), dict) else {}
            drop = [k for k in props if str(k) not in allowed]
            if not drop:
                continue
            data["properties"] = {k: v for k, v in props.items() if k not in drop}
            node["data"] = data
            removed += len(drop)
        if removed or changed:
            proj.graph_data = gd
            flag_modified(proj, "graph_data")
            db.commit()  # 触发 after_flush 监听器：行表按新 blob 重建
        return removed
    except Exception as exc:  # noqa: BLE001 —— 剔除失败不阻断构建
        from app.core.logging import logger as _l

        _l.warning(f"[pipeline] 实例属性对齐框架失败 project={project_id}: {exc}")
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return 0


def _record_merge_outcome(task_id: str, adj: dict,
                          stages: Optional[list[dict]] = None) -> None:
    """把 AI 对相似叫法的判断（合并/保持分开）补进「同义收敛」子进度与阶段结论。

    消解子任务报告确定性合并，管线额外执行模型复核。这里把
    裁决结果回填，保证「合并重复对象」小步的数字/明细与 AI 处理记录一致。
    """
    mo = (adj or {}).get("merge_outcome") or {}
    if not mo:
        return
    try:
        sub_id = f"{task_id}:resolution"
        sub = get_task_progress(sub_id) or {}
        stats = dict(sub.get("stats") or {}) if isinstance(sub.get("stats"), dict) else {}
        auto_groups = list(stats.get("merged_groups") or [])
        reviews: list[dict] = []
        seen: set[tuple] = set()
        for g in auto_groups:
            key = (g.get("canonical"), tuple(sorted(g.get("duplicates") or [])))
            if key in seen:
                continue
            seen.add(key)
            reviews.append({**g, "labels": list(g.get("duplicates") or []) + [g.get("canonical")],
                            "decision": "merged", "source": "auto"})
        for g in (mo.get("groups") or []):
            key = (g.get("canonical"), tuple(sorted(g.get("duplicates") or [])))
            if key in seen:
                continue
            seen.add(key)
            reviews.append({**g, "source": "ai"})
        merged_ai = [{"canonical": g.get("canonical"), "class": g.get("class"),
                      "duplicates": g.get("duplicates") or []}
                     for g in (mo.get("groups") or [])
                     if g.get("decision") == "merged"]
        auto_n = int(stats.get("auto_merged") or 0)
        ai_n = int(mo.get("merged") or 0)
        kept = int(mo.get("kept_separate") or 0)
        merged = auto_n + ai_n
        stage_detail = (
            f"同义收敛完成：合并 {merged} 组重复叫法（另有 {kept} 组确认是不同对象）"
            if merged and kept else
            f"同义收敛完成：合并 {merged} 组重复叫法" if merged else
            f"同义收敛完成：{kept} 组相似叫法确认是不同对象" if kept else
            "同义收敛完成")
        stats.update({
            "ai_merge_reviewed": int(mo.get("reviewed") or 0),
            "ai_merged": ai_n,
            "ai_kept_separate": kept,
            "merge_reviews": reviews,
            "merged_groups": auto_groups + merged_ai,
        })
        set_task_progress(sub_id, "resolution", int(sub.get("percent") or 100),
                          str(sub.get("message") or ""), stats, queue="extract")
        # 阶段时间线也更新为最终口径（消解任务完成消息里只有确定性合并数）
        if stages:
            for st in stages:
                if st.get("key") == "resolution":
                    st["detail"] = stage_detail
            cur = get_task_progress(task_id) or {}
            cur_stats = dict(cur.get("stats") or {}) if isinstance(cur.get("stats"), dict) else {}
            cur_stats["stages"] = stages
            set_task_progress(task_id, cur.get("stage"), cur.get("percent"),
                              cur.get("message"), cur_stats, queue=cur.get("queue"),
                              status=str(cur.get("status") or "running"))
    except Exception:  # noqa: BLE001 —— 回填失败不影响构建
        pass


def _task_index() -> dict:
    """懒加载既有任务对象（apply 就地执行用）。"""
    from app.tasks.extract_tasks import (
        run_axiom_suggestion_task,
        run_conflict_detection_task,
        run_instance_extraction,
        run_resolution_task,
        run_schema_extraction,
    )

    return {
        "schema": run_schema_extraction,
        "instances": run_instance_extraction,
        "resolution": run_resolution_task,
        "conflicts": run_conflict_detection_task,
        "axioms": run_axiom_suggestion_task,
    }


def _extract_request_interval(db, project_id: int, model_config_id: Optional[int] = None) -> float:
    """批间隔秒：extract 行 params.request_interval（远程限速配置；2026-11-08
    前是死字段——组装后全仓无消费者）。异常回落 0（不限速）。"""
    try:
        from app.adapters.provider import ModelPurpose, resolve_provider

        resolved = resolve_provider(ModelPurpose.EXTRACT, project_id=project_id,
                                    db=db, config_id=model_config_id)
        return max(0.0, float((resolved.params or {}).get("request_interval") or 0))
    except Exception:  # noqa: BLE001
        return 0.0


def _friendly_error(e: BaseException | str) -> str:
    """构建失败原因 → 小白能看懂能行动的话（2026-11-08 用户反馈 #2）。

    原样透传的 "LLM 调用硬超时（330s 无任何响应）"/"Connection refused" 是黑话；
    超时/断连/限流/鉴权四类占构建失败绝大多数，逐类翻译成人话+下一步动作。
    """
    msg = str(e)
    low = msg.lower()
    if "图谱写入超过数据库单包限制" in msg:
        return msg[msg.index("图谱写入超过数据库单包限制"):][:280]
    if "max_allowed_packet" in low or "packet bigger than" in low or "(1153," in low:
        return "图谱写入超过数据库单包限制，请调高 MySQL max_allowed_packet 并刷新后端和构建进程的连接。"
    # 数据库异常必须先于“连接异常”判定：MySQL 重启/OOM 时会抛 "Lost connection to
    # MySQL server" / "Can't connect to MySQL server"，旧逻辑会误报成模型服务连不上
    # （2026-11-13 项目 17 实测：MySQL 容器 OOM 重启，构建失败提示指向模型配置）。
    if any(k in low for k in ("mysql", "pymysql", "sqlalchemy", "operationalerror",
                              "database", "lost connection", "lock wait timeout")):
        return ("数据库连接异常：构建过程中与数据库的连接中断或超时（数据库可能正在重启"
                "或资源不足）。请稍后重新构建；若反复出现，请检查 MySQL 容器状态与内存限制。")
    if "硬超时" in msg or "timeout" in low or "timed out" in low:
        return ("模型请求超时：模型服务长时间没有响应，已自动重试仍未成功。"
                "请稍后重新构建，或在「系统配置 → 模型配置」里换更快的模型 / 调大超时时间。")
    if any(k in low for k in ("connection", "connect", "refused", "unreachable",
                              "getaddrinfo failed", "连接异常", "连接失败", "不可达",
                              "熔断", "all_chunks_failed")):
        return ("无法连接模型服务：请检查本机网络，并到「系统配置 → 模型配置」"
                "确认服务地址是否可达，然后重新构建。")
    if "429" in msg or "rate limit" in low or "限流" in msg:
        return ("模型限流（429）：请求过于频繁或账号配额暂时超限。"
                "请等一两分钟再重新构建，或换一个模型。")
    if "401" in msg or "unauthorized" in low or "forbidden" in low or "鉴权" in msg or "api key" in low:
        return "模型鉴权失败：请到「系统配置 → 模型配置」检查该模型的 API Key 是否有效。"
    return msg[:300]


class _StageFailed(RuntimeError):
    """某一阶段失败（reason 已经是翻成人话的原因）。

    自带阶段名（「骨架抽取失败：无法连接模型服务…」），外层收尾时不得再走一次
    _friendly_error——那会把前缀洗掉（429/鉴权等分支只返回通用文案），用户就又
    不知道是哪一步挂了。stage_key 留给收尾逻辑定位红格子。
    step_label：失败时正在跑的子步骤名（「批次抽取失败：…」），比只报阶段名
    更能定位问题；拿不到时回退阶段中文名。
    """

    def __init__(self, stage_key: str, reason: str, step_label: str = ""):
        self.stage_key = stage_key
        self.reason = reason
        super().__init__(f"{step_label or _stage_label(stage_key)}失败：{reason}")


def _failed_step_label(stage_key: str, sub: Optional[dict]) -> str:
    """失败时当前子步骤的中文名（如「批次抽取」）；无法判断返回空串。"""
    if not isinstance(sub, dict) or not sub:
        return ""
    try:
        steps = build_sub_steps(stage_key, sub)
        cur = next((s for s in steps if s.get("state") == "failed"), None) \
            or next((s for s in steps if s.get("state") == "running"), None)
        if cur:
            return str(cur.get("label") or "")
    except Exception:  # noqa: BLE001 —— 文案增强失败不影响原始错误
        pass
    return ""


_STAGE_DONE_HEAD = re.compile(
    r"^(骨架抽取|实例抽取|冲突检测|消解|公理扫描|结构自检|裁决|业务规则挖掘|能力问题评测)完成：")


def summarize_stage_detail(message: str, limit: int = 40) -> str:
    """阶段完成摘要的展示文本：去掉「XX完成：」头和括号补充，并限制长度。

    子任务的完成消息信息量最大，但常带括号备注（「386 类 / 1002 关系（含跨切片
    缝合 12 条/3 段）」）——详情区一行放不下，展示层只保留括号前的主结果；
    完整内容仍在子进度键里，需要时可回溯。
    """
    text = _STAGE_DONE_HEAD.sub("", str(message or "")).strip()
    for sep in ("（", "("):
        cut = text.find(sep)
        if cut > 0:
            text = text[:cut].rstrip(" ；;，,、")
            break
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _run_stage_task(task, stage_key: str, stages: list[dict], task_id: str,
                    **kwargs) -> dict:
    """经 task.apply 就地执行子任务；失败转异常（子任务体已写 failed 进度）。
    成功后把子任务进度键的最终 message 存进阶段 detail——那是各阶段的产出摘要
    （"15 检出/15 新建待审"、"91 实体/5 关系"），前端结果摘要行渲染它，
    否则冲突检测/自检修复"一闪而过"用户根本不知道它们干了什么。"""
    sub_id = f"{task_id}:{stage_key}"
    _stage(stages, stage_key)["task_id"] = sub_id
    _sync_stage_times(stages, current=stage_key)
    # 立即重推一份快照：上面的 task_id 只改了内存里的 stages，Redis 里停留在
    # 子任务入场前的版本（task_id=null）——cancel 端点照旧快照遍历会整段漏写
    # 本阶段的子任务取消键（2026-11-10"停止了还在跑"根因之一）。重推失败不影响阶段。
    try:
        cur = get_task_progress(task_id)
        # 停止中/终态不再重推：这里不传 status，默认会写成 running，把「停止中」
        # 顶回「进行中」，阶段时间线又往前走一格（2026-11-19 停止流程反馈）
        if cur and cur.get("status") in ("running", "queued"):
            set_task_progress(task_id, cur.get("stage") or stage_key,
                              cur.get("percent") or 0,
                              cur.get("message") or "",
                              cur.get("stats") or {})
    except Exception:  # noqa: BLE001 —— 快照推送失败不阻断阶段
        pass
    if stage_key == "axioms" and os.getenv("AXIOM_ISOLATED_WORKER") == "1":
        # Separate queue only: the waiting pipeline must never occupy the
        # worker slot needed by its child. Send IDs, never the graph.
        import gc
        from app.tasks.extract_tasks import is_cancelled, request_cancel
        gc.collect()
        try:
            import ctypes
            ctypes.CDLL(None).malloc_trim(0)
        except (AttributeError, OSError):
            pass
        if is_cancelled(task_id):
            raise _PipelineCancelled()
        res = task.apply_async(kwargs=kwargs, task_id=sub_id, queue="axioms",
                               expires=900, time_limit=7200, soft_time_limit=7140)
        deadline = time.monotonic() + 8160
        try:
            while not res.ready():
                if is_cancelled(task_id):
                    raise _PipelineCancelled()
                if time.monotonic() >= deadline:
                    raise TimeoutError("独立公理校验超时")
                time.sleep(1)
        except Exception:
            try:
                request_cancel(sub_id)
                res.revoke(terminate=False)
            except Exception:
                logger.warning("无法撤销独立公理任务 %s", sub_id, exc_info=True)
            raise
    else:
        res = task.apply(kwargs=kwargs, task_id=sub_id)
    if res.failed():
        err = res.result
        msg = str(getattr(err, "message", None) or err)[:300]
        try:
            sub = get_task_progress(sub_id)
        except Exception:  # noqa: BLE001
            sub = None
        raise _StageFailed(stage_key, _friendly_error(msg),
                           _failed_step_label(stage_key, sub))
    try:
        sub_prog = get_task_progress(sub_id)
        if sub_prog and sub_prog.get("message"):
            # 摘要行自带"{阶段名}："前缀，剥掉子消息里的"XX完成："头，
            # 否则渲染成"骨架抽取：骨架抽取完成：12 类…"（2026-11-08 实测）；
            # 只保留括号前的主结果并限长，避免一行塞进整段统计（2026-11-19 反馈）
            detail = summarize_stage_detail(str(sub_prog["message"]))
            _stage(stages, stage_key)["detail"] = detail or "已完成"
        # 剖析：把子任务进度里的统计（切片数/缓存命中/批次数等）带进阶段指标
        if sub_prog and isinstance(sub_prog.get("stats"), dict):
            metrics = sub_prog["stats"]
            if stage_key == "schema" and "same_type_predicates" in metrics:
                _stage(stages, stage_key)["same_type_predicates"] = metrics["same_type_predicates"]
            if stage_key == "resolution" and metrics.get("identity_fusion") is not None:
                fusion = metrics["identity_fusion"]
                _stage(stages, stage_key)["identity_summary"] = {
                    **{key: fusion.get(key, 0) for key in ("groups", "merged_groups", "different", "pending")},
                    "model_decisions": fusion.get("model_decisions"),
                    "delta": fusion.get("delta"),
                    "arrays_reused": fusion.get("arrays_reused", False),
                    "fusion_seconds": fusion.get("fusion_seconds"),
                    "write_seconds": fusion.get("write_seconds"),
                    "reviewed": fusion.get("reviewed", 0),
                    "unreviewed": max(0, fusion.get("groups", 0) - fusion.get("reviewed", 0)),
                    "stop_reason": fusion.get("stop_reason"),
                    "missing_evidence": metrics.get("missing_evidence_count", 0),
                }
            profile_metric(f"{stage_key}_stats", metrics)
    except Exception:  # noqa: BLE001 —— 摘要拿不到不影响主流程
        pass
    return res.result if isinstance(res.result, dict) else {}


def _mine_business_rules(db, project_id: int, model_config_id=None, cancel=None) -> dict:
    """四通道统一规则发现（R1）：原文规则 / 公理 / 结构路径 / 统计规律。

    空原文规则不再阻断其他通道；无模型配置时不调用模型；候选与拒绝原因全部留痕。
    返回字段保持旧口径（rules_added/mined/rejected/doc_rules/patterns/evidence）并新增 channels。
    """
    import hashlib as _hashlib
    import json as _json

    from sqlalchemy import inspect as _sa_inspect

    from app.infrastructure.database import Entity, OntologyRule, Project
    from app.services.reasoning_v2.discovery import (
        DISCOVERY_VERSION, POLICY_VERSION, PROMPT_VERSION, discover, discovery_fingerprint,
    )
    from app.services.reasoning_v2.engine import Limits, from_graph_data
    from app.services.reasoning_v2.quality import may_auto_enable
    from app.services.reasoning_v2.rules import RuleV2
    from app.services.reasoning_v2.store import (
        load_rules, mark_stale_automatic, save_rules,
    )
    from app.services.topology_query import snapshot_id

    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        return {"rules_added": 0, "skipped": "project_not_found"}
    source_version = (db.query(Project.graph_version)
                      .filter(Project.id == project_id).scalar())
    gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
    schema = gd.get("schema") if isinstance(gd.get("schema"), dict) else {}
    schema = {**schema, "axiom_records": (gd.get("data") or {}).get("axiom_records") or {}}
    doc_rules = [r for r in (schema.get("business_rules") or [])
                 if isinstance(r, dict) and (str(r.get("statement") or "").strip() or (r.get("body") and r.get("head")))]

    # Cache fingerprint: graph facts + schema + document rules + discovery policy/version.
    facts = _hashlib.sha256()
    for collection in ("nodes", "edges"):
        for item in gd.get(collection) or []:
            facts.update(_json.dumps(item, sort_keys=True, ensure_ascii=False).encode())
            facts.update(b"\n")
    doc_hashes = sorted(str(x) for x in (schema.get("source_document_hashes") or {}).values()) \
        if isinstance(schema.get("source_document_hashes"), dict) else []
    try:
        from app.infrastructure.database import UploadedDocument as _UD
        doc_hashes = sorted(set(doc_hashes) | {
            str(sha) for (sha,) in db.query(_UD.sha256)
            .filter(_UD.project_id == project_id, _UD.deleted_at.is_(None)).all()
            if sha})
    except Exception:  # noqa: BLE001
        pass
    fp = _hashlib.sha256(_json.dumps({
        "classes": sorted(str(c.get("label")) for c in (schema.get("classes") or [])
                          if isinstance(c, dict)),
        "relations": sorted(str(o.get("label")) for o in (schema.get("object_properties") or [])
                            if isinstance(o, dict)),
        "rule_version": 10, "model_config_id": model_config_id,
        "axiom_records": schema["axiom_records"], "class_shapes": schema.get("classes"),
        "source_docs": schema.get("source_document_ids"),
        "discovery_version": DISCOVERY_VERSION,
        "policy": POLICY_VERSION,
        "prompt": PROMPT_VERSION,
        "source_rules": doc_rules,
        "document_hashes": doc_hashes,
        "signatures": schema.get("object_properties"),
        "facts_digest": facts.hexdigest(),
        "entities": db.query(Entity).filter(Entity.project_id == project_id).count(),
    }, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    cache = gd.get("business_rules_cache") if isinstance(gd.get("business_rules_cache"), dict) else {}
    if (cache.get("fingerprint") == fp and isinstance(cache.get("result"), dict)
            and cache.get("complete", True) and cache["result"].get("complete", True)):
        return {**cache["result"], "cached": True, "doc_rules": len(doc_rules)}

    snap = snapshot_id(db, project_id)
    graph = from_graph_data(gd, snapshot=snap)

    # Existing rule.v2 rows (for manual disable decisions) plus schema/legacy rules.
    try:
        # Manual/legacy rules must survive; automatic rules are re-discovered each run
        # and become stale when their source disappears.
        loaded = load_rules(db, project_id, snapshot=snap)
        active_before = {r.fingerprint() for r in loaded if r.state == "active"}
        existing_rules = [
            r for r in loaded
            if (r.meta or {}).get("legacy") or r.origin in ("manual", "human")
            or (r.meta or {}).get("manual_decision")
        ]
    except Exception:
        db.rollback()
        raise  # Never overwrite manual decisions if the baseline could not be read.

    from app.services.axiom_suggestion_service import _build_llm
    from app.services.auto_adjudication import _llm_for_adjudication
    client = (_llm_for_adjudication(db, project_id, model_config_id)
              if model_config_id is not None else _build_llm(db, project_id))
    # Channel 1a: model-based document rule suggestions — only when raw doc rules exist.
    llm_status = {"called": False, "model": None, "prompt_version": PROMPT_VERSION}
    llm_candidates, llm_stats = [], {}
    if doc_rules:
        try:
            from app.services.reasoning_service import llm_rule_suggestions
            if not client:
                raise RuntimeError("抽取模型不可用")
            llm_candidates, llm_stats = llm_rule_suggestions(db, proj, llm=client, doc_rules=doc_rules, cancel=cancel)
            llm_stats = llm_stats or {}
            llm_status["called"] = not bool(llm_stats.get("skipped"))
            if llm_stats.get("skipped"):
                llm_status["skipped"] = llm_stats["skipped"]
                if "llm_call_failed" in str(llm_stats["skipped"]):
                    llm_status["failed"] = True
            if llm_stats.get("parse_rejected"):
                llm_status["parse_rejected"] = llm_stats["parse_rejected"]
        except _PipelineCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 —— 模型失败不阻断结构/统计通道
            llm_stats = {"skipped": f"llm_call_failed: {str(exc)[:120]}"}
            llm_status["called"] = False
            llm_status["failed"] = True
            llm_status["error"] = str(exc)[:200]

    proposed: list[RuleV2] = []
    for idx, cand in enumerate(llm_candidates or []):
        if not isinstance(cand, dict):
            continue
        try:
            # Find a document-rule quote that mentions this candidate's declared terms.
            quote = ""
            for row in doc_rules:
                text = str(row.get("statement") or "") + " " + str(row.get("evidence") or "")
                if all(str(x) in text for x in (cand.get("if_predicate", ""),
                                                 cand.get("then_predicate", ""))):
                    quote = str(row.get("evidence") or "").strip()
                    break
            rv2 = RuleV2(
                id=f"llm:{_hashlib.sha256((str(cand.get('name')) + str(idx)).encode()).hexdigest()[:12]}",
                kind="implication", origin="document", state="candidate",
                name=str(cand.get("name") or f"规则{idx + 1}")[:200],
                variables={"x": str(cand.get("if_subject_class") or ""),
                           "y": str(cand.get("if_object_class") or "")},
                body=[{"s": "x", "p": str(cand.get("if_predicate") or ""), "o": "y"}],
                head={"s": "x", "p": str(cand.get("then_predicate") or ""), "o": "y"},
                evidence=[{"quote": quote}] if quote else [],
                scope={"project_id": project_id, "snapshot": snap},
                meta={"support": cand.get("support"), "llm_reason": cand.get("llm_reason") or "",
                      "confidence": cand.get("confidence")},
            )
            proposed.append(rv2)
        except Exception:  # noqa: PERF203 —— 形状异常候选跳过并保留原因
            continue

    # Scan active documents once. Keep exact quote offsets, not the full corpus.
    from app.infrastructure.database import DocumentChunk, UploadedDocument
    from app.services.reasoning_v2.discovery import extract_explicit_subclasses
    wanted = set()
    for raw in [*doc_rules, *(r.to_dict() for r in proposed)]:
        evidence = raw.get("evidence")
        for ev in evidence if isinstance(evidence, list) else [evidence]:
            item = ev if isinstance(ev, dict) else {"quote": ev}
            quote = str(item.get("quote") or "").strip()
            if quote:
                wanted.add((quote, item.get("document_id", raw.get("document_id")),
                            item.get("chunk", raw.get("chunk_index"))))
    from app.services.reasoning_v2.model_review import collect, balanced, semantic_rules
    from sqlalchemy import func as sql_func
    materials = {}
    evidence_chunks, taxonomy_by_pair = [], {}
    cursor = 0
    while True:
        rows = (db.query(DocumentChunk.id, DocumentChunk.document_id, DocumentChunk.chunk_index, DocumentChunk.text)
                .join(UploadedDocument, UploadedDocument.id == DocumentChunk.document_id)
                .filter(UploadedDocument.project_id == project_id, UploadedDocument.deleted_at.is_(None),
                        sql_func.coalesce(DocumentChunk.meta["record_format"].as_string(), "") != "incomplete",
                        DocumentChunk.id > cursor)
                .order_by(DocumentChunk.id).limit(128).all())
        if not rows:
            break
        cursor = rows[-1][0]
        batch = [{"document_id": d, "chunk_index": c, "text": t or ""} for _, d, c, t in rows]
        for item in extract_explicit_subclasses(batch):
            taxonomy_by_pair.setdefault((item["child"], item["parent"]), item)
        for ch in batch:
            collect(materials, ch)
            for key in tuple(wanted):
                quote, doc, chunk = key
                if doc is not None and doc != ch["document_id"] or chunk is not None and chunk != ch["chunk_index"]:
                    continue
                start = ch["text"].find(quote)
                if start >= 0:
                    evidence_chunks.append({**ch, "text": quote, "offset": start})
                    wanted.remove(key)
    snippets = balanced(materials)
    semantic_audit = {"scanned": 0, "compiled": 0, "calls": 0}
    if snippets:
        if client:
            db.commit()  # release the read snapshot while awaiting model calls
            selected, semantic_audit = semantic_rules(client, snippets, schema, cancel)
            llm_status["called"] = True
            if semantic_audit["failed"]:
                llm_status["failed"] = True
            proposed.extend(selected)
            evidence_chunks.extend(snippets)
        else:
            semantic_audit.update(scanned=len(snippets), unavailable=True)
            llm_status["failed"] = True
    taxonomy = list(taxonomy_by_pair.values())
    schema_disc = {**schema}
    schema_disc["classes"] = [dict(c) for c in (schema.get("classes") or []) if isinstance(c, dict)]
    schema_disc["data"] = dict(schema_disc.get("data") or {})
    schema_disc["data"]["axiom_records"] = dict(schema.get("axiom_records") or schema_disc["data"].get("axiom_records") or {})
    taxonomy_added = []
    if taxonomy:
        by_label = {str(c.get("label")): c for c in schema_disc["classes"] if c.get("label")}
        for item in taxonomy:
            child, parent = item["child"], item["parent"]
            for label in (child, parent):
                if label not in by_label:
                    entry = {"label": label, "properties": [], "source_document_id": item.get("document_id"),
                             "source_chunk_no": item.get("chunk")}
                    schema_disc["classes"].append(entry)
                    by_label[label] = entry
            child_entry = by_label[child]
            parents = child_entry.setdefault("parent_classes", [])
            if parent not in parents:
                parents.append(parent)
                taxonomy_added.append(item)
                key = f"subclass_of:{child}|{parent}"
                schema_disc["data"]["axiom_records"].setdefault(key, {
                    "origin": "document",
                    "summary": f"原文声明：{child} 是 {parent} 的子类",
                    "evidence": {"quote": item["quote"], "document_id": item.get("document_id"),
                                 "chunk": item.get("chunk")},
                    "declared_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "human_approved": False,
                })
    schema_disc["axiom_records"] = schema_disc["data"]["axiom_records"]
    schema_use = schema_disc

    discovery_result = discover(
        graph, schema_use, project_id=project_id, snapshot=snap,
        doc_rules=doc_rules, proposed_rules=proposed, rules=existing_rules,
        evidence_chunks=evidence_chunks, llm_status=llm_status,
        limits=Limits(max_work=1_500_000, deadline=time.monotonic() + 20))

    # Check the candidate batch against the same snapshot before taking the write lock.
    from app.services.reasoning_v2.engine import run_engine
    from app.services.reasoning_v2.quality import shadow_check
    v2_rules = [RuleV2.from_dict(x) for x in discovery_result.get("rules") or []]
    controlled = {r.fingerprint(): r for r in existing_rules if r.meta.get("manual_decision")}
    v2_rules = [controlled.get(r.fingerprint(), r) for r in v2_rules]
    from app.services.reasoning_v2.semantic_paths import discover_compositions
    if not (db.new or db.dirty or db.deleted):
        db.commit()
    paths, analysis = discover_compositions(
        client, graph, schema_use, discovery_result["patterns"], v2_rules, project_id, snap, cancel)
    semantic_audit["structure"] = analysis
    if analysis["failed"] or analysis.get("unavailable") or analysis["evaluated"] < analysis["eligible"]:
        discovery_result["complete"] = False
        discovery_result["limits"].append("部分路径未取得完整的模型判断")
    if cancel:
        cancel()
    fresh = [r for r in v2_rules if r.state == "active" and r.origin not in ("manual", "human")
             and (r.kind == "implication" or r.fingerprint() not in active_before)
             and not r.meta.get("manual_decision")]
    shadow = {"ok": True, "checked": len(fresh)}
    if fresh:
        base = [r for r in v2_rules if r not in fresh and r.state == "active"]
        def simulate(plan):
            return run_engine(graph, plan, schema=schema_use, include_structure=False,
                              limits=Limits(max_work=1_500_000, deadline=time.monotonic()+12))["summary"]
        before = simulate(base)
        after = simulate(base + fresh)
        shadow.update(shadow_check(before, after, fact_count=len(graph.facts)))
        if after["constraint_violations"] > before["constraint_violations"]:
            shadow.update(ok=False, reason="试算产生新的约束冲突，已暂停本轮新增规则")
        if not before["complete"] or not after["complete"]:
            shadow.update(ok=False, reason="试算未完整执行，暂不启用新增规则")
            discovery_result["complete"] = False
        if not shadow["ok"]:
            for candidate in fresh:
                candidate.state, candidate.reason = "quarantined", shadow["reason"]
            for ch in discovery_result["channels"].values():
                if ch.get("accepted"):
                    ch.setdefault("rejected", []).append({"reason": shadow["reason"]})
            discovery_result["channels"]["document_rules"]["accepted"] = 0

    # Terminal compositions are non-recursive and budgeted separately from logical closure.
    # Test against all enabled declarations and keep a safe subset if a hub blows up.
    occupied = {r.fingerprint() for r in v2_rules} | {
        r.fingerprint() for r in loaded if r.state in ("disabled", "rejected") or r.meta.get("manual_decision")}
    selected = []
    for rule in paths:
        if rule.fingerprint() not in occupied:
            selected.append(rule)
            occupied.add(rule.fingerprint())
    checked = []
    if selected:
        base = [r for r in v2_rules if r.state == "active"]
        trial = run_engine(graph, base + selected, schema=schema_use, include_structure=False,
                           trial_compositions=True, limits=Limits(
                               max_work=12_000_000, max_derived=8000,
                               deadline=time.monotonic()+60, cancel=cancel))["summary"]
        trials = trial.get("trials", {})
        analysis["trial_counts"] = trials
        for r in selected:
            row = trials.get(r.id)
            if row and not row["reason"] and row["count"]:
                r.meta.update(shadow_passed=True, trial_count=row["count"])
                checked.append(r)
                continue
            if not row:
                reason = "、".join(trial.get("limits", [])) or "规则未通过执行计划校验"
            else:
                reason = row["reason"] or "当前事实没有新增的目标对象对"
            if "上限" in reason:
                discovery_result["complete"] = False
                if reason not in discovery_result["limits"]:
                    discovery_result["limits"].append(reason)
            r.state, r.reason = "quarantined", reason
            analysis["rejected"].append({"reason": r.name + " · " + reason})
        v2_rules.extend(selected)
    shadow["checked"] += len(selected)
    shadow["composition_passed"] = len(checked)
    analysis["enabled"] = len(checked)
    analysis["examples"] = [dict(name=r.meta["meaning"], path=[step["p"] for step in r.body],
                                 roles=list(r.variables.values()), shared=bool(r.meta.get("shared_target")),
                                 conclusion=r.head["p"], count=r.meta["trial_count"],
                                 review=r.meta["review"]) for r in checked]
    channel = discovery_result["channels"]["structural_paths"]
    if analysis.get("shared"):
        channel.update(status="ok", reason="" if not channel.get("partial") else channel.get("reason"),
                       candidates=channel.get("candidates", 0) + analysis["shared"],
                       mined=channel.get("mined", 0) + analysis["shared"])
    channel.update(accepted=len(checked), model_called=bool(analysis["calls"]),
                   rejected=analysis["rejected"])
    if cancel:
        cancel()
    # Verify graph version under a short lock only after all model/discovery work;
    # stale output must never overwrite a newer snapshot.
    current = db.query(Project.graph_version).filter(Project.id == project_id).with_for_update().first()
    if current is None or current[0] != source_version:
        db.rollback()
        return {"rules_added": 0, "skipped": "graph_changed", "complete": False}

    # Keep pending axiom suggestions from this build as non-executable candidates.
    try:
        from app.infrastructure.database import ReviewItem
        from app.services.reasoning_v2.rules import rule_from_axiom_payload
        pending_axioms = (db.query(ReviewItem)
                          .filter(ReviewItem.project_id == project_id,
                                  ReviewItem.item_type == "axiom_suggestion",
                                  ReviewItem.status.in_(("pending", "approved", "edited")))
                          .order_by(ReviewItem.id.desc()).limit(50).all())
        existing_fp = {r.fingerprint() for r in v2_rules}
        for item in pending_axioms:
            payload = item.payload if isinstance(item.payload, dict) else {}
            cand = rule_from_axiom_payload(payload, project_id=project_id, snapshot=snap,
                                           review_id=item.id)
            if cand is None or cand.fingerprint() in existing_fp:
                continue
            _ref = item.result_ref if isinstance(item.result_ref, dict) else {}
            _manual = (payload.get("authorized") is True
                       or payload.get("human_approved") is True
                       or (getattr(item, "decided_by", None) is not None
                           and not _ref.get("auto_rule")))
            if _manual:
                cand.state = "active"
                cand.reason = "人工审核/显式授权"
            elif payload.get("kind") in ("functional", "inverse_functional", "cardinality",
                                         "disjoint_with", "subclass_of", "equivalent_classes",
                                         "transitive", "symmetric", "inverse_of", "subproperty_of"):
                cand.state = "quarantined"
            existing_fp.add(cand.fingerprint())
            v2_rules.append(cand)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[business_rules] 收集公理候选失败，忽略: {type(exc).__name__}")
    v2_saved = {"created": 0, "updated": 0, "merged": 0, "manual_preserved": 0}
    table_ok = False
    try:
        table_ok = _sa_inspect(db.get_bind()).has_table("reasoning_rules_v2")
    except Exception:  # noqa: BLE001
        table_ok = False
    if table_ok:
        v2_saved = save_rules(db, project_id, v2_rules, snapshot=snap)
        # An unconfirmed composition must not survive a partial model response.
        v2_saved["stale"] = mark_stale_automatic(
            db, project_id, {r.fingerprint() for r in v2_rules}, snapshot=snap,
            compositions_only=not discovery_result.get("complete") or bool(llm_status.get("failed")))["stale"]

    else:
        discovery_result["complete"] = False
        analysis.update(enabled=0, examples=[], storage_error=True)
        discovery_result["channels"]["structural_paths"].update(accepted=0, status="failed",
                                                               reason="规则库未就绪，无法保存结构规则")
        for r in checked:
            r.state = "quarantined"
    # Use actual persisted decisions when reporting active counts.
    effective_rules = load_rules(db, project_id, snapshot=snap) if table_ok else v2_rules
    # Legacy ontology_rules compatibility: only verified active implication rules are
    # mirrored for old CRUD/UI; manual disabled/duplicate keys are preserved.
    accepted_legacy = []
    existing_legacy = db.query(OntologyRule).filter(OntologyRule.project_id == project_id).all()
    existing_keys = {(r.if_subject_class, r.if_predicate, r.if_object_class, r.then_predicate)
                     for r in existing_legacy}
    added = 0
    for rule in effective_rules:
        if rule.kind != "implication" or rule.state != "active":
            continue
        head = rule.head or {}
        if (rule.meta.get("model_reviewed") or len(rule.body) != 1 or rule.conditions or not rule.body[0].get("p")
                or head.get("s") != rule.body[0].get("s") or head.get("o") != rule.body[0].get("o")):
            continue
        step = rule.body[0]
        key = (rule.variables.get(step.get("s"), ""), step.get("p"),
               rule.variables.get(step.get("o"), ""), head.get("p"))
        if key in existing_keys:
            continue
        existing_keys.add(key)
        row = OntologyRule(
            project_id=project_id, name=(rule.name or f"自动规则{len(existing_legacy) + added + 1}")[:128],
            if_subject_class=str(key[0])[:128], if_predicate=str(key[1])[:128],
            if_object_class=str(key[2])[:128], then_predicate=str(key[3])[:128], enabled=True)
        db.add(row)
        accepted_legacy.append((row, rule))
        added += 1
    if added:
        db.flush()

    channels = discovery_result.get("channels") or {}
    def _channel_brief(ch):
        if not isinstance(ch, dict):
            return {}
        return {k: ch.get(k) for k in
                ("status", "reason", "candidates", "accepted", "deduped",
                 "facts_scanned", "facts_deduped", "signatures", "mined",
                 "material_count", "partial", "model_called", "declared", "breakdown")
                if k in ch} | {"rejected_count": len(ch.get("rejected") or [])}

    channels["axioms"]["accepted"] = sum(
        r.id.startswith("axiom:") and r.state == "active" for r in effective_rules)
    structural = channels.get("structural_paths") or {}
    reasons = []
    for name, ch in channels.items():
        for item in (ch.get("rejected") or [])[:4]:
            reasons.append(f"{name}: {item.get('reason') if isinstance(item, dict) else item}")
    if llm_status.get("skipped"):
        reasons.append(f"原文模型通道：{llm_status['skipped']}")
    complete = bool(discovery_result.get("complete")) and not llm_status.get("failed")
    result = {
        "rules_added": sum(r.kind == "implication" and r.state == "active"
                           and r.fingerprint() not in active_before for r in effective_rules),
        "semantic_review": semantic_audit,
        "mined": len(v2_rules),
        "business_rules_active": sum(
            1 for r in effective_rules if r.kind == "implication" and r.state == "active"),
        "rejected": sum(len(ch.get("rejected") or []) for ch in channels.values()),
        "reasons": reasons[:12],
        "complete": complete,
        "doc_rules": len(doc_rules),
        "skipped": llm_stats.get("skipped") if not doc_rules else None,
        "patterns": {
            "mined": structural.get("mined", len(discovery_result.get("patterns") or [])),
            "validated": structural.get("accepted", 0),
            "rejected": len(structural.get("rejected") or []),
            "path_audit": (gd.get("identity_discovery") or {}).get("path_audit") or {},
        },
        "channels": {name: _channel_brief(ch) for name, ch in channels.items()},
        "rules_v2_saved": v2_saved, "shadow": shadow,
        "v2_states": {state: sum(1 for r in v2_rules if r.state == state)
                      for state in sorted({r.state for r in v2_rules})},
        "evidence": [
            {"rule_id": r.id, "state": r.state, "kind": r.kind,
             "evidence_level": (r.meta or {}).get("evidence_level"),
             **((r.evidence or [{}])[0] if r.evidence else {})}
            for r in v2_rules if r.origin == "document"
        ][:20],
        "snapshot": snap,
    }

    # Persist discovery audit + cache atomically. Failed/incomplete results are visible
    # in this response but never reused as a complete cached result.
    try:
        from app.services.graph_metadata import patch_metadata

        gd2 = {}
        if taxonomy_added:
            gd2_schema = {**(gd.get("schema") or {})}
            gd2_schema["classes"] = schema_disc["classes"]
            gd2_schema["data"] = schema_disc["data"]
            gd2["schema"] = gd2_schema
            gd2_data = {**(gd.get("data") or {})}
            gd2_data["axiom_records"] = schema_disc["data"]["axiom_records"]
            gd2["data"] = gd2_data
            result["taxonomy_added"] = taxonomy_added[:12]
        if table_ok and complete:
            gd2["business_rules_cache"] = {
                "fingerprint": fp, "result": result, "complete": True,
                "cached_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        else:
            gd2["business_rules_cache"] = {
                "fingerprint": fp if complete else "",
                "result": {**result, "complete": False},
                "complete": False, "cached_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        # Keep a compact auditable discovery snapshot (no huge raw fact dumps).
        audit_channels = {}
        for name, ch in channels.items():
            audit_channels[name] = {
                k: v for k, v in (ch or {}).items()
                if k in ("status", "reason", "candidates", "accepted", "deduped",
                         "facts_scanned", "facts_deduped", "signatures", "mined",
                         "material_count", "partial", "model_called", "batches",
                         "batch_failures", "uncovered", "breakdown", "risk")
            } | {"rejected": (ch or {}).get("rejected", [])[:20]}
        gd2["reasoning_v2_discovery"] = {
            "semantic_review": semantic_audit,
            "shadow": shadow,
            "schema_version": discovery_result.get("schema_version"),
            "scope": discovery_result.get("scope"),
            "fingerprint": discovery_result.get("fingerprint"),
            "complete": complete,
            "limits": result["reasons"] + list(discovery_result.get("limits") or []),
            "channels": audit_channels,
            "patterns": (discovery_result.get("patterns") or [])[:24],
            "statistical": discovery_result.get("statistical") or [],
            "rule_counts": {key: sum(f"{r.origin}:{r.kind}" == key for r in v2_rules)
                            for key in sorted({f"{r.origin}:{r.kind}" for r in v2_rules})},
            "rules": [{"id": r.id, "kind": r.kind, "state": r.state,
                       "origin": r.origin, "name": r.name, "reason": r.reason,
                       "meta": r.meta} for r in v2_rules][:200],
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        patch_metadata(db, project_id, existing_object=isinstance(gd, dict) and bool(gd), **gd2)
        from app.services.graph_revision import bump_graph_version
        bump_graph_version(db, project_id)
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        raise
    return result

def _default_guidance(proj) -> Optional[str]:
    """guidance 默认值：从项目知识域/描述自动生成（新手免填；CQ 追加注入）。"""
    parts = []
    if (proj.domains or "").strip():
        parts.append(f"本项目属于知识域「{proj.domains.strip()}」。")
    if (proj.description or "").strip():
        parts.append(f"项目背景：{proj.description.strip()}")
    if not parts:
        return None
    parts.append("请围绕上述领域抽取领域本体骨架，类与关系命名使用业务术语（中文），"
                 "避免发明与领域无关的泛化类型。")
    return " ".join(parts)


# 管线任务 6h 时限（2026-11-09）：全局 1h 上限对大文档（500+ 切片 × 两轮抽取）
# 不够——单任务串联下整条管线被强杀。仅管线本体放宽（软 6h / 硬 6h5m），
# 其余任务保持全局 1h 不变。
PIPELINE_SOFT_TIME_LIMIT = 6 * 3600
PIPELINE_TIME_LIMIT = 6 * 3600 + 300


def _merge_extraction_health(summary: dict, stage_key: str, res: Any) -> None:
    """Record model/extraction partial failures without failing a completed run."""
    if not isinstance(res, dict):
        return
    warnings = [str(w)[:240] for w in (res.get("warnings") or [])]
    failures = [w for w in warnings if "抽取失败" in w]
    entry: dict[str, Any] = {
        "failed_chunks": int(res.get("failed_chunks") or 0),
        "failure_reasons": failures[:5],
        "warnings": warnings[:5],
    }
    if stage_key == "resolution" and isinstance(res.get("identity_fusion"), dict):
        fusion = res["identity_fusion"]
        entry["identity_limited"] = bool(fusion.get("limited"))
        entry["identity_pending"] = int(fusion.get("pending") or 0)
    summary.setdefault("extraction_health", {})[stage_key] = entry


@celery_app.task(name="app.tasks.pipeline_tasks.run_pipeline",
                 bind=True, max_retries=0, acks_late=True,
                 soft_time_limit=PIPELINE_SOFT_TIME_LIMIT,
                 time_limit=PIPELINE_TIME_LIMIT)
def run_pipeline(self, project_id: int, trigger_user_id: Optional[int] = None,
                 options: Optional[dict] = None) -> dict:
    """一键构建管线（阶段同步串联；进度/失败语义见模块头注释）。"""
    task_id = self.request.id
    options = options or {}
    stages = _stages_reset()
    from app.services.build_resources import BuildResources
    resources = BuildResources(stages, None)
    _stage_index = {k: i for i, (k, _) in enumerate(STAGE_DEFS)}

    from app.tasks.extract_tasks import is_cancelled  # noqa: F811 —— _prog 的停止中判定也要用

    def _prog(stage_key: str, msg: str = "", pct_in_stage: float | None = None,
              status_change: bool = True) -> None:
        # 停止中（2026-11-19 反馈）：用户点了停止后，阶段边界和计时线程还会再调
        # 到这里——不能再写 status=running，否则界面从「停止中」闪回「进行中」，
        # 阶段时间线也会继续往前挪；进度键停在被打断的位置，交给取消收尾落终态。
        try:
            if is_cancelled(task_id):
                return
        except Exception:  # noqa: BLE001 —— Redis 抖动不能反过来打断进度上报
            pass
        resources.sample()
        _sync_stage_times(stages, current=stage_key)
        base = _stage_index[stage_key]
        frac = (pct_in_stage if pct_in_stage is not None else (1.0 if status_change else 0.0))
        # round 而非 int：解析阶段第一步只占全程 0.6%，int 会截成 0%，
        # 看起来像「子步骤都完成了总进度还没动」（2026-11-17 用户反馈）
        percent = min(99, round((base + max(0.0, min(1.0, frac)))
                                * 100 / len(STAGE_DEFS)))
        set_task_progress(task_id, stage_key, percent, msg,
                          {"project_id": project_id, "pipeline": True,
                           "stages": stages},
                          queue="extract")

    def _cancel_check():
        from app.tasks.extract_tasks import is_cancelled

        if is_cancelled(task_id):
            raise _PipelineCancelled()
        if resources.lost.is_set():
            raise RuntimeError("构建资源租约已失效，已停止后续处理")

    restart = bool(options.get("restart"))
    depth = str(options.get("depth") or DEFAULT_DEPTH)
    if depth not in DEPTH_PROFILES:
        depth = DEFAULT_DEPTH
    profile = DEPTH_PROFILES[depth]

    # 耗时剖析（2026-11）：每次 run 一个本地 JSON；采集失败绝不影响管线本体
    try:
        _prof = begin_pipeline_profile(project_id, task_id,
                                       trigger_user_id=trigger_user_id,
                                       options=options)
        _prof.add_metrics({
            "depth": depth,
            "depth_label": profile.get("label"),
            "restart": restart,
            "selfcheck_rounds": profile.get("selfcheck_rounds"),
            "include_axioms": profile.get("include_axioms"),
        })
        _enqueued_at = options.get("_enqueued_at")
        if _enqueued_at:
            try:
                _prof.add_metric("queue_wait_seconds",
                                 round(max(0.0, time.time() - float(_enqueued_at)), 6))
            except (TypeError, ValueError):
                pass
    except Exception:  # noqa: BLE001
        _prof = None

    def _prof_extra() -> dict:
        """把本次剖析文件路径带进进度 stats，页面/日志可直接定位。"""
        try:
            return {"profile_file": str(_prof.file_path)} if _prof is not None else {}
        except Exception:  # noqa: BLE001
            return {}

    def _check_stage_result(res: Any, stage_key: str) -> None:
        """子任务结果传导：cancelled 停管线；failed 同样必须停并报错。

        子任务（如 run_instance_extraction 全切片失败）以 res.result={'status':
        'failed', 'reason': ...} 字典返回而非抛异常——旧版只拦 cancelled，
        failed 被无视后阶段照样标 done、管线假装继续跑，最终假 completed
        （2026-11-06 测试2 实测：LLM 拒连，实例全丢却无任何报错）。

        重跑语义：该阶段从头发起（抽取产物只在阶段末尾落库，中断不留半成品）；
        已完成阶段不重跑（已解析文档按指纹复用，见 document_pipeline；已有骨架默认跳过）。
        """
        if not isinstance(res, dict):
            return
        if res.get("status") == "cancelled":
            st = _stage(stages, stage_key)
            st["status"] = "pending"
            st["detail"] = "已取消（重新构建将重跑本阶段）"
            raise _PipelineCancelled()
        if res.get("status") == "failed":
            # 子任务进度键的最终 message 信息量最大（"全部 31 个切片抽取失败…
            # 首因：chunk #0 …Connection error"）——res.reason 只有裸的
            # all_chunks_failed，翻译不出人话；优先取前者再分类
            try:
                sub = get_task_progress(f"{task_id}:{stage_key}")
            except Exception:  # noqa: BLE001
                sub = None
            raw = str((sub or {}).get("message") or res.get("reason") or "未知原因")
            reason = raw[:300] if raw.startswith("身份核对未完成") else _friendly_error(raw)
            failed = _StageFailed(stage_key, reason,
                                  _failed_step_label(stage_key, sub))
            st = _stage(stages, stage_key)
            st["status"] = "failed"
            st["detail"] = str(failed)
            raise failed

    summary: dict[str, Any] = {}
    db = None
    # 主进度键心跳（2026-11-06 项目 258 实测）：主键只在阶段边界更新，骨架缝合等
    # 长阶段安静期可超 15 分钟——GET /pipeline/status 的「15 分钟无更新=worker 已死」
    # 看门狗会误清 pipeline:running 锁 → 项目列表算成「草稿」+ 幂等锁失效可被二次
    # 并发构建。60s 读改写一次主键刷新 updated_at；读到终态即自停（绝不覆盖
    # cancel 端点已落的「已停止」）。
    import threading as _threading

    hb_stop = _threading.Event()

    def _heartbeat() -> None:
        while not hb_stop.wait(60):
            try:
                cur = get_task_progress(task_id)
                if cur is None or cur.get("status") not in ("running", "queued"):
                    return
                # 半途快照：进程被强杀（SIGKILL/OOM，finally 不会执行）时，
                # 仍能保留至少到最近 60s 的耗时与 LLM 调用现场
                if _prof is not None:
                    _prof.write_snapshot()
                _sync_stage_times(stages)
                set_task_progress(task_id, cur.get("stage") or "",
                                  int(cur.get("percent") or 0),
                                  cur.get("message") or "",
                                  stats=cur.get("stats"),
                                  queue=cur.get("queue") or "",
                                  status=cur.get("status") or "running")
            except Exception:  # noqa: BLE001 —— 心跳失败不影响管线本体
                pass

    _threading.Thread(target=_heartbeat, name=f"pipeline-hb-{task_id}",
                      daemon=True).start()
    try:
        from app.infrastructure.database import Project, SessionLocal

        db = SessionLocal()

        def _fresh_read() -> None:
            """阶段边界刷新本会话的读视图（项目 245 实测事故）。

            管线主会话从首个查询起持有读事务，MySQL REPEATABLE READ 下快照
            固定在事务起点——子任务（各自持会话）提交的骨架/审核项在主会话里
            不可见：自检读到空骨架（0 轮假通过）、收尾裁决 scanned=0、收尾统计
            全 0。commit 结束读事务 + expire_all 强制 ORM 重读。
            """
            try:
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
            db.expire_all()

        try:
            from sqlalchemy.orm import defer
            resources.client = _redis()
            waiting_since = time.monotonic()
            while True:
                _cancel_check()
                if resources.admit():
                    break
                if time.monotonic() - waiting_since > int(os.getenv("BUILD_QUEUE_TIMEOUT", "3600")):
                    raise TimeoutError("构建资源等待超时，未执行本轮构建")
                set_task_progress(task_id, "queued", 0, "正在等待可用构建资源，资源释放后自动开始",
                                  {"project_id": project_id, "pipeline": True, "stages": stages},
                                  queue="extract", status="queued")
                for _ in range(5):
                    time.sleep(1)
                    _cancel_check()
            resources.start()
            summary["resource_wait_seconds"] = round(time.monotonic() - waiting_since, 2)
            proj = db.query(Project).options(defer(Project.graph_data)).filter(Project.id == project_id).first()
            if proj is None:
                if _prof is not None:
                    _prof.status = "failed"
                    _prof.error = "project_not_found"
                finish_task_progress(task_id, "failed", f"项目不存在: {project_id}",
                                     stats={"project_id": project_id, "stages": stages})
                return {"status": "failed", "reason": "project_not_found"}

            # 本轮审核基线：项目累计待办保持不变，仅统计/裁决本轮新增项。
            from sqlalchemy import func as _sa_func0

            from app.infrastructure.database import ReviewItem as _ReviewItem0

            _review_baseline_id = int(
                db.query(_sa_func0.coalesce(_sa_func0.max(_ReviewItem0.id), 0))
                .filter(_ReviewItem0.project_id == project_id).scalar() or 0
            )
            summary["review_baseline_id"] = _review_baseline_id
            summary["task_id"] = task_id

            # ── 阶段 1：解析文档（backend=auto，自动路由含扫描件嗅探）──
            # 已解析文档是否复用由后端按指纹判定（见 document_pipeline 顶部说明）：
            # 文件/切片策略变 → 重新解析；仅嵌入模型或集合变 → 只重嵌入；否则复用。
            from app.infrastructure.database import UploadedDocument
            from app.services.document_pipeline import (
                build_vector_fingerprint,
                decide_parse_action,
                resync_document_vectors,
                run_parse,
            )

            replay = options.get("start_from") == "resolution"
            if replay:
                from app.tasks.extract_tasks import validate_resolution_source
                meta = validate_resolution_source(db, project_id, proj.graph_data or {})
                summary["start_from"] = "resolution"
                summary["extraction_health"] = meta.get("health") or {
                    "instances": {"failed_chunks": meta.get("failed_chunks", 0)}}
                for key in ("parse", "schema", "instances"):
                    _stage(stages, key).update(status="skipped", detail="复用原始抽取快照")
                _prog("resolution", "复用已有抽取结果，准备同义收敛", 0.0)
            else:
                st = _stage(stages, "parse")
                st["status"] = "running"
                profile_stage_begin("parse", "读取文档")

                # 小步结论（2026-12-07）：判定完成 / 补写向量完成时分别记下文案，
                # 后续每次写 steps 都带上，不再等整个解析阶段收尾才出现
                _parse_notes: dict = {"inspect": "", "resync": ""}

                def _parse_steps(inspect_state: str = "running",
                                 resync_state: str = "pending", resync_pct: int = 0,
                                 parse_state: str = "pending", parse_pct: int = 0) -> list[dict]:
                    """解析阶段的子步骤：检查复用 → 补写向量 → 逐份解析。

                    前端时间线详情区按 steps 逐条渲染；没有这一步时，解析阶段整个
                    期间子区为空，会表现为「从 0 直接跳到骨架抽取」（2026-11-16）。
                    """
                    _steps = [
                        _step("inspect", "检查已解析文档", inspect_state,
                              100 if inspect_state == "done" else 0),
                        _step("resync", "补写向量", resync_state, resync_pct),
                        _step("parse", "逐份解析", parse_state, parse_pct),
                    ]
                    for _sp in _steps:
                        _note = _parse_notes.get(str(_sp.get("key")))
                        if _note and _sp.get("state") == "done":
                            _sp["result"] = _note
                    return _steps

                _sub_stage_progress(
                    task_id, "parse", 0, "检查已解析文档与切片…",
                    steps=_parse_steps(inspect_state="running"))
                _prog("parse", "检查已解析文档与切片…", 0.0)
                # 所有未删除文档都参与判定：uploaded/failed 必解析；parsing 在途的
                # 等它结束（否则骨架阶段读到 0 切片直接失败）；parsed 的按指纹决定
                # 「直接复用 / 只重嵌入向量 / 重新解析」——restart 不再无条件重解析。
                parse_statuses = ("uploaded", "failed", "parsing", "parsed")
                docs = (db.query(UploadedDocument)
                        .filter(UploadedDocument.project_id == project_id,
                                UploadedDocument.deleted_at.is_(None),
                                UploadedDocument.parse_status.in_(parse_statuses))
                        .all())
                # 阶段 A：等待在途解析（10s 轮询，上限 30 分钟；取消可中断）
                input_versions = {d.id: d.sha256 for d in docs}
                parsing_ids = [d.id for d in docs if d.parse_status == "parsing"]
                if parsing_ids:
                    st["detail"] = f"等待 {len(parsing_ids)} 个解析中的文档…"
                    st["task_id"] = ",".join(f"{task_id}:parse:{i}" for i in parsing_ids[:3])
                    _prog("parse", st["detail"], 0.0)
                    _sub_stage_progress(
                        task_id, "parse", 0, st["detail"],
                        steps=_parse_steps(inspect_state="running"))
                    import time as _time

                    for _i in range(180):
                        _cancel_check()
                        _time.sleep(10)
                        # commit 刷新 REPEATABLE READ 快照——只 expire_all 看不到子任务
                        # 已提交的 parsed（快照仍固定在事务起点，白等 30 分钟）
                        try:
                            db.commit()
                        except Exception:  # noqa: BLE001
                            db.rollback()
                        db.expire_all()
                        still = (db.query(UploadedDocument)
                                 .filter(UploadedDocument.id.in_(parsing_ids))
                                 .filter(UploadedDocument.parse_status == "parsing")
                                 .count())
                        if not still:
                            break
                        _sub_stage_progress(
                            task_id, "parse", 0,
                            f"等待 {still} 个解析中的文档…（已 {(_i + 1) * 10} 秒）",
                            steps=_parse_steps(inspect_state="running"))
                    db.expire_all()
                    docs = (db.query(UploadedDocument)
                            .filter(UploadedDocument.project_id == project_id,
                                    UploadedDocument.deleted_at.is_(None),
                                    UploadedDocument.parse_status.in_(parse_statuses))
                            .all())
                # 阶段 B：逐文档判定处置（复用 / 只重嵌入 / 重新解析）
                parsed_docs = [d for d in docs if d.parse_status == "parsed"]
                vector_fp = build_vector_fingerprint() if parsed_docs else ""
                _vm_holder: list = []

                def _vec_manager():
                    """惰性连接向量库：只有解析指纹对得上的文档才需要。"""
                    if not _vm_holder:
                        from app.services.document_pipeline import _new_vector_manager

                        _vm_holder.append(_new_vector_manager())
                    return _vm_holder[0]

                todo: list = []      # 需要重新解析
                resync: list = []    # 切片可复用，只需重嵌入向量
                reused = 0           # 直接复用
                parse_decisions: list[dict] = []
                _reason_map = {
                    "reuse": "文档内容和解析结果都没有变化，直接复用已有切片",
                    "resync_vectors": "文档内容未变，但向量模型或集合有变化，只需补写向量",
                    "reparse": "文件内容有更新或解析结果缺失，需要重新解析",
                }
                from app.core.logging import logger as _plog
                for d in docs:
                    action = "reparse"
                    if d.parse_status in ("uploaded", "failed"):
                        action = "reparse"
                    elif d.parse_status == "parsed" and not restart:
                        action = decide_parse_action(
                            d, db, backend="auto", vector_fp=vector_fp,
                            vm_getter=_vec_manager)
                    if restart and d.parse_status == "parsed":
                        _reason_map["reparse"] = "已选择重新构建，重新解析原件并抽取"
                    _plog.info(f"[pipeline] 解析复用判定 doc={d.id}({d.filename}): {action}")
                    if action == "reparse":
                        todo.append(d)
                    elif action == "resync_vectors":
                        resync.append(d)
                    else:
                        reused += 1
                    reason = _reason_map.get(action)
                    if d.parse_status in ("uploaded", "failed"):
                        reason = ("上次解析失败，本次重新解析" if d.parse_status == "failed"
                                  else "新上传文档，尚未解析")
                    parse_decisions.append({
                        "document_id": d.id, "filename": d.filename,
                        "action": action, "reason": reason,
                        "sha256": (d.sha256 or "")[:12],
                    })
                _patch_sub_stats(task_id, "parse", {"parse_decisions": parse_decisions})

                _parse_judge_msg = (f"判定完成：待解析 {len(todo)} 个、"
                                    f"补写向量 {len(resync)} 个、复用 {reused} 个")
                _parse_notes["inspect"] = _parse_judge_msg
                _sub_stage_progress(
                    task_id, "parse", 5, _parse_judge_msg,
                    steps=_parse_steps(
                        inspect_state="done",
                        resync_state="running" if resync else "skipped",
                        parse_state="running" if todo else "skipped"))
                # 第一步（检查已解析文档）已结束，主进度必须跟着走；否则后面
                # 还没开始解析时总进度一直停在 0%（2026-11-17 用户反馈）
                _prog("parse", _parse_judge_msg, 0.05)

                if not todo and not resync:
                    if docs:  # 在途解析已全部结束 / 已解析文档全部命中复用
                        st["status"] = "done"
                        st["detail"] = (f"{reused} 个已解析文档直接复用（未重复解析）"
                                        if reused else f"{len(docs)} 个文档已就绪")
                        _p_steps = _parse_steps(inspect_state="done", resync_state="skipped",
                                                parse_state="skipped")
                        for _sp in _p_steps:
                            if _sp.get("key") == "inspect" and _sp.get("state") == "done":
                                _sp["result"] = (f"{reused} 份资料可直接复用" if reused else "没有可直接复用的资料")
                        _sub_stage_progress(
                            task_id, "parse", 100, st["detail"], steps=_p_steps)
                        _prog("parse", st["detail"])
                    else:
                        st["status"] = "skipped"
                        st["detail"] = "没有待解析文档"
                        _sub_stage_progress(
                            task_id, "parse", 100, st["detail"],
                            steps=_parse_steps(inspect_state="skipped", resync_state="skipped",
                                               parse_state="skipped"))
                        _prog("parse", "没有待解析文档")
                else:
                    parse_failed: list[str] = []
                    parse_doc_times: list[dict] = []
                    resync_times: list[dict] = []
                    total_work = max(1, len(resync) + len(todo))
                    done_idx = 0
                    # 先补写向量：换嵌入模型/重建集合不需要再读原件、再切片
                    for i, d in enumerate(resync):
                        _cancel_check()
                        st["detail"] = f"补写向量 {i + 1}/{len(resync)}"
                        # 检查已解析文档固定占阶段前 5%，其余 95% 按工作量折算；
                        # 直接拿工作量当阶段进度会让「逐份解析」与阶段总进度相等
                        _parse_frac = 0.05 + 0.95 * (done_idx / total_work)
                        _prog("parse", f"补写向量 {i + 1}/{len(resync)}：{d.filename}",
                              _parse_frac)
                        _sub_stage_progress(
                            task_id, "parse", min(99, math.ceil(100 * _parse_frac)),
                            f"补写向量 {i + 1}/{len(resync)}：{d.filename}",
                            steps=_parse_steps(
                                inspect_state="done", resync_state="running",
                                resync_pct=int(100 * i / max(1, len(resync))),
                                parse_state="running" if todo else "skipped"))
                        _doc_t0 = time.perf_counter()
                        try:
                            _n = resync_document_vectors(d, db, vector_fp)
                            _ok = bool(_n)
                            _err = None if _ok else "向量写入未完成（Milvus/嵌入服务）"
                        except Exception as e:  # noqa: BLE001 —— 向量补写失败不阻断管线
                            _n, _ok, _err = 0, False, str(e)[:300]
                        resync_times.append({
                            "document_id": d.id,
                            "filename": d.filename,
                            "seconds": round(time.perf_counter() - _doc_t0, 6),
                            "ok": _ok,
                            "error": _err,
                            "vectors": _n,
                        })
                        done_idx += 1
                    profile_metric("parse_vector_resync", resync_times)
                    if resync:
                        _rs_ok_n = sum(1 for x in resync_times if x.get("ok"))
                        _parse_notes["resync"] = (f"为 {len(resync)} 份资料补写向量"
                                                  f"（成功 {_rs_ok_n}）")
                        _sub_stage_progress(
                            task_id, "parse",
                            min(99, math.ceil(100 * (0.05 + 0.95 * (done_idx / total_work)))),
                            f"补写向量完成 {_rs_ok_n}/{len(resync)}",
                            steps=_parse_steps(
                                inspect_state="done", resync_state="done", resync_pct=100,
                                parse_state="running" if todo else "skipped"))
                    for i, d in enumerate(todo):
                        _cancel_check()
                        sub_id = f"{task_id}:parse:{d.id}"
                        st["task_id"] = sub_id
                        st["detail"] = f"{i + 1}/{len(todo)}"
                        _parse_frac = 0.05 + 0.95 * (done_idx / total_work)
                        _prog("parse", f"解析中 {i + 1}/{len(todo)}：{d.filename}",
                              _parse_frac)
                        _sub_stage_progress(
                            task_id, "parse", min(99, math.ceil(100 * _parse_frac)),
                            f"解析中 {i + 1}/{len(todo)}：{d.filename}",
                            steps=_parse_steps(
                                inspect_state="done",
                                resync_state="done" if resync else "skipped",
                                resync_pct=100,
                                parse_state="running",
                                parse_pct=int(100 * i / max(1, len(todo)))))
                        # 单文档解析要几十秒、内部有 5/30/55/70/88% 的真实进度
                        # （run_parse 写在 {sub_id} 键里）；不折进主进度的话，第一份
                        # 文档解析全程总进度都停在 0%（2026-11-16 用户反馈）
                        # done_idx 此时尚未 +1，就是「当前文档之前已完成的工作数」；
                        # 之前多减 1 会让第 2 份文档起阶段进度回退到接近 5%
                        _doc_base = done_idx
                        _doc_i, _doc_n, _doc_name = i, len(todo), d.filename
                        _doc_stop = _threading.Event()

                        def _doc_ticker(_sid=sub_id, _base=_doc_base, _i=_doc_i,
                                        _n=_doc_n, _name=_doc_name) -> None:
                            while not _doc_stop.wait(2):
                                p = get_task_progress(_sid) or {}
                                try:
                                    dp = int(p.get("percent") or 0)
                                except (TypeError, ValueError):
                                    dp = 0
                                frac = 0.05 + 0.95 * min(
                                    1.0, (_base + dp / 100) / total_work)
                                msg = f"解析中 {_i + 1}/{_n}：{_name}"
                                _prog("parse", msg, frac)
                                # 「逐份解析」子步骤用跨文档累计进度；直接写文档内
                                # dp 会让第 2 份文档开始时从 0/5% 重新开始
                                parse_pct = int(100 * (_i + dp / 100) / max(1, _n))
                                _sub_stage_progress(
                                    task_id, "parse", min(99, math.ceil(100 * frac)), msg,
                                    steps=_parse_steps(
                                        inspect_state="done",
                                        resync_state="done" if resync else "skipped",
                                        resync_pct=100,
                                        parse_state="running", parse_pct=parse_pct))

                        _doc_thread = _threading.Thread(
                            target=_doc_ticker, name=f"parse-tick-{task_id}", daemon=True)
                        _doc_thread.start()
                        done_idx += 1
                        _doc_t0 = time.perf_counter()
                        _parse_res: dict = {}
                        try:
                            _parse_res = run_parse(d.id, backend="auto", task_id=sub_id) or {}
                            _doc_ok, _doc_err = True, None
                        except Exception as e:  # noqa: BLE001 —— 单文档失败继续其余
                            _doc_ok, _doc_err = False, str(e)[:300]
                            parse_failed.append(f"{d.filename}: {str(e)[:120]}")
                        finally:
                            _doc_stop.set()
                            _doc_thread.join(timeout=1)
                        parse_doc_times.append({
                            "document_id": d.id,
                            "filename": d.filename,
                            "seconds": round(time.perf_counter() - _doc_t0, 6),
                            "ok": _doc_ok,
                            "error": _doc_err,
                            "chunks": _parse_res.get("chunks"),
                            "chars": _parse_res.get("chars"),
                            "backend": _parse_res.get("backend"),
                            "page_count": _parse_res.get("page_count"),
                        })
                    profile_metric("parse_documents", parse_doc_times)
                    if parse_failed:
                        st["status"] = "failed"
                        st["detail"] = f"{len(parse_failed)}/{len(todo)} 个待解析文档失败，已暂停抽取"
                        _sub_stage_progress(
                            task_id, "parse",
                            min(99, math.ceil(100 * (0.05 + 0.95
                                                     * (done_idx / total_work)))),
                            st["detail"],
                            steps=_parse_steps(
                                inspect_state="done",
                                resync_state="done" if resync else "skipped", resync_pct=100,
                                parse_state="failed", parse_pct=100))
                        profile_stage_end("parse", status="failed", detail=st["detail"])
                        raise RuntimeError(st["detail"] + "，首因：" + parse_failed[0])
                    st["status"] = "done"
                    parts = []
                    if todo:
                        parts.append(f"{len(todo) - len(parse_failed)}/{len(todo)} 个文档解析")
                    if reused:
                        parts.append(f"复用 {reused} 个已解析文档")
                    if resync:
                        ok_vectors = sum(1 for x in resync_times if x.get("ok"))
                        parts.append(f"重嵌入向量 {ok_vectors}/{len(resync)} 个")
                    st["detail"] = "，".join(parts) if parts else "文档已就绪"
                    if parse_failed:
                        st["detail"] += f"（{len(parse_failed)} 个解析失败）"
                    summary["parse"] = {"total": len(todo), "failed": parse_failed,
                                        "reused": reused, "vector_resync": len(resync),
                                        "decisions": parse_decisions}
                    # 解析完成后补最终处置（失败原因 / 实际新增切片数），供明细逐份展示
                    _doc_ok = {int(x["document_id"]): x for x in parse_doc_times}
                    _resync_ok = {int(x["document_id"]): x for x in resync_times}
                    for _dec in parse_decisions:
                        _d_id = int(_dec.get("document_id") or 0)
                        if _dec.get("action") == "reparse":
                            _r = _doc_ok.get(_d_id) or {}
                            _dec["status"] = "parsed" if _r.get("ok") else "failed"
                            _dec["chunks"] = _r.get("chunks")
                            if _r.get("error"):
                                _dec["error"] = str(_r["error"])[:160]
                        elif _dec.get("action") == "resync_vectors":
                            _r = _resync_ok.get(_d_id) or {}
                            _dec["status"] = "resynced" if _r.get("ok") else "failed"
                            _dec["vectors"] = _r.get("vectors")
                            if _r.get("error"):
                                _dec["error"] = str(_r["error"])[:160]
                        else:
                            _dec["status"] = "reused"
                    _patch_sub_stats(task_id, "parse", {"parse_decisions": parse_decisions})
                    _p_steps = _parse_steps(
                        inspect_state="done",
                        resync_state="done" if resync else "skipped", resync_pct=100,
                        parse_state="done" if todo else "skipped", parse_pct=100)
                    for _sp in _p_steps:
                        if _sp.get("state") != "done":
                            continue
                        if _sp.get("key") == "inspect":
                            _sp["result"] = (f"{reused} 份资料可直接复用" if reused else "没有可直接复用的资料")
                        elif _sp.get("key") == "resync":
                            _sp["result"] = f"为 {len(resync)} 份资料补写向量"
                        elif _sp.get("key") == "parse":
                            _sp["result"] = (f"解析了 {len(todo)} 份资料"
                                             + (f"（失败 {len(parse_failed)}）" if parse_failed else ""))
                    _sub_stage_progress(
                        task_id, "parse", 100, f"解析完成（{st['detail']}）",
                        steps=_p_steps)
                    _prog("parse", f"解析完成（{st['detail']}）")
                _fresh_read()
                live = db.query(UploadedDocument.id, UploadedDocument.sha256, UploadedDocument.parse_status).filter(
                    UploadedDocument.project_id == project_id, UploadedDocument.deleted_at.is_(None)).all()
                if set(input_versions) != {i for i, _, _ in live} or any(
                        state != "parsed" or (input_versions[i] and input_versions[i] != sha)
                        for i, sha, state in live):
                    st.update(status="failed", detail="文档版本发生变化或尚未解析完成，请确认文件后重新构建")
                    raise RuntimeError(st["detail"])
                profile_stage_end("parse", status=st["status"], detail=st["detail"])

            # 模型前置检查：解析不需要 LLM，抽取需要——缺配置时文档已解析完，
            # 报错提示人话（不浪费已完成的解析成果）
            profile_stage_begin("preflight", "构建前置检查", tracked=False)
            from app.adapters.provider import ModelPurpose, resolve_provider

            try:
                _llm = resolve_provider(ModelPurpose.EXTRACT, project_id, db=db)
                has_llm = bool(_llm.model_name and _llm.base_url)
            except Exception:  # noqa: BLE001 —— 未配置/密钥解密失败都按缺模型处理
                has_llm = False
            if not has_llm:
                profile_stage_end("preflight", status="failed",
                                  detail="未配置可用的抽取模型")
                if _prof is not None:
                    _prof.status = "failed"
                    _prof.error = "no_extract_model"
                finish_task_progress(
                    task_id, "failed",
                    "文档解析已完成，但尚未配置可用的抽取模型：请在「模型配置」中"
                    "添加并启用抽取模型后重新一键构建",
                    stats={"project_id": project_id, "stages": stages, **_prof_extra()})
                return {"status": "failed", "reason": "no_extract_model"}

            model_config_id = None
            if trigger_user_id:
                from app.infrastructure.database import UserModelPick

                pick = (db.query(UserModelPick)
                        .filter(UserModelPick.user_id == trigger_user_id,
                                UserModelPick.purpose == "extract").first())
                model_config_id = pick.config_id if pick else None
            profile_metrics({"model_config_id": model_config_id})
            profile_stage_end("preflight", status="done",
                              detail="抽取模型已配置")
            try:
                from app.core.config import settings as _settings

                profile_metrics({
                    "llm_max_concurrency": max(
                        1, int(getattr(_settings, "LLM_MAX_CONCURRENCY", 16) or 16)),
                    "extract_request_interval": _extract_request_interval(
                        db, project_id, model_config_id),
                })
            except Exception:  # noqa: BLE001
                pass

            tasks = _task_index()
            from app.tasks.extract_tasks import _preloaded_raw, reusable_extraction
            prepared = None
            if not replay and not restart and not todo:
                _cancel_check()
                _fresh_read()
                try:
                    prepared = reusable_extraction(db, proj, model_config_id)
                    db.commit()
                except Exception as exc:
                    # Snapshot loss or incompatible legacy metadata is a cache miss.
                    db.rollback()
                    _plog.info("[pipeline] project=%s skip raw cache: %s",
                               project_id, type(exc).__name__)
                if prepared:
                    replay = True
                    summary["start_from"] = "resolution"
                    summary["extraction_health"] = dict(prepared["meta"].get("health") or {})
                    for key in ("schema", "instances"):
                        _stage(stages, key).update(status="skipped", detail="已复用上次结果")
                    _prog("resolution", "正在整理实体与关系", 0.0)

            if not replay:
                # ── 阶段 2：骨架抽取（已有骨架跳过，避免覆盖人工修订）──
                _cancel_check()
                _fresh_read()
                st = _stage(stages, "schema")
                profile_stage_begin("schema", "提炼概念")
                proj = db.query(Project).options(defer(Project.graph_data)).filter(Project.id == project_id).first()
                schema, prior_health = db.query(
                    Project.graph_data["schema"], Project.graph_data["raw_extraction"]["health"]
                ).filter(Project.id == project_id).one()
                schema = schema if isinstance(schema, dict) else {}
                prior_health = prior_health if isinstance(prior_health, dict) else {}
                # R28 三态：锁定 / 增量演化 / 全量抽取
                from datetime import datetime as _dt

                from app.infrastructure.database import UploadedDocument as _Doc

                locked = bool(getattr(proj, "schema_locked", False) or schema.get("locked"))
                active_docs = (db.query(_Doc.id, _Doc.updated_at, _Doc.sha256)
                               .filter(_Doc.project_id == project_id,
                                       _Doc.deleted_at.is_(None)).all())
                active_doc_ids = {int(i) for i, _, _ in active_docs}
                extracted_at = int(schema.get("extracted_at") or 0)
                prev_sources = {int(x) for x in (schema.get("source_document_ids") or [])}
                prev_hashes = schema.get("source_document_hashes") or {}
                changed_doc_ids = [
                    int(i) for i, updated, sha in active_docs
                    if (prev_sources and i not in prev_sources)
                    or (str(i) in prev_hashes and prev_hashes[str(i)] != sha)
                    or (str(i) not in prev_hashes and extracted_at and updated
                        and updated > _dt.utcfromtimestamp(extracted_at))
                ]
                deleted_doc_ids = sorted(prev_sources - active_doc_ids)
                has_schema = bool(schema.get("classes"))
                if (prior_health.get("schema") or {}).get("failed_chunks"):
                    restart = True
                # 删除后补传不能只做增量合并，否则被删除的概念仍会保留。
                if not locked and deleted_doc_ids and changed_doc_ids:
                    restart = True

                if locked:
                    _sk_meta = schema.get("skeleton") if isinstance(schema, dict) else {}
                    _sk_id = (_sk_meta or {}).get("id") if isinstance(_sk_meta, dict) else None
                    # 历史治理可能把锁定骨架的类归档/收敛（394：30 → 24）。重新构建时
                    # 以骨架资产为准恢复一次，避免用户还要手动「重新应用骨架」。
                    _drifted = bool(schema.get("archived_classes")
                                    or schema.get("collapsed_classes")
                                    or (isinstance(_sk_meta, dict) and _sk_meta.get("class_count")
                                        and len(schema.get("classes") or [])
                                        != int(_sk_meta.get("class_count"))))
                    if _sk_id and _drifted:
                        from app.core.logging import logger as _heal_logger

                        try:
                            from app.infrastructure.database import SkeletonTemplate as _Skel
                            from app.services.skeleton_service import apply_template_to_project as _apply_tpl

                            _tpl = db.query(_Skel).filter(_Skel.id == int(_sk_id)).first()
                            if _tpl is not None:
                                _apply_tpl(db, proj, _tpl,
                                           user_id=int(trigger_user_id or proj.owner_id or 0),
                                           rebuild_instances=True, lock=True)
                                db.expire_all()
                                proj = db.query(Project).filter(Project.id == project_id).first()
                                gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
                                schema = gd.get("schema") if isinstance(gd.get("schema"), dict) else {}
                                _heal_logger.info(f"[pipeline] 锁定骨架漂移已恢复 project={project_id} "
                                                  f"classes={len(schema.get('classes') or [])}")
                        except Exception as _heal_err:  # noqa: BLE001
                            _heal_logger.warning(f"[pipeline] 锁定骨架恢复失败 project={project_id}: {_heal_err}")
                    _sk_name = (schema.get("skeleton") or {}).get("name") if isinstance(schema, dict) else None
                    st["status"] = "skipped"
                    st["detail"] = (
                        f"使用自定义骨架「{_sk_name}」，跳过语义提炼；实例严格按该骨架生成" if _sk_name
                        else ("已使用自定义语义框架，跳过提炼；具体数据仍按该框架识别"
                              "（如需调整请先解锁）"))
                    summary["schema_locked"] = True
                    if isinstance(schema, dict) and schema.get("skeleton"):
                        summary["skeleton"] = schema.get("skeleton")
                    _prog("schema", st["detail"])
                    profile_stage_end("schema", status="skipped", detail=st["detail"])
                elif has_schema and not restart and changed_doc_ids:
                    # ── 增量演化：只抽变更文档，旧骨架保留，冲突/删除进审核 ──
                    st["status"] = "running"
                    _init_stage_sub(task_id, "schema", "增量提炼骨架中…")
                    _prog("schema", f"增量提炼 {len(changed_doc_ids)} 份变更文档…", 0.0)
                    try:
                        from app.services.cq_service import guidance_from_cqs

                        guidance = guidance_from_cqs(db, project_id, _default_guidance(proj))
                    except Exception:  # noqa: BLE001
                        guidance = _default_guidance(proj)
                    _schema_res = _run_stage_task(
                        tasks["schema"], "schema", stages, task_id,
                        project_id=project_id, document_ids=changed_doc_ids,
                        request_interval=_extract_request_interval(db, project_id, model_config_id),
                        guidance=guidance,
                        model_config_id=model_config_id, strict_config=None,
                        merge_base=schema, evolution_changed_docs=changed_doc_ids)
                    _check_stage_result(_schema_res, "schema")
                    _merge_extraction_health(summary, "schema", _schema_res)
                    _evolution = (_schema_res or {}).get("evolution") or {}
                    _added = (_evolution.get("added") or {})
                    _n_cls = len(_added.get("classes") or [])
                    _n_rel = len(_added.get("relations") or [])
                    _n_conf = len(_evolution.get("conflicts") or [])
                    _n_rem = len(_evolution.get("removal_candidates") or [])
                    st["detail"] = (f"语义提炼完成：新增 {_n_cls} 个对象 / {_n_rel} 种关系；"
                                    f"{_n_conf} 处与已有框架不一致、{_n_rem} 个待清理（AI 已判断）")
                    summary["schema_evolution"] = _evolution
                    st["status"] = "done"
                    _prog("schema", st["detail"])
                    profile_stage_end("schema", status="done", detail=st["detail"])
                elif has_schema and not restart and deleted_doc_ids:
                    # ── 仅删档：不重抽，只产出"待确认移除"审核项 ──
                    from app.services.schema_evolution import (
                        merge_schema as _merge_schema,
                        persist_evolution_reviews as _persist_evo,
                    )

                    _merged, _diff = _merge_schema(schema, {}, active_doc_ids=active_doc_ids)
                    _gd = dict(proj.graph_data or {})
                    _gd["schema"] = _merged
                    proj.graph_data = _gd
                    from sqlalchemy.orm.attributes import flag_modified as _flag

                    _flag(proj, "graph_data")
                    db.commit()
                    try:
                        _persist_evo(db, project_id, _diff)
                        db.commit()
                    except Exception:  # noqa: BLE001
                        db.rollback()
                    st["status"] = "skipped"
                    st["detail"] = (f"语义框架保持稳定（没有新增文档）；检测到 {len(deleted_doc_ids)} 份文档"
                                    f"已删除，{len(_diff.get('removal_candidates') or [])} 个元素待清理（AI 已处理）")
                    summary["schema_evolution"] = _diff
                    _prog("schema", st["detail"])
                    profile_stage_end("schema", status="skipped", detail=st["detail"])
                elif has_schema and not restart:
                    st["status"] = "skipped"
                    _n_cls = len(schema["classes"])
                    _n_docs = len(active_doc_ids)
                    st["detail"] = (
                        f"项目已有 {_n_cls} 个对象的语义框架，且 {_n_docs} 份资料的内容"
                        "没有新增、修改或删除，本次不需要重复提炼；为避免覆盖已有框架，"
                        "直接沿用上次结果。如需按当前资料全量重抽，请点「重新构建」。")
                    _prog("schema", st["detail"])
                    profile_stage_end("schema", status="skipped", detail=st["detail"])
                else:
                    st["status"] = "running"
                    _prog("schema", "正在从资料里识别业务对象和关系…", 0.0)
                    # 骨架抽取前还有 CQ 设计（数秒到数十秒），先把分步清单写出去
                    _init_stage_sub(task_id, "schema", "准备抽取骨架…")
                    # CQ 前置（外部方法论「能力问题法」）：解析完成后、建模前先圈定
                    # "本体要能回答什么"，经 guidance 注入骨架抽取（抽取受它约束）
                    try:
                        from app.services.cq_service import generate_cqs, sample_cq_documents

                        doc_heads = sample_cq_documents(db, project_id)
                        _cq_t0 = time.perf_counter()
                        cq_res = generate_cqs(db, project_id, created_by=trigger_user_id,
                                              doc_texts=doc_heads)
                        profile_metric("cq_generation_seconds",
                                       round(time.perf_counter() - _cq_t0, 6))
                        summary["cq_generation"] = cq_res
                        n_cq = int(cq_res.get("generated") or 0)
                        if n_cq:
                            st["detail"] = f"已设计能力问题 {n_cq} 条"
                            _prog("schema", st["detail"], 0.02)
                    except Exception as e:  # noqa: BLE001 —— CQ 生成失败不阻断构建
                        summary["cq_generation"] = {"generated": 0, "skipped": str(e)[:120]}
                    guidance = _default_guidance(proj)
                    try:
                        from app.services.cq_service import guidance_from_cqs

                        guidance = guidance_from_cqs(db, project_id, guidance)
                    except Exception:  # noqa: BLE001
                        pass
                    _schema_res = _run_stage_task(
                        tasks["schema"], "schema", stages, task_id,
                        project_id=project_id, document_ids=None,
                        request_interval=_extract_request_interval(db, project_id, model_config_id),
                        guidance=guidance,
                        model_config_id=model_config_id, strict_config=None)
                    _check_stage_result(_schema_res, "schema")
                    _merge_extraction_health(summary, "schema", _schema_res)
                    st["status"] = "done"
                    _prog("schema", "语义提炼完成")
                    profile_stage_end("schema", status="done",
                                      detail=st.get("detail") or "完成")

                # Release the old snapshot before materialising a second instance graph.
                gd = _gd = None
                _fresh_read()
                # ── 阶段 3：实例抽取 ──
                _cancel_check()
                st = _stage(stages, "instances")
                profile_stage_begin("instances", "识别业务数据")
                st["status"] = "running"
                _prog("instances", "正在把具体数据归到对象上…", 0.0)
                _init_stage_sub(task_id, "instances", "准备抽取实例…")
                _inst_res = _run_stage_task(
                    tasks["instances"], "instances", stages, task_id,
                    project_id=project_id, document_ids=None,
                    strict_gate=True, promote_policy="review",
                    request_interval=_extract_request_interval(db, project_id, model_config_id),
                    model_config_id=model_config_id)
                _check_stage_result(_inst_res, "instances")
                _merge_extraction_health(summary, "instances", _inst_res)
                st["status"] = "done"
                _prog("instances", "角色识别完成")
                profile_stage_end("instances", status="done",
                                  detail=st.get("detail") or "完成")

            # A reused or locked schema may predate CQ generation. Respect disabled questions.
            if "cq_generation" not in summary:
                from app.services.cq_service import generate_cqs, list_cqs, sample_cq_documents
                _cancel_check()
                try:
                    if not list_cqs(db, project_id):
                        _prog("resolution", "正在补充能力问题（CQ）…", 0.0)
                        summary["cq_generation"] = generate_cqs(
                            db, project_id, created_by=trigger_user_id,
                            doc_texts=sample_cq_documents(db, project_id))
                        db.commit()
                except _PipelineCancelled:
                    raise
                except Exception as exc:
                    db.rollback()
                    from app.core.logging import logger as cq_log
                    cq_log.exception("CQ 补充失败 project=%s", project_id)
                    summary["cq_generation"] = {"generated": 0, "skipped": type(exc).__name__}

            # ── 阶段 4：实体消解 ──
            _cancel_check()
            st = _stage(stages, "resolution")
            profile_stage_begin("resolution", "合并重复项")
            st["status"] = "running"
            _prog("resolution", "正在合并重复叫法…", 0.0)
            _init_stage_sub(task_id, "resolution", "准备消解实体…")
            token = _preloaded_raw.set(prepared)
            try:
                _resolution = _run_stage_task(
                    tasks["resolution"], "resolution", stages, task_id,
                    project_id=project_id, resolve_raw=True, replay=replay,
                    model_config_id=model_config_id, extraction_health=summary.get("extraction_health"))
            finally:
                _preloaded_raw.reset(token)
                prepared = None
            _check_stage_result(_resolution, "resolution")
            _merge_extraction_health(summary, "resolution", _resolution)
            # Resolve pending identities before mining any constraints or paths.
            # A late merge changes both join cardinality and middle-node identity.
            _fresh_read()
            _cancel_check()
            from app.services.auto_adjudication import run_auto_adjudication
            _prog("resolution", "模型正在核对相似对象的身份和适用范围…")
            merge_review = run_auto_adjudication(
                project_id, db=db, level="llm", include_high=True, model_config_id=model_config_id,
                item_types=["entity_merge"], build_task_id=task_id, build_stage="resolution",
                reconfirmed_merge_ids=_resolution.get("reconfirmed_merge_ids"),
                min_review_id=summary.get("review_baseline_id"))
            summary["identity_review"] = {
                key: merge_review.get(key) for key in ("scanned", "auto_approved", "llm")}
            _cancel_check()
            unresolved = int((merge_review.get("llm") or {}).get("unresolved") or 0)
            if unresolved:
                raise _StageFailed("resolution", f"仍有 {unresolved} 组同义称呼未核对，已停止后续构建。", "判断同义称呼")
            st["status"] = "done"
            _fresh_read()
            # Keep all source identifiers available until both identity passes finish.
            _props_added = _sync_instance_props_to_classes(db, project_id)
            if _props_added:
                summary["schema_props_added"] = _props_added
            fusion_summary = st.get("identity_summary") or {}
            missing_groups = fusion_summary.get("unreviewed", 0)
            _prog("resolution", f"仍有 {missing_groups} 组未核对" if missing_groups else "同义收敛完成")
            _fresh_read()
            _rec = {}
            # 索引表对账：LLM/结构展开可能漏行（3820 实测 152 行只建 151 个
            # 前端接口）。消解后按索引表补建/补多类成员，幂等；失败不阻断构建。
            try:
                from app.services.index_reconcile import reconcile_frontend_index

                _rec = reconcile_frontend_index(db, project_id, apply=True) or {}
                if _rec.get("created") or _rec.get("linked"):
                    st["detail"] = (f"{st.get('detail') or '完成'}；"
                                    f"索引对账补建 {len(_rec.get('created') or [])}、"
                                    f"补多类 {len(_rec.get('linked') or [])} 个")
                    _prog("resolution", st["detail"])
            except Exception as _rec_err:  # noqa: BLE001
                from app.core.logging import logger as _logger

                db.rollback()
                _logger.warning(f"[pipeline] 索引表对账失败 project={project_id}: {_rec_err}")
            # 索引对账可能补建实例：再同步一次实例属性 → 类属性，保证子集关系
            _props_added2 = _sync_instance_props_to_classes(db, project_id) if _rec.get("created") or _rec.get("linked") else 0
            if _props_added2:
                summary["schema_props_added"] = int(summary.get("schema_props_added") or 0) + _props_added2
            profile_stage_end("resolution", status="done",
                              detail=st.get("detail") or "完成")
            # 合并后实例数会变少：补写进 instances 子进度，前端小步结果能用
            # 「找到 104 条（合并后保留 92 条）」对齐明细数量。
            try:
                from app.infrastructure.database import Entity as _E

                _final_n = (db.query(_E)
                            .filter(_E.project_id == project_id,
                                    _E.is_class_node.is_(False),
                                    _E.status != "rejected").count())
                _patch_sub_stats(task_id, "instances", {"final_instances": int(_final_n)})
            except Exception:  # noqa: BLE001
                pass

            # ── 阶段 5：冲突检测 ──
            _cancel_check()
            st = _stage(stages, "conflicts")
            profile_stage_begin("conflicts", "核对冲突")
            st["status"] = "running"
            _prog("conflicts", "正在核对资料之间的矛盾…", 0.0)
            _init_stage_sub(task_id, "conflicts", "准备检测冲突…")
            from sqlalchemy import func as _conf_func

            from app.infrastructure.database import ReviewItem as _CRI0

            _conf_max_id = int(db.query(_conf_func.coalesce(_conf_func.max(_CRI0.id), 0))
                               .filter(_CRI0.project_id == project_id).scalar() or 0)
            _check_stage_result(_run_stage_task(
                tasks["conflicts"], "conflicts", stages, task_id,
                project_id=project_id), "conflicts")
            # 冲突在「分歧调和」内先由 AI 判断处理（值/类型/关系/公理），
            # 不全部堆到结果核检；高优先级留待核检做二次复核。
            _conf_adj: dict = {}
            try:
                _fresh_read()
                from app.services.auto_adjudication import run_auto_adjudication

                _conf_adj = run_auto_adjudication(
                    project_id, db=db, level="llm", model_config_id=model_config_id,
                    build_task_id=task_id, build_stage="conflicts",
                    item_types=["conflict_value", "conflict_type",
                                "conflict_relationship", "conflict_axiom"],
                    skip_priority=("critical", "high"),
                    min_review_id=summary.get("review_baseline_id"))
            except Exception as _ce:  # noqa: BLE001 —— 单项失败留给结果核检
                from app.core.logging import logger as _clog

                _clog.warning(f"[pipeline] 分歧调和 AI 判断失败（留待核检）: {_ce}")
            from app.infrastructure.database import ReviewItem as _CRI

            _conf_new = (db.query(_CRI)
                         .filter(_CRI.project_id == project_id,
                                 _CRI.item_type.like("conflict%"),
                                 _CRI.id > _conf_max_id).all())
            _conf_total = len(_conf_new)
            _conf_pending = sum(1 for r in _conf_new if r.status == "pending")
            _conf_processed = _conf_total - _conf_pending
            _patch_sub_stats(task_id, "conflicts", {
                "conflict_ai_processed": _conf_processed,
                "conflict_ai_kept": _conf_pending,
            })
            st["status"] = "done"
            st["detail"] = (
                f"发现 {_conf_total} 处说法不一致，AI 已判断处理 {_conf_processed} 处"
                + (f"，{_conf_pending} 处留待结果核检" if _conf_pending else ""))
            _prog("conflicts", st["detail"])
            profile_stage_end("conflicts", status="done", detail=st["detail"])

            # ── 阶段 6：自检修复环（准出标准：机检无硬伤；LLM 定向修复，最小动作）──
            st = _stage(stages, "selfcheck")
            profile_stage_begin("selfcheck", "检查结构")
            st["status"] = "running"
            _prog("selfcheck", "正在检查框架结构…", 0.0)
            _init_stage_sub(task_id, "selfcheck", "准备质量自检…")
            _cancel_check()
            _fresh_read()
            try:
                from app.services.pipeline_selfcheck import run_selfcheck_repair

                # 小步统计累计下发（2026-12-07）：机检/修复/复检各自完成即可出结论
                _sc_acc: dict = {"project_id": project_id}

                def _sc_prog(msg: str, frac: float,
                             stats: Optional[dict] = None) -> None:
                    _prog("selfcheck", msg, frac)
                    if stats:
                        _sc_acc.update(stats)
                    # 自检不走子任务，但详情区同样需要分步明细（机检/修复/复检）
                    pct = max(1, min(99, int(round(frac * 100))))
                    set_task_progress(
                        task_id, "selfcheck", pct, msg,
                        {**_sc_acc,
                         "steps": build_sub_steps(
                             "selfcheck",
                             {"percent": pct, "status": "running", "stats": _sc_acc})},
                        queue="extract")

                # Replays bypass schema extraction. Re-read both lock sources before any repair.
                project_lock, schema_lock = db.query(
                    Project.schema_locked, Project.graph_data["schema"]["locked"]
                ).filter(Project.id == project_id).one()
                locked = bool(project_lock or schema_lock)
                sc = run_selfcheck_repair(project_id, db=db,
                                          rounds=profile["selfcheck_rounds"],
                                          model_config_id=model_config_id,
                                          progress_cb=_sc_prog,
                                          cancel_fn=lambda: is_cancelled(task_id),
                                          apply_repairs=not locked)
                summary["selfcheck"] = sc
                st["status"] = "done"
                _sc_n0 = len(sc.get("initial_errors") or [])
                _sc_fixed = int(sc.get("fixed") or 0)
                _sc_rem = int(sc.get("remaining") or 0)
                if _sc_n0 == 0:
                    st["detail"] = "检查了框架结构，没有发现问题，无需修正"
                elif locked:
                    st["detail"] = (f"检查发现 {_sc_n0} 个结构问题；"
                                    "骨架已锁定，未自动修改")
                else:
                    st["detail"] = (f"检查发现 {_sc_n0} 个结构问题，AI 修正 {_sc_fixed} 处"
                                    + (f"，仍有 {_sc_rem} 处结构问题未解决" if _sc_rem else "，复核通过"))
                _patch_sub_stats(task_id, "selfcheck", {
                    "selfcheck_initial": _sc_n0,
                    "selfcheck_fixed": _sc_fixed,
                    "selfcheck_remaining": _sc_rem,
                    "selfcheck_actions": (sc.get("fixed_actions") or [])[:50],
                    "selfcheck_issues": (sc.get("initial_errors") or [])[:50],
                    "selfcheck_remaining_issues": (sc.get("remaining_errors") or [])[:20],
                })
                _prog("selfcheck", st["detail"])
                _sub_stage_progress(
                    task_id, "selfcheck", 100, st["detail"],
                    steps=build_sub_steps(
                        "selfcheck", {"percent": 100, "status": "completed"}))
                profile_stage_end("selfcheck", status="done", detail=st["detail"])
            except _PipelineCancelled:
                raise
            except Exception as e:  # noqa: BLE001 —— 自检失败不阻断后续（机检结论照常出）
                st["status"] = "failed"
                st["detail"] = f"自检修复失败（不影响其余结果）: {str(e)[:120]}"
                _prog("selfcheck", st["detail"])
                _sub_stage_progress(
                    task_id, "selfcheck", 0, st["detail"],
                    steps=build_sub_steps(
                        "selfcheck", {"percent": 0, "status": "failed"}))
                profile_stage_end("selfcheck", status="failed", detail=st["detail"])

            # ── 阶段 7：AI 公理扫描（深度=fast 跳过；失败/跳过不阻断收尾）──
            _cancel_check()
            st = _stage(stages, "axioms")
            profile_stage_begin("axioms", "补充规则")
            if not profile["include_axioms"]:
                st["status"] = "skipped"
                st["detail"] = "快速档跳过公理扫描"
                _prog("axioms", st["detail"])
                profile_stage_end("axioms", status="skipped", detail=st["detail"])
            else:
                st["status"] = "running"
                _prog("axioms", "正在检查并补充公理规则…", 0.0)
                _init_stage_sub(task_id, "axioms", "准备公理扫描…")
                # 公理扫描子任务只写段内 percent（0-100），把它按 35% 权重
                # 折算到阶段主进度，总进度条才会跟着动（2026-11-17）
                _ax_stop = _threading.Event()

                def _ax_ticker() -> None:
                    while not _ax_stop.wait(2):
                        p = get_task_progress(f"{task_id}:axioms") or {}
                        try:
                            sp = int(p.get("percent") or 0)
                        except (TypeError, ValueError):
                            sp = 0
                        _prog("axioms", "正在检查并补充公理规则…",
                              _silent_overall("axioms", "scan", sp) / 100)

                _ax_thread = _threading.Thread(
                    target=_ax_ticker, name=f"ax-tick-{task_id}", daemon=True)
                _ax_thread.start()
                n_axioms = 0
                try:
                    axiom_res = _run_stage_task(tasks["axioms"], "axioms", stages, task_id,
                                                project_id=project_id, channel="all")
                    _check_stage_result(axiom_res, "axioms")
                    if axiom_res.get("worker_peak_mb"):
                        st["worker_peak_mb"] = axiom_res["worker_peak_mb"]
                    summary["reconfirmed_axiom_ids"] = axiom_res.get("reconfirmed_axiom_ids") or []
                    owl = ((axiom_res.get("llm") or {}).get("gates") or {}).get("owlrl") or {}
                    shadow = ((axiom_res.get("llm") or {}).get("gates") or {}).get("shadow_shacl") or {}
                    if shadow.get("incomplete"):
                        owl = {**owl, "incomplete": True}
                    if axiom_res.get("cached") and owl:
                        owl = {**owl, "closures": 0, "cache_hits": 1, "seconds": 0}
                    if owl:
                        st["owl_check"] = {k: owl[k] for k in (
                            "checked", "closures", "cache_hits", "seconds", "incomplete", "skipped", "rejected", "scope", "deferred", "batches", "batch_limit"
                        ) if k in owl}
                    if (axiom_res.get("llm") or {}).get("skipped") or axiom_res.get("skipped"):
                        st["status"] = "skipped"
                        st["detail"] = "模型不可用，已跳过公理扫描"
                    else:
                        # 状态保持 running 到数据规则校验结束（2026-11-16 用户反馈：
                        # 先置 done 再挖规则，页面会在「AI 公理扫描」已完成的格子上
                        # 挂着「业务规则挖掘中…」近 1 分钟，状态与进度自相矛盾）
                        llm_ch = axiom_res.get("llm") or {}
                        n_axioms = int(axiom_res.get("review_created") or 0) + len(summary["reconfirmed_axiom_ids"])
                        if axiom_res.get("cached"):
                            # 骨架/数据未变化：沿用上次扫描与已申报公理，不重复调用模型
                            n_axioms = 0
                            _patch_sub_stats(task_id, "axioms", {"candidates": 0})
                            st["detail"] = "公理规则沿用上次检查结果（骨架与数据未变化）"
                        elif n_axioms > 0:
                            # 汇总行保留条数（此前只写「完成扫描」，子进度里的
                            # 「新增公理建议 11 条」在规则挖掘结束后就丢了）
                            st["detail"] = f"检查公理规则：本轮新增或调整 {n_axioms} 条"
                        elif llm_ch.get("skipped"):
                            st["detail"] = f"未产出公理（{str(llm_ch['skipped'])[:50]}）"
                        else:
                            # "完成扫描"掩盖空手而归（2026-11-08 项目 265 实测：
                            # 方舟限流时段空响应，parsed=0 用户以为扫描没用）
                            st["detail"] = "完成扫描，未产出公理（模型响应为空，稍后重新构建可重试）"
                    # 列级数据规则在 schema 阶段已确定性产出，这里一并披露条数
                    try:
                        from app.infrastructure.database import Project as _P

                        rules = db.query(_P.graph_data["schema"]["data_rules"]).filter(_P.id == project_id).scalar()
                        _dr_n = len(rules) if isinstance(rules, list) else int(rules or 0)
                        if _dr_n:
                            st["detail"] += f"；数据规则校验：列级 {_dr_n} 条（明细见「映射与规则」）"
                    except Exception:  # noqa: BLE001 —— 仅展示增强
                        pass
                    _prog("axioms", st["detail"],
                          _silent_overall("axioms", "scan", 100) / 100)
                except _PipelineCancelled:
                    raise  # 取消传导：不得当作阶段失败吞掉
                except Exception as e:  # noqa: BLE001 —— 公理扫描失败不阻碍自动裁决其余项
                    st["status"] = "failed"
                    st["owl_check"] = {"incomplete": True, "skipped": "scan_failed"}
                    st["detail"] = f"公理扫描失败（不影响其余结果）: {str(e)[:120]}"
                    _prog("axioms", st["detail"],
                          _silent_overall("axioms", "scan", 100) / 100)
                finally:
                    _ax_stop.set()
                    _ax_thread.join(timeout=1)

                # ── 业务规则挖掘（外部方法论对照：SWRL 控制规则层）：
                #    IF-THEN 产生式候选（IF 侧逐字命中白名单的存在性门禁在
                #    rule_llm 内做）→ 直接落推理规则表（错误规则可停用，风险低）。
                #    失败静默，不影响公理阶段主产物；进度写在公理阶段的子进度键，
                #    界面沿用该阶段的子进度区展示，不新增阶段/前端组件。
                #    阶段状态保持 running 直到本段结束：业务规则挖掘属于公理阶段
                #    的一部分，不能先给阶段打勾再继续干活（2026-11-16 用户反馈）。
                try:
                    from app.infrastructure.database import DataRule as _DR0
                    _dr_early = int(db.query(_DR0).filter(_DR0.project_id == project_id).count())
                except Exception:  # noqa: BLE001
                    _dr_early = 0
                _patch_sub_stats(task_id, "axioms", {"data_rules_total": _dr_early})
                _br_start = _silent_overall("axioms", "business_rules", 5)
                _sub_stage_progress(
                    task_id, "axioms", _br_start, "正在生成业务规则（四通道统一发现）…",
                    steps=_phase_steps("axioms", "business_rules", "running", 5))
                _prog("axioms", "正在生成业务规则（四通道统一发现）…", _br_start / 100)
                # 单次 LLM 调用要 1 分钟上下，期间没有可报的百分比；
                # 每 10s 把「已用时」和软进度写进子进度，避免看起来卡死（2026-11-16）
                _br_t0 = time.perf_counter()
                _br_stop = _threading.Event()

                def _br_ticker() -> None:
                    while not _br_stop.wait(10):
                        elapsed = int(time.perf_counter() - _br_t0)
                        pct = min(90, 5 + 10 * (elapsed // 10))
                        overall = _silent_overall("axioms", "business_rules", pct)
                        _sub_stage_progress(
                            task_id, "axioms", overall,
                            f"业务规则生成中… 已 {elapsed} 秒",
                            steps=_phase_steps(
                                "axioms", "business_rules", "running", pct))
                        _prog("axioms", f"业务规则生成中… 已 {elapsed} 秒",
                              overall / 100)

                _br_thread = _threading.Thread(
                    target=_br_ticker, name=f"br-tick-{task_id}", daemon=True)
                _br_thread.start()
                _br_msg = ""
                _br_step_state = "done"
                n_rules = 0
                _dr_total = _or_total = 0
                try:
                    _fresh_read()
                    if not profile.get("include_axioms"):
                        rules_res = {"rules_added": 0, "mined": 0,
                                     "skipped": "快速档跳过数据规则校验"}
                    else:
                        from app.services.auto_adjudication import run_auto_adjudication
                        _cancel_check()
                        _prog("axioms", "正在确认公理与适用范围…", _br_start / 100)
                        summary["axiom_governance"] = run_auto_adjudication(
                            project_id, db=db, level="llm", model_config_id=model_config_id,
                            item_types=["axiom_suggestion"], include_high=True,
                            build_task_id=task_id, build_stage="axioms",
                            reconfirmed_axiom_ids=summary.get("reconfirmed_axiom_ids"),
                            min_review_id=summary.get("review_baseline_id"))
                        _fresh_read()
                        _cancel_check()
                        rules_res = _mine_business_rules(db, project_id, model_config_id, _cancel_check)
                    profile_metric("business_rules_seconds",
                                   round(time.perf_counter() - _br_t0, 6))
                    summary["business_rules"] = rules_res
                    n_rules = int(rules_res.get("rules_added") or 0)
                    # 数据规则校验口径 = 列级数据规则 + IF-THEN 业务规则（全量，不是仅新增）
                    try:
                        from app.infrastructure.database import DataRule as _DR
                        from app.infrastructure.database import OntologyRule as _OR

                        _dr_total = (db.query(_DR)
                                     .filter(_DR.project_id == project_id).count())
                        _or_total = (db.query(_OR)
                                     .filter(_OR.project_id == project_id).count())
                        if rules_res.get("business_rules_active") is not None:
                            _or_total = int(rules_res.get("business_rules_active") or 0)
                        _patch_sub_stats(task_id, "axioms", {
                            "data_rules_total": _dr_total,
                            "business_rules_total": _or_total,
                        })
                    except Exception:  # noqa: BLE001
                        _dr_total = _or_total = 0
                    _ch = rules_res.get("channels") or {}
                    _patch_sub_stats(task_id, "axioms", {
                        "data_rules_total": _dr_total,
                        "business_rules_total": _or_total,
                        "axiom_approved": (summary.get("axiom_governance") or {}).get("auto_approved"),
                        "business_rules_added": n_rules,
                        "business_rules_rejected": int(rules_res.get("rejected") or 0),
                        "business_rules_mined": int(rules_res.get("mined") or 0),
                        "business_rules_channels": {
                            name: {k: int((ch or {}).get(k) or 0) for k in
                                   ("candidates", "accepted", "deduped", "rejected_count", "mined")}
                            | {"status": (ch or {}).get("status"),
                               "reason": (ch or {}).get("reason")}
                            for name, ch in _ch.items()
                        },
                        "discovery_limits": (rules_res.get("reasons") or [])[:8],
                    })
                    if rules_res.get("skipped") and not n_rules and not _ch:
                        _br_msg = f"业务规则生成结束（{str(rules_res['skipped'])[:40]}）"
                        _br_step_state = "skipped"
                    else:
                        st["detail"] += f"、业务规则 {_or_total} 条"
                        _doc = _ch.get("document_rules") or {}
                        _ax = _ch.get("axioms") or {}
                        _sp = _ch.get("structural_paths") or {}
                        _st = _ch.get("statistical_patterns") or {}
                        _br_msg = (
                            f"业务规则生成：原文通过 {_doc.get('accepted', 0)}/{_doc.get('candidates', 0)}"
                            f" · 启用公理 {_ax.get('accepted', 0)}"
                            f" · 结构规则启用 {_sp.get('accepted', 0)}/{_sp.get('mined', 0)}"
                            f" · 关系分布观察 {_st.get('candidates', 0)}"
                            f"；可执行业务规则 {rules_res.get('business_rules_active', 0)} 条，过滤候选 {rules_res.get('rejected', 0)} 条"
                            + ("（沿用上次结果）" if rules_res.get("cached") else ""))
                except _PipelineCancelled:
                    raise
                except Exception as e:  # noqa: BLE001
                    db.rollback()
                    from app.core.logging import logger as _rules_log
                    _rules_log.exception("业务规则生成或复核失败 project=%s", project_id)
                    summary["business_rules"] = {"rules_added": 0, "complete": False, "error": type(e).__name__}
                    from sqlalchemy.exc import DBAPIError
                    if isinstance(e, DBAPIError):
                        st["status"] = "running"
                        raise _StageFailed("axioms", "业务规则生成或保存时数据库异常，事务已回滚，请确认数据库恢复后重新构建。", "业务规则生成") from e
                    _br_msg = "业务规则生成或复核未完成"
                    _br_step_state = "failed"
                finally:
                    _br_stop.set()
                    _br_thread.join(timeout=1)
                _ax_steps = _phase_steps("axioms", "business_rules", _br_step_state, 100)
                for _sp in _ax_steps:
                    if _sp.get("state") != "done":
                        continue
                    if _sp.get("key") == "scan":
                        _sp["result"] = (f"发现 {n_axioms} 条公理候选" if n_axioms
                                         else "公理规则没有变化")
                    elif _sp.get("key") == "data_rules":
                        _sp["result"] = (f"校验了 {_dr_total} 条列级数据规则" if _dr_total
                                         else "没有列级数据规则")
                    elif _sp.get("key") == "business_rules":
                        _sp["result"] = _br_msg
                _sub_stage_progress(
                    task_id, "axioms", 100, _br_msg, steps=_ax_steps)
                # 扫描成功才收尾为 done；扫描本身失败/跳过时保持原状态，只补规则结果
                if st["status"] == "running":
                    st["status"] = "done"
                _prog("axioms", st["detail"])
                profile_stage_end("axioms", status=st["status"], detail=st["detail"])

            # ── 阶段 8：AI 自动裁决（含公理自动申报 + 一致性复验撤回）──
            _cancel_check()
            _fresh_read()
            st = _stage(stages, "adjudicate")
            profile_stage_begin("adjudicate", "检查结果")
            st["status"] = "running"
            _adj_wall0 = datetime.utcnow()
            # 阶段一开始就把子步骤写出来（结果确认 running / 能力问题评测 pending）：
            # 裁决本身没有子任务进度键，等 CQ 开始才写会导致整个裁决期间子区空白
            _adj_start = _silent_overall("adjudicate", "adjudicate", 5)
            _sub_stage_progress(
                task_id, "adjudicate", _adj_start, "正在复核结果…",
                steps=_phase_steps("adjudicate", "adjudicate", "running", 5))
            _prog("adjudicate", "正在复核结果…", _adj_start / 100)
            from app.services.auto_adjudication import run_auto_adjudication

            # 裁决里可能带 LLM 复核遗留项，耗时不定：每 5s 报已用时
            _adj_t0 = time.perf_counter()
            _adj_stop = _threading.Event()

            def _adj_ticker() -> None:
                while not _adj_stop.wait(5):
                    elapsed = int(time.perf_counter() - _adj_t0)
                    # 审查无真实百分比，按耗时给软进度（每 5s +10%，封顶 90%），
                    # 避免子步骤一直显示 0%（2026-11-16 实测）
                    pct = min(90, 10 * (elapsed // 5))
                    overall = _silent_overall("adjudicate", "adjudicate", pct)
                    _sub_stage_progress(
                        task_id, "adjudicate", overall,
                        f"正在复核结果… 已 {elapsed} 秒",
                        steps=_phase_steps("adjudicate", "adjudicate", "running", pct))
                    _prog("adjudicate", f"正在复核结果… 已 {elapsed} 秒",
                          overall / 100)

            _adj_thread = _threading.Thread(
                target=_adj_ticker, name=f"adj-tick-{task_id}", daemon=True)
            _adj_thread.start()
            # 本轮高优先级项也交给所选抽取模型复核。
            try:
                adj = run_auto_adjudication(
                    project_id, db=db, level="llm", include_high=True, model_config_id=model_config_id,
                    build_task_id=task_id, build_stage="adjudicate", exclude_types=("entity_merge",),
                    reconfirmed_axiom_ids=summary.get("reconfirmed_axiom_ids"),
                    min_review_id=summary.get("review_baseline_id"))
            finally:
                _adj_stop.set()
                _adj_thread.join(timeout=1)
            for early in (merge_review, summary.get("axiom_governance") or {}):
                for key in ("scanned", "auto_approved", "rolled_back"):
                    adj[key] = int(adj.get(key) or 0) + int(early.get(key) or 0)
                types = adj.setdefault("by_type", {})
                for kind, count in (early.get("by_type") or {}).items():
                    types[kind] = types.get(kind, 0) + count
                for key, count in (early.get("llm") or {}).items():
                    if type(count) is int:
                        totals = adj.setdefault("llm", {})
                        old = int(totals.get(key) or 0)
                        totals[key] = max(old, count) if key.startswith("parallel_") else old + count
            adj["merge_outcome"] = merge_review.get("merge_outcome") or {}
            summary["adjudication"] = adj
            _record_merge_outcome(task_id, adj, stages)
            # AI 裁决可能又合并了若干实体：重算最终实例数，保证小步数字与明细一致
            try:
                from app.infrastructure.database import Entity as _E2

                _final_n2 = (db.query(_E2)
                             .filter(_E2.project_id == project_id,
                                     _E2.is_class_node.is_(False),
                                     _E2.status != "rejected").count())
                _patch_sub_stats(task_id, "instances", {"final_instances": int(_final_n2)})
                _patch_sub_stats(task_id, "resolution", {"final_entities": int(_final_n2)})
            except Exception:  # noqa: BLE001
                pass
            # 不在这里置 done：能力问题评测还在同一张阶段卡里跑（2026-11-16
            # 用户反馈——8 个阶段全打勾了，页面还挂着「能力问题评测中…」）
            # 影响较大的结果重检口径：只看 critical/high（其余低风险项已在前面
            # 由规则/AI 直接处理），数量上限 20——超过时也只展示最重要的 20 条。
            from sqlalchemy import func as sa_func

            from app.infrastructure.database import ReviewItem

            _hi_reviewed = (db.query(ReviewItem)
                            .filter(ReviewItem.project_id == project_id,
                                    ReviewItem.priority.in_(("critical", "high")),
                                    ReviewItem.status.in_(("approved", "edited", "rejected")),
                                    ReviewItem.decided_at >= _adj_wall0).count())
            _hi_pending = (db.query(ReviewItem)
                           .filter(ReviewItem.project_id == project_id,
                                   ReviewItem.priority.in_(("critical", "high")),
                                   ReviewItem.status == "pending").count())
            _patch_sub_stats(task_id, "adjudicate", {
                "adjudicate_high_reviewed": _hi_reviewed,
                "adjudicate_high_pending": _hi_pending,
            })
            _adj_parts = [f"重检影响较大的结果 {_hi_reviewed} 项"]
            if _hi_pending:
                _adj_parts.append(f"项目累计 {_hi_pending} 项尚未解决")
            if adj.get("llm", {}).get("llm_adjudicated"):
                _adj_parts.append(f"模型通过 {adj['llm']['llm_approved']} 项，驳回 {adj['llm']['llm_rejected']} 项")
            elif _hi_reviewed and not _hi_pending:
                _adj_parts.append("均已确认")
            if adj.get("rolled_back"):
                _adj_parts.append(f"撤回 {adj['rolled_back']} 条引发矛盾的公理")
            st["detail"] = "，".join(_adj_parts)
            profile_stage_end("adjudicate", status="done", detail=st["detail"])

            # 收尾统计：项目累计待办与本轮待办分开呈现（历史待办不自动处理）
            profile_stage_begin("finalize_stats", "收尾统计", tracked=False)
            _base_id = int(summary.get("review_baseline_id") or 0)
            pending_rows = (db.query(ReviewItem.priority, sa_func.count())
                            .filter(ReviewItem.project_id == project_id,
                                    ReviewItem.status.in_(("pending", "claimed")))
                            .group_by(ReviewItem.priority).all())
            project_by_priority = {p: int(c) for p, c in pending_rows}
            project_need_human = (project_by_priority.get("critical", 0)
                                  + project_by_priority.get("high", 0))
            current_rows = (db.query(ReviewItem.priority, sa_func.count())
                            .filter(ReviewItem.project_id == project_id,
                                    ReviewItem.status.in_(("pending", "claimed")),
                                    ReviewItem.id > _base_id)
                            .group_by(ReviewItem.priority).all())
            by_priority = {p: int(c) for p, c in current_rows}
            need_human = by_priority.get("critical", 0) + by_priority.get("high", 0)
            summary["review_scope"] = {
                "baseline_id": _base_id,
                "task_id": task_id,
                "current": {"pending_by_priority": by_priority,
                            "pending_total": sum(by_priority.values()),
                            "need_human": need_human},
                "project": {"pending_by_priority": project_by_priority,
                            "pending_total": sum(project_by_priority.values()),
                            "need_human": project_need_human},
            }
            # 区分完整成功 / 部分结果 / 待复查：模型结构输出或身份分析部分失败
            # 不能伪装成全部成功；本轮高优先级待审项需要用户复查。
            health = summary.get("extraction_health") or {}
            partial_reasons = []
            owl_state = _stage(stages, "axioms").get("owl_check") or {}
            if owl_state.get("incomplete") or owl_state.get("skipped"):
                partial_reasons.append("部分公理未完成约束或一致性核验")
            if _stage(stages, "selfcheck")["status"] == "failed":
                partial_reasons.append("语义编排未完成，结构自检结果不可用")
            build_rules = summary.get("business_rules") or {}
            if profile.get("include_axioms") and build_rules.get("complete") is False:
                partial_reasons.append("本轮业务规则发现或复核未完成，推理范围受限")
            if (merge_review.get("llm") or {}).get("unresolved"):
                partial_reasons.append("模型未完成部分相似对象的判断，未确认的对象保持独立")
            from app.infrastructure.database import DocumentChunk as _Chunk
            quality_rows = (db.query(UploadedDocument.filename, _Chunk.meta["parse_quality"])
                            .join(_Chunk, _Chunk.document_id == UploadedDocument.id)
                            .filter(UploadedDocument.project_id == project_id,
                                    UploadedDocument.deleted_at.is_(None), _Chunk.chunk_index == 0))
            for filename, quality in quality_rows:
                missing = int(quality.get("incomplete_records") or 0) if isinstance(quality, dict) else 0
                if missing:
                    partial_reasons.append(f"{filename} 有 {missing} 条源记录不完整，只使用可核实的内容。缺失部分需补齐原文件后重新构建")
            for stage_key, entry in health.items():
                failed_n = int((entry or {}).get("failed_chunks") or 0)
                if failed_n:
                    first = ((entry or {}).get("failure_reasons") or [""])[0]
                    partial_reasons.append(
                        f"{stage_key} 阶段 {failed_n} 个切片抽取失败"
                        + (f"（{str(first)[:100]}）" if first else "")
                    )
                if (entry or {}).get("identity_limited"):
                    partial_reasons.append(f"{_stage_label(stage_key)}阶段身份核对不完整")
            review_reasons = []
            if sum(by_priority.values()):
                review_reasons.append(f"本轮 {sum(by_priority.values())} 项未完成自动复核")
            if sum(project_by_priority.values()) > sum(by_priority.values()):
                review_reasons.append(f"项目累计另有 {sum(project_by_priority.values()) - sum(by_priority.values())} 项历史待办未改动")
            # 事实审计中的悬空端点/约束冲突不能伪装成完整成功。
            try:
                import json as _json
                _fa_raw = db.execute(
                    __import__("sqlalchemy").text(
                        "SELECT JSON_EXTRACT(graph_data, '$.fact_audit') FROM projects WHERE id = :p"
                    ), {"p": project_id},
                ).scalar()
                if isinstance(_fa_raw, (bytes, bytearray)):
                    _fa_raw = _fa_raw.decode()
                _fa = _json.loads(_fa_raw) if isinstance(_fa_raw, str) and _fa_raw else (_fa_raw or {})
                if isinstance(_fa, dict):
                    if int(_fa.get("missing_endpoints") or 0) > 0:
                        partial_reasons.append(f"事实审计发现 {int(_fa['missing_endpoints'])} 条关系端点缺失")
                    if int(_fa.get("incompatible") or 0) > 0:
                        review_reasons.append(f"事实审计发现 {int(_fa['incompatible'])} 条端点/约束不一致待复查")
                    if int(_fa.get("cardinality") or 0) > 0:
                        review_reasons.append(f"事实审计发现 {int(_fa['cardinality'])} 条基数约束冲突待复查")
            except Exception:  # noqa: BLE001
                pass
            summary["result_status"] = (
                "partial" if partial_reasons
                else "needs_review" if review_reasons
                else "complete"
            )
            summary["result_reasons"] = partial_reasons + review_reasons
            profile_stage_end("finalize_stats", status="done",
                              detail=f"本轮未决 {sum(by_priority.values())} 项（项目累计 {sum(project_by_priority.values())} 项）")

            # ── 能力问题评测（外部方法论对照：CQ 在真实产物上验证）：
            #    先补 SPARQL 模板（骨架就绪后才能生成），再双口径评测——
            #    有模板且图可查 = SPARQL 真执行出答案行；否则回落检索式。
            #    任一环节失败都不影响构建终态 ──
            profile_stage_begin("cq_eval", "能力问题评测", tracked=False)
            # 进度写进「AI 结果审查」的阶段子进度区（与业务规则挖掘同一展示位）
            _cq_start = _silent_overall("adjudicate", "cq_eval", 5)
            _sub_stage_progress(
                task_id, "adjudicate", _cq_start, "正在检查能否回答业务问题…",
                steps=_phase_steps("adjudicate", "cq_eval", "running", 5))
            _prog("adjudicate", "正在检查能否回答业务问题…", _cq_start / 100)
            # CQ 实测约 28s，其中 attach_sparql 占 27s 且没有百分比可报；
            # 每 5s 写已用时，阶段保持 running 直到评测结束
            _report_cache = None
            cq_note = ""
            _cq_msg = ""
            _cq_step_state = "done"
            _cq_t0 = time.perf_counter()
            _cq_stop = _threading.Event()

            def _cq_ticker() -> None:
                while not _cq_stop.wait(5):
                    elapsed = int(time.perf_counter() - _cq_t0)
                    # CQ 无真实百分比（attach_sparql 占大半且不可观测），
                    # 同样按耗时给软进度，封顶 90%，结束时置 100%
                    pct = min(90, 5 + 10 * (elapsed // 5))
                    overall = _silent_overall("adjudicate", "cq_eval", pct)
                    _sub_stage_progress(
                        task_id, "adjudicate", overall,
                        f"能力问题评测中… 已 {elapsed} 秒",
                        steps=_phase_steps("adjudicate", "cq_eval", "running", pct))
                    _prog("adjudicate", f"能力问题评测中… 已 {elapsed} 秒",
                          overall / 100)

            _cq_thread = _threading.Thread(
                target=_cq_ticker, name=f"cq-tick-{task_id}", daemon=True)
            _cq_thread.start()
            try:
                from app.services.cq_service import (
                    attach_sparql, cached_cq_evaluation, cq_eval_fingerprint,
                    ensure_rdf_graphs, evaluate_cqs, list_cqs, cq_cache_entry,
                )

                enabled_cqs = list_cqs(db, project_id, enabled_only=True)
                _cq_fp = cq_eval_fingerprint(db, project_id) if enabled_cqs else None
                _cached_ev = cached_cq_evaluation(db, project_id, _cq_fp) if _cq_fp else None
                if _cached_ev is not None:
                    ev = _cached_ev
                    graph_state = "cached"
                    summary["cq_evaluation_id"] = ev.id
                    summary["cq_graph_state"] = "cached"
                    ok = ev.answerable_count == ev.total_cq
                    mode_note = "（复用上次评测）"
                    cq_note = (f"，能力问题可回答 {ev.answerable_count}/{ev.total_cq}{mode_note}")
                    _cq_msg = (f"{ev.answerable_count}/{ev.total_cq} 个能力问题可回答（缓存）"
                               if ev.answerable_count < ev.total_cq else
                               f"{ev.total_cq} 个能力问题全部可回答（缓存）")
                elif enabled_cqs:
                    _cq_steps: dict = {}
                    _t = time.perf_counter()
                    _fresh_read()
                    _cq_steps["fresh_read_seconds"] = round(time.perf_counter() - _t, 6)
                    _t = time.perf_counter()
                    attach_sparql(db, project_id)
                    _cq_steps["attach_sparql_seconds"] = round(time.perf_counter() - _t, 6)
                    # rebuild=True：构建刚改完全部图谱数据，评测必须用新图
                    _t = time.perf_counter()
                    graph_state = ensure_rdf_graphs(project_id, rebuild=True)
                    _cq_steps["ensure_rdf_graphs_seconds"] = round(
                        time.perf_counter() - _t, 6)
                    _t = time.perf_counter()
                    _fresh_read()
                    _cq_steps["fresh_read2_seconds"] = round(time.perf_counter() - _t, 6)
                    _t = time.perf_counter()
                    ev = evaluate_cqs(db, project_id, trigger="auto_post_extract")
                    _cq_steps["evaluate_cqs_seconds"] = round(time.perf_counter() - _t, 6)
                    db.commit()  # CQ 模板/评测结果落库（attach_sparql 无自带提交）
                    profile_metric("cq_eval_steps", _cq_steps)
                    if ev is not None:
                        summary["cq_evaluation_id"] = ev.id
                        summary["cq_graph_state"] = graph_state
                        from app.services.cq_repair import repair_build_gaps

                        if ev.answerable_count < ev.total_cq:
                            _cancel_check()
                            try:
                                repair = repair_build_gaps(db, project_id, ev, model_config_id)
                                if repair:
                                    summary["cq_repair"] = repair
                                    db.commit()
                                    if repair.get("added"):
                                        from app.infrastructure.database import CqEvaluation
                                        ev = db.get(CqEvaluation, repair["evaluation_id"])
                                        summary["cq_evaluation_id"] = ev.id
                                        summary["cq_graph_state"] = ensure_rdf_graphs(project_id, rebuild=True)
                            except Exception as repair_error:
                                db.rollback()
                                from app.core.logging import logger as repair_logger
                                repair_logger.warning("CQ 定向补抽未完成 %s", type(repair_error).__name__)
                        _report_cache = cq_cache_entry(cq_eval_fingerprint(db, project_id), ev)
                        unjudged = sum(r.get("judged") is False for r in ev.results or [])
                        summary["cq_unjudged"] = unjudged
                        if unjudged:
                            summary["result_status"] = "partial"
                            summary["result_reasons"].append(f"{unjudged} 个能力问题尚未完成模型复核")
                        ok = ev.answerable_count == ev.total_cq
                        mode_note = "（图查询与检索评测）" if ev.mode == "sparql+retrieval" else ""
                        cq_note = (f"，能力问题可回答 {ev.answerable_count}/{ev.total_cq}{mode_note}"
                                   + (f"（{unjudged} 项待复核，可重新评测）" if unjudged else "" if ok else "（请查看评测明细核对缺口）"))
                        _cq_msg = (f"{ev.answerable_count}/{ev.total_cq} 个能力问题可回答"
                                   if ev.answerable_count < ev.total_cq else
                                   f"{ev.total_cq} 个能力问题全部可回答")
                    else:
                        _cq_msg = "能力问题验证结束：暂无评测结果"
                        _cq_step_state = "failed"
                else:
                    if list_cqs(db, project_id):
                        _cq_msg = "没有启用的能力问题，跳过评测"
                        _cq_step_state = "skipped"
                    else:
                        _cq_msg = "未生成能力问题，无法评测，请检查模型配置和文档内容"
                        _cq_step_state = "failed"
                if enabled_cqs and ev is not None:
                    gaps=sum(r.get("assessment")=="source_missing" for r in ev.results or [])
                    if gaps:
                        summary["cq_source_missing"]=gaps
                        _cq_msg=f"严格通过 {ev.answerable_count}/{ev.total_cq} 题，{gaps} 题原文缺值"
                        cq_note=f"，{_cq_msg}"
            except Exception as e:  # noqa: BLE001
                from app.core.logging import logger

                logger.warning(f"[pipeline] CQ 评测失败 project={project_id}: {e}")
                db.rollback()
                _cq_msg = "能力问题评测失败，未取得覆盖结果"
                _cq_step_state = "failed"
            finally:
                _cq_stop.set()
                _cq_thread.join(timeout=1)
            if _cq_step_state == "failed":
                summary["result_status"] = "partial"
                summary["result_reasons"].append(_cq_msg)
            summary["cq_status"] = _cq_step_state
            if not cq_note:
                cq_note = "，" + _cq_msg
            _adj_steps = _phase_steps("adjudicate", "cq_eval", _cq_step_state, 100)
            _auto_n = int((adj or {}).get("auto_approved") or 0)
            # llm 档单列模型裁决；全自动档的 llm_leftover 已计入 auto_approved。
            _auto_n += int(((adj or {}).get("llm") or {}).get("llm_adjudicated") or 0)
            for _sp in _adj_steps:
                if _sp.get("key") == "adjudicate":
                    _sp["result"] = f"处理 {_auto_n} 项"
                elif _sp.get("key") == "cq_eval":
                    _sp["result"] = _cq_msg or "已检查"
            _sub_stage_progress(
                task_id, "adjudicate", 100, _cq_msg, steps=_adj_steps)
            if cq_note:
                st["detail"] += cq_note
            # 2026-11-30 用户反馈：核验先置 done、收尾再跑 → 「核验 100% 但总进度 99%」。
            # 收尾（覆盖/治理/索引/报告）并入本阶段，完成前保持 running 并明确文案。
            # 2026-12-03：收尾期间小步保持 done（否则「检查能否回答业务问题」一直转圈）。
            _final_steps = [{**sp,
                             "state": ("done" if sp.get("state") == "running" else sp.get("state")),
                             "percent": 100 if sp.get("state") != "skipped" else 0}
                            for sp in _adj_steps]
            _sub_stage_progress(
                task_id, "adjudicate", 100,
                "结果核验完成，构建收尾中（治理/索引/报告）…",
                steps=_final_steps)
            _prog("adjudicate", "结果核验完成，构建收尾中…")

            # ── R27：目标覆盖（CQ → 类/关系 元素级链接 + 覆盖率；确定性词法匹配）──
            profile_stage_begin("cq_coverage", "目标覆盖", tracked=False)
            try:
                from app.core.logging import logger as _cov_logger
                from app.infrastructure.database import Project as _Project
                from app.services import cq_coverage as _coverage
                from app.services.cq_service import list_cqs as _list_cqs

                _fresh_read()
                _cov_schema = db.query(_Project.graph_data["schema"]).filter_by(id=project_id).scalar() or {}
                _cov_cqs = _list_cqs(db, project_id, enabled_only=True)
                _coverage.attach_cq_links(db, project_id, _cov_cqs, _cov_schema)
                # SessionLocal 是 autoflush=False：先 flush 再统计，否则报告读到 0
                db.flush()
                _cov_report = _coverage.coverage_report(db, project_id, _cov_schema)
                db.commit()
                summary["cq_coverage"] = {
                    "covered_cq": _cov_report["covered_cq"],
                    "total_cq": _cov_report["total_cq"],
                    "coverage_rate": _cov_report["coverage_rate"],
                    "class_linked": _cov_report["class_linked"],
                    "class_total": _cov_report["class_total"],
                    "uncovered_cq": len(_cov_report["uncovered_cq"]),
                }
                if _cov_report["total_cq"]:
                    st["detail"] += (f"，目标覆盖 {_cov_report['covered_cq']}/"
                                     f"{_cov_report['total_cq']}")
            except Exception as _cov_err:  # noqa: BLE001 —— 覆盖统计失败不阻塞构建
                from app.core.logging import logger as _cov_logger2

                _cov_logger2.warning(
                    f"[pipeline] CQ 元素覆盖失败 project={project_id}: {_cov_err}")
            profile_stage_end("cq_coverage", status="done", detail="完成")

            # ── 过度抽取治理（CQ 评测之后：避免归档类影响覆盖，只收尾图谱）──
            # 锁定骨架（自定义/导入）不做归档/合并：用户要的就是这份骨架，
            # 按“零实例/无引用”把类归档会让类数从 30 掉到 24（2026-12-07 394 反馈）。
            _locked_now = False
            try:
                _p_row = db.query(Project.schema_locked, Project.graph_data["schema"]["locked"]).filter_by(
                    id=project_id).first()
                _locked_now = bool(_p_row and (_p_row[0] or _p_row[1]))
            except Exception:  # noqa: BLE001
                _locked_now = False
            profile_stage_begin("schema_governance", "过度抽取治理", tracked=False)
            if _locked_now:
                summary["schema_governance"] = {"skipped": "骨架已锁定，保持原样"}
            else:
                try:
                    from app.services.schema_governance import govern_schema

                    _sub_stage_progress(task_id, "adjudicate", 100,
                                        "构建收尾：过度抽取治理中…",
                                        steps=_final_steps)
                    _gov = govern_schema(project_id, db, apply=True)
                    summary["schema_governance"] = {
                        k: _gov.get(k) for k in
                        ("classes_before", "classes_after", "archived")}
                    db.expire_all()
                except Exception as _gov_err:  # noqa: BLE001
                    db.rollback()
                    summary["result_status"] = "partial"
                    summary["result_reasons"].append("结构治理未完成")
                    summary["schema_governance_failed"] = True
                    from app.core.logging import logger as _logger

                    _logger.warning(f"[pipeline] 过度抽取治理失败 project={project_id}: {_gov_err}")
            profile_stage_end("schema_governance", status="failed" if summary.get("schema_governance_failed") else "done", detail="未完成" if summary.get("schema_governance_failed") else "完成")

            # ── 建议级警告的 AI 清理（2026-12-05）：硬伤清零后，把孤岛类/单子类链/
            # 兄弟层级等建议项交给 AI 判断；有实例的类禁止合并，高风险动作需更高
            # 置信度；落地后复跑机检，新增硬伤则整轮回滚。结果写入 schema.warning_repairs
            # 供质量卡展示"高风险 AI 代处理"。
            profile_stage_begin("warning_repair", "建议项清理", tracked=False)
            if _locked_now:
                summary["warning_repair"] = {"skipped": "骨架已锁定，保持原样"}
            else:
                try:
                    from app.services.schema_warning_repair import run_warning_repair

                    _sub_stage_progress(task_id, "adjudicate", 100,
                                        "构建收尾：AI 整理结构建议项…",
                                        steps=_final_steps)
                    _wr = run_warning_repair(project_id, db,
                                             model_config_id=model_config_id,
                                             cancel_fn=lambda: is_cancelled(task_id))
                    summary["warning_repair"] = {
                        k: _wr.get(k) for k in
                        ("warnings", "applied", "high_risk", "kept", "rejected",
                         "rolled_back", "skipped") if _wr.get(k) is not None}
                    db.expire_all()
                except Exception as _wr_err:  # noqa: BLE001 —— 建议项清理失败不阻塞构建
                    db.rollback()
                    summary["result_status"] = "partial"
                    summary["result_reasons"].append("建议项清理未完成")
                    summary["warning_repair_failed"] = True
                    from app.core.logging import logger as _logger

                    _logger.warning(f"[pipeline] 建议项清理失败 project={project_id}: {_wr_err}")
            profile_stage_end("warning_repair", status="failed" if summary.get("warning_repair_failed") else "done", detail="未完成" if summary.get("warning_repair_failed") else "完成")

            # 治理/建议清理可能归档、合并类：同步“语义提炼”阶段口径，让阶段摘要
            # 与明细弹窗、构建报告统一为终态 schema 数字（393 实测 359 vs 282）。
            try:
                _fresh_read()
                _final_schema = (db.query(Project.graph_data["schema"])
                                 .filter_by(id=project_id).scalar() or {})
                _final_classes = [c for c in (_final_schema.get("classes") or [])
                                  if isinstance(c, dict) and str(c.get("label") or "").strip()]
                _final_ops = [o for o in (_final_schema.get("object_properties") or [])
                              if isinstance(o, dict) and str(o.get("label") or "").strip()]
                _st_schema = _stage(stages, "schema")
                if _st_schema and _final_classes:
                    _archived_n = int((_final_schema.get("quality") or {}).get("archived") or 0)
                    _st_schema["detail"] = (
                        f"{len(_final_classes)} 类 / {len(_final_ops)} 关系"
                        + (f"（含 {_archived_n} 个已归档类）" if _archived_n else "")
                    )
            except Exception:  # noqa: BLE001 —— 仅展示口径同步
                pass

            # 收尾再对账一次：治理/自检可能重写 graph_data，最后确认索引行和多类成员
            # 都在终态里（重复执行幂等，失败不阻断）。
            profile_stage_begin("index_reconcile", "索引对账", tracked=False)
            try:
                from app.services.index_reconcile import reconcile_frontend_index

                _sub_stage_progress(task_id, "adjudicate", 100,
                                    "构建收尾：索引对账中…",
                                    steps=_final_steps)
                _final_rec = reconcile_frontend_index(db, project_id, apply=True) or {}
                if _final_rec.get("created") or _final_rec.get("linked"):
                    summary["index_reconcile_final"] = {
                        "created": _final_rec.get("created"),
                        "linked": _final_rec.get("linked")}
            except Exception as _final_err:  # noqa: BLE001
                db.rollback()
                summary["result_status"] = "partial"
                summary["result_reasons"].append("索引对账未完成")
                summary["index_reconcile_failed"] = True
                from app.core.logging import logger as _logger

                _logger.warning(f"[pipeline] 收尾索引对账失败 project={project_id}: {_final_err}")
            profile_stage_end("index_reconcile", status="failed" if summary.get("index_reconcile_failed") else "done", detail="未完成" if summary.get("index_reconcile_failed") else "完成")

            # ── 构建报告（外部方法论交付物对照：人话版，零 LLM）──
            profile_stage_begin("build_report", "构建报告", tracked=False)
            report_started = time.monotonic()
            st = _stage(stages, "adjudicate")
            st["report_write"] = {"state": "running"}
            _prog("adjudicate", "正在生成构建报告…", 0.99)
            _sub_stage_progress(task_id, "adjudicate", 100,
                                "构建收尾：生成构建报告…",
                                steps=_final_steps)
            try:
                from app.services.build_report import generate_build_report

                model_name = ""
                try:
                    from app.adapters.provider import ModelPurpose, resolve_provider

                    model_name = resolve_provider(
                        ModelPurpose.EXTRACT, project_id, db=db).model_name
                except Exception:  # noqa: BLE001
                    pass
                report_res = generate_build_report(
                    db, project_id, depth_label=profile["label"], model_name=model_name,
                    cq_cache=_report_cache,
                    cq_run={"id": summary.get("cq_evaluation_id") if _cq_step_state == "done" else None,
                            "message": _cq_msg},
                    review_baseline_id=summary.get("review_baseline_id"),
                    result_status=summary.get("result_status"),
                    result_reasons=summary.get("result_reasons") or [],
                    extraction_health=summary.get("extraction_health") or {})
                summary["build_report"] = {k: report_res[k] for k in
                                           ("sections", "chars", "pending", "skipped",
                                            "rules", "doc_rules") if k in report_res}
            except Exception as e:  # noqa: BLE001 —— 报告失败不影响构建终态
                db.rollback()
                from app.core.logging import logger as report_log
                report_log.exception("构建报告写入失败 project=%s", project_id)
                summary["build_report"] = {"skipped": type(e).__name__}
            report_failed = bool(summary["build_report"].get("skipped"))
            st["report_write"] = {"state": "failed" if report_failed else "done",
                                  "seconds": round(time.monotonic() - report_started, 2)}
            if report_failed:
                summary["result_status"] = "partial"
                summary["result_reasons"].append("本轮报告未保存，请核对报告时间")
                st["detail"] = (st.get("detail") or "核验结束") + "；本轮报告未保存"
            profile_stage_end("build_report", status="failed" if report_failed else "done",
                              detail=("跳过"
                                      if (summary.get("build_report") or {}).get("skipped")
                                      else "完成"))

            # 收尾全部完成：核验阶段此时才置 done（总进度由 finish_task_progress 置 100）
            st["status"] = "done"
            _prog("adjudicate", f"结果核检完成{cq_note}" if cq_note else "结果核检完成")
            profile_stage_end("cq_eval", status=_cq_step_state, detail=cq_note or "完成")

            profile_stage_begin("finalize", "落终态", tracked=False)
            sc = summary.get("selfcheck") or {}
            remaining = int(sc.get("remaining") or 0)
            sc_note = ("结构自检通过" if remaining == 0
                       else f"结构自检发现 {remaining} 处提示（已记录）") if sc else ""
            done_note = (f"AI 自动处理 {_auto_n} 项" if _auto_n
                         else "本次没有需要额外处理的内容")
            if "_hi_reviewed" in locals() and _hi_reviewed:
                done_note += f"（影响较大重检 {_hi_reviewed} 项）"
            if sum(by_priority.values()):
                done_note += f"，本轮 {sum(by_priority.values())} 项未完成自动复核"
            if sum(project_by_priority.values()) > sum(by_priority.values()):
                done_note += f"（项目另有历史待办 {sum(project_by_priority.values()) - sum(by_priority.values())} 项未改动）"
            if summary.get("result_status") == "partial":
                done_note += "；部分结果，详见构建报告"
            if _prof is not None:
                _prof.status = "completed"
            finish_task_progress(
                task_id, "completed",
                f"一键构建完成（{profile['label']}档{'，' + sc_note if sc_note else ''}）："
                f"{done_note}{cq_note}",
                stats={"project_id": project_id, "pipeline": True, "stages": stages,
                       "depth": depth, "pending_by_priority": by_priority,
                       "project_pending_by_priority": project_by_priority,
                       "need_human": need_human,
                       "project_need_human": project_need_human, **_prof_extra(), **summary})
            profile_stage_end("finalize", status="done", detail="完成")
            if os.getenv("ONTOLOGY_REPORT_CACHE_DIR") and summary.get("result_status") != "partial":
                try:
                    warm_inference_report.apply_async(args=[project_id], expires=300, retry=False)
                except Exception:
                    from app.core.logging import logger as warm_logger
                    warm_logger.warning("推理报告预计算未入队，访问时再计算", exc_info=True)
            return {"status": "completed", "need_human": need_human,
                    "pending_by_priority": by_priority,
                    "project_need_human": project_need_human,
                    "project_pending_by_priority": project_by_priority,
                    "result_status": summary.get("result_status"),
                    "adjudication": adj}
        finally:
            hb_stop.set()  # 停心跳：终态已落，别再刷新主键
            # SIGTERM（revoke terminate）不会走 _PipelineCancelled 分支，但 finally
            # 仍会执行；进度键若停在 cancelling，这里补写 cancelled，避免锁释放后
            # 页面永远卡在「停止中」。
            try:
                cur = get_task_progress(task_id)
                if cur and cur.get("status") == "cancelling":
                    for st in stages:
                        if st["status"] == "running":
                            st["status"] = "cancelled"
                    _sync_stage_times(stages)
                    finish_task_progress(
                        task_id, "cancelled", "已停止（用户取消）",
                        stats={"project_id": project_id, "stages": stages,
                               **_prof_extra()})
            except Exception:  # noqa: BLE001 —— 收尾补写失败不影响进程退出
                pass
            resources.close()
            if db is not None:
                db.close()
            release_pipeline_lock(project_id)  # celery 模式的锁清理（inline 在线程 finally 兜底）
    except _PipelineCancelled:
        # 终态落库前收尾阶段状态：正在跑的阶段快照仍是 running，不改会被
        # 前端渲染成"已停止但格子还在转圈"（2026-11-06 测试2 实测）
        for st in stages:
            if st["status"] == "running":
                st["status"] = "cancelled"
        _sync_stage_times(stages)
        if _prof is not None:
            _prof.status = "cancelled"
        finish_task_progress(task_id, "cancelled", "已取消：重新构建将从被中断的阶段继续",
                             stats={"project_id": project_id, "stages": stages,
                                    **_prof_extra()})
        return {"status": "cancelled"}
    except Exception as e:  # noqa: BLE001
        # 取消优先：子任务可能因 LLM 调用硬超时抛异常返回，但用户已点停止——
        # 此时按取消收场（格子标 cancelled），不得以 failed 覆盖"已停止"终态
        if is_cancelled(task_id):
            for st in stages:
                if st["status"] == "running":
                    st["status"] = "cancelled"
            _sync_stage_times(stages)
            if _prof is not None:
                _prof.status = "cancelled"
            finish_task_progress(task_id, "cancelled", "已停止（用户取消）",
                                 stats={"project_id": project_id, "stages": stages,
                                        **_prof_extra()})
            return {"status": "cancelled"}
        if isinstance(e, _StageFailed):
            # 阶段内已经翻成大白话并带了「XX失败：」前缀，不能再翻一次——
            # _friendly_error 对 429/鉴权等分支只回通用文案，会把阶段名洗掉
            reason = str(e)
        else:
            reason = _friendly_error(e)
            # 阶段间隙抛的异常（如解析批量失败）同样补上当前阶段名：
            # 「解析文档失败：无法连接模型服务…」比裸原因更能定位停在哪一步
            running_key = next((st["key"] for st in stages if st["status"] == "running"), None)
            if running_key:
                reason = f"{_stage_label(running_key)}失败：{reason}"
        for st in stages:
            if st["status"] == "running":
                st["status"] = "failed"
                st["detail"] = reason  # 红格子上直接写人话原因，不用点开猜
        _sync_stage_times(stages)
        if _prof is not None:
            _prof.status = "failed"
            _prof.error = reason
        finish_task_progress(task_id, "failed", reason,
                             stats={"project_id": project_id, "stages": stages,
                                    **_prof_extra()})
        return {"status": "failed", "reason": reason}
    finally:
        summary["peak_rss_mb"] = resources.peak
        summary["stage_resources"] = {st["key"]: {k: st[k] for k in
            ("peak_rss_mb", "worker_peak_mb", "duration_seconds") if k in st} for st in stages}
        # 剖析收尾：无论成功/失败/取消都落一个完整的本地 JSON（含未闭合阶段）
        try:
            # 兜底：BaseException（KeyboardInterrupt/SystemExit 等）或异常退出没走
            # 到状态设置时，不能把文件写成 "running"——按 failed 收口并注明
            _final_status = _prof.status if _prof is not None else "failed"
            if _prof is not None and _final_status == "running":
                _final_status = "failed"
                _prof.error = _prof.error or "pipeline_ended_without_terminal_status"
            _path = finish_pipeline_profile(
                _prof,
                status=_final_status,
                error=(_prof.error if _prof is not None else None),
                extra={
                    "summary": summary,
                    "stage_statuses": {s["key"]: s["status"] for s in stages},
                })
            if _path:
                from app.core.logging import logger as _plog

                _plog.info(f"[pipeline] 耗时剖析已写入 {_path}")
        except Exception as _pe:  # noqa: BLE001 —— 剖析绝不影响任务终态
            try:
                from app.core.logging import logger as _plog

                _plog.warning(f"[pipeline] 耗时剖析收尾失败: {_pe}")
            except Exception:
                pass


def _redis():
    import redis

    from app.services.env_config_service import redis_url

    return redis.Redis.from_url(redis_url(), decode_responses=True,
                                socket_connect_timeout=2)


def _worker_alive() -> bool:
    """extract 队列 worker 存活探测（复用 extract_tasks 实现）。"""
    try:
        from app.tasks.extract_tasks import _extract_worker_alive

        return _extract_worker_alive()
    except Exception:  # noqa: BLE001
        return False


def dispatch_pipeline_run(project_id: int, trigger_user_id: Optional[int] = None,
                          options: Optional[dict] = None) -> dict:
    """派发一键管线（幂等）：已有进行中管线 → 返回其 task_id 不再新起。

    options.schedule_at（ISO 时间串，未来时刻）→ 定时构建：登记 schedule 键 +
    celery eta 派发（inline 模式用 threading.Timer 兜底，进程重启会丢——状态页可见），
    到点才真正抢锁起跑；已登记定时 → 返回 already_scheduled。
    立即构建返回 {"mode", "task_id", "already_running"}。
    """
    from app.core.logging import logger

    options = options or {}
    r = _redis()
    key = _RUNNING_KEY.format(project_id=project_id)
    sched_key = _SCHEDULE_KEY.format(project_id=project_id)

    # 定时构建（2026-11-06 根治）：只登记 Redis schedule 键（fire 时间 + kwargs JSON），
    # 由 beat 每 30s 的 check_scheduled_pipelines 轮询到点触发——
    # 旧实现 eta 派发（redis broker 不持久化，worker 重启即丢）+ threading.Timer 兜底
    # （挂 backend 进程内存，backend 重启即蒸发）都会让定时构建无声失效；
    # 登记表方案在任何进程重启后自愈。
    sched_at_raw = str(options.get("schedule_at") or "").strip()
    if sched_at_raw:
        import datetime as _dt

        fire = _dt.datetime.fromisoformat(sched_at_raw.replace("Z", "+00:00"))
        if fire.tzinfo is None:
            # 无时区输入（datetime-local 表单）按服务器本地时间解释
            fire = fire.replace(tzinfo=_dt.datetime.now().astimezone().tzinfo)
        now_utc = _dt.datetime.now(_dt.timezone.utc)
        if fire <= now_utc:
            return {"mode": "invalid", "task_id": None, "error": "schedule_at 必须是未来时间"}
        existing_sched = r.get(sched_key)
        if existing_sched:
            return {"mode": "scheduled", "task_id": None,
                    "scheduled_at": sched_at_raw, "already_scheduled": True}
        payload = json.dumps({"fire_at": fire.astimezone(_dt.timezone.utc).isoformat(),
                              "trigger_user_id": trigger_user_id,
                              "options": {k: v for k, v in options.items() if k != "schedule_at"}},
                             ensure_ascii=False)
        r.set(sched_key, payload, ex=_SCHEDULE_TTL)
        return {"mode": "scheduled", "task_id": None,
                "scheduled_at": sched_at_raw, "already_scheduled": False}

    existing = r.get(key)
    if existing:
        prog = get_task_progress(existing)
        # 停止中超时（worker 卡死/被 SIGKILL 没执行收尾）→ 强制收尾再放行
        if force_finish_cancel_timeout(project_id, existing, prog):
            prog = None
        # 锁 + 进度新鲜度：worker 崩溃/服务重启留下的 running 进度超过 3 分钟
        # 不再挡新构建，否则项目要等 6h 锁过期或打开状态页才能重新发起
        if prog is not None and _progress_alive(prog):
            return {"mode": "existing", "task_id": existing, "already_running": True}
        # 死任务落终态：页面按最近任务回落时不会继续显示「构建中」
        if prog is not None and prog.get("status") in ("running", "queued"):
            try:
                finish_task_progress(existing, "cancelled", PIPELINE_STALE_MESSAGE)
            except Exception:  # noqa: BLE001
                pass
        r.delete(key)  # 残留锁（worker 崩溃未清理）→ 重新发起

    task_id = f"pipeline-{uuid.uuid4().hex[:12]}"
    locked = r.set(key, task_id, nx=True, ex=_RUNNING_TTL)
    if not locked:
        winner = r.get(key) or ""
        return {"mode": "existing", "task_id": winner, "already_running": True}
    # 手动立即构建取代已登记的定时：清登记，防 beat 到点把项目重复拉起
    # （beat 触发=删键+dispatch 抢锁；运行中能幂等挡住，跑完后到点照样二跑）
    r.delete(sched_key)
    # 登记最近一次构建（status 端点在锁释放后回落查它，失败态刷新页面不丢）
    r.set(_LAST_KEY.format(project_id=project_id), task_id, ex=_LAST_TTL)

    # 预写「已入队」进度：锁存在即进度可查，幂等判定不依赖 worker 已开工
    set_task_progress(task_id, "queued", 0, "管线已入队",
                      {"project_id": project_id, "pipeline": True,
                       "stages": _stages_reset(), "broker_pending": True},
                      queue="extract", status="queued")

    # 登记入队时刻：run_pipeline 一开始据此算「排队/派发等待」（只用于剖析，
    # 不参与幂等/定时判定；下划线键不对外暴露）
    options = dict(options)
    options["_enqueued_at"] = time.time()
    kwargs = {"project_id": project_id, "trigger_user_id": trigger_user_id,
              "options": options}
    if _worker_alive():
        try:
            run_pipeline.apply_async(kwargs=kwargs, task_id=task_id, expires=int(os.getenv("BUILD_QUEUE_TIMEOUT", "3600")))
            return {"mode": "celery", "task_id": task_id, "already_running": False}
        except Exception as e:  # noqa: BLE001 —— 派发失败降级进程内（锁继续沿用）
            logger.warning(f"[pipeline dispatch] Celery 派发失败，降级进程内执行: {e}")

    import threading

    def _worker() -> None:
        try:
            run_pipeline.apply(kwargs=kwargs, task_id=task_id)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[pipeline dispatch] 进程内管线 project={project_id} 失败: {e}")
        finally:
            try:
                _redis().delete(key)
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=_worker, name=f"pipeline-inline-{project_id}",
                     daemon=True).start()
    return {"mode": "inline", "task_id": task_id, "already_running": False}


@celery_app.task(name="app.tasks.pipeline_tasks.warm_inference_report", ignore_result=True)
def warm_inference_report(project_id):
    from app.adapters.retrieval import RetrievalQuery
    from app.infrastructure.database import SessionLocal
    from app.services.inference_report import get_report
    with SessionLocal() as session:
        get_report(session, RetrievalQuery(project_id=project_id, question="项目推理分析"))


@celery_app.task(name="app.tasks.pipeline_tasks.run_scheduled_pipeline",
                 bind=True, max_retries=0)
def run_scheduled_pipeline(self, project_id: int, trigger_user_id: Optional[int] = None,
                           options: Optional[dict] = None) -> dict:
    """定时构建的到点载体（兼容保留：beat 轮询也复用本入口）。"""
    from app.core.logging import logger

    try:
        _redis().delete(_SCHEDULE_KEY.format(project_id=project_id))
    except Exception:  # noqa: BLE001
        pass
    logger.info(f"[pipeline] 定时构建到点 project={project_id}")
    return dispatch_pipeline_run(project_id, trigger_user_id=trigger_user_id,
                                 options=options)


@celery_app.task(name="app.tasks.pipeline_tasks.check_scheduled_pipelines")
def check_scheduled_pipelines() -> dict:
    """beat 每 30s 轮询：扫描定时构建登记表，到点的触发真正执行（重启自愈）。

    登记键值 = JSON{fire_at(UTC ISO), trigger_user_id, options}；到点 → 删键 →
    dispatch（抢锁幂等）。未到点跳过；解析失败/派发失败的键保留到下轮再试
    （SCHEDULE_TTL 兜底过期）。
    """
    import datetime as _dt

    from app.core.logging import logger

    r = _redis()
    fired = []
    try:
        for k in r.scan_iter("pipeline:schedule:*"):
            key = k.decode() if isinstance(k, bytes) else k
            if key.endswith(":task"):
                continue  # 兼容旧 eta 载体键
            raw = r.get(key)
            if not raw:
                continue
            try:
                payload = json.loads(raw)
                fire = _dt.datetime.fromisoformat(str(payload["fire_at"]).replace("Z", "+00:00"))
            except Exception:  # noqa: BLE001 —— 脏数据（旧版纯时间串）按到点处理
                try:
                    fire = _dt.datetime.fromisoformat(raw.decode() if isinstance(raw, bytes) else str(raw))
                    if fire.tzinfo is None:
                        fire = fire.replace(tzinfo=_dt.datetime.now().astimezone().tzinfo)
                    payload = None
                except Exception:  # noqa: BLE001
                    r.delete(key)
                    continue
            if fire > _dt.datetime.now(_dt.timezone.utc):
                continue  # 未到点
            pid_match = key.rsplit(":", 1)[-1]
            try:
                project_id = int(pid_match)
            except ValueError:
                r.delete(key)
                continue
            r.delete(key)  # 先删登记（防重复触发），失败由下轮登记消失兜底
            kwargs = {"project_id": project_id,
                      "trigger_user_id": (payload or {}).get("trigger_user_id"),
                      "options": (payload or {}).get("options") or {}}
            try:
                run_scheduled_pipeline.apply(kwargs=kwargs)
                fired.append(project_id)
                logger.info(f"[pipeline] beat 触发定时构建 project={project_id}")
            except Exception as e:  # noqa: BLE001 —— 派发失败登记已删，日志留痕
                logger.error(f"[pipeline] beat 触发定时构建 project={project_id} 失败: {e}")
    except Exception as e:  # noqa: BLE001 —— redis 抖动下轮再扫
        logger.warning(f"[pipeline] 定时构建扫描失败: {e}")
    return {"fired": fired}


def cancel_scheduled_pipeline(project_id: int) -> bool:
    """取消定时构建（还没开跑的）：清登记键 + revoke eta 任务。返回是否有定时被取消。"""
    r = _redis()
    sched_key = _SCHEDULE_KEY.format(project_id=project_id)
    had = r.get(sched_key) is not None
    if not had:
        return False
    r.delete(sched_key)
    carrier = r.get(sched_key + ":task")
    if carrier:
        r.delete(sched_key + ":task")
        try:
            from app.tasks.celery_app import celery_app

            celery_app.control.revoke(carrier, terminate=False)
        except Exception:  # noqa: BLE001
            pass
    return True


def _parse_schedule_payload(raw) -> Optional[dict]:
    """Redis 定时登记值 → {fire_at(UTC ISO), depth, restart, trigger_user_id}。

    兼容两种历史格式：JSON {fire_at, trigger_user_id, options} 与旧版纯时间串。
    时间统一转成带 +00:00 的 UTC ISO，前端 new Date() 自动转本地展示。
    """
    import datetime as _dt

    txt = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")
    txt = txt.strip()
    if not txt:
        return None
    fire_raw, options, trigger_user_id = txt, {}, None
    try:
        data = json.loads(txt)
        if isinstance(data, dict):
            fire_raw = str(data.get("fire_at") or "").strip() or txt
            options = data.get("options") if isinstance(data.get("options"), dict) else {}
            trigger_user_id = data.get("trigger_user_id")
    except Exception:  # noqa: BLE001 —— 旧版纯时间串
        pass
    fire_iso = fire_raw
    try:
        fire = _dt.datetime.fromisoformat(fire_raw.replace("Z", "+00:00"))
        if fire.tzinfo is None:
            fire = fire.replace(tzinfo=_dt.datetime.now().astimezone().tzinfo)
        fire_iso = fire.astimezone(_dt.timezone.utc).isoformat()
    except Exception:  # noqa: BLE001 —— 解析失败原样返回，前端自行容错
        pass
    return {
        "fire_at": fire_iso,
        "depth": options.get("depth"),
        "restart": bool(options.get("restart")),
        "trigger_user_id": (int(trigger_user_id)
                            if str(trigger_user_id or "").isdigit() else trigger_user_id),
    }


def pipeline_schedule_for(project_id: int) -> Optional[dict]:
    """单个项目的定时登记信息（详情页用）；未登记返回 None。"""
    try:
        return _parse_schedule_payload(
            _redis().get(_SCHEDULE_KEY.format(project_id=project_id)))
    except Exception:  # noqa: BLE001
        return None


def pipeline_scheduled_info() -> dict[int, dict]:
    """批量读取已登记的定时构建（列表页用）：{project_id: schedule_info}。

    已定时的项目通常很少；Redis 抖动时返回空字典，列表退化为不显示时间。
    """
    out: dict[int, dict] = {}
    try:
        r = _redis()
        for key in r.scan_iter(match="pipeline:schedule:*", count=500):
            k = key.decode() if isinstance(key, bytes) else str(key)
            tail = k.rsplit(":", 1)[-1]
            if not tail.isdigit():
                continue  # 跳过 :task 兼容键
            info = _parse_schedule_payload(r.get(k))
            if info:
                out[int(tail)] = info
    except Exception as e:  # noqa: BLE001
        from app.core.logging import logger

        logger.warning(f"[pipeline] 批量读取定时构建信息失败: {e}")
    return out


def pipeline_scheduled_at(project_id: int) -> Optional[str]:
    """已登记的定时构建时间（UTC ISO，未开跑）；无则 None。

    旧实现直接返回 Redis 原始 JSON（整段 payload），现在解析成 fire_at。
    """
    info = pipeline_schedule_for(project_id)
    return info.get("fire_at") if info else None


def pipeline_active_project_ids() -> tuple[set[int], set[int]]:
    """批量读取「构建中」与「已登记定时」的项目 ID（列表状态筛选用）。

    状态存在 Redis（管线锁/定时登记），不能直接写进 SQL WHERE，所以先批量取出
    再转成 id 集合。Redis 抖动时按「没有构建中项目」降级，不影响列表本身。
    """
    running: set[int] = set()
    scheduled: set[int] = set()
    try:
        r = _redis()
        for key in r.scan_iter(match="pipeline:running:*", count=500):
            tail = str(key).rsplit(":", 1)[-1]
            if not tail.isdigit():
                continue
            # 与状态端点同口径：服务重启留下的死锁不能让列表一直显示「构建中」
            tid = r.get(key)
            try:
                prog = get_task_progress(tid) if tid else None
            except Exception:  # noqa: BLE001 —— Redis 抖动：按构建中处理
                prog = None
            if _progress_alive(prog):
                running.add(int(tail))
        for key in r.scan_iter(match="pipeline:schedule:*", count=500):
            # 同前缀还有 {id}:task 的携带键，只取纯数字的那一类
            tail = str(key).rsplit(":", 1)[-1]
            if tail.isdigit():
                scheduled.add(int(tail))
    except Exception as e:  # noqa: BLE001 —— 状态筛选降级，不影响列表
        logger.warning(f"[pipeline] 批量读取构建状态失败: {e}")
    return running, scheduled


def pipeline_running_task_id(project_id: int) -> Optional[str]:
    """当前（或最近 6h 内）管线的 task_id；锁过期/不存在返回 None。"""
    try:
        return _redis().get(_RUNNING_KEY.format(project_id=project_id))
    except Exception:  # noqa: BLE001
        return None


def reconcile_pipeline_locks(stale_seconds: int = PIPELINE_STALE_SECONDS) -> dict:
    """服务启动自检：核对运行锁与 Celery 实际在跑的任务，立刻收尾死锁。

    服务重启（compose 重建 backend/worker）后，被杀掉的任务不会再写心跳，
    但 Redis 锁仍在——只靠 3 分钟看门狗会让页面持续显示「构建中」。这里
    在启动阶段查询 Celery 的 active/reserved/scheduled：

    - worker 在线且任务在其中 → 仍在跑，保留锁
    - worker 在线但任务不在任何队列 → 死锁，标 cancelled + 释放
    - worker 全不在线 → 无法判断是否会被重新投递，只清理心跳已超时的
    """
    from app.tasks.celery_app import celery_app

    r = _redis()
    guard = "pipeline:reconcile:guard"
    try:
        if not r.set(guard, "1", nx=True, ex=90):
            return {"skipped": "another_instance"}
    except Exception:  # noqa: BLE001 —— 守卫失败不阻断自检
        pass
    try:
        insp = celery_app.control.inspect(timeout=2.0)
        active = insp.active() or {}
        reserved = insp.reserved() or {}
        scheduled = insp.scheduled() or {}
        workers = len(set(active) | set(reserved) | set(scheduled))
        live: set[str] = set()
        for mapping in (active, reserved):
            for tasks in mapping.values():
                for t in tasks or []:
                    tid = t.get("id") if isinstance(t, dict) else None
                    if tid:
                        live.add(str(tid))
        for tasks in scheduled.values():
            for t in tasks or []:
                if not isinstance(t, dict):
                    continue
                tid = (t.get("request") or {}).get("id") or t.get("id")
                if tid:
                    live.add(str(tid))

        released: list[int] = []
        kept: list[int] = []
        unknown: list[int] = []
        now = int(time.time())
        for key in list(r.scan_iter("pipeline:running:*")):
            tail = str(key).rsplit(":", 1)[-1]
            if not tail.isdigit():
                continue
            pid = int(tail)
            tid = r.get(key)
            prog = get_task_progress(tid) if tid else None
            status = (prog or {}).get("status")
            if status in ("completed", "failed", "cancelled"):
                r.delete(key)
                released.append(pid)
                continue
            if tid and str(tid) in live:
                kept.append(pid)
                continue
            # 启动竞态保护（2026-12-02 实测）：刚派发的任务可能还没被 worker 取走
            # （active/reserved 都看不到），按"死锁"清理会把新任务误杀（页面显示
            # "服务重启后任务未恢复"）。最近 60s 内仍有进度的先放过，交给 3 分钟
            # 看门狗；进度键缺失也先不杀（锁 6h 会自然过期）。
            if prog is None:
                unknown.append(pid)
                continue
            if now - int(prog.get("updated_at") or 0) <= 60:
                unknown.append(pid)
                continue
            if workers == 0:
                idle = now - int((prog or {}).get("updated_at") or 0)
                if idle <= stale_seconds:
                    unknown.append(pid)  # 刚重启、worker 未上线：交给看门狗
                    continue
            # worker 在线但任务不在任何队列（或心跳已超时）→ 死锁
            if tid and status in ("running", "queued"):
                try:
                    finish_task_progress(
                        tid, "cancelled", "构建已中断：服务重启后任务未恢复（启动自检已清理）")
                except Exception:  # noqa: BLE001
                    pass
            r.delete(key)
            released.append(pid)
        return {"workers": workers, "released": released, "kept": kept,
                "unknown": unknown}
    finally:
        try:
            r.delete(guard)
        except Exception:  # noqa: BLE001
            pass


def mark_pipeline_cancelling(task_id: str, prog: Optional[dict] = None) -> None:
    """停止请求落「停止中」：保留运行锁，等 worker 自查取消/被 revoke 后收尾。

    不立即释放锁，避免前端刚显示已停止、用户马上重新构建，老任务仍在写产物
    造成新旧任务并发（2026-11-18 讨论）。超时兜底见 force_finish_cancel_timeout。
    """
    # 以 Redis 最新值为准（端点读快照到这里的几毫秒里 worker 可能已经收尾）：
    # 已落终态就不能再被「停止中」盖回去，否则项目会卡在停止中直到超时兜底
    cur = get_task_progress(task_id) or prog or {}
    if cur.get("status") in ("completed", "failed", "cancelled"):
        return
    set_task_progress(task_id, cur.get("stage") or "",
                      int(cur.get("percent") or 0),
                      "正在停止（等待任务退出）…",
                      stats=dict(cur.get("stats") or {}),
                      queue=cur.get("queue") or "", status="cancelling")
    try:
        if not _redis().get(_CANCEL_KEY.format(task_id=task_id)):
            _redis().set(_CANCEL_KEY.format(task_id=task_id),
                         str(int(time.time())), ex=300)
    except Exception:  # noqa: BLE001 —— 取消时间戳失败不影响取消键
        pass


def _cancel_requested_at(task_id: str) -> int:
    try:
        return int(_redis().get(_CANCEL_KEY.format(task_id=task_id)) or 0)
    except Exception:  # noqa: BLE001
        return 0


def force_finish_cancel_timeout(project_id: int, task_id: str,
                                prog: Optional[dict] = None) -> bool:
    """停止中超过阈值仍未退出 → 强制标已停止并释放锁（worker 卡死兜底）。"""
    p = prog or get_task_progress(task_id) or {}
    if p.get("status") != "cancelling":
        return False
    started = _cancel_requested_at(task_id)
    if started and time.time() - started <= PIPELINE_CANCEL_TIMEOUT_SECONDS:
        return False
    stats = dict(p.get("stats") or {})
    # 2026-12-03：强制收尾时 worker 不会再回来改阶段快照；不把 running 改成
    # cancelled，前端会一直显示「角色识别 进行中」的转圈（用户实测）。
    _stages = stats.get("stages") or []
    for _st in _stages:
        if isinstance(_st, dict) and _st.get("status") == "running":
            _st["status"] = "cancelled"
    try:
        _sync_stage_times(_stages)
    except Exception:  # noqa: BLE001 —— 时间戳补写失败不影响终态
        pass
    stats["stages"] = _stages
    finish_task_progress(task_id, "cancelled",
                         "已停止（强制收尾：任务未在超时内退出）",
                         stats=stats)
    release_pipeline_lock(project_id)
    try:
        _redis().delete(_CANCEL_KEY.format(task_id=task_id))
    except Exception:  # noqa: BLE001
        pass
    return True


def _progress_alive(prog: Optional[dict],
                    stale_seconds: int = PIPELINE_STALE_SECONDS) -> bool:
    """进度键是否代表还活着的任务（心跳 60s，默认 180s 容错）。

    缺失（刚入队尚未写 / 24h 后过期）按存活处理；终态或连续 3 次心跳没更新
    视为死亡——服务重启/worker 掉线后不能继续把项目显示成「构建中」。
    """
    if not prog:
        return True
    if prog.get("status") in ("completed", "failed", "cancelled"):
        return False
    if prog.get("status") == "queued" and (prog.get("stats") or {}).get("broker_pending"):
        stale_seconds = max(stale_seconds, int(os.getenv("BUILD_QUEUE_TIMEOUT", "3600")))
    return int(time.time()) - int(prog.get("updated_at") or 0) <= stale_seconds


def pipeline_build_active(project_id: int,
                          stale_seconds: int = PIPELINE_STALE_SECONDS,
                          *, allow_stopping: bool = False) -> bool:
    """项目是否正在构建（文档上传/删除的互斥判定）。

    运行锁 + 进度新鲜度双重判定：只看锁会在 worker 崩溃后把项目误锁 6 小时，
    文档接口被无辜拒绝；进度 3 分钟不更新与状态端点的看门狗同口径，视为死任务。
    进度键缺失（24h 后过期）时保守按构建中处理——锁最长 6h，状态页/锁过期会清理。

    allow_stopping：状态为「停止中(cancelling)」时按"不再活跃"处理。用户点过停止后
    老任务只剩收尾，新增文档写入不会与被取消的产物竞争；上传接口据此放行，
    删除/清空仍走默认（保守拒绝）。
    """
    tid = pipeline_running_task_id(project_id)
    if not tid:
        return False
    try:
        prog = get_task_progress(tid)
    except Exception:  # noqa: BLE001 —— Redis 抖动：保守拒绝
        return True
    if prog and prog.get("status") == "cancelling":
        started = _cancel_requested_at(tid)
        if started and time.time() - started > PIPELINE_CANCEL_TIMEOUT_SECONDS:
            return False
        if allow_stopping:
            return False
    return _progress_alive(prog, stale_seconds)


def pipeline_last_task_id(project_id: int) -> Optional[str]:
    """最近一次发起的管线 task_id（7d）；无登记返回 None。"""
    try:
        return _redis().get(_LAST_KEY.format(project_id=project_id))
    except Exception:  # noqa: BLE001
        return None


def release_pipeline_lock(project_id: int) -> None:
    try:
        _redis().delete(_RUNNING_KEY.format(project_id=project_id))
    except Exception:  # noqa: BLE001
        pass


__all__ = ["STAGE_DEFS", "DEPTH_PROFILES", "build_sub_steps", "build_stage_subs",
           "display_sub_percent", "run_pipeline", "dispatch_pipeline_run",
           "run_scheduled_pipeline", "cancel_scheduled_pipeline",
           "pipeline_scheduled_at", "pipeline_schedule_for", "pipeline_scheduled_info",
           "pipeline_running_task_id", "pipeline_build_active",
           "mark_pipeline_cancelling", "force_finish_cancel_timeout",
           "reconcile_pipeline_locks",
           "release_pipeline_lock", "pipeline_active_project_ids"]
