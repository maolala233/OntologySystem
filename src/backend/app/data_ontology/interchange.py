# SPDX-License-Identifier: Apache-2.0
"""数据本体互操作：模型文档（YAML）、Apache Ossie 视图、R2RML 导入导出。

三种格式的定位：

- **model（本平台原生）**：`data-ontology-model.v1`，一次导出「目录 + Term/属性 +
  关系 + 指标 + 家族」，可原样导回（幂等，只补不删）。用来做环境间迁移与评审留档。
- **ossie**：Apache Ossie 风格的两段式文档（`ontology` + `mapping`）。class = Term，
  object_property = 关系，data_property = 属性；mapping 说明表/列如何变成 class 实例。
  这是单文件 YAML 的子集，不含 Ossie 的 zip 打包。
- **r2rml**：导出在 `service.export_r2rml`；导入在这里解析 Turtle，把 triples map /
  joinCondition 还原成本平台的关系，用来接外部 R2RML 工具链产出的映射。

导入一律**只补不删**：按名字/triple 匹配已有行，缺失的补上，冲突的跳过并计数。
"""

from __future__ import annotations

import datetime
from typing import Any

import yaml

from app.data_ontology.models import (
    DataCatalogColumn,
    DataCatalogTable,
    DataSource,
    SemColumnAttribute,
    SemRelationship,
    SemTerm,
)

DOC_VERSION = "data-ontology-model.v1"
OSSIE_DOC_VERSION = "data-ontology-ossie.v1"


class InterchangeError(RuntimeError):
    """文档格式/结构不合法。"""


# ---------------------------------------------------------------------------
# 原生模型文档
# ---------------------------------------------------------------------------


def build_model_document(
    service: Any, project_id: int, source_id: int | None = None
) -> dict[str, Any]:
    """导出 `data-ontology-model.v1` 文档。"""
    db = service.db
    terms = service.list_terms(project_id, source_id)
    relationships = service.list_relationships(project_id, source_id)
    metrics = service.list_metrics(project_id, source_id)
    families = service.list_families(project_id, source_id)

    source_rows = (
        db.query(DataSource)
        .filter(DataSource.project_id == project_id)
        .order_by(DataSource.id)
        .all()
    )
    sources = [
        {"id": s.id, "name": s.name, "kind": s.kind}
        for s in source_rows
        if source_id is None or s.id == source_id
    ]

    table_query = (
        db.query(DataCatalogTable)
        .join(DataSource, DataSource.id == DataCatalogTable.source_id)
        .filter(DataSource.project_id == project_id)
    )
    if source_id is not None:
        table_query = table_query.filter(DataCatalogTable.source_id == source_id)
    tables = table_query.order_by(DataCatalogTable.id).all()
    table_by_id = {t.id: t for t in tables}
    columns = (
        db.query(DataCatalogColumn)
        .filter(DataCatalogColumn.table_id.in_([t.id for t in tables] or [-1]))
        .order_by(DataCatalogColumn.table_id, DataCatalogColumn.ordinal)
        .all()
    )
    columns_by_table: dict[int, list[DataCatalogColumn]] = {}
    for column in columns:
        columns_by_table.setdefault(column.table_id, []).append(column)

    term_name_by_id = {t["id"]: t["name"] for t in terms}

    return {
        "version": DOC_VERSION,
        "project_id": project_id,
        "generated_at": datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "sources": sources,
        "tables": [
            {
                "name": t.table_name,
                "schema": t.schema_name or "",
                "source": next(
                    (s["name"] for s in sources if s["id"] == t.source_id), None
                ),
                "pk": list(t.pk or []),
                "is_junction": bool(t.is_junction),
                "columns": [
                    {
                        "name": c.column_name,
                        "type": c.data_type,
                        "description": c.description,
                        "is_unique": bool(c.is_unique),
                    }
                    for c in columns_by_table.get(t.id, [])
                ],
            }
            for t in tables
        ],
        "terms": [
            {
                "id": term["id"],
                "name": term["name"],
                "description": term["description"],
                "synonyms": term["synonyms"],
                "concept_uri": term["concept_uri"],
                "generation_status": term["generation_status"],
                "certified": term["certified"],
                "attributes": [
                    {
                        "name": attr["name"],
                        "display_name": attr["display_name"],
                        "source_column": attr["source_column"],
                        "table": table_by_id[attr["table_id"]].table_name
                        if attr["table_id"] in table_by_id
                        else None,
                        "datatype": attr["datatype"],
                        "description": attr["description"],
                        "certified": attr["certified"],
                    }
                    for attr in term["attributes"]
                ],
            }
            for term in terms
        ],
        "relationships": [
            {
                "source_table": rel["source_table"],
                "source_column": rel["source_column"],
                "target_table": rel["target_table"],
                "target_column": rel["target_column"],
                "method": rel["method"],
                "containment": rel.get("containment"),
                "join_verified": rel.get("join_verified"),
                "use_in_join_paths": rel.get("use_in_join_paths", True),
                "rationale": rel.get("rationale"),
            }
            for rel in relationships
        ],
        "metrics": [
            {
                "name": metric["name"],
                "description": metric["description"],
                "expression": metric["expression"],
                "source": metric["source"],
                "owner_term": term_name_by_id.get(metric["owner_term_id"]),
                "certified": metric["certified"],
            }
            for metric in metrics
        ],
        "families": [
            {
                "schema": family["schema"],
                "prefix": family["prefix"],
                "members": [
                    {
                        "table": member["table"],
                        "base_name": member["base_name"],
                        "term": member["term_name"],
                    }
                    for member in family["members"]
                ],
            }
            for family in families
        ],
    }


def dump_yaml(document: dict[str, Any]) -> str:
    return yaml.safe_dump(document, allow_unicode=True, sort_keys=False)


def load_document(text: str) -> dict[str, Any]:
    """解析 YAML/JSON 文本并校验版本号。"""
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:  # pragma: no cover - 取决于输入
        raise InterchangeError(f"YAML 解析失败：{exc}") from exc
    if not isinstance(document, dict):
        raise InterchangeError("文档必须是 YAML/JSON 对象")
    version = str(document.get("version") or "")
    if version not in {DOC_VERSION, OSSIE_DOC_VERSION}:
        raise InterchangeError(
            f"不支持的文档版本 {version!r}，期望 {DOC_VERSION} 或 {OSSIE_DOC_VERSION}"
        )
    if version == OSSIE_DOC_VERSION:
        document = ossie_to_model_document(document)
    return document


# ---------------------------------------------------------------------------
# Apache Ossie 视图
# ---------------------------------------------------------------------------


def to_ossie_document(document: dict[str, Any]) -> dict[str, Any]:
    """模型文档 → Ossie 风格的 `ontology` + `mapping` 两段。"""
    if document.get("version") != DOC_VERSION:
        raise InterchangeError("只有原生模型文档可以转换为 Ossie 文档")

    term_by_name = {t["name"]: t for t in document.get("terms", [])}
    table_names = {t["name"] for t in document.get("tables", [])}
    term_of_table: dict[str, str] = {}
    for term in document.get("terms", []):
        for attr in term.get("attributes", []):
            if attr.get("table"):
                term_of_table.setdefault(attr["table"], term["name"])

    classes = [
        {
            "id": term["id"],
            "uri": term.get("concept_uri") or f"urn:onto:concept/{term['name']}",
            "label": term["name"],
            "description": term.get("description"),
            "synonyms": term.get("synonyms") or [],
        }
        for term in document.get("terms", [])
    ]

    data_properties = []
    for term in document.get("terms", []):
        for attr in term.get("attributes", []):
            data_properties.append(
                {
                    "id": f"{term['id']}:{attr['source_column']}",
                    "uri": f"urn:onto:property/{term['name']}/{attr['name']}",
                    "domain": term["name"],
                    "column": attr["source_column"],
                    "table": attr.get("table"),
                    "label": attr.get("display_name") or attr.get("name"),
                    "datatype": attr.get("datatype"),
                }
            )

    object_properties = []
    relations = []
    for index, rel in enumerate(document.get("relationships", []), start=1):
        domain_term = term_of_table.get(rel["source_table"])
        range_term = term_of_table.get(rel["target_table"])
        if not domain_term or not range_term:
            continue
        prop = {
            "id": f"op{index}",
            "uri": f"urn:onto:relation/{rel['source_table']}/{rel['source_column']}",
            "domain": domain_term,
            "range": range_term,
            "join": {
                "child_table": rel["source_table"],
                "child_column": rel["source_column"],
                "parent_table": rel["target_table"],
                "parent_column": rel["target_column"],
            },
            "method": rel.get("method"),
            "verified": bool(rel.get("join_verified")),
        }
        object_properties.append(prop)
        relations.append(
            {"property": prop["id"], "from": domain_term, "to": range_term}
        )

    mapping_entities = []
    for table in sorted(table_names):
        term = term_name_for_table(term_of_table, table, term_by_name)
        if term is None:
            continue
        mapping_entities.append(
            {
                "table": table,
                "class": term,
                "id_template": f"urn:onto:instance/{table}/{{pk}}",
                "columns": {
                    prop["column"]: prop["uri"]
                    for prop in data_properties
                    if prop.get("table") == table
                },
            }
        )

    return {
        "version": OSSIE_DOC_VERSION,
        "project_id": document.get("project_id"),
        "generated_at": document.get("generated_at"),
        "ontology": {
            "classes": classes,
            "data_properties": data_properties,
            "object_properties": object_properties,
        },
        "mapping": {"entities": mapping_entities, "relations": relations},
        "metrics": document.get("metrics", []),
    }


def term_name_for_table(
    term_of_table: dict[str, str],
    table: str,
    term_by_name: dict[str, dict[str, Any]],
) -> str | None:
    name = term_of_table.get(table)
    return name if name in term_by_name else None


def ossie_to_model_document(ossie: dict[str, Any]) -> dict[str, Any]:
    """Ossie 风格文档 → 模型文档（导入走同一条路径）。"""
    ontology = ossie.get("ontology") or {}
    mapping = ossie.get("mapping") or {}
    if not ontology.get("classes"):
        raise InterchangeError("Ossie 文档缺少 ontology.classes")

    attributes_by_class: dict[str, list[dict[str, Any]]] = {}
    for prop in ontology.get("data_properties") or []:
        attributes_by_class.setdefault(str(prop.get("domain")), []).append(
            {
                "name": prop.get("label") or prop.get("column"),
                "display_name": prop.get("label"),
                "source_column": prop.get("column"),
                "table": prop.get("table"),
                "datatype": prop.get("datatype"),
                "description": None,
                "certified": False,
            }
        )

    terms = [
        {
            "id": item.get("id"),
            "name": item.get("label"),
            "description": item.get("description"),
            "synonyms": item.get("synonyms") or [],
            "concept_uri": item.get("uri"),
            "generation_status": None,
            "certified": False,
            "attributes": attributes_by_class.get(str(item.get("label")), []),
        }
        for item in ontology.get("classes") or []
        if item.get("label")
    ]

    relationships = []
    for prop in ontology.get("object_properties") or []:
        join = prop.get("join") or {}
        if not join.get("child_column") or not join.get("parent_column"):
            continue
        relationships.append(
            {
                "source_table": join.get("child_table"),
                "source_column": join.get("child_column"),
                "target_table": join.get("parent_table"),
                "target_column": join.get("parent_column"),
                "method": "imported",
                "containment": None,
                "join_verified": None,
                "use_in_join_paths": True,
                "rationale": f"Ossie 导入：{prop.get('uri')}",
            }
        )

    tables = sorted(
        {
            entity.get("table")
            for entity in mapping.get("entities") or []
            if entity.get("table")
        }
    )
    return {
        "version": DOC_VERSION,
        "project_id": ossie.get("project_id"),
        "generated_at": ossie.get("generated_at"),
        "sources": [],
        "tables": [{"name": name, "schema": "", "pk": [], "columns": []} for name in tables],
        "terms": terms,
        "relationships": relationships,
        "metrics": ossie.get("metrics") or [],
        "families": [],
    }


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------


def import_document(
    service: Any,
    document: dict[str, Any],
    *,
    source_id: int | None = None,
) -> dict[str, Any]:
    """把模型文档合并进本平台语义层（只补不删）。"""
    if document.get("version") != DOC_VERSION:
        raise InterchangeError("导入文档必须是原生模型文档或 Ossie 文档")
    db = service.db
    project_id = document.get("project_id")
    if not isinstance(project_id, int):
        raise InterchangeError("文档缺少 project_id")

    stats: dict[str, Any] = {
        "terms_matched": 0,
        "terms_enriched": 0,
        "attributes_enriched": 0,
        "relationships_created": 0,
        "relationships_skipped": 0,
        "metrics_created": 0,
        "metrics_skipped": 0,
        "unmatched_tables": [],
        "unmatched_targets": [],
    }

    # --- catalog 索引（本项目范围内，按表名/列名匹配） ---------------------
    table_query = (
        db.query(DataCatalogTable)
        .join(DataSource, DataSource.id == DataCatalogTable.source_id)
        .filter(DataSource.project_id == project_id)
    )
    if source_id is not None:
        table_query = table_query.filter(DataCatalogTable.source_id == source_id)
    tables = table_query.all()
    table_by_name: dict[str, DataCatalogTable] = {}
    for table in tables:
        table_by_name[table.table_name.casefold()] = table
        if table.schema_name:
            table_by_name[f"{table.schema_name}.{table.table_name}".casefold()] = table
    {t.id: t for t in tables}

    def resolve_table(raw: str) -> DataCatalogTable | None:
        """按表名匹配：`schema.table`、`"schema"."table"`、纯表名都认。"""
        name = str(raw or "").replace('"', "").strip()
        if not name:
            return None
        direct = table_by_name.get(name.casefold())
        if direct is not None:
            return direct
        tail = name.rsplit(".", 1)[-1].strip()
        return table_by_name.get(tail.casefold())
    columns = (
        db.query(DataCatalogColumn)
        .filter(DataCatalogColumn.table_id.in_([t.id for t in tables] or [-1]))
        .all()
    )
    column_by_key = {
        (c.table_id, c.column_name.casefold()): c for c in columns
    }
    attr_by_key = {
        (a.table_id, a.source_column.casefold()): a
        for a in db.query(SemColumnAttribute)
        .filter(SemColumnAttribute.table_id.in_([t.id for t in tables] or [-1]))
        .all()
    }

    # --- 1) Term：按名字匹配，只补空字段 --------------------------------
    term_query = db.query(SemTerm).filter(SemTerm.project_id == project_id)
    if source_id is not None:
        term_query = term_query.filter(SemTerm.source_id == source_id)
    terms_by_name = {t.name.casefold(): t for t in term_query.all()}

    for item in document.get("terms") or []:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        term = terms_by_name.get(name.casefold())
        if term is None:
            continue
        stats["terms_matched"] += 1
        touched = False
        if item.get("description") and not term.description:
            term.description = str(item["description"])[:4000]
            touched = True
        if item.get("synonyms") and not (term.synonyms or []):
            term.synonyms = [str(s) for s in item["synonyms"]][:20]
            touched = True
        if touched:
            stats["terms_enriched"] += 1

        for attr_item in item.get("attributes") or []:
            table_name = str(attr_item.get("table") or attr_item.get("table_name") or "")
            column_name = str(attr_item.get("source_column") or "")
            if not table_name or not column_name:
                continue
            table = resolve_table(table_name)
            if table is None:
                continue
            attr = attr_by_key.get((table.id, column_name.casefold()))
            if attr is None:
                continue
            changed = False
            display = str(attr_item.get("display_name") or "").strip()
            if display and not attr.display_name:
                attr.display_name = display[:255]
                changed = True
            description = str(attr_item.get("description") or "").strip()
            if description and not attr.description:
                attr.description = description[:4000]
                changed = True
            if changed:
                stats["attributes_enriched"] += 1

    db.commit()

    # --- 2) 关系：按 (表, 列) → (表, 列) 还原 -----------------------------
    for rel in document.get("relationships") or []:
        source_table = str(rel.get("source_table") or "")
        target_table = str(rel.get("target_table") or "")
        source_column = str(rel.get("source_column") or "")
        target_column = str(rel.get("target_column") or "")
        if not (source_table and target_table and source_column and target_column):
            continue
        src_table = resolve_table(source_table)
        tgt_table = resolve_table(target_table)
        if src_table is None or tgt_table is None:
            stats["unmatched_tables"].append(f"{source_table}/{target_table}")
            continue
        src_col = column_by_key.get((src_table.id, source_column.casefold()))
        if src_col is None:
            stats["unmatched_targets"].append(f"{source_table}.{source_column}")
            continue
        target_attr = attr_by_key.get((tgt_table.id, target_column.casefold()))
        if target_attr is None:
            stats["unmatched_targets"].append(f"{target_table}.{target_column}")
            continue
        exists = (
            db.query(SemRelationship.id)
            .filter(
                SemRelationship.source_column_id == src_col.id,
                SemRelationship.target_attribute_id == target_attr.id,
            )
            .first()
        )
        if exists is not None:
            stats["relationships_skipped"] += 1
            continue
        db.add(
            SemRelationship(
                project_id=project_id,
                source_column_id=src_col.id,
                target_attribute_id=target_attr.id,
                method=str(rel.get("method") or "imported")[:24],
                containment=rel.get("containment"),
                join_verified=rel.get("join_verified"),
                rationale=(f"文档导入：{rel.get('rationale') or ''}"[:2000] or None),
                use_in_join_paths=bool(rel.get("use_in_join_paths", True)),
            )
        )
        stats["relationships_created"] += 1
    db.commit()

    # --- 3) 指标：名字唯一，冲突跳过 -------------------------------------
    term_id_by_name = {t.name.casefold(): t.id for t in terms_by_name.values()}
    for metric in document.get("metrics") or []:
        name = str(metric.get("name") or "").strip()
        expression = str(metric.get("expression") or "").strip()
        if not name or not expression:
            continue
        if not service._valid_expression(expression):
            stats["metrics_skipped"] += 1
            continue
        owner_name = str(metric.get("owner_term") or "").strip()
        if service._add_metric_safe(
            project_id,
            name,
            expression,
            description=str(metric.get("description") or ""),
            source=str(metric.get("source") or "manual")[:16],
            owner_term_id=term_id_by_name.get(owner_name.casefold()) if owner_name else None,
            source_id=source_id,
        ):
            stats["metrics_created"] += 1
        else:
            stats["metrics_skipped"] += 1
    db.commit()

    stats["unmatched_tables"] = sorted(set(stats["unmatched_tables"]))[:50]
    stats["unmatched_targets"] = sorted(set(stats["unmatched_targets"]))[:50]
    return stats


# ---------------------------------------------------------------------------
# R2RML 导入
# ---------------------------------------------------------------------------


def parse_r2rml(text: str) -> dict[str, Any]:
    """解析 R2RML Turtle → {tables, classes, relationships}。

    取两点：triples map 的 logicalTable/tableName + subjectMap/class（→ 术语名），
    predicateObjectMap 上的 parentTriplesMap + joinCondition（→ 关系）。
    """
    from rdflib import Graph, Namespace
    from rdflib.namespace import RDF

    rr = Namespace("http://www.w3.org/ns/r2rml#")
    graph = Graph()
    try:
        graph.parse(data=text, format="turtle")
    except Exception as exc:  # noqa: BLE001 - 输入格式问题
        raise InterchangeError(f"R2RML 解析失败：{exc}") from exc

    tables: dict[str, dict[str, Any]] = {}
    triples_map_table: dict[Any, str] = {}
    for tm in graph.subjects(RDF.type, rr.TriplesMap):
        logical = graph.value(tm, rr.logicalTable)
        table_name = None
        if logical is not None:
            raw = graph.value(logical, rr.tableName) or graph.value(
                logical, rr.sqlQuery
            )
            if raw is not None:
                table_name = str(raw)
        subject_map = graph.value(tm, rr.subjectMap)
        class_uri = (
            str(graph.value(subject_map, rr["class"])) if subject_map is not None else ""
        )
        label = None
        if class_uri:
            label = class_uri.rstrip("/").rsplit("/", 1)[-1] or None
        qualified = (table_name or "").strip()
        if qualified:
            triples_map_table[tm] = qualified
            entry = tables.setdefault(
                qualified,
                {"name": qualified, "class": label, "columns": set()},
            )
            if label and not entry["class"]:
                entry["class"] = label

    relationships = []
    for tm, table_name in triples_map_table.items():
        for pom in graph.objects(tm, rr.predicateObjectMap):
            object_map = graph.value(pom, rr.objectMap)
            if object_map is None:
                continue
            parent_tm = graph.value(object_map, rr.parentTriplesMap)
            if parent_tm is None or parent_tm not in triples_map_table:
                continue
            join = graph.value(object_map, rr.joinCondition) or graph.value(
                parent_tm, rr.joinCondition
            )
            child_column = str(graph.value(join, rr.child)) if join is not None else ""
            parent_column = str(graph.value(join, rr.parent)) if join is not None else ""
            if not child_column or not parent_column:
                continue
            relationships.append(
                {
                    "source_table": table_name,
                    "source_column": child_column,
                    "target_table": triples_map_table[parent_tm],
                    "target_column": parent_column,
                    "method": "imported",
                }
            )
            tables[table_name]["columns"].add(child_column)

    return {
        "tables": [
            {**value, "columns": sorted(value["columns"])}
            for value in tables.values()
        ],
        "relationships": relationships,
    }


def r2rml_to_model_document(
    text: str, project_id: int, source_id: int | None = None
) -> dict[str, Any]:
    parsed = parse_r2rml(text)
    if not parsed["tables"]:
        raise InterchangeError("R2RML 文档里没有可用的 rr:TriplesMap")
    return {
        "version": DOC_VERSION,
        "project_id": project_id,
        "generated_at": datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "sources": [],
        "tables": [
            {
                "name": table["name"].split("}")[-1],
                "schema": "",
                "pk": [],
                "columns": [{"name": name} for name in table["columns"]],
                "class": table.get("class"),
            }
            for table in parsed["tables"]
        ],
        "terms": [
            {"name": table["class"], "attributes": []}
            for table in parsed["tables"]
            if table.get("class")
        ],
        "relationships": [
            {**rel, "source_table": rel["source_table"].split("}")[-1],
             "target_table": rel["target_table"].split("}")[-1]}
            for rel in parsed["relationships"]
        ],
        "metrics": [],
        "families": [],
    }


def import_r2rml(
    service: Any, text: str, project_id: int, *, source_id: int | None = None
) -> dict[str, Any]:
    document = r2rml_to_model_document(text, project_id, source_id)
    return import_document(service, document, source_id=source_id)
