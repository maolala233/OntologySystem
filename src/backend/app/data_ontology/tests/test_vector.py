# SPDX-License-Identifier: Apache-2.0
"""向量层单元测试（假 VectorStoreManager，不依赖 Milvus）。"""

from __future__ import annotations

from app.data_ontology.vector import DataVectorIndex


class FakeStore:
    is_enabled = True

    def __init__(self):
        self.inserted = []

    def insert_data(self, texts, metas, project_id=None, source_types=None):
        self.inserted.append({"texts": texts, "metas": metas, "project_id": project_id})

    def search(self, query, top_k=5, project_id=None):
        return [
            {"metadata": {"id": "t1", "label": "Term", "source_id": 1}, "distance": 0.1},
            {"metadata": {"id": "a1", "label": "ColumnAttribute", "source_id": 1}, "distance": 0.2},
            {"metadata": {"id": "m1", "label": "Metric", "source_id": 2}, "distance": 0.3},
        ]


def test_vector_index_and_filter():
    store = FakeStore()
    index = DataVectorIndex(store=store)
    assert index.available() is True

    written = index.index(
        7,
        [
            {"id": "t1", "label": "Term", "name": "Customer", "source_id": 1, "text": "Term: Customer"},
            {"id": "a1", "label": "ColumnAttribute", "name": "Email", "source_id": 1, "text": "ColumnAttribute: Email"},
        ],
    )
    assert written == 2
    assert store.inserted[0]["project_id"] == 7

    hits = index.search(7, "email", kinds={"ColumnAttribute"})
    assert len(hits) == 1
    assert hits[0]["id"] == "a1"
    assert hits[0]["label"] == "ColumnAttribute"
