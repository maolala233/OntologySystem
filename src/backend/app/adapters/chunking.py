# app/adapters/chunking.py - 中文切片（docs/design/04 §2.3）
# 里程碑：M3 实现（分句状态机的边界逻辑已在 M0 落地并测试）。
#
# 修复缺陷 #13：semantica split 的分句正则只认英文句号，中文长文必须走
# 本模块的中文分句状态机；修复缺陷 #8：chunk_size 从 15000 降为 2000。

from __future__ import annotations

from itertools import islice

from pydantic import BaseModel, Field

from app.adapters.structured_records import record_windows

# 中文优先的分隔符序列（recursive 策略；注意句号后无空格 —— 修复缺陷 #13）
CHINESE_SEPARATORS = ["\n\n", "\n", "。", "！", "？", "；", ".", " "]

# 平台默认切片参数（03 §7 可被请求覆盖；2026-11 远程抽取调优：2000→1200——
# 单切片更小，远程 LLM 单次推理更快返回，超时命中率下降；代价是切片数增多）
DEFAULT_CHUNK_SIZE = 1200
DEFAULT_CHUNK_OVERLAP_RATIO = 0.15
# MySQL TEXT 和 Milvus VARCHAR 均以字节限长。按 utf8mb4 最坏情况限定窗口，
# 即使手动重解析指定超大 chunk_size，也不会切开 Unicode 字符或溢出。
MAX_CHUNK_CHARS = 65_535 // 4

# 中文分句状态机的终结符与引号处理（04 §2.3 伪代码落地）
_SENTENCE_ENDINGS = "。！？；"
_QUOTE_OPEN = "“"
_QUOTE_CLOSE = "”"
_DASH_CHARS = "…—"


class Chunk(BaseModel):
    text: str
    start_index: int  # 原文 char 偏移（Unicode 码点，溯源定位基准）
    end_index: int
    chunk_index: int = 0
    meta: dict = Field(default_factory=dict)  # 章节路径/页码/表格标记


class ChunkParams(BaseModel):
    chunk_size: int = DEFAULT_CHUNK_SIZE
    overlap_ratio: float = DEFAULT_CHUNK_OVERLAP_RATIO
    strategy: str = "recursive"  # recursive | entity_aware | structural


def split_sentences_cn(text: str) -> list[str]:
    """中文分句状态机（04 §2.3）。

    规则：。！？； 为句界；引号内不切分，收尾引号后切分；…— 视为句界。
    M0 已实现并可测试；M3 接入切片主流程。
    """
    sentences: list[str] = []
    buf: list[str] = []
    state_quote = False
    prev_dash = False
    for ch in text:
        buf.append(ch)
        if ch == _QUOTE_OPEN:
            state_quote = True
            continue
        if ch == _QUOTE_CLOSE:
            state_quote = False
            sentences.append("".join(buf))
            buf = []
            continue
        is_dash = ch in _DASH_CHARS
        if not state_quote and (ch in _SENTENCE_ENDINGS or (is_dash and not prev_dash)):
            sentences.append("".join(buf))
            buf = []
        prev_dash = is_dash
    if buf:
        sentences.append("".join(buf))
    return [s for s in (x.strip() for x in sentences) if s]


def chunk_text(text: str, params: ChunkParams | None = None) -> list[Chunk]:
    """recursive 切片主流程（04 §2.3）。

    算法：先按结构块（markdown 表格/代码围栏）分段——结构块整块保留不切断，
    超限时才退化为硬切；普通文本按 CHINESE_SEPARATORS 递归下钻
    （段落 → 行 → 句 → 硬切），块内把相邻原子片段窗口化合并至 chunk_size，
    相邻窗口按 overlap 比例回看重叠。
    不变量：每块 text 恒为原文 text[start_index:end_index] 的精确子串
    （溯源 char 定位与前端高亮的硬前提）。
    """
    p = params or ChunkParams()
    size = min(MAX_CHUNK_CHARS, max(1, int(p.chunk_size)))
    overlap = int(size * min(0.5, max(0.0, p.overlap_ratio)))
    if not text or not text.strip():
        return []

    blocks = _structural_blocks(text)
    spans: list[tuple[int, int, str | None, str | None]] = []  # (start, end, kind, header)
    records = {}
    for off, content, kind, header in blocks:
        cursor = off
        if kind == "table" and header or kind is None:
            for start, end, meta in record_windows(content, off, size, header, overlap):
                # 结构化记录不参与跨行合并；行前只有表头时随首片保留。
                prefix = text[cursor:start]
                if prefix.strip():
                    if (header and cursor == off and end - cursor <= size
                            and header in prefix and not prefix.split(header, 1)[1].strip()):
                        start = cursor
                        meta["fragment_start"] = start
                    else:
                        spans.extend((s, e, kind, header) for s, e in
                                     _table_spans(prefix, cursor, size, overlap))
                records[start] = meta
                spans.append((start, end, "record", None))
                cursor = end
        tail = text[cursor:off + len(content)]
        if not tail.strip():
            continue
        split = _table_spans if kind == "table" else _hard_spans if kind else _recursive_spans
        spans.extend((s, e, kind, header) for s, e in split(tail, cursor, size, overlap))

    # 合并相邻且表头相同的表格周期：解析层为避免续片丢列语义，会每 ~900 字符
    # 重发一次「Sheet 头+表头行」；不合并时每个周期都会变成一个独立 chunk，
    # 一份 154 Sheet 的接口基线会产出 200+ 个极小切片（schema/instance 各 200+ 次
    # LLM 调用）。合并只影响切片边界，text[start:end] 仍是原文精确子串。
    spans = _merge_adjacent_tables(spans, size)

    chunks: list[Chunk] = []
    for s, e, kind, header in spans:
        if kind == "record":
            chunks.append(Chunk(text=text[s:e], start_index=s, end_index=e, meta=records[s]))
            continue
        content = text[s:e].rstrip()
        if not content.strip():
            continue
        meta: dict = {}
        if kind:
            meta["structural"] = kind
        # 超宽表头本身已经在切片正文里，避免在每个续片的 JSON 和抽取提示中复制大段原文。
        if header and len(header) <= size:
            meta["table_header"] = header
        chunks.append(Chunk(text=content, start_index=s, end_index=s + len(content), meta=meta))
    for i, c in enumerate(chunks):
        c.chunk_index = i
    return chunks


def _merge_adjacent_tables(spans: list[tuple[int, int, str | None, str | None]],
                           size: int) -> list[tuple[int, int, str | None, str | None]]:
    """合并相邻、同表头、总长不超过 size 的表格 span。

    解析层为保续片列语义，每 ~900 字符重发一次表头；这些周期在切片层若不合并，
    会变成大量 900 字符小 chunk（154 Sheet 的接口文档可膨胀到 200+ 片）。
    只合并连续 span 且 header 完全相同；text[start:end] 仍是原文精确子串。
    """
    if not spans:
        return spans
    out: list[tuple[int, int, str | None, str | None]] = []
    for s, e, kind, header in spans:
        if (out and kind == "table" and header
                and out[-1][2] == "table" and out[-1][3] == header
                and e - out[-1][0] <= size):
            ps, _pe, pk, ph = out[-1]
            out[-1] = (ps, e, pk, ph)
        else:
            out.append((s, e, kind, header))
    return out


def _is_table_line(stripped: str) -> bool:
    """md 表格行判定：首尾都是 |（右侧容忍 \\r 与行尾空格，兼容 Windows 换行）。

    旧实现用 `stripped.endswith("|")`：CRLF 文本的行尾是 "|\r"，永远判定失败，
    整张表退化成普通正文（丢列语义、可能被按句切开）。
    """
    return stripped.startswith("|") and stripped.rstrip().endswith("|")


def _is_html_placeholder(stripped: str) -> bool:
    """docling 的 HTML 注释占位符（`<!-- image -->` 等）。

    它不是表格行，但也不能截断表格；少量（内容截图）归入相邻块，跨页高频的
    背景图占位符已在 text_clean 层整行移除。
    """
    return stripped.startswith("<!--") and stripped.rstrip().endswith("-->")


def _table_header(content: str) -> str | None:
    """从表格块提取表头（首行 + 分隔行）。

    容忍 docling 偶发的空行（`| | | |` 夹在表头与分隔行之间）：先过滤空行，
    再在前 3 个非空行里找分隔行；找不到分隔行时退化为首行。
    """
    rows = [ln.strip() for ln in content.split("\n")
            if ln.strip().startswith("|") and ln.replace("|", "").strip()]
    if not rows:
        return None
    for i in range(1, min(3, len(rows))):
        if set(rows[i].replace("|", "").strip()) <= set("-: "):
            return rows[i - 1] + "\n" + rows[i]
    return rows[0]


def _col_count(table_line: str) -> int:
    s = table_line.strip()
    return max(0, s.count("|") - 1)


def _starts_new_table(lines: list[str], i: int, cur_cols: int | None = None) -> bool:
    """空行 i 之后是否跟着一张“新表”，而不是同表的续行/图片。

    docling 在表格行之间插入空行/`<!-- image -->` 时，续行是数据行（没有分隔行）；
    只有「下一段第一/二行是分隔行」才像新表表头。再比较列数：与当前表列数相同
    时视为分页续片（docling 常丢表头，把首个数据行当表头），继续并入当前表；
    列数不同才结束当前表块。
    """
    # 只检查接下来三行有效表格行，避免每个空行都重新扫描整份长文档。
    candidates = (k for k in range(i + 1, len(lines))
                  if lines[k].lstrip().startswith("|") and lines[k].replace("|", "").strip())
    pipe_idxs = list(islice(candidates, 3))
    if not pipe_idxs:
        return False
    header_like = any(set(lines[k].replace("|", "").strip()) <= set("-: ")
                      for k in pipe_idxs[1:3])
    if not header_like:
        return False
    if cur_cols is not None and _col_count(lines[pipe_idxs[0]]) == cur_cols:
        return False  # 同列数续片：并回当前表，避免续片丢表头/首行被误当表头
    return True


def _merge_small_blocks(blocks: list[tuple[int, int, str | None]], text: str,
                        min_chars: int = 60) -> list[tuple[int, int, str | None]]:
    """把 < min_chars 的碎片块并入相邻块（只在间隔是空白、不是两张不同表时）。

    典型来源：`## 3.请求参数` 这类小节标题、孤立的 `<!-- image -->`——它们单独成片
    只有 8~70 字符，白占一次 LLM 调用；并进下一块（标题+正文/表格/代码）或前一块。
    """
    out: list[tuple[int, int, str | None]] = []
    i = 0
    while i < len(blocks):
        s, e, k = blocks[i]
        if (e - s) < min_chars and i + 1 < len(blocks):
            ns, ne, nk = blocks[i + 1]
            mergeable = (not text[e:ns].strip() and k == nk
                         and k in (None, "table") and nk in (None, "table"))
            if mergeable and k == "table" and nk == "table":
                mergeable = _table_header(text[s:e]) == _table_header(text[ns:ne])
            if mergeable:
                kind = "table" if (k == "table" or nk == "table") else (
                    "code" if (k == "code" or nk == "code") else None)
                out.append((s, ne, kind))
                i += 2
                continue
        out.append((s, e, k))
        i += 1
    # 末尾碎块并入前一块
    if len(out) >= 2:
        s, e, k = out[-1]
        if (e - s) < min_chars:
            ps, pe, pk = out[-2]
            mergeable = (not text[pe:s].strip() and pk == k
                         and k in (None, "table"))
            if mergeable and pk == "table" and k == "table":
                mergeable = _table_header(text[ps:pe]) == _table_header(text[s:e])
            if mergeable:
                kind = "table" if (pk == "table" or k == "table") else (
                    "code" if (pk == "code" or k == "code") else None)
                out[-2:] = [(ps, e, kind)]
    return out


def _structural_blocks(text: str) -> list[tuple[int, str, str | None, str | None]]:
    """把文本切成结构块：markdown 表格（连续 | 行）与代码围栏整块保留，其余为普通块。

    表格块额外返回表头（首行 + 分隔行，供切片 meta 携带——切片按行界硬切时
    表头不重复出现，抽取 prompt 靠 meta 补列语义）。
    表格块偏移向前吞并紧邻的短标题/说明行（<80 字符的 # 标题），避免
    「### Sheet: X」落成 20 字符的孤儿切片。

    2026-11-23 修复（切头丢内容，实测 pdf/pptx/doc 丢 19%~96%）：
    - **块内容一律用原文切片 text[start:end] 生成**，不再用行数组 join 重建。
      旧实现把“短标题”插到缓冲区头部、并把块起点回退到该标题偏移：只要正文里
      出现任何以 # 开头且 <80 字的行（md 标题 / shell 注释 / .doc 乱码行），
      整块普通正文就被重排成「最后一个小标题 + 前面的内容」，块起点跳到全文
      最后一个 # 行，它之前的内容永远进不了切片。
    - 短标题先 flush 再挂起：挂起时缓冲区必为空，认领时起点就是标题偏移。
    - 代码围栏开始时丢弃挂起标题（避免围栏内吞内容）；EOF 仍挂着的标题单独成块。
    - 相邻普通块（间隔仅为空白）合并回一块，避免每个小标题切出一个碎片切片。
    """
    raw: list[tuple[int, int, str | None]] = []  # (start, end, kind)
    lines = text.split("\n")
    off = 0
    cur_kind: str | None = None
    cur_cols: int | None = None  # 当前表块的列数（判断空行后的续片是否同表）
    buf_off: int | None = None
    pending_small: tuple[int, str] | None = None  # 未挂靠的短标题（偏移, 行）
    pending_image: int | None = None  # 孤立图片占位符的起点（附到下一块，不单独成片）
    in_code = False

    def flush(end: int) -> None:
        nonlocal buf_off, cur_kind, cur_cols
        if buf_off is not None and end > buf_off and text[buf_off:end].strip():
            raw.append((buf_off, end, cur_kind))
        buf_off = None
        cur_kind = None
        cur_cols = None

    def absorb_start(fallback: int) -> int:
        """新块起点：优先带上挂起的短标题/图片占位符，保证它们不成为碎片切片。"""
        nonlocal pending_small, pending_image
        starts = [x for x in (pending_small[0] if pending_small else None, pending_image) if x is not None]
        pending_small = None
        pending_image = None
        return min(starts) if starts else fallback

    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith("```"):
            if in_code:  # 收尾围栏行并入代码块
                off += len(line) + 1
                flush(off)
                in_code = False
                continue
            if pending_small is not None:
                # 短标题后紧跟代码围栏：标题先单独落块，不能清掉 pending 把它一起吞了
                buf_off = pending_small[0]
                pending_small = None
            elif pending_image is not None:
                buf_off = pending_image
                pending_image = None
            flush(off)  # 把围栏前的普通正文/孤立标题封口
            cur_kind, in_code, buf_off = "code", True, off
            off += len(line) + 1
            continue
        if not in_code and _is_table_line(stripped):
            if cur_kind != "table":
                flush(off)
                # 表格块吸收紧邻短标题/图片占位符：起点=挂起偏移，中间内容由原文切片自然保留
                buf_off = absorb_start(off)
                cur_kind = "table"
                cur_cols = None
            if cur_cols is None:
                cur_cols = _col_count(stripped)
            off += len(line) + 1
            continue
        if not in_code and _is_html_placeholder(stripped):
            # 图片占位符不能把表格截断（docling 会把图注/截图夹在表格行之间）：
            # - 表格内：直接归入表格块；
            # - 标题/正文后：归入当前块；
            # - 孤立图片：挂起附到下一块，避免 10 token 的碎片切片。
            if cur_kind == "table" or buf_off is not None or pending_small is not None:
                off += len(line) + 1
                continue
            if pending_image is None:
                pending_image = off
            off += len(line) + 1
            continue
        if not stripped:
            # 表格内的空行不截断表格：docling 常在行间插入空行/图片；
            # 仅当空行后面第一张表是“新表”（表头 + 分隔行）时才结束当前表。
            if cur_kind == "table" and not _starts_new_table(lines, i, cur_cols):
                off += len(line) + 1
                continue
            if cur_kind == "table":
                flush(off)
            off += len(line) + 1  # 空行不单独成块；切片按原文偏移取，内容不会丢
            continue
        if cur_kind == "table":
            flush(off)
        if (pending_small is None and cur_kind is None and not in_code
                and stripped.startswith("#") and len(stripped) < 80):
            flush(off)  # 先封口，保证挂起标题一定是新块的开头
            start = pending_image if pending_image is not None else off
            pending_image = None
            pending_small = (start, line)
            off += len(line) + 1
            continue
        if buf_off is None:
            buf_off = absorb_start(off)
            cur_kind = None
        off += len(line) + 1
    if pending_small is not None and buf_off is None:
        buf_off = pending_small[0]  # EOF 的孤立短标题：单独成块，不再丢弃
        pending_small = None
    elif pending_image is not None and buf_off is None and pending_small is None:
        buf_off = pending_image  # EOF 的孤立图片占位符：保留（不丢内容）
        pending_image = None
    flush(off)

    # 相邻普通块合并（间隔只有空白）：标题与后续正文回到同一块，
    # 不因每个短标题多切一个碎片切片
    merged: list[tuple[int, int, str | None]] = []
    for s, e, k in raw:
        if (merged and k is None and merged[-1][2] is None
                and not text[merged[-1][1]:s].strip()):
            ps, _pe, pk = merged[-1]
            merged[-1] = (ps, e, pk)
        else:
            merged.append((s, e, k))

    merged = _merge_small_blocks(merged, text)

    out: list[tuple[int, str, str | None, str | None]] = []
    for s, e, k in merged:
        content = text[s:e].rstrip("\n")  # 精确子串：text[s:e] 即块内容
        if not content.strip():
            continue
        header = _table_header(content) if k == "table" else None
        out.append((s, content, k, header))
    return out


def _recursive_spans(text: str, base: int, size: int,
                     overlap: int) -> list[tuple[int, int]]:
    """按分隔符序列递归下钻：> size 的段落按下一级分隔符再切，最后硬切。

    返回 (start, end) 绝对偏移对；相邻片段窗口化合并时保留中间分隔符，
    保证 text[s:e] 精确还原。
    """
    if len(text) <= size:
        return [(base, base + len(text))]
    for sep in CHINESE_SEPARATORS:
        if sep and sep in text:
            spans: list[tuple[int, int]] = []
            off = base
            for part in text.split(sep):
                if part.strip():
                    if len(part) > size:
                        spans.extend(_recursive_spans(part, off, size, overlap))
                    else:
                        spans.append((off, off + len(part)))
                off += len(part) + len(sep)
            return _window(spans, size, overlap)
    return _hard_spans(text, base, size, overlap)


def _window(spans: list[tuple[int, int]], size: int, overlap: int) -> list[tuple[int, int]]:
    """把有序原子片段合并为 ≤ size 的窗口，相邻窗口按 overlap 回看重叠片段。"""
    out: list[tuple[int, int]] = []
    n = len(spans)
    i = 0
    while i < n:
        s = spans[i][0]
        j = i
        while j + 1 < n and spans[j + 1][1] - s <= size:
            j += 1
        out.append((s, spans[j][1]))
        if j + 1 >= n:
            break
        # 下一个窗口起点：回看到 overlap 界内最早的片段（且必须严格前进）
        k = j + 1
        if overlap:
            limit = spans[j][1] - overlap
            # 回看旧行的同时必须放得下下一行，否则会产生只包含重复内容的窗口。
            while (k > i + 1 and spans[k - 1][0] > limit
                   and spans[j + 1][1] - spans[k - 1][0] <= size):
                k -= 1
        i = k
        while i < n and spans[i][0] <= s:  # 单片段超长等异常时的前进保证
            i += 1
    return out


def _table_spans(text: str, base: int, size: int, overlap: int) -> list[tuple[int, int]]:
    """按逻辑行组窗。普通行保持完整，只有单行本身超限才在行内分段。"""
    if len(text) <= size:
        return [(base, base + len(text))]

    # 紧邻表格的标题、空行和表头作为一个前缀。非 | 续行（如图片注释）归前行。
    lines = text.split("\n")
    pipe_idxs = [i for i, line in enumerate(lines)
                 if line.lstrip().startswith("|") and line.replace("|", "").strip()]
    data_start = pipe_idxs[0] + 1 if pipe_idxs else 0
    for k in pipe_idxs[1:3]:
        if set(lines[k].replace("|", "").strip()) <= set("-: "):
            data_start = k + 1
            break

    rows: list[tuple[int, int]] = []
    off = 0
    for i, line in enumerate(lines):
        end = off + len(line)
        if line.strip():
            if not rows or (i >= data_start and line.lstrip().startswith("|")):
                rows.append((off, end))
            else:
                rows[-1] = (rows[-1][0], end)
        off = end + 1

    # 首行本身就要分段时，让第一段带上短表头，避免每行都多出一个孤立表头片。
    if len(rows) > 1 and data_start and rows[0][1] < size and rows[1][1] - rows[1][0] > size:
        rows[:2] = [(0, rows[1][1])]

    spans: list[tuple[int, int]] = []
    for start, end in rows:
        while end - start > size:
            # 优先在后半窗的列界、列表或句界切开。找不到边界时按字符切，
            # 不丢分隔符，且每次严格前进。偏移始终相对于原始 Markdown。
            limit = start + size
            mid = start + size // 2
            cut = text.rfind(" | ", mid, limit)
            if cut >= 0:
                cut += 3
            else:
                delim = max(text.rfind(ch, mid, limit) for ch in "；。，,、\n")
                cut = delim + 1 if delim >= 0 else limit
            spans.append((base + start, base + cut))
            start = cut - min(overlap, (cut - start) // 2)
        spans.append((base + start, base + end))
    return _window(spans, size, overlap)


def _hard_spans(text: str, base: int, size: int, overlap: int) -> list[tuple[int, int]]:
    """无分隔符可用时的定长硬切（窗口间带 overlap）。

    缺陷修复（3454 实测）：切点落在行中间会把表格行拦腰切断（半行丢失/下游
    引用不可读）——切点回退到最近的行边界（\n 之后）；行超长（无 \n 可回退）
    才允许字符位切割。
    """
    out = []
    j = 0
    while j < len(text):
        end = min(j + size, len(text))
        if not text[j:end].strip():
            j = end
            continue
        if end < len(text):
            # 回看区内的换行已经处理过；回退到那里会反复生成同一行的后缀。
            nl = text.rfind("\n", j + overlap + 1, end)
            if nl >= 0:
                end = nl
        content = text[j:end]
        if content.strip():
            out.append((base + j, base + end))
        if end >= len(text):
            break
        # overlap 回看：旧实现 j=end 直接前进，overlap 参数完全没用
        j = max(end - max(0, int(overlap)), j + 1)
    return out


__all__ = [
    "CHINESE_SEPARATORS", "DEFAULT_CHUNK_SIZE", "DEFAULT_CHUNK_OVERLAP_RATIO",
    "Chunk", "ChunkParams", "split_sentences_cn", "chunk_text", "_table_spans",
]

