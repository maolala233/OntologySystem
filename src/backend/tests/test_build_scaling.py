"""大图消解、批量复验及能力问题取样的回归测试。"""

from types import SimpleNamespace
from unittest.mock import Mock

from app.adapters.axiom_gates import find_data_contradictions
from app.adapters.resolution import detect_duplicates
from app.services.cq_service import sample_cq_documents


def test_pair_budget_preserves_global_order_across_classes():
    rows = [
        dict(id=i, label=name, class_label=cls)
        for i, (name, cls) in enumerate(
            [
                ("服务1", "服务"),
                ("北馆", "地点"),
                ("服务2", "服务"),
                ("南馆", "地点"),
                ("查询服务", "服务"),
                ("中心", "地点"),
            ]
        )
    ]
    batches = []

    def embed(texts):
        batches.append(texts)
        return [[1.0, float(i)] for i, _ in enumerate(texts)]

    detect_duplicates(rows, embeddings_fn=embed, max_vector_pairs=2)
    # 服务1和服务2只差编号，前两个合法候选是 (0,4) 和 (1,3)。
    assert batches[-1] == ["服务1", "北馆", "南馆", "查询服务"]


def test_changed_axiom_rechecked_on_same_facts():
    entities = [dict(id=i, label=str(i), class_label="地点") for i in range(3)]
    edges = [dict(subject_id=0, object_id=i, predicate="包含") for i in (1, 2)]
    schema = {"object_properties": [{"label": "包含"}]}
    cache = {}
    assert not find_data_contradictions(schema, entities, edges, fact_cache=cache)
    schema["object_properties"][0]["functional"] = True
    assert find_data_contradictions(schema, entities, edges, fact_cache=cache) == (
        find_data_contradictions(schema, entities, edges)
    )
    assert find_data_contradictions(schema, entities, edges, fact_cache=cache)


def test_sample_spreads_across_documents_and_skips_partial_record():
    db = Mock()
    index = db.query.return_value.join.return_value.filter.return_value.order_by.return_value
    index.yield_per.return_value = [
        (1, 1, {"record_format": "incomplete", "record_start": 0}),
        (2, 1, {"record_start": 100}),
        (3, 1, {"record_start": 100}),
        (4, 1, {}),
        (5, 1, {}),
        (6, 1, {}),
        (7, 2, {}),
    ]
    db.query.return_value.filter.return_value = [SimpleNamespace(id=i, meta={}, text=f"段{i}") for i in range(1, 8)]
    assert sample_cq_documents(db, 1, limit=3) == ["段2", "段6", "段7"]
