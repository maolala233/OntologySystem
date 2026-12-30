"""Patch derived metadata without marking graph nodes and edges as changed."""

import json

from sqlalchemy import case, func, update

from app.infrastructure.database import Project


def patch_metadata(db, project_id, *, existing_object=False, **fields):
    db.flush()
    graph = Project.graph_data
    if db.get_bind().dialect.name in {"mysql", "sqlite"}:
        obj = graph if existing_object else case((func.lower(func.json_type(graph)) == "object", graph), else_=func.json_object())
        args = []
        for key, value in fields.items():
            args.extend(("$." + key, func.json_extract(json.dumps(value, ensure_ascii=False), "$")))
        patched = func.json_set(obj, *args)
    else:
        old = db.query(graph).filter(Project.id == project_id).with_for_update().scalar()
        patched = {**(old if isinstance(old, dict) else {}), **fields}
    db.execute(
        update(Project)
        .where(Project.id == project_id)
        .values(graph_data=patched)
        .execution_options(synchronize_session=False)
    )
    # build_report/cq_eval_cache 是派生展示元数据，不改变拓扑快照语义，无需递增图版本。
    loaded = db.identity_map.get(db.identity_key(Project, project_id))
    if loaded is not None:
        db.expire(loaded, ["graph_data"])
