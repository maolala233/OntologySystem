"""结构化记录切片。坐标始终指向解析正文，行上下文单独保存。"""

from __future__ import annotations

import json
import re
from bisect import bisect_right

_DECODER = json.JSONDecoder()
_CELL = re.compile(r"\|\s*(?=[\[{])")
_GRAPH_START = re.compile(r'^\{\s*"(nodes|vertices|entities)"\s*:\s*\[')
_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[{}\[\],]')


def graph_keys(value: object) -> tuple[str, str] | None:
    """仅接纳显式节点、边数组，普通列表交给常规抽取。"""
    if isinstance(value, dict):
        for nodes in ("nodes", "vertices", "entities"):
            for edges in ("edges", "links", "relationships"):
                if isinstance(value.get(nodes), list) and isinstance(value.get(edges), list):
                    return nodes, edges
    return None


def _cuts(raw: str, size: int) -> list[int]:
    """字符串和转义符内的标点不算分隔符。优先在数组元素之间分段。"""
    if len(raw) <= size:
        return [len(raw)]
    arrays, fields, stack = [], [], []
    for token in _TOKEN.finditer(raw):
        ch = token[0][0]
        if ch in "[{":
            stack.append(ch)
        elif ch in "]}":
            stack.pop()
        elif ch == "," and stack:
            (arrays if stack[-1] == "[" else fields).append(token.end())
    ends = []
    start = 0
    while start + size < len(raw):
        limit = start + size
        for candidates in (arrays, fields):
            i = bisect_right(candidates, limit)
            if i and candidates[i - 1] > start:
                limit = candidates[i - 1]
                break
        ends.append(limit)
        start = limit
    return [*ends, len(raw)]


def _context(header: str, row: str, start: int, end: int) -> dict:
    """为续片保留同一行的短字段，避免把前一条记录当成本条主体。"""
    if not header:
        return {}
    names = header.split("\n", 1)[0].strip().strip("|").split("|")
    cells = (row[:start] + "…" + row[end:]).strip().removeprefix("|").removesuffix("|").split("|")
    return {
        k.strip(): v.strip()
        for k, v in list(zip(names, cells))[:12]
        if 0 < len(k.strip()) <= 64 and 0 < len(v.strip()) <= 96 and v.strip() != "…"
    }


def _json_region(row: str, table: bool):
    starts = (m.end() for m in _CELL.finditer(row)) if table else [len(row) - len(row.lstrip())]
    for start in starts:
        try:
            value, end = _DECODER.raw_decode(row, start)
        except (ValueError, RecursionError):
            if table and _GRAPH_START.match(row[start:]) and len(row) >= 32767:
                return start, len(row), "incomplete"
            continue
        tail = row[end:].lstrip()
        if isinstance(value, (list, dict)) and (not tail or (table and tail.startswith("|"))):
            return start, end, "graph" if graph_keys(value) else "json"
    return None


def record_windows(text: str, base: int, size: int, header: str | None = None, overlap: int = 0):
    """返回连续的 (start, end, meta)，未识别的区间由通用切片器接管。"""
    if header is None:
        if not text.lstrip().startswith(("{", "[")):
            return
        lines = [text]
    else:
        lines = text.split("\n")
    off = 0
    for row in lines:
        pos = base + off
        off += len(row) + 1
        if header is not None and (not row.lstrip().startswith("|") or row.strip() == header.split("\n", 1)[0]):
            continue
        region = _json_region(row, header is not None)
        if region is None:
            if not header or len(row) <= size:
                continue
            # 长文本单元格也保留列名和行内标识。
            longest = max(re.finditer(r"[^|]+", row), key=lambda m: len(m[0]), default=None)
            if longest is None or len(longest[0]) <= size:
                continue
            region = longest.start(), longest.end(), "cell"
        start, end, fmt = region
        if fmt == "json" and header and len(row) <= size:
            continue
        meta = {
            "record_start": pos,
            "record_end": pos + len(row),
            "record_format": fmt,
            "record_fields": _context(header or "", row, start, end),
        }
        if header:
            meta["structural"] = "table"
            if len(header) <= size:
                meta["table_header"] = header
            col = row[:start].count("|") - 1
            names = header.split("\n", 1)[0].strip("|").split("|")
            if 0 <= col < len(names):
                meta["record_column"] = names[col].strip()[:80]
        prefix = pos - base if header and pos - base < size // 3 else 0
        if fmt in ("graph", "json"):
            meta.update(json_start=pos + start, json_end=pos + end)
            # 留出行标识和表头预算，避免第一条完整对象又被普通窗口切断。
            reserve = start + prefix + len(row) - end
            budget = size - reserve if reserve < size // 2 else size
            cuts = _cuts(row[start:end], budget)
        else:
            left = 0
            while left < len(row):
                stop = min(left + size - (0 if left else prefix), len(row))
                yield pos + left, pos + stop, {**meta, "fragment_start": pos + left}
                if stop == len(row):
                    break
                left = stop - overlap
            continue
        # 首尾的其他单元格尽量并入同一片。对极宽前后缀仍执行硬上限。
        limits = [start + c for c in cuts[:-1]] + [len(row)]
        left = 0
        for right in limits:
            while left < right:
                stop = min(left + size, right)
                yield pos + left, pos + stop, {**meta, "fragment_start": pos + left}
                left = stop


def record_context(meta: dict) -> str:
    fields = [f"{k}={v}" for k, v in (meta.get("record_fields") or {}).items()]
    if meta.get("record_column"):
        fields.append("字段=" + meta["record_column"])
    return "，".join(fields)[:400]


def restore_excel_records(rows: list[list[str]]) -> list[list[str]]:
    """Excel 导入 CSV 时可能把超出单格上限的带引号字段摊到下一行。

    只在恰达 Excel 上限、下行有 CSV 双引号转义且拼回后通过 JSON 解析时合并。
    到工作表最右列仍未闭合的记录保留原片段，交给后续标记为不完整。
    """
    out: list[list[str]] = []
    for row in rows:
        prev = out[-1] if out else []
        if (
            not prev
            or len(prev[-1]) != 32767
            or not prev[-1].startswith(("{", "["))
            or len(row) < 2
            or not any('""' in c for c in row[:10])
        ):
            out.append(row)
            continue
        prefix = prev[-1]
        try:
            _DECODER.raw_decode(prefix)
        except (ValueError, RecursionError):
            pass
        else:
            out.append(row)
            continue
        suffix = ",".join(row).replace('""', '"')
        for glue in ("", '"'):
            raw = prefix + glue + suffix
            try:
                _, end = _DECODER.raw_decode(raw)
            except (ValueError, RecursionError):
                continue
            tail = raw[end:]
            if tail == '"' or tail.startswith('",'):
                # 用原行剩余的单元格保留时间、名称等字段，不对值内逗号再拆列。
                remaining = len(tail[2:])
                n = 0
                while remaining > 0 and n < len(row):
                    n += 1
                    remaining -= len(row[-n].replace('""', '"')) + 1
                prev[-1] = raw[:end]
                if n:
                    prev.extend(row[-n:])
                break
        else:
            if len(row) == 16384 and _GRAPH_START.match(prefix):
                # 仅还原 CSV 分隔符及转义，不补造缺失内容。
                prev[-1] += suffix
            else:
                out.append(row)
    return out
