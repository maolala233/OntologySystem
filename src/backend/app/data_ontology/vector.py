# SPDX-License-Identifier: Apache-2.0
"""数据本体向量索引（Milvus，复用平台 VectorStoreManager）。

默认关闭（DATA_ONTOLOGY_VECTOR_ENABLED=true 才启用），避免对未配置向量服务的
部署产生依赖。文本模板与检索结果都带 label/source_id，供候选召回过滤。
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

COLLECTION = "data_ontology_semantic"


class DataVectorIndex:
    def __init__(self, collection_name: str | None = None, store: Any = None):
        self.collection_name = collection_name or COLLECTION
        self._store = store

    def _store_obj(self):
        if self._store is None:
            from app.infrastructure.vector_client import VectorStoreManager

            self._store = VectorStoreManager(collection_name=self.collection_name)
        return self._store

    def available(self) -> bool:
        try:
            return bool(getattr(self._store_obj(), "is_enabled", False))
        except Exception:  # noqa: BLE001
            return False

    def index(self, project_id: int, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        store = self._store_obj()
        texts = [str(item.get("text") or "")[:65000] for item in items]
        metas = [
            {
                "id": item.get("id"),
                "label": item.get("label"),
                "source_id": item.get("source_id"),
                "name": item.get("name"),
                "project_id": project_id,
                "type": "data_ontology",
            }
            for item in items
        ]
        store.insert_data(
            texts,
            metas,
            project_id=project_id,
            source_types=["data_ontology"] * len(items),
        )
        return len(items)

    def search(
        self, project_id: int, query: str, top_k: int = 20, kinds: set[str] | None = None
    ) -> list[dict[str, Any]]:
        store = self._store_obj()
        hits = store.search(query, top_k=top_k, project_id=project_id)
        out: list[dict[str, Any]] = []
        for hit in hits or []:
            meta = hit.get("metadata") or hit.get("meta") or {}
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except Exception:  # noqa: BLE001
                    continue
            label = meta.get("label")
            if kinds and label not in kinds:
                continue
            out.append(
                {
                    "id": meta.get("id"),
                    "label": label,
                    "source_id": meta.get("source_id"),
                    "name": meta.get("name"),
                    "score": hit.get("distance"),
                }
            )
        return out


def enabled() -> bool:
    """默认启用；Milvus 不可达时 VectorStoreManager 自身降级为 no-op。

    `DATA_ONTOLOGY_VECTOR_ENABLED=false/0/no/off` 可显式关闭（例如没有向量服务
    的部署，避免每轮编译都尝试建连）。
    """
    raw = os.environ.get("DATA_ONTOLOGY_VECTOR_ENABLED")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}
