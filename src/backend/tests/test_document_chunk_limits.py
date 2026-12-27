"""超长单元格、稀疏宽表与 MySQL TEXT 写入边界回归。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.adapters.chunking import ChunkParams, chunk_text
from app.adapters.structure_expand import mapping_hit
from app.services.parser import _parse_excel, _sheet_md


@pytest.mark.parametrize("encoding,sep", [("utf-8-sig", ","), ("gb18030", ";"), ("utf-16", "\t")])
def test_csv_upload_parse_and_chunk(db, project, user, monkeypatch, encoding, sep):
    import asyncio
    from io import BytesIO
    from pathlib import Path
    from fastapi import UploadFile
    from app.api import documents
    from app.adapters.parsing import parse_document

    stored = {}
    def put(bucket, key, path, **kwargs):
        stored[key] = Path(path).read_bytes()
    storage = SimpleNamespace(build_key=lambda pid, name: name, put_file=put)
    monkeypatch.setattr(documents, "get_minio_client", lambda: storage)
    monkeypatch.setattr(documents, "_reject_if_building", lambda *a, **kw: None)
    name = "客户.CSV"
    content = f'编号{sep}说明\r\n001{sep}"北京{sep}上海\n甲|乙"'.encode(encoding)
    result = asyncio.run(documents.upload_documents(
        project.id, [UploadFile(BytesIO(content), filename=name)], False, "auto", user, db))
    assert result["saved"][0]["filename"] == name
    md = parse_document(stored[name], name).full_text_md
    assert f"| 001 | 北京{sep}上海；甲|乙 |" in md
    assert "编号" in md and len(md.splitlines()) == 3
    assert "001" in chunk_text(md, ChunkParams(chunk_size=500))[0].text


def _check_spans(md, chunks, size):
    end = 0
    for i, chunk in enumerate(chunks):
        assert chunk.chunk_index == i
        assert 0 < len(chunk.text) <= size
        assert len(chunk.text.encode("utf-8")) <= 65_535
        assert md[chunk.start_index : chunk.end_index] == chunk.text
        assert not md[end : chunk.start_index].strip()
        assert chunk.end_index > end
        end = chunk.end_index
    assert not md[end:].strip()


@pytest.mark.parametrize("overlap", [0, 0.15, 0.5])
def test_long_table_cell_retains_context_and_neighbour_rows(overlap):
    header = "| 编号 | 描述 |\n| --- | --- |"
    md = f"开头\n{header}\n| A | 短行 |\n| B | " + "拓扑🧩；" * 8000 + " |\n| C | 尾行 |"
    chunks = chunk_text(md, ChunkParams(chunk_size=500, overlap_ratio=overlap))
    _check_spans(md, chunks, 500)
    assert all(c.meta.get("table_header") == header for c in chunks[1:])
    assert "| A | 短行 |" in chunks[1].text
    assert "| C | 尾行 |" in chunks[-1].text
    assert any(c.start_index < prev.end_index for prev, c in zip(chunks, chunks[1:])) == bool(overlap)


@pytest.mark.parametrize("wrapper", ["{}", "```\n{}\n```", "| {} |", "| 名字 |\n| --- |\n| {} |"])
def test_oversized_manual_chunk_size_is_safe_for_utf8mb4(wrapper):
    md = wrapper.format("🧩" * 50000)
    chunks = chunk_text(md, ChunkParams(chunk_size=100000))
    _check_spans(md, chunks, 100000)
    assert all(len(c.meta.get("table_header", "")) <= 16383 for c in chunks)


def test_sparse_xlsx_preserves_overflow_columns_and_merged_cells(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append(["编号", "描述", "备注"])
    ws.append(["A", "合并值"])
    ws.merge_cells("B2:C2")
    ws.append(["B", "中" * 30000])
    ws.cell(3, 16384, "最右列")
    ws.append(["C", None, "结束"])
    path = tmp_path / "wide.xlsx"
    wb.save(path)
    md = _parse_excel(str(path))
    assert "| A | 合并值 | 合并值 |\n" in md
    assert "| C |  | 结束 |\n" in md
    assert md.count("最右列") == 1
    assert next(line for line in md.splitlines() if "最右列" in line).count("|") == 16385
    assert len(md) < 81000
    chunks = chunk_text(md)
    _check_spans(md, chunks, 1200)
    assert all("编号" in c.meta["table_header"] for c in chunks)


def test_oversized_header_is_stored_once():
    header = "长表头" * 10000
    md = _sheet_md("表", [header], [["数据" * 400] for _ in range(10)])
    assert md.count(header) == 1
    chunks = chunk_text(md)
    _check_spans(md, chunks, 1200)
    assert all("table_header" not in c.meta for c in chunks)


def test_partial_row_cannot_be_handled_by_whole_row_mapping():
    header = "| 编号 | 描述 |\n| --- | --- |"
    maps = [{"signature": "编号|描述"}]
    assert mapping_hit(header + "\n| A | 短行 |", header, maps)
    md = header + "\n| B | " + "超长值" * 1000 + " |"
    first = chunk_text(md)[0]
    assert not mapping_hit(first.text, first.meta["table_header"], maps)


def test_failed_chunk_commit_rolls_back_before_recording_error(monkeypatch):
    from app.services import document_pipeline as pipeline

    db = Mock()
    doc = SimpleNamespace(id=3, project_id=1, storage_key="file", filename="f.txt", sha256=pipeline.hashlib.sha256(b"hello").hexdigest())
    db.query.return_value.filter.return_value.with_for_update.return_value.first.return_value = doc
    db.query.return_value.populate_existing.return_value.filter.return_value.with_for_update.return_value.first.return_value = doc
    db.commit.side_effect = [None, RuntimeError("save failed"), None]
    monkeypatch.setattr(pipeline, "SessionLocal", lambda: db)
    monkeypatch.setattr(pipeline, "build_vector_fingerprint", lambda: "test")
    store = Mock()
    store.get_bytes.return_value = b"hello"
    monkeypatch.setattr(pipeline, "get_minio_client", lambda: store)
    for name in ("profile_metric", "set_task_progress", "finish_task_progress"):
        monkeypatch.setattr(pipeline, name, Mock())
    with pytest.raises(RuntimeError, match="save failed"):
        pipeline.run_parse(3, chunk_params={"chunk_size": 100})
    assert doc.parse_status == "failed" and doc.parse_error == "save failed"
    assert [call[0] for call in db.method_calls if call[0] in {"commit", "rollback"}] == [
        "commit",
        "commit",
        "rollback",
        "commit",
    ]


def test_single_long_cell_does_not_disappear_as_header():
    value = "单元格" * 10000
    md = _sheet_md("单行", [value], [])
    assert value in md
    _check_spans(md, chunk_text(md), 1200)


def _chunks_as_rows(md, size=180):
    chunks = chunk_text(md, ChunkParams(chunk_size=size))
    _check_spans(md, chunks, size)
    return [dict(index=c.chunk_index, doc="sample", text=c.text, meta=c.meta) for c in chunks]


def test_long_csv_record_keeps_boundaries_and_row_identity():
    import csv
    import io
    import json

    from app.adapters.explicit_graph import ExplicitGraphs
    from app.adapters.extraction import ExtractionResult, SchemaExtractionResult
    from app.adapters.parsing import _parse_csv
    from app.tasks.extract_tasks import _tbox_from_graph

    graph = {
        "vertices": [
            {"id": 0, "name": "手稿", "type": "文献", "data": '中文|],{"' * 23000},
            {"id": 1, "name": "展厅", "type": "地点"},
        ],
        "links": [{"source": 0, "target": 1, "relation": "收藏于"}] * 2,
    }
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["编号", "内容", "部门"])
    for code in ("X01", "X02"):
        writer.writerow([code, json.dumps(graph, ensure_ascii=False, indent=2), "馆藏部"])
    md = _parse_csv(buf.getvalue().encode())
    rows = _chunks_as_rows(md, size=1200)
    assert {c["meta"]["record_fields"]["编号"] for c in rows} == {"X01", "X02"}
    assert all(c["meta"]["record_fields"]["部门"] == "馆藏部" for c in rows)
    schema = SchemaExtractionResult()
    scan = ExplicitGraphs()
    assert not scan.consume(rows)
    scan.merge_schema(schema)
    tbox = _tbox_from_graph({"schema": {**schema.model_dump(), "explicit_graph": True}})
    instances = ExplicitGraphs()
    assert not instances.consume(rows, tbox=tbox)
    assert instances.stats() == dict(records=2, nodes=4, edges=2, duplicates=2, invalid=0)
    result = ExtractionResult()
    instances.merge_instances(result)
    entities = {e.label: e for e in result.entities}
    assert len(entities) == 4
    assert entities["手稿"].props["data"] == graph["vertices"][0]["data"]
    for r in result.relations:
        assert entities[r.subject_label].props["编号"] == entities[r.object_label].props["编号"]
        assert r.evidence in rows[r.chunk_index]["text"]
        assert md[r.locator["start"] : r.locator["end"]] == r.evidence
    # 人工约束不允许反向关系时，按常规抽取流程处理。
    tbox["object_properties"]["收藏于"]["range"] = "文献"
    assert ExplicitGraphs().consume(rows, tbox=tbox) == rows


def test_plain_json_and_malformed_records_are_distinguished():
    from app.adapters.explicit_graph import ExplicitGraphs

    rows = _chunks_as_rows('{"items":["a", "b"]}')
    assert ExplicitGraphs().consume(rows) == rows
    graph = '{"nodes":[{"id":"a"}],"edges":[{"from":"a","to":"b"}]}'
    with pytest.raises(ValueError, match="未定义"):
        ExplicitGraphs().consume(_chunks_as_rows(graph, 20))
    rows = _chunks_as_rows(graph.replace('"b"', '"a"'), 20)
    with pytest.raises(ValueError, match="不连续"):
        ExplicitGraphs().consume(rows[:1] + rows[2:])
    tail = dict(index=len(rows), doc="other", text="正常文本", meta={})
    assert ExplicitGraphs().consume([*rows, tail]) == [tail]


def test_excel_restore_requires_parseable_continuation():
    from app.adapters.structured_records import restore_excel_records

    prefix = '{"data":"' + "x" * (32767 - len('{"data":"'))
    row = ['end""', '""n"":1}"', "尾列"]
    assert restore_excel_records([["A", prefix], row]) == [["A", prefix + 'end","n":1}', "尾列"]]
    other = ["普通行", '""', "同名"]
    assert restore_excel_records([["A", prefix], other]) == [["A", prefix], other]


def test_quote_context_is_confined_to_the_matching_record():
    from app.adapters.retrieval import RetrievalQuery, RetrievedSource, _build_user_prompt, _document_context

    def part(i, start, text, record):
        return SimpleNamespace(
            document_id=1,
            chunk_index=i,
            text=text,
            char_start=start,
            char_end=start + len(text),
            meta={"record_start": record, "record_fields": {"档号": "A72"}},
        )

    long_text = "正文" * 1600 + "校对码XH-73029"
    rows = [
        part(0, 0, "前文", 0),
        part(1, 2, long_text, 0),
        part(2, 2 + len(long_text), "同一行后文", 0),
        part(3, 7 + len(long_text), "别的记录", 7 + len(long_text)),
    ]
    db = Mock()
    db.query.return_value.join.return_value.filter.return_value = rows
    query = RetrievalQuery(project_id=2, question="XH-73029 的校对码")
    sources = [RetrievedSource(doc_file="f", quote="", source_document_id=1, chunk_index=i) for i in (1, 2)]
    _document_context(sources, query, db)
    assert all("档号=A72" in s.quote and "别的记录" not in s.quote for s in sources)
    assert "同一行后文" in sources[0].quote
    assert "XH-73029" in _build_user_prompt(query.question, sources[:1]).split("【参考信息列表】")[1]


def test_partial_vector_failures_are_not_counted():
    from app.infrastructure.vector_client import VectorStoreManager

    vm = Mock(spec=VectorStoreManager)
    vm.is_enabled = True
    vm.collection = Mock()
    vm.collection.query.return_value = []
    vm.embedding_dim = 2
    vm.get_embeddings.return_value = [[0, 0], [1, 2]]
    n = VectorStoreManager.insert_data(vm, ["无效", "原文"], [{}, {"record_context": "编号=A2"}])
    assert n == 1
    vm.get_embeddings.assert_called_once_with(["无效", "编号=A2\n原文"])
    assert vm.collection.insert.call_args.args[0][1] == ["原文"]


def test_record_prompt_preserves_non_json_field_context():
    from app.adapters.extraction import _chunk_iter, _prompt_header, _record_metadata

    md = "| 批次 | 观测 | 地址 |\n| --- | --- | --- |\n| X21 | " + "天气正常" * 800 + " | 西湾 |"
    rows = _chunks_as_rows(md, 256)
    meta = _record_metadata(rows)
    for idx, text, _, header in _chunk_iter(rows):
        assert "西湾" not in header
        prompt = _prompt_header(header, meta[idx])
        assert "批次=X21" in prompt and "地址=西湾" in prompt and "字段=观测" in prompt


def test_truncated_record_is_reported_and_never_becomes_an_edge():
    from app.adapters.explicit_graph import ExplicitGraphs

    record = '{"nodes":[{"id":"X","name":"' + "文" * 32767
    rows = _chunks_as_rows("| 范围 | 详情 |\n| --- | --- |\n| L1 | " + record + " |")
    assert all(r["meta"]["record_format"] == "incomplete" for r in rows)
    with pytest.raises(ValueError, match="不完整"):
        ExplicitGraphs().consume(rows)
    graph = ExplicitGraphs()
    text = dict(index=len(rows), doc="text", text="单独的普通记录", meta={})
    assert graph.consume([*rows, text]) == [text]
    assert graph.stats()["invalid"] == 1 and not graph.relations


def test_instance_question_keeps_explicit_edge_for_definition_wording(monkeypatch):
    from app.adapters import retrieval

    query = retrieval.RetrievalQuery(project_id=3, question="蓝雨手稿的收藏地点是什么？", use_inferred=False)
    entity = SimpleNamespace(id=7, label="蓝雨手稿")
    for fn in (
        "_vector_sources",
        "_keyword_sources",
        "_rule_sources",
        "_axiom_sources",
        "_match_class_labels",
        "_tbox_class_anchor",
    ):
        monkeypatch.setattr(retrieval, fn, lambda *a: [])
    monkeypatch.setattr(retrieval, "_match_entities", lambda *a: [entity])

    def expand(db, query, seeds):
        assert seeds == [entity]
        return [dict(subject="蓝雨手稿", predicate="收藏于", object="月光馆", score=1.0, entity_ids=[7, 8], hop=1)]

    monkeypatch.setattr(retrieval, "_graph_expand", expand)
    prov = SimpleNamespace(extraction_method="json", evidence_text='{"id":7}', source_document_id=None)
    monkeypatch.setattr(retrieval, "_prov_by_entity", lambda *a: {7: prov})
    sources = retrieval.retrieve(query, db=Mock())
    assert any(s.quote == "蓝雨手稿 —收藏于→ 月光馆" for s in sources)
