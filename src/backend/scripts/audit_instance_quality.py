# scripts/audit_instance_quality.py - 存量实例名质量审计/修复（平台级，2026-12-05）
# 背景：表格「序号/行号」列曾被当成实例名（386 业务系统、368/379 接口字段、361 输入项）。
# 新构建已由 instance_quality 守卫拦截；本脚本处理存量：
#   · 安全清理：无名称属性、同类有命名实例、数字是连续序号、且没有被语义关系引用
#     → 实体置 rejected + 关系/画布节点边一并清理；
#   · 建议重建：有名称属性（序号被合并成同一个实体，关系归属已混乱）或带语义关系
#     → 不自动改，列出项目建议重建（重建后新守卫会按名称列正确落库）；
#   · 业务码保留：整类都是数字且起点较高/类名带码义（产品码/校验码/端口）→ 不动。
# 用法：cd src/backend && python scripts/audit_instance_quality.py [--apply] [--project ID]
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import or_, update

from app.infrastructure.database import Entity, Project, Relation, SessionLocal
from app.services.instance_quality import (
    SEQ_DENSITY,
    SEQ_MIN_RUN,
    SEQ_START_MAX,
    is_code_class,
    is_sequence_label,
    name_from_props,
)


def _props(row: Entity) -> dict:
    return row.props if isinstance(row.props, dict) else {}


def audit_project(db, pid: int, apply: bool) -> dict:
    rows = (db.query(Entity)
            .filter(Entity.project_id == pid, Entity.is_class_node.is_(False),
                    Entity.status != "merged")
            .all())
    groups: dict[str, list[Entity]] = defaultdict(list)
    named: dict[str, int] = defaultdict(int)
    for e in rows:
        label = str(e.label or "")
        cls = str(e.class_label or "")
        if is_sequence_label(label):
            groups[cls].append(e)
        else:
            named[cls] += 1

    safe, rebuild, keep = [], [], []
    for cls, ents in groups.items():
        nums = sorted({int(str(e.label)) for e in ents if str(e.label).isdigit()})
        span = nums[-1] - nums[0] + 1 if nums else 0
        density = len(nums) / span if span else 0
        labeled = [(e, name_from_props(_props(e))) for e in ents]
        has_name = [(e, n) for e, n in labeled if n]
        run_like = (len(nums) >= SEQ_MIN_RUN and nums[0] <= SEQ_START_MAX
                    and density >= SEQ_DENSITY)
        if has_name:
            rebuild.append({"project": pid, "class": cls, "count": len(ents),
                            "named": len(has_name),
                            "reason": "数字实例带名称属性（序号已合并成同一实体，关系归属需重建）"})
            continue
        if named.get(cls, 0) == 0 or is_code_class(cls) or not run_like:
            keep.append({"project": pid, "class": cls, "count": len(ents),
                         "reason": "业务编码/非连续序号"})
            continue
        ids = [e.id for e in ents]
        sem_edges = (db.query(Relation)
                     .filter(Relation.project_id == pid,
                             Relation.is_class_edge.is_(False),
                             Relation.status != "rejected",
                             or_(Relation.subject_id.in_(ids),
                                 Relation.object_id.in_(ids)))
                     .count())
        if sem_edges:
            rebuild.append({"project": pid, "class": cls, "count": len(ents),
                            "named": 0, "semantic_edges": sem_edges,
                            "reason": f"连续序号但被 {sem_edges} 条语义关系引用（删除会丢边）"})
            continue
        safe.append({"project": pid, "class": cls, "count": len(ents),
                     "range": f"{nums[0]}~{nums[-1]}", "ids": ids,
                     "labels": {str(e.label) for e in ents}})

    applied = 0
    if apply and safe:
        gd_rows = {p.id: p for p in db.query(Project).filter(Project.id == pid)}
        proj = gd_rows.get(pid)
        gd = proj.graph_data if proj and isinstance(proj.graph_data, dict) else None
        for g in safe:
            ids = g["ids"]
            labels = g["labels"]
            (db.query(Entity).filter(Entity.id.in_(ids))
             .update({"status": "rejected"}, synchronize_session=False))
            (db.query(Relation)
             .filter(Relation.project_id == pid,
                     or_(Relation.subject_id.in_(ids), Relation.object_id.in_(ids)))
             .update({"status": "rejected"}, synchronize_session=False))
            applied += len(ids)
            if gd is not None:
                gd["nodes"] = [n for n in (gd.get("nodes") or [])
                               if not (str((n.get("data") or {}).get("label")) in labels
                                       and str((n.get("data") or {}).get("type"))
                                       in ("owl:NamedIndividual", "NamedIndividual"))]
                gd["edges"] = [e for e in (gd.get("edges") or [])
                               if not (str((e.get("data") or {}).get("domain")) in labels
                                       or str((e.get("data") or {}).get("range")) in labels
                                       or str(e.get("source")) in {str(i) for i in ids}
                                       or str(e.get("target")) in {str(i) for i in ids})]
        if gd is not None:
            db.execute(update(Project).where(Project.id == pid).values(graph_data=gd))
        db.commit()

    for g in safe:
        print(f"  [安全清理] {g['class']}: {g['count']} 条（序号 {g['range']}）")
    for g in rebuild:
        extra = f"，语义边 {g.get('semantic_edges')}" if g.get("semantic_edges") else ""
        print(f"  [建议重建] {g['class']}: {g['count']} 条{extra} —— {g['reason']}")
    for g in keep:
        print(f"  [保留业务码] {g['class']}: {g['count']} 条 —— {g['reason']}")
    return {"safe": len(safe), "rebuild": rebuild, "keep": len(keep),
            "applied": applied}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true",
                    help="只对'安全清理'组落库（默认只读）")
    ap.add_argument("--project", type=int, default=None)
    args = ap.parse_args()

    db = SessionLocal()
    try:
        pids = ([args.project] if args.project else
                [r[0] for r in db.query(Entity.project_id)
                 .filter(Entity.is_class_node.is_(False), Entity.status != "merged")
                 .distinct().all()])
        totals = {"safe": 0, "rebuild": 0, "keep": 0, "applied": 0}
        affected = []
        for pid in sorted(pids):
            res = audit_project(db, int(pid), args.apply)
            if res["safe"] or res["rebuild"]:
                affected.append(pid)
                print(f"== project {pid} ==")
            totals["safe"] += res["safe"]
            totals["rebuild"] += len(res["rebuild"])
            totals["keep"] += res["keep"]
            totals["applied"] += res["applied"]
        print("\n汇总：安全清理组 %d，建议重建组 %d，保留业务码组 %d，已清理实体 %d"
              % (totals["safe"], totals["rebuild"], totals["keep"], totals["applied"]))
        print("受影响项目：", affected)
        if not args.apply and totals["safe"]:
            print("（未加 --apply，本次只读；安全清理组可加 --apply 落库）")
    finally:
        db.close()


if __name__ == "__main__":
    main()
