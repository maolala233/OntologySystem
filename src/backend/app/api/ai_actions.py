# app/api/ai_actions.py - R30「AI 处理记录」（非专家模式）
# 构建结束后把所有自动决策（合并/更新/移除/关闭提醒）整理成用户能看懂的处理记录。
# 不展示审核项原始 payload、相似度、聚类层等实现细节；只给 结论 + 判断 + 影响。
from __future__ import annotations

import json
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, require_project_role
from app.infrastructure.database import Project, ReviewItem, User, get_db

router = APIRouter(prefix="/api/projects/{project_id}", tags=["ai-actions"])

_KIND_LABEL = {
    "merge": "合并叫法",
    "schema": "框架调整",
    "rule": "补充规则",
    "conflict": "统一数据",
}

_CLOSE_TYPES = {
    "low_confidence_entity", "low_confidence_relation", "missing_evidence",
    "mapping_issue", "schema_match_suggestion", "cq_suggestion",
}


def _clip(v: object, n: int = 80) -> str:
    s = str(v or "").strip().replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def _cluster_labels(payload: dict) -> tuple[str, list[str]]:
    cluster = payload.get("cluster") or {}
    canonical = str(cluster.get("canonical_label") or payload.get("label") or "").strip()
    members = [str(x).strip() for x in (cluster.get("member_labels") or []) if str(x).strip()]
    aliases = [m for m in members if m != canonical]
    return canonical, aliases


def _merge_action(row: ReviewItem) -> Optional[dict]:
    payload = row.payload or {}
    canonical, aliases = _cluster_labels(payload)
    if not canonical and not aliases:
        return None
    if (row.result_ref or {}).get("auto_rule") == "stale_merge":
        return None  # 行表重建导致的过期合并：不当作一次用户可感知的处理
    cluster = payload.get("cluster") or {}
    layer = str(payload.get("layer") or cluster.get("layer") or "")
    try:
        sim = float(cluster.get("similarity") or payload.get("similarity") or 0)
    except (TypeError, ValueError):
        sim = 0.0
    # "影响较大"：拼音/跨类、或相似度落在复核区间——AI 仍处理，但记录要突出
    high = layer in ("pinyin", "crossclass") or (0 < sim < 0.85)
    same_label = not aliases and bool(canonical)
    if row.status == "rejected":
        if same_label:
            title = "判断为不同对象，保持分开"
            detail = f"「{canonical}」出现多次，同名但指向不同记录"
            mc = payload.get("member_classes")
            if isinstance(mc, list) and mc:
                classes = [f"{x.get('label')}（{x.get('class')}）" for x in mc
                           if isinstance(x, dict) and x.get("class")]
                if len({str(x.get('class')) for x in mc if isinstance(x, dict)}) > 1:
                    detail += "；分属：" + " / ".join(dict.fromkeys(classes))
        else:
            title = "判断为不同对象，保持分开"
            detail = "、".join([canonical] + aliases) if aliases else canonical
        impact = "没有合并"
    else:
        if same_label:
            title = "合并了同名重复记录"
            detail = f"「{canonical}」出现多次 → 合并为一条"
        else:
            title = "合并了重复叫法"
            detail = (f"{'、'.join(aliases)} → {canonical}" if aliases else canonical)
        count = max(1, len(aliases))
        impact = f"{count} 个重复对象合并"
    return {"kind": "merge", "lane": "high" if high else "normal",
            "title": title, "detail": _clip(detail, 120), "impact": impact,
            "step_key": "merge"}


def _schema_action(row: ReviewItem) -> Optional[dict]:
    payload = row.payload or {}
    change = str(payload.get("change") or "")
    label = str(payload.get("label") or "")
    kind = str(payload.get("kind") or "class")
    noun = "类" if kind == "class" else "关系"
    approved = row.status in ("approved", "edited")
    if change == "remove":
        if approved:
            return {"kind": "schema", "lane": "high",
                    "title": f"移除了{noun}「{label}」",
                    "detail": "支撑它的文档已删除，相关关系一并清理",
                    "impact": "框架已更新", "step_key": "write"}
        return {"kind": "schema", "lane": "high",
                "title": f"保留了{noun}「{label}」",
                "detail": "删除依据不足，维持现有框架",
                "impact": "没有变化", "step_key": "write"}
    if change == "definition":
        if approved:
            before, after = _clip(payload.get("before"), 60), _clip(payload.get("after"), 60)
            return {"kind": "schema", "lane": "high",
                    "title": f"更新了「{label}」的定义",
                    "detail": f"{before} → {after}" if before or after else "采用资料里的新定义",
                    "impact": "引用该定义的地方同步更新", "step_key": "write"}
        return {"kind": "schema", "lane": "high",
                "title": f"保留了「{label}」的原有定义",
                "detail": "新资料里的说法与已确认框架不一致，保留现有版本",
                "impact": "没有变化", "step_key": "write"}
    if change == "parent":
        if approved:
            return {"kind": "schema", "lane": "high",
                    "title": f"调整了「{label}」的上级分类",
                    "detail": f"{_clip(payload.get('before'), 40)} → {_clip(payload.get('after'), 40)}",
                    "impact": "层级结构已更新", "step_key": "write"}
        return {"kind": "schema", "lane": "high",
                "title": f"保留了「{label}」现有的上级分类",
                "detail": "与已确认框架不一致，维持原层级",
                "impact": "没有变化", "step_key": "write"}
    if change == "endpoints":
        if approved:
            return {"kind": "schema", "lane": "high",
                    "title": f"调整了关系「{label}」的起止对象",
                    "detail": "按新资料更新了关系两端",
                    "impact": "相关数据关联已更新", "step_key": "write"}
        return {"kind": "schema", "lane": "high",
                "title": f"保留了关系「{label}」现有的起止对象",
                "detail": "与已确认框架不一致，维持原关系",
                "impact": "没有变化", "step_key": "write"}
    return None


def _conflict_detail(payload: dict) -> str:
    """冲突审核项 → 用户能看懂的具体冲突（优先用调查指引第一句/冲突值原文）。"""
    raw_values = [str(v).strip() for v in (payload.get("conflicting_values") or [])
                  if str(v).strip()]
    if raw_values:
        base = "；".join(raw_values[:4])
        if not any(k in base for k in ("谓词", "类「", "实体「")):
            srcs0 = payload.get("sources") or []
            label0 = ""
            if srcs0 and isinstance(srcs0[0], dict):
                label0 = str(srcs0[0].get("label") or "")
            if label0:
                base = f"对象「{label0}」：{base}"
            field0 = str(payload.get("property_name") or "").strip()
            if field0 and field0 not in base:
                base = f"「{field0}」：{base}"
        return base[:200]
    guide = payload.get("guide") or {}
    guide_steps = guide.get("steps") if isinstance(guide, dict) else None
    if isinstance(guide_steps, list):
        first = str(guide_steps[0] or "").strip() if guide_steps else ""
        if len(first) >= 8:
            return first[:200]
    srcs = payload.get("sources") or []
    labels: list[str] = []
    classes: list[str] = []
    for s in srcs[:6]:
        if isinstance(s, dict):
            if s.get("label"):
                labels.append(str(s["label"]))
            if s.get("class"):
                classes.append(str(s["class"]))
    field = str(payload.get("property_name") or "").strip()
    parts: list[str] = []
    if labels:
        parts.append("对象「" + labels[0] + "」")
    if classes:
        parts.append("涉及类型：" + " / ".join(dict.fromkeys(classes)))
    if field:
        parts.append(f"字段「{field}」")
    return "；".join(parts) or "资料里的说法不一致，已按多数说法统一"


def _simple_action(row: ReviewItem) -> Optional[dict]:
    payload = row.payload or {}
    if row.item_type == "axiom_suggestion":
        kind = str(payload.get("kind") or "")
        summary = str(payload.get("summary") or "").strip()
        classes = [str(x) for x in (payload.get("classes") or []) if x]
        preds = [str(x) for x in (payload.get("predicates") or []) if x]
        if kind == "subclass_of" and len(classes) >= 2:
            return {"kind": "rule", "lane": "normal", "title": "整理了分类层级",
                    "detail": summary or f"「{classes[0]}」归到「{classes[1]}」下",
                    "impact": "层级已更新", "step_key": "scan"}
        if kind == "functional" and preds:
            return {"kind": "rule", "lane": "normal", "title": "补充了唯一性规则",
                    "detail": summary or f"「{preds[0]}」只会有一个值", "impact": "已加入规则清单",
                    "step_key": "scan"}
        if kind == "inverse_of" and len(preds) >= 2:
            return {"kind": "rule", "lane": "normal", "title": "补充了互反关系",
                    "detail": summary or f"「{preds[0]}」和「{preds[1]}」互为反向", "impact": "已加入规则清单",
                    "step_key": "scan"}
        if kind in ("disjoint_with", "equivalent_classes") and len(classes) >= 2:
            return {"kind": "rule", "lane": "normal",
                    "title": "区分了两个类" if kind == "disjoint_with" else "确认了两个类等价",
                    "detail": summary or f"「{classes[0]}」与「{classes[1]}」",
                    "impact": "已加入规则清单", "step_key": "scan"}
        title_by_kind = {
            "inverse_functional": "补充了反函数规则",
            "transitive": "补充了传递规则",
            "symmetric": "补充了对称规则",
            "cardinality": "补充了数量约束",
            "domain_fix": "修正了关系主体范围",
            "range_fix": "修正了关系客体范围",
        }
        raw_detail = (summary or payload.get("statement") or payload.get("quote")
                      or payload.get("label") or (preds[0] if preds else ""))
        detail = _clip(raw_detail, 100)
        return {"kind": "rule", "lane": "normal",
                "title": title_by_kind.get(kind, "补充了业务规则"),
                "detail": detail or "按资料补充了一条业务约束", "impact": "已加入规则清单",
                "step_key": "scan"}
    if row.item_type in ("conflict_value", "conflict_relationship", "conflict_type"):
        return {"kind": "conflict", "lane": "normal", "title": "统一了不一致的数据",
                "detail": _conflict_detail(payload), "impact": "相关数据已对齐",
                "step_key": "materialize"}
    return None


def _build_started_at(proj: Project):
    """最近一次构建的开始时间（取阶段 started_at 最小值），用于只展示本轮处理。"""
    import datetime as _dt

    bp = proj.build_progress if isinstance(proj.build_progress, dict) else {}
    vals: list[_dt.datetime] = []
    for st in bp.get("stages") or []:
        raw = st.get("started_at") if isinstance(st, dict) else None
        if not raw:
            continue
        try:
            dt = _dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except Exception:  # noqa: BLE001
            continue
        if dt.tzinfo is not None:
            dt = dt.astimezone(_dt.timezone.utc).replace(tzinfo=None)
        vals.append(dt)
    return min(vals) if vals else None


def _current_pipeline_task_id(proj: Project) -> str | None:
    """当前/最近一次管线 task_id。

    build_progress 快照只在构建结束时写，构建进行中点开小步明细拿不到当前
    task_id；这里扫 progress 键按 project_id + 更新时间找最新一份。
    """
    bp = proj.build_progress if isinstance(proj.build_progress, dict) else {}
    fallback = bp.get("task_id")
    try:
        from app.services.env_config_service import get_redis_client

        r = get_redis_client(decode_responses=True)
        best: tuple[int, str] | None = None
        for key in r.scan_iter("progress:pipeline-*", count=200):
            raw = r.get(key)
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except Exception:  # noqa: BLE001
                continue
            stats = data.get("stats") or {}
            if int(stats.get("project_id") or 0) != int(proj.id) or not stats.get("pipeline"):
                continue
            upd = int(data.get("updated_at") or 0)
            if best is None or upd > best[0]:
                best = (upd, str(key).split("progress:", 1)[-1])
        if best is not None:
            return best[1]
    except Exception:  # noqa: BLE001 —— 读不到退回快照 task_id
        pass
    return fallback


@router.get("/ai-actions")
def list_ai_actions(project_id: int,
                    limit: int = Query(80, ge=1, le=300),
                    current_user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    """最近一次自动处理记录（只读）：摘要 + 可读条目 + 关闭提醒计数。

    只取系统自动决策（decided_by 为空）；人工裁决不进这里，避免把"用户自己做的"
    算成"AI 处理"。历史积压 pending 在下一轮构建会被自动决策，不会出现在此。
    """
    require_project_role(project_id, "viewer", current_user, db)
    # 只为了取 build_progress（本轮构建起点）；不要读整行 Project——
    # 大项目 graph_data 可达数十 MB（项目 409 实测该接口 1.0s+）。
    from types import SimpleNamespace

    bp_row = (db.query(Project.build_progress)
              .filter(Project.id == project_id).first())
    if bp_row is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="项目不存在")
    proj = SimpleNamespace(build_progress=bp_row[0])
    rows = (db.query(ReviewItem)
            .filter(ReviewItem.project_id == project_id,
                    ReviewItem.decided_by.is_(None),
                    ReviewItem.status.in_(("approved", "edited", "rejected")))
            .order_by(ReviewItem.id.desc())
            .limit(600)
            .all())
    items: list[dict] = []
    closed = 0
    by_kind: dict[str, int] = {}
    total_actions = 0
    high_actions = 0
    schema_removals: list[tuple[str, str]] = []
    merge_kept: list[str] = []
    cutoff = _build_started_at(proj)
    for row in rows:
        # 只看本轮构建之后的决策：避免把上一轮"补充规则"的旧记录也算进本次摘要，
        # 导致环形进度旁的数字与 adjudicate 阶段的"自动处理 N 项"对不上。
        decided = row.decided_at or row.created_at
        if cutoff is not None and decided is not None and decided < cutoff:
            continue
        if row.item_type in _CLOSE_TYPES:
            closed += 1
            continue
        if row.item_type == "entity_merge":
            # 「判断为不同对象」通常一批十几条：聚合成一张卡（明细在小步浮窗里逐条看）
            if row.status == "rejected":
                canonical, aliases = _cluster_labels(row.payload or {})
                if (row.result_ref or {}).get("auto_rule") == "stale_merge":
                    continue
                if canonical or aliases:
                    merge_kept.append(" / ".join([canonical] + aliases) if aliases else canonical)
                    continue
            item = _merge_action(row)
        elif row.item_type == "schema_change":
            payload = row.payload or {}
            # 同一轮删档通常一次移除一批元素：聚合为一张卡，避免浮窗被 10 条同类刷屏
            if (str(payload.get("change") or "") == "remove"
                    and row.status in ("approved", "edited")):
                schema_removals.append((str(payload.get("kind") or "class"),
                                        str(payload.get("label") or "")))
                continue
            item = _schema_action(row)
        else:
            item = _simple_action(row)
        if not item:
            continue
        item.update({
            "id": row.id,
            "status": row.status,
            "at": row.decided_at.isoformat() if row.decided_at else None,
            "auto_rule": (row.result_ref or {}).get("auto_rule"),
        })
        items.append(item)
        total_actions += 1
        if item["lane"] == "high":
            high_actions += 1
        by_kind[item["kind"]] = by_kind.get(item["kind"], 0) + 1
        if len(items) >= limit:
            break
    if schema_removals:
        n = len(schema_removals)
        shown = "、".join(f"{('类' if k == 'class' else '关系')}「{l}」"
                          for k, l in schema_removals[:5])
        more = f" 等 {n} 个" if n > 5 else ""
        items.insert(0, {
            "id": 0,
            "kind": "schema",
            "lane": "high",
            "title": f"移除了 {n} 个失效元素",
            "detail": f"{shown}{more}",
            "impact": "仅由已删除文档支撑，相关关系一并清理",
            "count": n, "step_key": "write",
            "status": "approved",
            "at": None,
            "auto_rule": None,
        })
        total_actions += n
        high_actions += n
        by_kind["schema"] = by_kind.get("schema", 0) + n
    if merge_kept:
        n = len(merge_kept)
        shown = "；".join(_clip(x, 60) for x in merge_kept[:3])
        more = f" 等 {n} 组" if n > 3 else ""
        items.insert(0, {
            "id": 0,
            "kind": "merge",
            "lane": "normal",
            "title": f"确认了 {n} 组相似叫法不是同一对象",
            "detail": f"{shown}{more}",
            "impact": "保持各自独立，没有合并",
            "count": n, "step_key": "merge",
            "status": "rejected",
            "at": None,
            "auto_rule": None,
        })
        total_actions += n
        by_kind["merge"] = by_kind.get("merge", 0) + n
    high = high_actions
    return {
        "summary": {
            "total": total_actions + closed,
            "high_impact": high,
            "by_kind": by_kind,
            "closed_alerts": closed,
            "labels": {k: _KIND_LABEL.get(k, k) for k in by_kind},
        },
        "items": items,
    }


@router.get("/build-details")
def build_step_details(project_id: int, stage: str, step: str,
                       limit: int = Query(200, ge=1, le=500),
                       current_user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    """小步数字的明细（点「检查了 104 个对象的叫法 / 发现 4 处矛盾」看具体内容）。

    全部确定性读取当前项目数据；不做 LLM 调用。找不到返回空列表，前端显示"暂无明细"。
    """
    from app.infrastructure.database import (
        CompetencyQuestion, CqEvaluation, DataRule, Entity, OntologyRule, Relation,
        UploadedDocument,
    )

    require_project_role(project_id, "viewer", current_user, db)
    proj = db.query(Project).filter(Project.id == project_id).first()
    if proj is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="项目不存在")
    gd = proj.graph_data if isinstance(proj.graph_data, dict) else {}
    schema = gd.get("schema") if isinstance(gd.get("schema"), dict) else {}
    title = "明细"
    items: list[dict] = []
    total = 0
    cutoff = _build_started_at(proj)

    def push(t: str, d: str = "", *, badge: str | None = None,
             table: dict | None = None, section: str | None = None):
        item = {"title": str(t)[:240], "detail": str(d)[:700]}
        if badge:
            item["badge"] = str(badge)[:24]
        if section:
            item["section"] = str(section)[:24]
        if table and isinstance(table.get("columns"), list) and isinstance(table.get("rows"), list):
            item["table"] = {
                "columns": [str(x)[:40] for x in table["columns"][:8]],
                "rows": [[str(c)[:180] for c in row[:8]] for row in table["rows"][:60]],
            }
        items.append(item)

    if stage == "parse" and step == "inspect":
        decisions: list[dict] = []
        try:
            from app.tasks.pipeline_tasks import get_task_progress

            task_id = _current_pipeline_task_id(proj)
            sub = get_task_progress(f"{task_id}:parse") if task_id else {}
            decisions = ((sub or {}).get("stats") or {}).get("parse_decisions") or []
        except Exception:  # noqa: BLE001
            decisions = []
        title = "每份资料的处理方式"
        if decisions:
            total = len(decisions)
            _badge = {"reuse": "已复用", "reused": "已复用",
                      "resync_vectors": "补写向量", "resynced": "已补向量",
                      "reparse": "重新解析", "parsed": "已重新解析",
                      "failed": "解析失败"}
            for dec in decisions[:limit]:
                action = str(dec.get("action") or "")
                status = str(dec.get("status") or action)
                badge = _badge.get(status) or _badge.get(action) or "已处理"
                detail = str(dec.get("reason") or "")
                extra = []
                if dec.get("chunks") is not None:
                    extra.append(f"生成 {dec.get('chunks')} 个切片")
                if dec.get("vectors") is not None:
                    extra.append(f"补写 {dec.get('vectors')} 条向量")
                if dec.get("error"):
                    extra.append(f"失败原因：{dec['error']}")
                if extra:
                    detail = (detail + "；" if detail else "") + "；".join(extra)
                push(str(dec.get("filename") or "资料"), detail, badge=badge)
        else:
            docs = (db.query(UploadedDocument)
                    .filter(UploadedDocument.project_id == project_id,
                            UploadedDocument.deleted_at.is_(None)).all())
            total = len(docs)
            _status_badge = {"parsed": "已解析", "parsing": "解析中",
                             "uploaded": "待解析", "failed": "解析失败"}
            for d in docs[:limit]:
                push(d.filename,
                     f"{len(d.chunks or [])} 段 · {d.parse_status}",
                     badge=_status_badge.get(d.parse_status, d.parse_status))
    elif stage == "schema" and step == "extract":
        classes = [c for c in (schema.get("classes") or []) if isinstance(c, dict)]
        ops = [o for o in (schema.get("object_properties") or []) if isinstance(o, dict)]
        total = len(classes) + len(ops)
        title = "认出的业务对象与关系"
        for c in classes[:limit]:
            props = [p for p in (c.get("properties") or []) if isinstance(p, dict)]
            tbl = None
            if props:
                rows = []
                for p in props[:20]:
                    enum = "、".join(str(x) for x in (p.get("enum_values") or [])[:6])
                    desc = str(p.get("description") or "")
                    if enum:
                        desc = (desc + "；" if desc else "") + f"可选值：{enum}"
                    rows.append([str(p.get("name") or ""),
                                 str(p.get("data_type") or "string"), desc])
                tbl = {"columns": ["属性名", "数据类型", "说明"], "rows": rows}
            push(f"对象：{c.get('label')}", str(c.get("definition") or "")[:160],
                 badge="对象", table=tbl)
        for o in ops[:max(0, limit - len(classes))]:
            push(f"关系：{o.get('label')}", f"{o.get('domain') or '—'} → {o.get('range') or '—'}",
                 badge="关系")
    elif stage == "schema" and step == "structure":
        maps = [m for m in (schema.get("structure_maps") or []) if isinstance(m, dict)]
        total = len(maps)
        title = "识别出的数据表"
        for m in maps[:limit]:
            cols = [c for c in (m.get("columns") or []) if isinstance(c, dict)]
            subject = str(m.get("subject_class") or m.get("subject") or "记录")
            rel_n = sum(1 for c in cols if c.get("kind") == "relation")
            attr_n = len(cols) - rel_n
            rows = []
            for c in cols[:24]:
                col = str(c.get("column") or "")
                if c.get("kind") == "relation":
                    rows.append([col, f"关联到「{c.get('target_class') or '—'}」"
                                       f"（关系：{c.get('predicate') or '关联'}）"])
                else:
                    mapped = str(c.get("attribute_name") or col)
                    rows.append([col, ("作为属性直接使用" if mapped == col
                                       else f"作为属性「{mapped}」")])
            # 不再用“签名=所有列名拼接”当标题（又长又看不懂），直接说清这张表描述什么
            key_col = str(m.get("key_column") or "")
            push(f"「{subject}」数据表",
                 f"这张表每一行是一条「{subject}」记录，共 {len(cols)} 列："
                 f"{attr_n} 列作为属性"
                 + (f"、{rel_n} 列映射为关系" if rel_n else "")
                 + (f"；第一列「{key_col}」用作识别这行记录的名称" if key_col else ""),
                 badge="数据表",
                 table=({"columns": ["表头列名", "整理结果"], "rows": rows[:20]}
                        if rows else None))
    elif stage == "schema" and step == "stitch":
        # 缝合分两种：同一份资料不同切片/段落之间的「跨段落关系」，
        # 以及同一对象在多份资料中出现。单文档项目只有前者，不能叫「跨资料」。
        from app.infrastructure.database import ProvenanceRecord

        ops = [o for o in (schema.get("object_properties") or []) if isinstance(o, dict)]
        class_names = {str(c.get("label")) for c in (schema.get("classes") or [])
                       if isinstance(c, dict)}
        # 只看两端都是类的真关系：表格列伪关系会出现 domain/range 为空的行，别混进明细
        ops = [o for o in ops
               if str(o.get("domain") or "") in class_names
               and str(o.get("range") or "") in class_names]
        stitched = [o for o in ops if o.get("_stitched")]
        if not stitched:
            # 旧构建没有 _stitched 标记：退化为带切片锚点/证据的类间关系
            stitched = [o for o in ops
                        if str(o.get("evidence") or "").strip()
                        and (o.get("_source_chunk_index") is not None
                             or o.get("source_chunk_no") is not None)]
        for o in stitched[:limit]:
            chunk = o.get("_source_chunk_index")
            if chunk is None:
                chunk = o.get("source_chunk_no")
            section = (f"来源：第 {int(chunk) + 1} 段" if chunk is not None
                       else "来源：跨切片缝合")
            push(f"{o.get('domain') or '?'} —[{o.get('label') or '?'}]→ {o.get('range') or '?'}",
                 str(o.get("evidence") or "").strip().replace("\n", " ")[:300]
                 or f"由跨段落缝合补上，置信度 {o.get('confidence', '—')}",
                 badge="跨段落", section=section)

        provs = (db.query(ProvenanceRecord)
                 .filter(ProvenanceRecord.project_id == project_id,
                         ProvenanceRecord.target_type == "entity")
                 .all())
        by_entity: dict[int, list] = {}
        for p in provs:
            by_entity.setdefault(int(p.target_id), []).append(p)
        doc_names = {int(d.id): d.filename for d in
                     db.query(UploadedDocument.id, UploadedDocument.filename)
                     .filter(UploadedDocument.project_id == project_id).all()}
        multi = []
        for eid, rows in by_entity.items():
            docs = {int(x.source_document_id) for x in rows if x.source_document_id}
            if len(docs) >= 2:
                multi.append((eid, rows, docs))
        ents = {int(e.id): e for e in (db.query(Entity)
                .filter(Entity.id.in_([x[0] for x in multi[:limit]] or [-1])).all())}
        for eid, rows, docs in multi[:limit]:
            e = ents.get(eid)
            label = e.label if e is not None else f"实体 {eid}"
            seen: set[tuple] = set()
            tbl_rows = []
            for r in rows:
                key = (int(r.source_document_id or 0), int(r.chunk_index or 0))
                if key in seen:
                    continue
                seen.add(key)
                ev = str(r.evidence_text or "").strip().replace("\n", " ")
                tbl_rows.append([doc_names.get(int(r.source_document_id or 0), "资料"),
                                 f"第 {int(r.chunk_index or 0) + 1} 段",
                                 ev[:120]])
            push(label, f"在 {len(docs)} 份资料中出现，按名称/属性归并为同一对象",
                 badge="跨资料", section="提及该对象的资料",
                 table={"columns": ["资料", "位置", "证据原文"], "rows": tbl_rows[:12]})

        total = len(stitched) + len(multi)
        if stitched and multi:
            title = "补全的跨段落关系与跨资料对象"
        elif stitched:
            title = "补全的跨段落关系"
        else:
            title = "在多份资料中出现的同一对象"
        # 旧构建没有 _stitched 标记，只能按证据/切片锚点追溯一部分；把两个数字
        # 都写出来，避免“步骤说 33 条、点开只有 12 条”被当成数据丢失。
        try:
            from app.tasks.pipeline_tasks import get_task_progress

            _tid = _current_pipeline_task_id(proj)
            _sub = get_task_progress(f"{_tid}:schema") if _tid else {}
            _reported = int((( _sub or {}).get("stats") or {}).get("stitched_relations") or 0)
        except Exception:  # noqa: BLE001
            _reported = 0
        if _reported and stitched and _reported != len(stitched):
            title += f"（本轮 {_reported} 条，可逐条追溯 {len(stitched)} 条）"
    elif stage == "instances" and step in ("extract", "enrich"):
        exp_labels: list[str] = []
        exp_added = 0
        if step == "enrich":
            try:
                from app.tasks.pipeline_tasks import get_task_progress

                task_id = _current_pipeline_task_id(proj)
                sub = get_task_progress(f"{task_id}:instances") if task_id else {}
                exp = ((sub or {}).get("stats") or {}).get("expansion") or {}
                if isinstance(exp, dict):
                    exp_labels = [str(x) for x in (exp.get("entity_labels") or []) if str(x)]
                    exp_added = int(exp.get("entities_added") or 0)
            except Exception:  # noqa: BLE001
                exp_labels = []
        _q = (db.query(Entity)
              .filter(Entity.project_id == project_id,
                      Entity.is_class_node.is_(False),
                      Entity.status != "rejected"))
        # 旧构建的 entity_labels 被截断到 300 条：按截断标签过滤会把 917 条压成 298 条。
        # 标签完整时按标签过滤；截断时退回全部实例统计，并在标题说明口径。
        labels_truncated = bool(step == "enrich" and exp_added and len(exp_labels) < exp_added)
        if exp_labels and not labels_truncated:
            _q = _q.filter(Entity.label.in_(exp_labels))
        matched = _q.count()
        total = matched
        ents = _q.limit(limit).all()
        title = "整理归属时补充的数据" if step == "enrich" else "具体数据"
        if step == "enrich" and exp_added and matched and exp_added != matched:
            note = f"展开新增 {exp_added}，现存 {matched}"
            if labels_truncated:
                note += "；旧构建标签已截断，按全部实例展示"
            title += f"（{note}）"
        _classes_by_label = {
            str(c.get("label")): c for c in (schema.get("classes") or [])
            if isinstance(c, dict) and c.get("label")}

        def _effective_types(label: str, stack: set[str]) -> dict[str, str]:
            if label in stack:
                return {}
            stack = stack | {label}
            c = _classes_by_label.get(label) or {}
            out: dict[str, str] = {}
            for parent in (c.get("parent_classes") or []):
                parent = str(parent or "")
                if parent and parent in _classes_by_label:
                    out.update(_effective_types(parent, stack))
            for p in (c.get("properties") or []):
                if isinstance(p, dict) and p.get("name"):
                    out[str(p["name"])] = str(p.get("data_type") or "string")
            return out

        cls_props = {label: _effective_types(label, set())
                     for label in _classes_by_label}
        for e in ents:
            props = e.props if isinstance(e.props, dict) else {}
            types = cls_props.get(str(e.class_label), {})
            # 实例属性 ⊆ 类属性：类里没有声明的属性不展示（构建期已回填补齐）
            if types:
                props = {k: v for k, v in props.items() if str(k) in types}
            rows = []
            for k, v in list(props.items())[:20]:
                if v is None or str(v).strip() == "":
                    continue
                _dt = types.get(str(k))
                if not _dt:
                    _sv = str(v).strip()
                    if isinstance(v, bool):
                        _dt = "布尔"
                    elif isinstance(v, (int, float)):
                        _dt = "数值"
                    elif isinstance(v, (list, tuple)):
                        _dt = "列表"
                    elif _sv.replace(".", "", 1).replace("-", "", 1).isdigit():
                        _dt = "数值"
                    else:
                        _dt = "文本"
                rows.append([str(k), _dt, str(v)[:120]])
            push(e.label, f"归类：{e.class_label}",
                 badge="实例",
                 table=({"columns": ["属性名", "数据类型", "值"], "rows": rows}
                        if rows else None))
    elif stage == "resolution" and step == "load":
        _q = (db.query(Entity)
              .filter(Entity.project_id == project_id,
                      Entity.is_class_node.is_(False),
                      Entity.status != "rejected"))
        total = _q.count()
        title = "检查过的对象叫法"
        for e in _q.limit(limit).all():
            push(e.label, f"归类：{e.class_label}")
    elif stage == "resolution" and step == "detect":
        import datetime as _dt
        import time as _time

        _q = (db.query(ReviewItem)
              .filter(ReviewItem.project_id == project_id,
                      ReviewItem.item_type == "entity_merge"))
        if cutoff is not None:
            # created_at 是数据库本地时间，cutoff 是 UTC
            _local_cutoff = cutoff + _dt.timedelta(seconds=-_time.timezone)
            _q = _q.filter(ReviewItem.created_at >= _local_cutoff)
        total = _q.count()
        rows = _q.order_by(ReviewItem.id.desc()).all()
        # 排除 merge_entities 的历史留痕行（无 cluster 成员清单），只留本轮候选
        rows = [r for r in rows
                if isinstance((r.payload or {}).get("cluster"), dict)
                and ((r.payload or {}).get("cluster") or {}).get("member_labels")]
        total = len(rows)
        rows = rows[:limit]
        title = "需要 AI 判断的相似叫法"
        for r in rows:
            payload = r.payload or {}
            cluster = payload.get("cluster") or {}
            members = [str(x) for x in (cluster.get("member_labels") or []) if x]
            canonical = str(cluster.get("canonical_label") or (members[0] if members else ""))
            _same = len(set(members)) == 1 and bool(members)
            _title = (f"「{members[0]}」×{len(members)}" if _same
                      else (" / ".join(members) or canonical))
            layer = str(cluster.get("layer") or payload.get("layer") or "")
            _why = ("跨类同名，需要确认是否同一对象" if layer == "crossclass"
                    else "同类别下叫法相近，需要确认是否同一对象")
            mc = payload.get("member_classes")
            if isinstance(mc, list) and mc:
                cls = [str(x.get("class")) for x in mc
                       if isinstance(x, dict) and x.get("class")]
                if len(set(cls)) > 1:
                    _why += "；分属：" + " / ".join(dict.fromkeys(cls))
            push(_title, _why + "（在「合并重复对象」里查看 AI 判断结果）",
                 badge="待判断" if r.status == "pending" else "已判断")
    elif stage == "resolution" and step == "merge":
        title = "相似叫法的判断结果"
        groups: list[dict] = []
        reviews: list[dict] = []
        try:
            from app.tasks.pipeline_tasks import get_task_progress

            task_id = _current_pipeline_task_id(proj)
            sub = get_task_progress(f"{task_id}:resolution") if task_id else {}
            stats = (sub or {}).get("stats") or {}
            groups = stats.get("merged_groups") or []
            reviews = stats.get("merge_reviews") or []
        except Exception:  # noqa: BLE001 —— 读不到就退回说明
            groups = []
        if reviews:
            total = len(reviews)
            for g in reviews[:limit]:
                labels = [str(x) for x in (g.get("labels") or []) if str(x).strip()]
                canonical = str(g.get("canonical") or "")
                if g.get("decision") == "merged":
                    same = len(set(labels)) == 1 and len(labels) > 1
                    _title = (f"「{canonical}」×{len(labels)}" if same
                              else ("、".join(x for x in labels if x != canonical) or canonical))
                    push(_title, f"合并为「{canonical}」· 归类：{g.get('class') or '—'}")
                else:
                    push("、".join(labels) or canonical,
                         "判断为不同对象，保持分开"
                         + (f" · 归类：{g.get('class')}" if g.get("class") else ""))
        elif groups:
            total = len(groups)
            for g in groups[:limit]:
                dups = [str(x) for x in (g.get("duplicates") or []) if str(x).strip()]
                canonical = str(g.get("canonical") or "")
                push(f"{'、'.join(dups)} → {canonical}" if dups else canonical,
                     f"统一叫法：{canonical} · 归类：{g.get('class') or '—'}")
        else:
            # 旧构建没有 merge_reviews/merged_groups：优先用合并留痕行
            _audit = (db.query(ReviewItem)
                      .filter(ReviewItem.project_id == project_id,
                              ReviewItem.item_type == "entity_merge",
                              ReviewItem.status == "approved"))
            if cutoff is not None:
                import datetime as _dt
                import time as _time

                _local_cutoff = cutoff + _dt.timedelta(seconds=-_time.timezone)
                _audit = _audit.filter(ReviewItem.created_at >= _local_cutoff)
            _audit_rows = _audit.order_by(ReviewItem.id.desc()).limit(limit).all()
            if _audit_rows:
                total = len(_audit_rows)
                for r in _audit_rows:
                    p = r.payload or {}
                    canonical = str(p.get("canonical_label") or "")
                    labels = [str(x) for x in (p.get("merged_labels") or []) if str(x)]
                    n = len(p.get("merged_ids") or labels or [])
                    dups = labels or [f"重复记录 {i + 1}" for i in range(max(0, n - 1))]
                    push(("、".join(dups) + f" → {canonical}") if dups else canonical,
                         f"合并为「{canonical}」· 共 {max(1, n)} 条重复记录",
                         badge="合并")
            elif not gd.get("identity_discovery"):
                # 再退回规范对象 aliases 反推合并组
                ents = (db.query(Entity)
                        .filter(Entity.project_id == project_id,
                                Entity.is_class_node.is_(False),
                                Entity.status != "rejected").all())
                merged = [e for e in ents if e.aliases]
                total = len(merged)
                for e in merged[:limit]:
                    aliases = [str(a) for a in (e.aliases or []) if str(a).strip()
                               and str(a) != e.label]
                    push(f"{'、'.join(aliases)} → {e.label}" if aliases else e.label,
                         f"统一叫法：{e.label} · 归类：{e.class_label}")
    elif stage == "conflicts" and step in ("scan", "materialize"):
        _q = (db.query(ReviewItem)
              .filter(ReviewItem.project_id == project_id,
                      ReviewItem.item_type.like("conflict%")))
        if step == "materialize":
            # 「AI 判断处理 N 处」= 分歧调和阶段先处理的中低风险项；
            # critical/high 留到结果核检，不在这一步重复计数。
            _q = _q.filter(ReviewItem.status.in_(("approved", "edited", "rejected")),
                           ReviewItem.priority.notin_(("critical", "high")))
            if cutoff is not None:
                _q = _q.filter(ReviewItem.decided_at >= cutoff)
        elif cutoff is not None:
            import datetime as _dt
            import time as _time

            _local_cutoff = cutoff + _dt.timedelta(seconds=-_time.timezone)
            _q = _q.filter(ReviewItem.created_at >= _local_cutoff)
        total = _q.count()
        rows = _q.order_by(ReviewItem.id.desc()).limit(limit).all()
        title = "资料之间的矛盾" if step == "scan" else "AI 对矛盾的处理结果"
        for r in rows:
            payload = r.payload or {}
            field = str(payload.get("property_name") or "").strip()
            values = [str(v) for v in (payload.get("conflicting_values") or [])
                      if str(v).strip()]
            srcs = [s for s in (payload.get("sources") or []) if isinstance(s, dict)]
            kind = r.item_type.replace("conflict_", "")
            if kind == "type":
                _title = "同一对象被归到了不同类别"
            elif kind == "relationship":
                _title = "同一关系的指向不一致"
            elif kind in ("axiom", "logical"):
                _t0 = field or (values[0][:30] if values else "规则")
                _title = f"规则与数据对不上：{_t0}"
            else:
                _title = f"「{field}」有 {len(values)} 种说法" if field else "同一字段有多套说法"
            _scan = "；".join(values[:4]) or "资料中的表述不一致"
            if srcs:
                docs = [str(s.get("source") or s.get("document") or s.get("label") or "")
                        for s in srcs[:4] if s]
                docs = [d for d in docs if d]
                if docs:
                    _scan = f"{'、'.join(docs)} 的说法不一致：" + _scan
            if step == "scan":
                push(_title, _scan, badge="待判断")
            else:
                note = str((r.result_ref or {}).get("llm_reason")
                           or (r.result_ref or {}).get("note") or "")
                if "fast 档" in note or "默认通过" in note:
                    note = "AI 核对后保留现状（未改动业务数据）"
                if r.status in ("approved", "edited"):
                    if kind == "type" and payload.get("chosen_class"):
                        _res = f"AI 判断：统一归为「{payload['chosen_class']}」"
                    elif kind == "value":
                        _res = "AI 判断：已核对资料说法，保留当前记录（不改动业务数据）"
                    else:
                        _res = "AI 判断：已核对，按资料证据保留现状"
                    badge = "已处理"
                elif r.status == "rejected":
                    _res = "AI 判断：证据不足，保持原样"
                    badge = "保持原样"
                else:
                    _res = "留待结果核检进一步判断"
                    badge = "待复核"
                if note:
                    if _res.startswith("AI 判断：已核对"):
                        _res = note
                    else:
                        _res += f"；{note}"
                push(_title, f"矛盾：{_scan}\n{_res}", badge=badge)
    elif stage == "selfcheck" and step in ("inspect", "repair", "verify"):
        stats: dict = {}
        try:
            from app.tasks.pipeline_tasks import get_task_progress

            task_id = _current_pipeline_task_id(proj)
            sub = get_task_progress(f"{task_id}:selfcheck") if task_id else {}
            stats = (sub or {}).get("stats") or {}
        except Exception:  # noqa: BLE001
            stats = {}
        if step == "inspect":
            issues = [i for i in (stats.get("selfcheck_issues") or []) if isinstance(i, dict)]
            total = int(stats.get("selfcheck_initial") or len(issues))
            title = "框架结构检查发现的问题"
            for it in issues[:limit]:
                push(str(it.get("rule") or "结构问题"), str(it.get("message") or ""),
                     badge="问题")
        elif step == "repair":
            actions = [str(x) for x in (stats.get("selfcheck_actions") or []) if str(x)]
            total = len(actions)
            title = "AI 自动修正的内容"
            for a in actions[:limit]:
                push(a, "已应用到框架结构", badge="已修正")
        else:
            rem = [i for i in (stats.get("selfcheck_remaining_issues") or [])
                   if isinstance(i, dict)]
            n_rem = int(stats.get("selfcheck_remaining") or len(rem))
            fixed = int(stats.get("selfcheck_fixed") or 0)
            title = "修正后的复核结果"
            if n_rem == 0:
                total = 1
                push("结构复核通过",
                     f"AI 修正了 {fixed} 处问题后，由同一修复流程重新执行结构机检"
                     "（确定性校验，不是另一个模型），未发现问题"
                     if fixed else "结构检查未发现问题", badge="通过")
            else:
                total = n_rem
                push(f"仍有 {n_rem} 处需要人工确认",
                     "这些问题交给人工复核，不计入已修正", badge="待确认")
                for it in rem[:max(0, limit - 1)]:
                    push(str(it.get("rule") or "结构问题"),
                         str(it.get("message") or ""), badge="待确认")
    elif stage == "axioms" and step == "scan":
        import datetime as _dt
        import time as _time

        from app.services.axiom_store import list_axioms

        _q = (db.query(ReviewItem)
              .filter(ReviewItem.project_id == project_id,
                      ReviewItem.item_type == "axiom_suggestion"))
        if cutoff is not None:
            # 本轮处理 = 本轮创建 或 本轮被 AI 裁决（旧候选本轮升级/审批也算）
            from sqlalchemy import or_ as _or

            _local_cutoff = cutoff + _dt.timedelta(seconds=-_time.timezone)
            _q = _q.filter(_or(ReviewItem.created_at >= _local_cutoff,
                               ReviewItem.decided_at >= cutoff))
        rows = _q.order_by(ReviewItem.id.desc()).limit(limit).all()
        _reused = False
        if not rows:
            # 旧构建命中公理扫描缓存：本轮没有新审核项，但小步报了候选数。
            # 退回最近一次公理候选，避免「详情 0 条」。
            rows = (db.query(ReviewItem)
                    .filter(ReviewItem.project_id == project_id,
                            ReviewItem.item_type == "axiom_suggestion")
                    .order_by(ReviewItem.id.desc()).limit(limit).all())
            _reused = bool(rows)
            if _reused:
                # 旧构建：小步结果里的候选数 = 本轮应展示的条数（缓存命中不新增）
                try:
                    from app.tasks.pipeline_tasks import get_task_progress

                    _tid = _current_pipeline_task_id(proj)
                    _want = int((((get_task_progress(f"{_tid}:axioms") or {}).get("stats") or {})
                                 .get("candidates")) or 0)
                    if _want > 0:
                        rows = rows[:_want]
                except Exception:  # noqa: BLE001
                    pass
        _kind_cn = {"functional": "唯一性", "inverse_functional": "反向唯一性",
                    "transitive": "传递性", "symmetric": "对称性",
                    "inverse_of": "互反关系", "subclass_of": "分类层级",
                    "disjoint_with": "互斥", "equivalent_classes": "等价",
                    "cardinality": "数量约束", "domain_fix": "主体范围",
                    "range_fix": "客体范围"}
        approved = [r for r in rows if r.status in ("approved", "edited")]
        rejected = [r for r in rows if r.status == "rejected"]
        axioms = list_axioms(proj)
        total = len(approved) + len(rejected)
        title = (f"本轮公理规则检查结果（当前共 {len(axioms)} 条生效）"
                 if axioms else "本轮公理规则检查结果")
        for r in approved[:limit]:
            p = r.payload or {}
            kind = _kind_cn.get(str(p.get("kind") or ""), str(p.get("kind") or "公理"))
            push(str(p.get("summary") or f"{kind}规则"), f"类型：{kind}",
                 badge=("沿用上次" if _reused else "新增/调整"))
        for r in rejected[:max(0, limit - len(approved))]:
            p = r.payload or {}
            kind = _kind_cn.get(str(p.get("kind") or ""), str(p.get("kind") or "公理"))
            note = str((r.result_ref or {}).get("llm_reason")
                       or (r.result_ref or {}).get("note") or "证据不足，未采纳")
            push(str(p.get("summary") or f"{kind}规则"), note,
                 badge=("沿用上次" if _reused else "未采纳"))
    elif stage == "axioms" and step == "business_rules":
        _data_rules = (db.query(DataRule)
                       .filter(DataRule.project_id == project_id)
                       .order_by(DataRule.id.desc()).all())
        _q = db.query(OntologyRule).filter(OntologyRule.project_id == project_id)
        rule_total = _q.count()
        rules = (_q.order_by(OntologyRule.id.desc())
                 .limit(max(0, limit - len(_data_rules))).all())
        total = len(_data_rules) + rule_total
        title = "数据规则校验结果"
        _type_cn = {"REQUIRED": "必填", "ENUM": "取值范围",
                    "RANGE": "数值范围", "FORMAT": "格式"}
        for r in _data_rules[:limit]:
            op = f" {r.operator} " if r.operator else " "
            val = str(r.value or "").strip()
            push(f"{r.target_class or '数据表'} · {r.target_column}",
                 f"{_type_cn.get(str(r.rule_type), r.rule_type)}：{op.strip() + ' ' if op.strip() else ''}{val}",
                 badge="列级规则")
        from app.services.rule_scope import rule_label
        for r in rules[:max(0, limit - len(_data_rules))]:
            push(rule_label(r.name), f"若 {r.if_subject_class}—{r.if_predicate}→{r.if_object_class}"
                                     f"，则 {r.then_predicate}", badge="业务规则")
    elif stage == "adjudicate" and step == "cq_eval":
        ev = (db.query(CqEvaluation)
              .filter(CqEvaluation.project_id == project_id)
              .order_by(CqEvaluation.id.desc()).first())
        results = (ev.results if ev and isinstance(ev.results, list) else [])
        total = len(results) or (ev.total_cq if ev else 0)
        title = "能力问题验证"
        if results:
            for r in results[:limit]:
                ok = bool(r.get("answerable"))
                cov = r.get("coverage")
                cov_txt = (f" · 覆盖 {round(float(cov) * 100)}%"
                           if isinstance(cov, (int, float)) else "")
                ans = str(r.get("answer") or "").strip()
                miss = str(r.get("missing") or "").strip()
                detail = ("能答对答全" if ok else "暂时答不全") + cov_txt + \
                         f" · 引用 {r.get('source_count') or 0} 条"
                if ans:
                    detail += f"\n答案：{ans[:300]}"
                if miss:
                    detail += f"\n还缺：{miss[:160]}"
                push(str(r.get("question") or f"CQ {r.get('cq_id')}"), detail,
                     badge="可回答" if ok else "待补充")
        else:
            qs = (db.query(CompetencyQuestion)
                  .filter(CompetencyQuestion.project_id == project_id,
                          CompetencyQuestion.enabled.is_(True))
                  .order_by(CompetencyQuestion.sort_order).all())
            total = len(qs)
            for q in qs[:limit]:
                push(q.question, "还没有评测结果")
    elif stage == "adjudicate" and step == "adjudicate":
        _q = (db.query(ReviewItem)
              .filter(ReviewItem.project_id == project_id,
                      ReviewItem.priority.in_(("critical", "high")),
                      ReviewItem.status.in_(("approved", "edited", "rejected"))))
        if cutoff is not None:
            _q = _q.filter(ReviewItem.decided_at >= cutoff)
        total = _q.count()
        rows = _q.order_by(ReviewItem.id.desc()).limit(min(limit, 20)).all()
        title = "影响较大的结果重检"
        _kind_cn = {"entity_merge": "合并叫法", "conflict_value": "矛盾说法",
                    "conflict_type": "类别不一致", "conflict_relationship": "关系指向不一致",
                    "conflict_axiom": "规则与数据冲突", "axiom_suggestion": "公理规则",
                    "schema_change": "框架调整", "new_class": "新增业务对象",
                    "new_predicate": "新增关系"}
        for r in rows:
            kind = _kind_cn.get(r.item_type, r.item_type)
            payload = r.payload or {}
            if r.item_type == "entity_merge":
                c = payload.get("cluster") or {}
                labels = [str(x) for x in (c.get("member_labels") or []) if str(x)]
                canonical = str(c.get("canonical_label") or (labels[0] if labels else ""))
                _t = ("、".join(labels) or canonical)
                _d = (f"合并为「{canonical}」" if r.status in ("approved", "edited")
                      else "判断为不同对象，保持分开")
            elif r.item_type.startswith("conflict"):
                _vals = [str(x) for x in (payload.get("conflicting_values") or [])
                         if str(x).strip()]
                _suffix = ("（" + " / ".join(_vals[:2]) + "）") if _vals else ""
                _t = f"{kind}：{payload.get('property_name') or '同一对象'}{_suffix}"
                _note = str((r.result_ref or {}).get("llm_reason")
                            or (r.result_ref or {}).get("note") or "")
                if "fast 档" in _note or "默认通过" in _note:
                    _note = "AI 复核后保留现状（未改动业务数据）"
                _d = (("资料里的说法：" + "、".join(_vals[:4]) + "；") if _vals else "") \
                    + (_note or ("已确认处理" if r.status in ("approved", "edited") else "保持原样"))
            elif r.item_type == "axiom_suggestion":
                _t = str(payload.get("summary") or kind)
                _d = ("已加入公理规则" if r.status in ("approved", "edited")
                      else "未采纳（证据不足）")
            else:
                _t = f"{kind}：{payload.get('label') or payload.get('name') or r.reason or ''}"
                _d = str((r.result_ref or {}).get("llm_reason")
                         or (r.result_ref or {}).get("note") or r.reason or "")
            badge = "已确认" if r.status in ("approved", "edited") else "保持现状"
            push(_t, _d, badge=badge)
    elif stage == "adjudicate":
        _q = (db.query(ReviewItem)
              .filter(ReviewItem.project_id == project_id,
                      ReviewItem.decided_by.is_(None),
                      ReviewItem.status.in_(("approved", "edited", "rejected"))))
        total = _q.count()
        rows = _q.order_by(ReviewItem.id.desc()).limit(limit).all()
        title = "AI 处理结果"
        for r in rows:
            push(r.reason or r.item_type, f"{r.item_type} · {r.status}")
    if stage == "resolution" and step in ("detect", "merge"):
        report = gd.get("identity_discovery") or {}
        decisions = report.get("decisions") or []
        if decisions or report.get("limited"):
            title = "同一对象候选与依据" if step == "detect" else "实体身份判断与合并结果"
            original = items
            items = []
            labels = {}
            for node in gd.get("nodes", []):
                data = node.get("data") or {}
                labels[node["id"]] = data.get("label")
                for record in data.get("identity_records") or []:
                    labels[record.get("original_id")] = record.get("label")
            for d in decisions[:limit]:
                names = d.get("labels") or [labels.get(i) or str(i) for i in d["members"]]
                policy = d.get("policy") or report.get("policies", {}).get(d["type"], {})
                badge = "已统一" if d.get("canonical") else (
                    "不同对象" if d["decision"] == "DIFFERENT" else "保留待定")
                why = [d.get("reason") or ""]
                for field, display in (("keys", "身份键"), ("scope", "作用域"), ("context", "上下文")):
                    if policy.get(field):
                        why.append(display + " · " + "、".join(policy[field]))
                if d.get("conflicts"):
                    why.append("差异或缺失 · " + "、".join(d["conflicts"]))
                push(" / ".join(names), " ｜ ".join(why), badge=badge, section=d["type"])
            if report.get("limited"):
                push("部分候选尚未完成判断", "保留原记录，未自动合并", badge="保留待定")
            total += len(decisions) + int(bool(report.get("limited")))
            items.extend(original)
    return {"title": title, "total": total,
            "items": items[:limit], "truncated": total > min(limit, len(items))}
