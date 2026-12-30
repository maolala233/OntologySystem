# app/services/build_report.py - 构建报告（人话版，2026-11-08 方法论对齐）
# 外部 skill 交付物对照：每次构建产出一份人能直接读的报告（类树/统计/CQ 验证/
# 业务规则/采集表规则层/待确认项）。纯模板渲染，零 LLM 成本。
# 存放：project_build_artifacts（每项目一份）；API 暴露 markdown 文本。
from __future__ import annotations

import datetime

from sqlalchemy.orm import Session

MAX_TREE_NODES = 120      # 类树渲染上限（超长截断）
MAX_RULE_ROWS = 40        # 采集表规则层渲染上限
MAX_CQ_ROWS = 20


def _class_tree(schema: dict) -> list[str]:
    """自顶向下类树（缩进文本）。确定性：同级按名称排序。"""
    classes = [c for c in (schema.get("classes") or []) if isinstance(c, dict)]
    labels = [str(c.get("label") or "").strip() for c in classes]
    label_set = {l for l in labels if l}
    children: dict[str, list[str]] = {}
    parent_of: dict[str, str] = {}
    # 关系边参与的类不算孤岛（与 schema_checks.isolated_class 口径一致）
    op_linked: set[str] = set()
    for op in schema.get("object_properties") or []:
        if not isinstance(op, dict):
            continue
        for side in ("domain", "range"):
            v = str(op.get(side) or "").strip()
            if v in label_set:
                op_linked.add(v)
    for c in classes:
        label = str(c.get("label") or "").strip()
        if not label:
            continue
        parents = [str(p).strip() for p in (c.get("parent_classes") or [])
                   if str(p).strip() in label_set and str(p).strip() != label]
        if parents:
            parent_of[label] = sorted(parents)[0]  # 多继承取规范父类渲染一次
    for child, parent in parent_of.items():
        children.setdefault(parent, []).append(child)
    roots = sorted(l for l in label_set if l not in parent_of)
    lines = []
    count = 0

    def _walk(label: str, depth: int) -> None:
        nonlocal count
        if count >= MAX_TREE_NODES:
            return
        count += 1
        # 孤岛标记（无父无子且不在任何关系上）：与 schema_checks.isolated_class 同口径
        note = "（孤岛：无父类也无关系）" \
            if label not in parent_of and not children.get(label) \
            and label not in op_linked else ""
        lines.append("  " * depth + f"- {label}{note}")
        for kid in sorted(children.get(label) or []):
            _walk(kid, depth + 1)

    for r in roots:
        _walk(r, 0)
    if count >= MAX_TREE_NODES:
        lines.append(f"…（类树超 {MAX_TREE_NODES} 节点已截断）")
    return lines


def _stats(db: Session, project_id: int, schema: dict) -> dict:
    from sqlalchemy import func as sa_func

    from app.infrastructure.database import Entity, Relation

    n_cls = len([c for c in (schema.get("classes") or [])
                 if isinstance(c, dict) and str(c.get("label") or "").strip()])
    n_sub = sum(1 for c in (schema.get("classes") or [])
                if isinstance(c, dict) and (c.get("parent_classes") or []))

    n_rel = (db.query(sa_func.count(Relation.id))
             .filter(Relation.project_id == project_id).scalar() or 0)
    n_inst, inst_classes = (db.query(sa_func.count(Entity.id), sa_func.count(sa_func.distinct(Entity.class_label)))
                    .filter(Entity.project_id == project_id,
                            Entity.is_class_node.is_(False)).one())
    return {"classes": n_cls, "hierarchy": n_sub, "instances": n_inst,
            "relations": n_rel, "inst_classes": inst_classes}


def generate_build_report(db: Session, project_id: int,
                          depth_label: str = "", model_name: str = "",
                          cq_cache: dict | None = None,
                          review_baseline_id: int | None = None,
                          result_status: str | None = None,
                          result_reasons: list[str] | None = None,
                          extraction_health: dict | None = None,
                          cq_run: dict | None = None) -> dict:
    """渲染构建报告并独立保存。返回 {sections: N} 概要。

    数据全部来自库内已有资产（零 LLM）：schema 类树 / 行表统计 / CQ 最近评测 /
    推理规则 / 采集表规则层 / 待确认审核项。失败静默返回 skipped，不阻断管线。
    """
    from app.infrastructure.database import (
        CqEvaluation, OntologyRule, Project, ReviewItem,
    )

    proj = (db.query(Project.name, Project.graph_data["schema"], Project.graph_data["narrative_stats"], Project.graph_version)
            .filter(Project.id == project_id).first())
    if proj is None:
        return {"skipped": "project_not_found"}
    schema = proj[1] if isinstance(proj[1], dict) else {}

    st = _stats(db, project_id, schema)
    now = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M")

    lines: list[str] = [f"# 构建报告 · {proj.name}", ""]
    meta = [f"- 构建时间：{now} (UTC)"]
    if model_name:
        meta.append(f"- 抽取模型：{model_name}")
    if depth_label:
        meta.append(f"- 构建档位：{depth_label}")
    _status_label = {"complete": "完整成功", "partial": "部分结果",
                     "needs_review": "待复查"}.get(str(result_status or ""), "")
    if _status_label:
        line = f"- 构建状态：{_status_label}"
        if result_reasons:
            line += "（" + "；".join(str(x)[:160] for x in result_reasons[:4]) + "）"
        meta.append(line)
    lines += meta + ["", "## 一、规模统计", "",
                     f"类 **{st['classes']}**（层次关系 {st['hierarchy']} 条，"
                     f"{st['inst_classes']} 个类有实例）｜实例 **{st['instances']}**｜"
                     f"关系 **{st['relations']}**", ""]

    stats = proj[2] if isinstance(proj[2], dict) else {}
    if fusion := stats.get("fusion"):
        lines += ["### 跨来源身份与关系",
                  f"候选 {fusion['groups']} 组，合并重复实例 {fusion['merged']} 条，"
                  f"合并重复关系 {fusion['duplicate_edges']} 条，保留待定 {fusion['pending']} 组。",
                  f"组合路径模板 {fusion['paths']} 条，模型调用 {fusion['calls']} 次，复用 {fusion['reused']} 批。",
                  "本次分析覆盖部分候选。" if fusion.get("limited") else "", ""]
    if stats.get("identity_conflicts"):
        lines += [f"同名冲突 {stats['identity_conflicts']} 组，暂缓 {stats.get('ambiguous_edges', 0)} 条端点不明确的关系。", ""]
    if "identity_groups" in stats:
        lines += [f"实例身份候选 {stats['identity_groups']} 组，待核实，未计入事实关系。", ""]
    if extraction_health:
        lines += ["### 抽取完整性", ""]
        for stage_key, entry in sorted(extraction_health.items()):
            entry = entry if isinstance(entry, dict) else {}
            failed_n = int(entry.get("failed_chunks") or 0)
            reasons = [str(x)[:160] for x in (entry.get("failure_reasons") or [])[:3]]
            label = "骨架抽取" if stage_key == "schema" else "实例抽取"
            if failed_n:
                lines.append(f"- {label}：{failed_n} 个切片在重试后仍失败"
                             + (f"，原因示例：{'；'.join(reasons)}" if reasons else ""))
            else:
                lines.append(f"- {label}：全部切片完成")
            if entry.get("identity_limited"):
                lines.append(f"- {label}：跨来源身份分析仅覆盖部分候选，未覆盖项保持待定")
        lines.append("")
    if stats:
        lines += [f"文本补抽窗口 {stats.get('windows', 0)} 个，失败 {stats.get('failed', 0)} 个。"
                  f"新增候选实体 {stats.get('added_entities', 0)} 个，候选关系 {stats.get('added_relations', 0)} 条。"
                  f"跨切片关系候选 {stats.get('cross_chunk', 0)} 条，证据或置信度检查过滤 {stats.get('rejected', 0)} 条。", ""]

    tree = _class_tree(schema)
    lines += ["## 二、类树（自顶向下）", ""] + tree + [""]

    # Pipeline reports must not attribute a prior run's evaluation to this snapshot.
    evaluations = db.query(CqEvaluation).filter(CqEvaluation.project_id == project_id)
    if cq_run is None:
        ev = evaluations.order_by(CqEvaluation.id.desc()).first()
    else:
        eid = cq_run.get("id")
        ev = evaluations.filter(CqEvaluation.id == eid).first() if eid else None
    lines += ["## 三、能力问题验证", ""]
    if ev is not None:
        mode_note = "（SPARQL 实查/检索式回落）" if ev.mode == "sparql+retrieval" \
            else ("（检索式）" if ev.mode == "retrieval" else "")
        lines.append(f"验证通过 **{ev.answerable_count}/{ev.total_cq}**{mode_note}，"
                     f"证据覆盖率 {float(ev.coverage_rate or 0):.0%}")
        lines.append("")
        for r in (ev.results or [])[:MAX_CQ_ROWS]:
            mark = "✅" if r.get("answerable") else "⚠️"
            mode = r.get("mode") or "retrieval"
            mode_txt = "SPARQL 实查" if mode.startswith("sparql") else "检索"
            if mode == "expected_path":
                mode_txt = "有向路径验收"
            elif r.get("judged"):
                mode_txt += "，已复核"
            elif r.get("judged") is False:
                mode_txt += "，未复核"
                mark = "待复核"
            if r.get("assessment")=="source_missing":
                mark="原文缺值"
            elif r.get("assessment")=="partial":
                mark="范围不全"
            if r.get("standard"):
                mode_txt = r["standard"]+" · "+("原文逐项核对" if mode=="record_inventory" else mode_txt)
            lines.append(f"- {mark} {r.get('question')}（{mode_txt}）")
            if r.get("judged") and r.get("answer"):
                lines.append(f"  - 评测回答 {str(r['answer'])[:500]}")
            if not r.get("answerable") and r.get("missing"):
                lines.append(f"  - 待补充 {str(r['missing'])[:300]}")
    else:
        lines.append((cq_run or {}).get("message") or "未执行能力问题评测")
    lines.append("")

    # 推理规则
    rule_query = db.query(OntologyRule).filter(OntologyRule.project_id == project_id)
    rule_count = rule_query.with_entities(OntologyRule.id).count()
    rules = rule_query.with_entities(
        OntologyRule.if_subject_class, OntologyRule.if_predicate, OntologyRule.if_object_class,
        OntologyRule.then_predicate, OntologyRule.enabled
    ).order_by(OntologyRule.id.asc()).limit(MAX_RULE_ROWS).all()
    lines += ["## 四、业务规则（推理引擎）", ""]
    if rules:
        for r in rules:
            lines.append(f"- 若「{r.if_subject_class}」经「{r.if_predicate}」连接"
                         f"「{r.if_object_class}」，则两者存在「{r.then_predicate}」关系"
                         + ("" if r.enabled else "（已停用）"))
        if rule_count > MAX_RULE_ROWS:
            lines.append(f"…（共 {rule_count} 条，已截断）")
    else:
        lines.append("本次构建未产出推理规则")
    lines.append("")

    # 采集表·规则层（文档原文锚定）
    doc_rules = [r for r in (schema.get("business_rules") or []) if isinstance(r, dict)]
    lines += ["## 五、语义采集表 · 规则层（原文出处可回溯）", ""]
    if doc_rules:
        for r in doc_rules[:MAX_RULE_ROWS]:
            ev_txt = str(r.get("evidence") or "").strip()
            src = f" —— 出处：{ev_txt[:60]}" if ev_txt else ""
            lines.append(f"- [{r.get('kind') or '约束'}] {r.get('statement')}{src}")
        if len(doc_rules) > MAX_RULE_ROWS:
            lines.append(f"…（共 {len(doc_rules)} 条，已截断）")
    else:
        lines.append("骨架阶段未采集到业务规则")
    lines.append("")

    # 待确认项：项目累计与本次构建分开统计，历史待办不自动处理。
    base_query = db.query(ReviewItem.priority, ReviewItem.reason, ReviewItem.item_type).filter(
        ReviewItem.project_id == project_id, ReviewItem.status == "pending")
    pending_count = base_query.count()
    current_query = base_query
    if review_baseline_id is not None:
        current_query = base_query.filter(ReviewItem.id > int(review_baseline_id))
    current_count = current_query.count()
    pending = (current_query
               .order_by(ReviewItem.priority.desc(), ReviewItem.id.asc()).limit(MAX_RULE_ROWS).all())
    lines += ["## 六、待确认项", ""]
    lines.append(f"- 本次构建新增待确认：{current_count} 项")
    lines.append(f"- 项目累计待确认：{pending_count} 项（含历史待办，本次构建未改动）")
    if pending:
        for it in pending[:MAX_RULE_ROWS]:
            lines.append(f"- [{it.priority}] {it.reason or it.item_type}")
        if current_count > MAX_RULE_ROWS:
            lines.append(f"…（本次共 {current_count} 条）")
    elif pending_count:
        lines.append("- 本次构建没有新增待确认项；历史待办请在审核页处理。")
    else:
        lines.append("无 —— 全部结果已自动确认")

    markdown = "\n".join(lines)
    report = {"markdown": markdown,
                          "generated_at": datetime.datetime.utcnow().isoformat() + "Z"}
    from app.infrastructure.database import ProjectBuildArtifact
    version = db.query(Project.graph_version).filter_by(id=project_id).with_for_update().one()
    if version[0] != proj[3]:
        db.rollback()
        return {"skipped": "生成报告期间图谱已变化，未覆盖原报告"}
    artifact = db.get(ProjectBuildArtifact, project_id, populate_existing=True, with_for_update=True)
    if artifact is None:
        artifact = ProjectBuildArtifact(project_id=project_id)
        db.add(artifact)
    artifact.graph_version = version[0]
    artifact.report = report
    if cq_cache and ev and cq_cache.get("evaluation_id") == ev.id:
        artifact.cq_cache = cq_cache
    db.commit()  # 报告是管线收尾的最后写入：自带提交，调用方不再依赖外层 commit
    return {"sections": 6, "chars": len(markdown),
            "pending": pending_count, "rules": rule_count, "doc_rules": len(doc_rules)}


__all__ = ["generate_build_report"]
