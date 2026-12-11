# SPDX-License-Identifier: Apache-2.0
"""互操作测试：模型文档 / Ossie / R2RML 的导出、解析与导入（只补不删）。"""

from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.data_ontology import interchange
from app.data_ontology.models import Base, DataSource, SemMetric, SemRelationship
from app.data_ontology.service import DataOntologyService


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def _make_source(service, project_id, tmp_path):
    db_path = str(tmp_path / "interchange.sqlite")
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute(
            "CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_id INTEGER, "
            "amount REAL, FOREIGN KEY(customer_id) REFERENCES customers(id))"
        )
        conn.execute("INSERT INTO customers VALUES (1,'A'),(2,'B'),(3,'C')")
        conn.execute("INSERT INTO orders VALUES (11,1,100.0),(12,1,200.0),(13,2,50.0)")
    source = DataSource(
        project_id=project_id,
        name="interchange",
        kind="file",
        dialect="sqlite",
        file_path=db_path,
    )
    service.db.add(source)
    service.db.commit()
    service.db.refresh(source)
    return source


def _compiled_service(db, project_id, tmp_path):
    service = DataOntologyService(db, llm=None, data_dir=str(tmp_path / "store"))
    source = _make_source(service, project_id, tmp_path)
    service.scan_source(source.id)
    service.compile_source(source.id, run_metrics=False)
    return service, source


def test_model_document_roundtrip_restores_relationships(db, tmp_path):
    service, source = _compiled_service(db, 1, tmp_path)
    before = service.list_relationships(1, source.id)
    assert before, "编译应产生至少一条关系"

    document = interchange.build_model_document(service, 1, source.id)
    assert document["version"] == interchange.DOC_VERSION
    assert document["terms"]
    text = interchange.dump_yaml(document)

    # 清空关系后按文档导回
    db.query(SemRelationship).delete()
    db.commit()
    assert service.list_relationships(1, source.id) == []

    loaded = interchange.load_document(text)
    stats = interchange.import_document(service, loaded, source_id=source.id)
    assert stats["relationships_created"] >= 1
    after = service.list_relationships(1, source.id)
    assert len(after) == len(before)
    keys = {(r["source_table"], r["source_column"], r["target_column"]) for r in after}
    assert ("orders", "customer_id", "id") in keys


def test_import_is_idempotent(db, tmp_path):
    service, source = _compiled_service(db, 2, tmp_path)
    document = interchange.build_model_document(service, 2, source.id)
    first = interchange.import_document(service, document, source_id=source.id)
    second = interchange.import_document(service, document, source_id=source.id)
    assert first["relationships_created"] == 0  # 已存在，不重复建
    assert second["relationships_skipped"] >= 1


def test_model_document_imports_metrics(db, tmp_path):
    service, source = _compiled_service(db, 3, tmp_path)
    document = interchange.build_model_document(service, 3, source.id)
    document["metrics"] = [
        {
            "name": "导入: 订单总额",
            "description": "文档里的指标",
            "expression": "SELECT SUM(amount) AS total FROM orders",
            "source": "manual",
        }
    ]
    stats = interchange.import_document(service, document, source_id=source.id)
    assert stats["metrics_created"] == 1
    names = {m["name"] for m in service.list_metrics(3, source.id)}
    assert "导入: 订单总额" in names

    # 重名不炸、不重复写
    again = interchange.import_document(service, document, source_id=source.id)
    assert again["metrics_created"] == 0
    assert again["metrics_skipped"] >= 1
    assert db.query(SemMetric).filter(SemMetric.project_id == 3).count() == 1


def test_ossie_export_shape_and_import(db, tmp_path):
    service, source = _compiled_service(db, 4, tmp_path)
    document = interchange.build_model_document(service, 4, source.id)
    ossie = interchange.to_ossie_document(document)

    assert ossie["version"] == interchange.OSSIE_DOC_VERSION
    classes = ossie["ontology"]["classes"]
    assert {c["label"] for c in classes} == {t["name"] for t in document["terms"]}
    props = ossie["ontology"]["object_properties"]
    assert len(props) == len(document["relationships"])
    for prop in props:
        assert prop["join"]["child_column"] and prop["join"]["parent_column"]
        assert prop["domain"] and prop["range"]
    assert osie_entities_have_class(ossie)

    # Ossie 文档可以再导回（识别 version 走 ossie_to_model_document）
    text = interchange.dump_yaml(ossie)
    db.query(SemRelationship).delete()
    db.commit()
    loaded = interchange.load_document(text)
    stats = interchange.import_document(service, loaded, source_id=source.id)
    assert stats["relationships_created"] >= 1


def osie_entities_have_class(ossie: dict) -> bool:
    entities = ossie["mapping"]["entities"]
    return bool(entities) and all(entity.get("class") for entity in entities)


def test_r2rml_export_then_import(db, tmp_path):
    service, source = _compiled_service(db, 5, tmp_path)
    ttl = service.export_r2rml(5, source.id)
    parsed = interchange.parse_r2rml(ttl)
    assert parsed["tables"], "R2RML 应至少解析出一张表"
    assert parsed["relationships"], "R2RML 应至少解析出一条 joinCondition"

    db.query(SemRelationship).delete()
    db.commit()
    stats = interchange.import_r2rml(service, ttl, 5, source_id=source.id)
    assert stats["relationships_created"] >= 1
    rels = service.list_relationships(5, source.id)
    assert any(
        r["source_column"] == "CustomerId" or r["source_column"] == "customer_id"
        for r in rels
    )


def test_load_document_rejects_unknown_version():
    with pytest.raises(interchange.InterchangeError):
        interchange.load_document("version: something-else\nfoo: 1\n")


def test_parse_r2rml_rejects_broken_turtle():
    with pytest.raises(interchange.InterchangeError):
        interchange.parse_r2rml("this is not turtle @@")
