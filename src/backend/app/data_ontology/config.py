# SPDX-License-Identifier: Apache-2.0
"""数据本体开关与默认值。

所有默认关闭，合入主干后对既有文档管线零影响。
"""

from __future__ import annotations

import os

#: 总开关（环境变量优先，其次本地 .env）。
ENABLED_KEY = "data_ontology_enabled"
#: 预留的结合开关，当前不实现任何对齐逻辑。
ALIGNMENT_KEY = "data_ontology_alignment_enabled"

#: 采样行数（与 auto-ontology 对齐：最多 1000 行）。
PROFILING_SAMPLE_LIMIT = int(os.environ.get("DATA_ONTOLOGY_SAMPLE_LIMIT", "1000"))
#: 唯一性阈值（非空值互异比例 >= 95% 视为唯一）。
UNIQUE_RATIO_THRESHOLD = 0.95
#: 低位 distinct 值上限（供外键值包含确认）。
KEY_DISTINCT_VALUES_LIMIT = 200
#: 值包含率阈值（auto-ontology 默认口径）。
MIN_CONTAINMENT = 0.95
#: 单次编译最多处理的表数（防止一次拉爆 LLM）。
MAX_TABLES_PER_RUN = int(os.environ.get("DATA_ONTOLOGY_MAX_TABLES", "50"))
#: 每个 Term 保留的 LLM 指标上限（重复编译时 LLM 换个名字就会多一条，必须设闸）。
MAX_METRICS_PER_TERM = int(os.environ.get("DATA_ONTOLOGY_MAX_METRICS_PER_TERM", "4"))
#: 上传文件上限（SQLite 库动辄几百 MB，默认放到 1GB，可用环境变量收窄）。
MAX_UPLOAD_MB = int(os.environ.get("DATA_ONTOLOGY_MAX_UPLOAD_MB", "1024"))


def store_dir() -> str:
    """数据源副本的存放目录（**不能**放进 uploads/temp：core.config 的定时清理
    会按目录超限删除最旧的 uploads/temp 文件，把 SQLite 数据源当垃圾删掉）。"""
    return os.environ.get("DATA_ONTOLOGY_STORE_DIR") or os.path.join(
        os.getcwd(), "data_ontology_store"
    )


def is_enabled() -> bool:
    """总开关：环境变量优先，其次本地 .env。"""
    raw = os.environ.get("DATA_ONTOLOGY_ENABLED")
    if raw is not None:
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    from app.core.config import settings
    return settings.DATA_ONTOLOGY_ENABLED


def is_alignment_enabled() -> bool:
    """预留：结合开关，当前恒读环境变量，默认关。"""
    raw = os.environ.get("DATA_ONTOLOGY_ALIGNMENT_ENABLED", "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}
