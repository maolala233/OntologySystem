# SPDX-License-Identifier: Apache-2.0
"""数据本体 Celery 任务（独立 data_semantic 队列，不挤占文档 extract 队列）。"""

from __future__ import annotations

import logging

from app.data_ontology.llm import build_project_llm
from app.data_ontology.models import DataSource
from app.data_ontology.service import DataOntologyService
from app.infrastructure.database import SessionLocal
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="app.data_ontology.tasks.compile_source_task", bind=True)
def compile_source_task(
    self, source_id: int, run_metrics: bool = True, run_id: int | None = None
) -> dict:
    db = SessionLocal()
    try:
        source = db.query(DataSource).filter(DataSource.id == source_id).first()
        if source is None:
            raise ValueError(f"数据源不存在: {source_id}")
        llm = build_project_llm(db, source.project_id)
        service = DataOntologyService(db, llm=llm)
        result = service.compile_source(
            source_id, run_metrics=run_metrics, run_id=run_id
        )
        logger.info("[data-ontology] Celery 编译完成 source=%s, stats=%s", source_id, result)
        return result
    finally:
        db.close()
