# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 OntologySystem contributors
"""结构化数据本体构建（独立 bounded context）。

本包只写入 data_* / sem_* 表，不读写文档本体的 entities/relations/versions，
与现有文档管线物理隔离；对外只通过 app.data_ontology.api 与 tasks 暴露。
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
