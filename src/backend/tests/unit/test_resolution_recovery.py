from unittest.mock import MagicMock

from app.infrastructure.database import Project
from app.services.resolution_service import _sync_resolution_to_blob


def test_no_resolution_work_skips_project_read():
    db = MagicMock()
    assert _sync_resolution_to_blob(db, 1, []) == 0
    db.query.assert_not_called()


def test_class_edge_recovery_ignores_same_named_instance_and_is_idempotent():
    db = MagicMock()
    db.get_bind.return_value.dialect.name = "sqlite"
    project = Project(graph_data={"nodes": [
        {"id": "child", "data": {"label": "电子合同", "type": "owl:Class"}},
        {"id": "parent", "data": {"label": "合同", "type": "owl:Class"}},
        {"id": "instance", "data": {"label": "合同", "type": "owl:NamedIndividual"}},
    ], "edges": []})
    query = db.query.return_value.filter.return_value.populate_existing.return_value
    query.with_for_update.return_value.first.return_value = project
    pairs = [("电子合同", "合同"), ("电子合同", "合同")]
    assert _sync_resolution_to_blob(db, 1, pairs) == 1
    assert _sync_resolution_to_blob(db, 1, pairs) == 0
    edge, = project.graph_data["edges"]
    assert (edge["source"], edge["target"], edge["label"]) == ("child", "parent", "SUBCLASS_OF")
