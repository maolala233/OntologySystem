"""P2 graph first-screen index/instance projections: long IDs, flags, batching."""
from app.infrastructure.database import Project


def _long_graph(project):
    long_id = "inst_" + "x" * 220 + "_END"
    graph = {
        "schema": {"classes": [{"label": "对象", "definition": "测试类"}],
                   "object_properties": [{"label": "关联", "domain": "对象", "range": "对象"}]},
        "nodes": [
            {"id": "C1", "type": "custom", "position": {"x": 10, "y": 20},
             "data": {"label": "对象", "type": "owl:Class"}},
            {"id": "inst-b", "type": "custom", "position": {"x": 1, "y": 2},
             "data": {"label": "实例B", "type": "owl:NamedIndividual", "class_label": "对象"}},
            {"id": long_id, "type": "custom", "position": {"x": 3, "y": 4},
             "data": {"label": "实例A", "type": "owl:NamedIndividual", "class_label": "对象"}},
        ],
        "edges": [
            {"id": "e-type-b", "source": "inst-b", "target": "C1",
             "data": {"relation": "instance_of", "label": "rdf:type"}},
            {"id": "e-type-long", "source": long_id, "target": "C1",
             "data": {"relation": "instance_of", "label": "rdf:type"}},
            {"id": "e-rel", "source": "inst-b", "target": long_id,
             "data": {"relation": "关联", "label": "关联", "inferred": True,
                      "archived": True, "confidence": 0.75}},
        ],
        "fact_audit": {"total": 1},
        "identity_discovery": {"groups": 0, "decisions": []},
    }
    project.graph_data = graph
    return long_id


def test_index_projection_is_small_and_preserves_counts(db, project):
    from app.api.ontology import _graph_index_from_sql, _graph_index_payload
    _long_graph(project)
    db.flush()
    out = _graph_index_from_sql(db, project.id)
    assert out is not None
    assert out["projection"] == "index" and out["schema_version"] == "graph.index.v1"
    # Only class nodes on first screen; no instance payload.
    assert {n["id"] for n in out["nodes"]} == {"C1"}
    assert out["counts"]["instances"] == 2
    assert out["counts"]["classes"] == 1
    assert out["class_counts"] == {"对象": 2}
    assert out["schema"]["classes"][0]["label"] == "对象"
    assert out["fact_audit"] == {"total": 1}
    # Python fallback matches the index shape and counts.
    fallback = _graph_index_payload(project.graph_data, project.id)
    assert {n["id"] for n in fallback["nodes"]} == {"C1"}
    assert fallback["class_counts"] == {"对象": 2}


def test_instances_pagination_keeps_long_ids_and_edge_flags(db, project):
    from app.api.ontology import _graph_instances_from_sql, _light_graph_from_sql
    long_id = _long_graph(project)
    db.flush()
    page1 = _graph_instances_from_sql(db, project.id, ["对象"], None, 1)
    assert page1 is not None and page1["returned"] == 1 and page1["total"] == 2
    assert page1["has_more"] is True and page1["next_cursor"]
    page2 = _graph_instances_from_sql(db, project.id, ["对象"], page1["next_cursor"], 1)
    assert page2 is not None and page2["returned"] == 1 and page2["complete"] is True
    ids = [page1["nodes"][0]["id"], page2["nodes"][0]["id"]]
    assert long_id in ids and len(long_id) > 128
    assert all(not str(x).endswith("…") for x in ids)
    # Edges on the second page preserve long endpoint IDs plus inference/archive flags.
    rel = [e for e in page2["edges"] if e["id"] == "e-rel"]
    assert rel and rel[0]["source"] == "inst-b" and rel[0]["target"] == long_id
    assert rel[0]["data"].get("inferred") is True and rel[0]["data"].get("archived") is True
    # Light projection must not truncate IDs either.
    light = _light_graph_from_sql(db, project.id)
    assert long_id in {n["id"] for n in light["nodes"]}
    long_edge = next(e for e in light["edges"] if e["id"] == "e-rel")
    assert long_edge["target"] == long_id
    assert long_edge["data"].get("inferred") is True


def test_graph_bundle_exact_parity_and_bounds(db, project):
    import json
    import pytest
    from fastapi import HTTPException
    from app.api.ontology import _graph_projection, _instance_bundle
    long_id = _long_graph(project)
    db.flush()
    projection = _graph_projection(db, project.id)
    payload = _instance_bundle(projection)
    assert payload is _instance_bundle(projection)
    data = json.loads(payload)
    assert data["snapshot_id"] == projection["snapshot_id"]
    assert {r[0] for r in data["nodes"]} == {long_id, "inst-b"}
    assert len(data["edges"]) == 3
    assert data["edges"][-1][-1] == {"inferred": True, "archived": True, "confidence": 0.75}
    with pytest.raises(HTTPException) as ex:
        _instance_bundle(dict(projection, counts=dict(projection["counts"], edges=75001)))
    assert ex.value.status_code == 413
