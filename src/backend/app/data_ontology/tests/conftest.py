# SPDX-License-Identifier: Apache-2.0
"""测试环境钳制：默认关掉数据本体的 Milvus 向量层。

向量层在生产默认启用（不可达自动降级）。单测必须完全脱离外部 Milvus/嵌入模型，
否则每次 compile 都会真实建连，既慢又受环境影响；向量行为由 test_vector.py 用
FakeStore 单独覆盖。
"""

from __future__ import annotations

import os

os.environ.setdefault("DATA_ONTOLOGY_VECTOR_ENABLED", "false")

import pytest  # noqa: E402


@pytest.fixture(autouse=True, scope="session")
def _disable_data_ontology_vector():
    os.environ["DATA_ONTOLOGY_VECTOR_ENABLED"] = "false"
    yield
