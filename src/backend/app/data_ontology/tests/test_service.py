# SPDX-License-Identifier: Apache-2.0
"""S1/S2/S3 服务编排测试：目录扫描 → Term/属性 → 关系 → 指标 → 映射包。

用独立 SQLite 内存库 + 假 LLM，完全不触碰平台 MySQL 与文档本体表。
"""

from __future__ import annotations

import re
import sqlite3

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.data_ontology.models import (
    Base,
    DataCatalogColumn,
    DataCatalogTable,
    DataCompileRun,
    DataOntologyVersion,
    DataReviewItem,
    DataSource,
    SemColumnAttribute,
    SemMetric,
    SemRelationship,
    SemTerm,
)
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


class FakeLLM:
    """按提示词里的表名/列名返回固定结构，验证清洗与降级逻辑。"""

    def __init__(self, metric: bool = True):
        self.metric = metric

    def __call__(self, system: str, user: str, schema: dict | None):
        if "business description" in system:
            names = re.findall(r"  - ([^\s(]+) \(", user)
            return {
                "descriptions": [
                    {"column_name": name, "description": f"{name} 的业务含义"} for name in names
                ]
            }
        if "foreign keys" in system:
            return {
                "proposals": [
                    {
                        "source_column": "reports_to",
                        "target_table": "employee",
                        "target_column": "employee_id",
                        "reason": "值指向员工主键",
                    }
                ]
            }
        if "business metrics" in system:
            if not self.metric:
                return None
            return {
                "metrics": [
                    {
                        "name": "记录数",
                        "description": "表的行数",
                        "expression": 'SELECT COUNT(*) AS cnt FROM "主表"',
                    }
                ]
            }
        table = re.search(r"Table:\s*([^\n]+)", user)
        table_name = table.group(1).strip() if table else "Table"
        columns = re.findall(r"source_column=([^\s(]+)", user)
        return {
            "terms": [
                {
                    "name": table_name.replace("_", " ").title(),
                    "description": f"{table_name} 业务实体",
                    "attributes": [
                        {"source_column": c, "display_name": c.replace("_", " ").title()}
                        for c in columns
                    ],
                }
            ]
        }


@pytest.fixture()
def sample_db_path(tmp_path):
    csv_path = tmp_path / "customers.csv"
    pd.DataFrame(
        {
            "id": [1, 2, 3],
            "name": ["Alice", "Bob", "Cathy"],
        }
    ).to_csv(csv_path, index=False)
    orders_path = tmp_path / "orders.csv"
    pd.DataFrame(
        {
            "order_id": [11, 12, 13],
            "customer_id": [1, 1, 2],
            "amount": [100.0, 200.0, 50.0],
        }
    ).to_csv(orders_path, index=False)
    return str(csv_path), str(orders_path)


def _make_multi_table_source(service, project_id, tmp_path):
    import sqlite3

    db_path = str(tmp_path / "multi.sqlite")
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute(
            "CREATE TABLE orders (order_id INTEGER PRIMARY KEY, "
            "customer_id INTEGER, amount REAL, "
            "FOREIGN KEY(customer_id) REFERENCES customers(id))"
        )
        conn.execute("INSERT INTO customers VALUES (1,'A'),(2,'B'),(3,'C')")
        conn.execute("INSERT INTO orders VALUES (11,1,100.0),(12,1,200.0),(13,2,50.0)")
    source = DataSource(
        project_id=project_id,
        name="multi",
        kind="file",
        dialect="sqlite",
        file_path=db_path,
    )
    service.db.add(source)
    service.db.commit()
    service.db.refresh(source)
    return source


def test_scan_is_idempotent(db, tmp_path):
    service = DataOntologyService(db, llm=None, data_dir=str(tmp_path / "store"))
    source = service.create_file_source(1, "customers", str(
        _write_csv(tmp_path, "customers.csv", {"id": [1, 2], "name": ["A", "B"]})
    ))
    first = service.scan_source(source.id)
    assert first["tables"] == 1
    assert first["columns"] == 2

    second = service.scan_source(source.id)
    assert second["tables"] == 1
    assert (
        db.query(DataCatalogTable).filter(DataCatalogTable.source_id == source.id).count()
        == 1
    )
    assert (
        db.query(DataCatalogColumn).join(DataCatalogTable).count() == 2
    )


def _write_csv(tmp_path, name, data):
    path = tmp_path / name
    pd.DataFrame(data).to_csv(path, index=False)
    return path


def test_compile_terms_attributes_and_metrics(db, tmp_path, sample_db_path):
    customers_csv, orders_csv = sample_db_path
    service = DataOntologyService(db, llm=FakeLLM(), data_dir=str(tmp_path / "store"))
    c = service.create_file_source(7, "customers", customers_csv)
    o = service.create_file_source(7, "orders", orders_csv)
    service.scan_source(c.id)
    service.scan_source(o.id)

    result = service.compile_source(c.id, run_metrics=True)
    assert result["terms"] == 1
    assert result["attributes"] == 2

    result2 = service.compile_source(o.id, run_metrics=True)
    assert result2["terms"] == 1

    terms = service.list_terms(7)
    names = {t["name"] for t in terms}
    assert "Customers" in names and "Orders" in names
    orders_term = next(t for t in terms if t["name"] == "Orders")
    assert {a["source_column"] for a in orders_term["attributes"]} == {
        "order_id", "customer_id", "amount"
    }

    metrics = service.list_metrics(7)
    assert metrics and metrics[0]["source"] == "table"

    # 增量：再次编译应跳过已有 Term
    third = service.compile_source(c.id, run_metrics=False)
    assert third["terms"] == 0
    assert third["skipped_tables"] == 1


def test_compile_records_stage_timings(db, tmp_path, sample_db_path):
    """每个阶段要带 ms / finished_at（前端的时间线与构建汇总按段用时展示）。"""
    customers_csv, _ = sample_db_path
    service = DataOntologyService(db, llm=FakeLLM(), data_dir=str(tmp_path / "store"))
    source = service.create_file_source(7, "customers", customers_csv)
    service.scan_source(source.id)

    result = service.compile_source(source.id, run_metrics=False)
    run = service.get_run(result["run_id"])
    stages = {stage["name"]: stage for stage in run.stages}

    assert "catalog" in stages
    # 真正跑过的阶段都有用时与结束时刻（没轮到就结束的阶段只标 skipped，不编造用时）
    ran = [stage for stage in run.stages if stage.get("state") == "done"]
    assert ran, run.stages
    for stage in ran:
        assert isinstance(stage.get("ms"), int) and stage["ms"] >= 0, stage
        assert stage.get("finished_at"), stage
    # 未开启指标的阶段应标成 skipped，别一直挂着"进行中"
    assert stages["metrics"]["state"] == "skipped"


def test_declared_relationship(db, tmp_path):
    service = DataOntologyService(db, llm=FakeLLM(metric=False), data_dir=str(tmp_path / "store"))
    source = _make_multi_table_source(service, 3, tmp_path)
    service.scan_source(source.id)
    service.compile_source(source.id, run_metrics=False)

    rels = service.list_relationships(3)
    declared = [r for r in rels if r["method"] == "declared"]
    assert declared, "orders.customer_id -> customers.id 应走声明外键直通"
    assert declared[0]["source_table"] == "orders"
    assert declared[0]["target_table"] == "customers"


def test_inferred_relationship_by_value_and_join(db, tmp_path):
    """同一数据源内、无声明外键时，靠名字候选 + 值包含 + join 探测推断。"""
    db_path = str(tmp_path / "inferred.sqlite")
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL)")
        conn.execute("INSERT INTO customers VALUES (1,'A'),(2,'B'),(3,'C')")
        conn.execute("INSERT INTO orders VALUES (11,1,100.0),(12,1,200.0),(13,2,50.0)")
    service = DataOntologyService(db, llm=FakeLLM(metric=False), data_dir=str(tmp_path / "store"))
    source = DataSource(
        project_id=13,
        name="inferred",
        kind="file",
        dialect="sqlite",
        file_path=db_path,
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    service.scan_source(source.id)
    service.compile_source(source.id, run_metrics=False)

    inferred = [r for r in service.list_relationships(13) if r["method"] == "value_confirmed"]
    assert inferred, "orders.customer_id -> customers.id 应由值包含 + join 探测推断出来"
    assert inferred[0]["source_table"] == "orders"
    assert inferred[0]["target_table"] == "customers"
    assert inferred[0]["containment"] == 1.0
    assert inferred[0]["join_verified"] is True


def test_llm_fk_pick_for_weak_name(db, tmp_path):
    """名字规则抓不到的外键（reports_to，自引用）由 LLM 选目标 + 值包含 + join 确认。"""
    db_path = str(tmp_path / "employee.sqlite")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE employee (employee_id INTEGER PRIMARY KEY, reports_to INTEGER, name TEXT)"
        )
        conn.execute("INSERT INTO employee VALUES (1,NULL,'A'),(2,1,'B'),(3,1,'C')")
    service = DataOntologyService(db, llm=FakeLLM(metric=False), data_dir=str(tmp_path / "store"))
    source = DataSource(
        project_id=21, name="employee", kind="file", dialect="sqlite", file_path=db_path
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    service.scan_source(source.id)
    service.compile_source(source.id, run_metrics=False)

    rels = service.list_relationships(21)
    picked = [r for r in rels if r["method"] == "llm_pick"]
    assert picked, rels
    assert picked[0]["source_column"] == "reports_to"
    assert picked[0]["target_table"] == "employee"
    assert picked[0]["target_column"] == "employee_id"
    assert picked[0]["join_verified"] is True


def test_junction_detection_by_all_key_columns(db, tmp_path):
    """复合主键且所有列都是主键 = 纯键桥表，不建 Term。"""
    db_path = str(tmp_path / "junction.sqlite")
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE playlist (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("CREATE TABLE track (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute(
            "CREATE TABLE playlist_track (playlist_id INTEGER, track_id INTEGER, "
            "PRIMARY KEY (playlist_id, track_id))"
        )
        conn.execute("INSERT INTO playlist VALUES (1,'P')")
        conn.execute("INSERT INTO track VALUES (1,'T')")
        conn.execute("INSERT INTO playlist_track VALUES (1,1)")
    service = DataOntologyService(db, llm=FakeLLM(metric=False), data_dir=str(tmp_path / "store"))
    source = DataSource(
        project_id=31, name="junction", kind="file", dialect="sqlite", file_path=db_path
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    service.scan_source(source.id)
    result = service.compile_source(source.id, run_metrics=False)

    tables = {
        t.table_name: t
        for t in db.query(DataCatalogTable).filter(DataCatalogTable.source_id == source.id).all()
    }
    assert tables["playlist_track"].is_junction is True
    assert result["junction_tables"] == 1
    assert result["terms"] == 2  # playlist + track，桥表不建 Term


def test_extension_table_detection(db, tmp_path):
    """CUSTOMER_DETAILS 的键指向 CUSTOMER，method=extension_key。"""
    db_path = str(tmp_path / "extension.sqlite")
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE customer (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute(
            "CREATE TABLE customer_details (id INTEGER PRIMARY KEY, phone TEXT, address TEXT)"
        )
        conn.execute("INSERT INTO customer VALUES (1,'A'),(2,'B')")
        conn.execute("INSERT INTO customer_details VALUES (1,'111','X'),(2,'222','Y')")
    service = DataOntologyService(db, llm=FakeLLM(metric=False), data_dir=str(tmp_path / "store"))
    source = DataSource(
        project_id=32, name="extension", kind="file", dialect="sqlite", file_path=db_path
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    service.scan_source(source.id)
    result = service.compile_source(source.id, run_metrics=False)

    assert result["extensions"] == 1
    rels = service.list_relationships(32)
    ext = [r for r in rels if r["method"] == "extension_key"]
    assert ext and ext[0]["source_table"] == "customer_details"
    assert ext[0]["target_table"] == "customer"
    child = (
        db.query(DataCatalogTable)
        .filter(DataCatalogTable.source_id == source.id, DataCatalogTable.table_name == "customer_details")
        .first()
    )
    assert child.extension_of_table_id is not None


def test_term_families_by_prefix(db, tmp_path):
    """OLD_CUSTOMERS / NEW_CUSTOMERS 归为两个前缀家族。"""
    db_path = str(tmp_path / "family.sqlite")
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE OLD_CUSTOMERS (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("CREATE TABLE NEW_CUSTOMERS (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO OLD_CUSTOMERS VALUES (1,'A')")
        conn.execute("INSERT INTO NEW_CUSTOMERS VALUES (1,'A')")
    service = DataOntologyService(db, llm=FakeLLM(metric=False), data_dir=str(tmp_path / "store"))
    source = DataSource(
        project_id=33, name="family", kind="file", dialect="sqlite", file_path=db_path
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    service.scan_source(source.id)
    result = service.compile_source(source.id, run_metrics=False)

    assert result["families"] == 2
    families = service.list_families(33)
    prefixes = {f["prefix"] for f in families}
    assert prefixes == {"OLD", "NEW"}
    assert all(m["base_name"] == "CUSTOMERS" for f in families for m in f["members"])


def test_pii_masked_and_descriptions_generated(db, tmp_path):
    csv_path = _write_csv(
        tmp_path,
        "customers.csv",
        {
            "customer_id": [1, 2],
            "email": ["a@x.com", "b@x.com"],
            "phone": ["111", "222"],
            "name": ["A", "B"],
        },
    )
    service = DataOntologyService(db, llm=FakeLLM(metric=False), data_dir=str(tmp_path / "store"))
    source = service.create_file_source(41, "pii", str(csv_path))
    stats = service.scan_source(source.id, generate_descriptions=True)

    columns = {
        c.column_name: c
        for c in db.query(DataCatalogColumn)
        .join(DataCatalogTable)
        .filter(DataCatalogTable.source_id == source.id)
        .all()
    }
    assert columns["email"].is_pii is True
    assert columns["email"].sample_values == []
    assert columns["phone"].is_pii is True
    assert stats["pii"] >= 2
    assert stats["described"] >= 1
    assert columns["name"].description


def test_family_mirrored_edges(db, tmp_path):
    db_path = str(tmp_path / "family_edges.sqlite")
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE OLD_CUSTOMERS (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("CREATE TABLE NEW_CUSTOMERS (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute(
            "CREATE TABLE OLD_ORDERS (id INTEGER PRIMARY KEY, customer_id INTEGER, "
            "FOREIGN KEY(customer_id) REFERENCES OLD_CUSTOMERS(id))"
        )
        conn.execute(
            "CREATE TABLE NEW_ORDERS (id INTEGER PRIMARY KEY, customer_id INTEGER, "
            "FOREIGN KEY(customer_id) REFERENCES NEW_CUSTOMERS(id))"
        )
        conn.execute("INSERT INTO OLD_CUSTOMERS VALUES (1,'A')")
        conn.execute("INSERT INTO NEW_CUSTOMERS VALUES (1,'A')")
        conn.execute("INSERT INTO OLD_ORDERS VALUES (1,1)")
        conn.execute("INSERT INTO NEW_ORDERS VALUES (1,1)")
    service = DataOntologyService(db, llm=FakeLLM(metric=False), data_dir=str(tmp_path / "store"))
    source = DataSource(
        project_id=42, name="family_edges", kind="file", dialect="sqlite", file_path=db_path
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    service.scan_source(source.id)
    result = service.compile_source(source.id, run_metrics=False)

    assert result["families"] == 2
    families = service.list_families(42)
    assert {f["prefix"] for f in families} == {"OLD", "NEW"}
    assert all(len(f["members"]) == 2 for f in families)


def test_review_approve_certifies_term(db, tmp_path):
    service = DataOntologyService(db, llm=None, data_dir=str(tmp_path / "store"))
    source = service.create_file_source(43, "review", str(
        _write_csv(tmp_path, "review.csv", {"a": [1], "b": [2]})
    ))
    service.scan_source(source.id, generate_descriptions=False)
    service.compile_source(source.id, run_metrics=False)

    reviews = service.list_reviews(43)
    assert reviews and reviews[0]["status"] == "pending"
    decision = service.decide_review(43, reviews[0]["id"], "approve", decided_by=1)
    assert decision["status"] == "approved"
    term = db.query(SemTerm).filter(SemTerm.project_id == 43).first()
    assert term is not None and term.certified is True


def test_default_join_selection(db, tmp_path):
    """同一表对多条关系时，只保留一条 use_in_join_paths=true。"""
    db_path = str(tmp_path / "joins.sqlite")
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute(
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, "
            "billing_customer_id INTEGER, "
            "FOREIGN KEY(customer_id) REFERENCES customers(id), "
            "FOREIGN KEY(billing_customer_id) REFERENCES customers(id))"
        )
        conn.execute("INSERT INTO customers VALUES (1,'A'),(2,'B')")
        conn.execute("INSERT INTO orders VALUES (1,1,2)")
    service = DataOntologyService(db, llm=FakeLLM(metric=False), data_dir=str(tmp_path / "store"))
    source = DataSource(
        project_id=51, name="joins", kind="file", dialect="sqlite", file_path=db_path
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    service.scan_source(source.id, generate_descriptions=False)
    result = service.compile_source(source.id, run_metrics=False)

    assert result["relationships"] == 2
    assert result["default_joins"] == 1
    rels = (
        db.query(SemRelationship)
        .filter(SemRelationship.project_id == 51)
        .all()
    )
    assert sum(1 for r in rels if r.use_in_join_paths) == 1
    assert sum(1 for r in rels if not r.use_in_join_paths) == 1


def test_graph_view_and_run_stages(db, tmp_path):
    db_path = str(tmp_path / "graph.sqlite")
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute(
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL, "
            "FOREIGN KEY(customer_id) REFERENCES customers(id))"
        )
        conn.execute("INSERT INTO customers VALUES (1,'A'),(2,'B')")
        conn.execute("INSERT INTO orders VALUES (1,1,10.0),(2,2,20.0)")
    service = DataOntologyService(db, llm=FakeLLM(metric=False), data_dir=str(tmp_path / "store"))
    source = DataSource(
        project_id=61, name="graph", kind="file", dialect="sqlite", file_path=db_path
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    service.scan_source(source.id, generate_descriptions=False)
    service.compile_source(source.id, run_metrics=False)

    run = service.latest_run(source.id)
    assert run is not None and run.status == "completed"
    names = {s["name"] for s in (run.stages or [])}
    assert {
        "catalog",
        "terms",
        "relationships",
        "default_joins",
        "snapshot",
    } <= names

    graph = service.graph_view(61, source.id)
    kinds = {n["kind"] for n in graph["nodes"]}
    assert {"table", "term", "attribute"} <= kinds
    assert any(e["kind"] == "fk" for e in graph["edges"])
    assert any(e["kind"] == "represents" for e in graph["edges"])


def test_bridge_metric_and_r2rml_export(db, tmp_path):
    db_path = str(tmp_path / "bridge.sqlite")
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE playlist (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("CREATE TABLE track (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute(
            "CREATE TABLE playlist_track (playlist_id INTEGER, track_id INTEGER, "
            "PRIMARY KEY (playlist_id, track_id), "
            "FOREIGN KEY(playlist_id) REFERENCES playlist(id), "
            "FOREIGN KEY(track_id) REFERENCES track(id))"
        )
        conn.execute("INSERT INTO playlist VALUES (1,'P')")
        conn.execute("INSERT INTO track VALUES (1,'T')")
        conn.execute("INSERT INTO playlist_track VALUES (1,1)")
    service = DataOntologyService(db, llm=FakeLLM(metric=True), data_dir=str(tmp_path / "store"))
    source = DataSource(
        project_id=71, name="bridge", kind="file", dialect="sqlite", file_path=db_path
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    service.scan_source(source.id, generate_descriptions=False)
    result = service.compile_source(source.id, run_metrics=True)

    assert result["bridge_metrics"] >= 1
    metrics = service.list_metrics(71, source.id)
    assert any(m["source"] == "bridgeTable" for m in metrics), metrics

    ttl = service.export_r2rml(71, source.id)
    assert "TriplesMap" in ttl
    assert "rr:subjectMap" in ttl


def test_history_metric_from_recorded_sql(db, tmp_path):
    service = DataOntologyService(db, llm=FakeLLM(metric=False), data_dir=str(tmp_path / "store"))
    source = service.create_file_source(81, "history", str(
        _write_csv(tmp_path, "history.csv", {"id": [1, 2], "amount": [10.0, 20.0]})
    ))
    service.scan_source(source.id, generate_descriptions=False)
    service.record_query_history(
        source.id, "SELECT SUM(amount) AS revenue FROM history", "总收入"
    )
    result = service.compile_source(source.id, run_metrics=True)

    assert result["history_metrics"] >= 1
    metrics = service.list_metrics(81)
    assert any(m["source"] == "history" for m in metrics), metrics


def test_fallback_without_llm_and_review_item(db, tmp_path):
    service = DataOntologyService(db, llm=None, data_dir=str(tmp_path / "store"))
    source = service.create_file_source(5, "plain", str(
        _write_csv(tmp_path, "plain.csv", {"a": [1], "b": [2]})
    ))
    service.scan_source(source.id)
    service.compile_source(source.id, run_metrics=False)

    term = db.query(SemTerm).filter(SemTerm.project_id == 5).first()
    assert term is not None
    assert term.generation_status == "fallback"
    review = db.query(DataReviewItem).filter(DataReviewItem.project_id == 5).first()
    assert review is not None and review.item_type == "new_term"


def test_bundle_and_version(db, tmp_path):
    service = DataOntologyService(db, llm=FakeLLM(metric=False), data_dir=str(tmp_path / "store"))
    source = _make_multi_table_source(service, 9, tmp_path)
    service.scan_source(source.id)
    service.compile_source(source.id, run_metrics=False)

    bundle = service.export_bundle(9)
    assert bundle["schema_version"] == "mapping-bundle.v1"
    assert len(bundle["concepts"]) == 2
    assert bundle["properties"]
    assert bundle["relations"]
    # 结合接缝：class_ref 预留且为 NULL
    assert all(c["class_ref"] is None for c in bundle["concepts"])
    assert all(c["concept_uri"].startswith("urn:onto:9:concept/") for c in bundle["concepts"])

    version = (
        db.query(DataOntologyVersion)
        .filter(DataOntologyVersion.project_id == 9)
        .order_by(DataOntologyVersion.version_no.desc())
        .first()
    )
    assert version is not None
    assert version.checksum and len(version.checksum) == 64
    assert version.stats["terms"] == 2


def test_delete_source_purges_derived_data(db, tmp_path):
    """删数据源必须连带清掉目录/语义/关系/指标，否则页面上留下“来源为空”的重复 Term。"""
    service = DataOntologyService(db, llm=FakeLLM(metric=False), data_dir=str(tmp_path / "store"))
    keep = _make_multi_table_source(service, 71, tmp_path)
    service.scan_source(keep.id)
    service.compile_source(keep.id, run_metrics=True)
    second_dir = tmp_path / "second"
    second_dir.mkdir()
    doomed = _make_multi_table_source(service, 71, second_dir)
    service.scan_source(doomed.id)
    service.compile_source(doomed.id, run_metrics=True)

    assert db.query(SemTerm).filter(SemTerm.source_id == doomed.id).count() > 0
    assert (
        db.query(DataCatalogTable).filter(DataCatalogTable.source_id == doomed.id).count() > 0
    )

    service.delete_source(doomed.id)

    assert db.query(SemTerm).filter(SemTerm.source_id == doomed.id).count() == 0
    assert (
        db.query(DataCatalogTable).filter(DataCatalogTable.source_id == doomed.id).count() == 0
    )
    assert db.query(SemMetric).filter(SemMetric.source_id == doomed.id).count() == 0
    assert db.query(DataCompileRun).filter(DataCompileRun.source_id == doomed.id).count() == 0
    # 关系不能悬空：本源每条关系的列/属性都必须还在
    dangling = (
        db.query(SemRelationship)
        .outerjoin(
            DataCatalogColumn, DataCatalogColumn.id == SemRelationship.source_column_id
        )
        .outerjoin(
            SemColumnAttribute, SemColumnAttribute.id == SemRelationship.target_attribute_id
        )
        .filter((DataCatalogColumn.id.is_(None)) | (SemColumnAttribute.id.is_(None)))
        .count()
    )
    assert dangling == 0
    # 保留的源不受影响
    assert db.query(SemTerm).filter(SemTerm.source_id == keep.id).count() > 0
    assert len(service.list_relationships(71, keep.id)) > 0


def test_history_metric_name_falls_back_to_question() -> None:
    """历史 SQL 沉淀的指标名不能是 SQL 片段（2026-12-11）。

    早期直接取 AS 别名，没有再退回表达式，图谱上就长出 `t1`、`COUNT "t1"."订单ID"`
    这样的节点。规则：中文别名 > 提问 > 可读别名 > 兜底。
    """
    from app.data_ontology.service import _readable_metric_name

    # 没有 AS，退回提问
    assert (
        _readable_metric_name('SELECT COUNT("t1"."订单ID") FROM "订单"', "一共有多少订单", "历史查询 #7")
        == "一共有多少订单"
    )
    # 裸表别名 t1 不算名字
    assert _readable_metric_name('SELECT 1 AS t1 FROM "订单"', "订单量", "历史查询 #8") == "订单量"
    # 中文别名优先
    assert (
        _readable_metric_name('SELECT COUNT(*) AS 订单总数 FROM "订单"', "多少订单", "历史查询 #9")
        == "订单总数"
    )
    # 长提问截断，短的不动
    long_q = "客户都来自哪些城市，各有多少客户，以及这些城市里订单金额最高的前十名是谁"
    assert _readable_metric_name('SELECT COUNT(*) FROM "客户"', long_q, "x").endswith("…")
    # 什么都没给时用兜底（不返回 SQL 片段）
    assert _readable_metric_name("SELECT COUNT(id) FROM t", None, "历史查询 #10") == "历史查询 #10"
    # 英文别名里的括号是正经名字（Average Deal Duration (Days)），不能当成 SQL 片段
    assert (
        _readable_metric_name(
            'SELECT AVG(x) AS "Average Deal Duration (Days)" FROM "deal"', None, "f"
        )
        == "Average Deal Duration (Days)"
    )
    # 带表别名的列引用（COUNT "t1"."订单ID"）不是名字
    assert (
        _readable_metric_name('SELECT COUNT("t1"."订单ID") FROM "订单" AS t1', "订单数", "f")
        == "订单数"
    )
