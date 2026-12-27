# app/adapters/parsing.py - 文件解析（docs/design/04 §2）
# 里程碑：M3 实现。首选 Docling（含扫描件 OCR），现有 services/parser.py + vl_parser.py 兜底。

from __future__ import annotations

import logging
import os
import re
import threading
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class ParseBackend(str, Enum):
    AUTO = "auto"                # 按格式与扫描件判定自动选择
    DOCLING_OCR = "docling_ocr"  # Docling + OCR（扫描件）
    DOCLING = "docling"          # Docling 文本层
    VL_MODEL = "vl_model"        # VL 视觉模型兜底（现 vl_parser 链路）
    NATIVE = "native"            # 现有 parser.py（pymupdf4llm/python-docx/pptx/xlsx...）


class ParsedPage(BaseModel):
    page_no: int
    text_md: str
    ocr_used: bool = False


class ParsedDocument(BaseModel):
    """解析统一产物（对齐 semantica DocumentParser 输出 + 平台溯源字段）。"""

    full_text_md: str
    pages: list[ParsedPage] = Field(default_factory=list)
    tables: list[dict] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    backend: ParseBackend = ParseBackend.NATIVE
    language: Optional[str] = None  # normalize.detect_language：zh/en/mixed
    page_count: int = 0
    ocr_page_count: int = 0


def looks_like_scanned(pages_text: list[str], image_ratio: float = 0.0) -> bool:
    """扫描件判定（04 §2.2）：平均每页可见字符 < 50，或图片占比高且文字层稀疏。

    2026-11-23 修正：旧规则“图片占比 > 60% 即扫描件”会把「文字层完整 + 整页背景图/
    水印图」误判成扫描件（实测带整页水印的文本 PDF，image_ratio=0.94），进而走 OCR：
    慢一倍，还把水印文字读进正文。现在要求“图片大 + 文字层稀疏（<150 字/页）”才算扫描件。

    本函数为纯逻辑，M0 即可测试；调用链在 M3 接入。
    """
    if not pages_text:
        return False
    avg_chars = sum(len(t.strip()) for t in pages_text) / len(pages_text)
    if avg_chars < 50:
        return True
    return image_ratio > 0.6 and avg_chars < 150


def looks_like_background_image(pages_text: list[str], image_ratio: float = 0.0) -> bool:
    """整页背景图/整页水印判定：图片几乎铺满页面，但文字层是完整的。

    这种页面不应触发 OCR（OCR 只会把水印文字读进正文，并把耗时翻倍）。
    阈值取 150 字/页：与 looks_like_scanned 的“稀疏”边界对齐——
    低于 150 仍按扫描件/混排处理，≥150 说明文字层可用，走文本路径。
    """
    if not pages_text or image_ratio <= 0.6:
        return False
    avg_chars = sum(len(t.strip()) for t in pages_text) / len(pages_text)
    return avg_chars >= 150


def parse_document(content: bytes, filename: str,
                   backend: ParseBackend = ParseBackend.AUTO,
                   chunk_params: Optional[dict] = None) -> ParsedDocument:
    """解析主入口（04 §2）。

    AUTO 流程：按扩展名分发 → PDF 先走快速文本层（pymupdf 每页）→
    looks_like_scanned 判定 → 扫描件走 docling OCR（首选）/ VL（兜底，未配置则报错）；
    文本型 PDF/DOCX/HTML 走 docling（首选，失败自动降级 native）；
    PPTX/XLSX/CSV/TXT/MD/JSON 直接 native。
    chunk_params 仅为签名兼容（切片在 adapters.chunking，由调用方接续）。
    单文档失败向上抛 AdapterError（批处理 continue_on_error 语义由任务层处理）。
    """
    from app.adapters.errors import AdapterError

    ext = _ext_of(filename)
    backend = _normalize_backend(backend, ext)

    # 文本型格式优先专用解析器（与 backend 无关：native/auto 产出必须一致，04 §2.1）
    if ext in {"txt", "md", "json"}:
        return _finalize(_parse_text(content, filename, ext), filename)
    if ext in {"csv", "xls", "xlsx"}:
        return _finalize(_parse_tabular(content, filename), filename)
    if ext == "pptx" or ext == "ppt":
        return _finalize(_parse_pptx(content, filename, backend=backend), filename)

    if backend == ParseBackend.DOCLING or backend == ParseBackend.DOCLING_OCR:
        doc = _parse_docling(content, filename, ocr=(backend == ParseBackend.DOCLING_OCR))
        if doc is None:
            raise AdapterError(f"Docling 解析失败且无可用兜底: {filename}")
        return _finalize(doc, filename)

    if backend == ParseBackend.VL_MODEL:
        # S14 接通 VL 后端：整文档页转图 → 视觉大模型逐批描述（services/vl_parser，
        # 模型配置走 model_configs 的 vl 通道）。仅 PDF/DOCX 支持页图渲染，其余格式报错提示。
        if ext not in {"pdf", "docx", "doc"}:
            raise AdapterError(f"VL 视觉模型解析仅支持 PDF/DOCX（当前: {ext}）；"
                               f"图文混排 PDF 用 auto 也会自动 OCR")
        import os
        import tempfile

        from app.services.vl_parser import parse_file_with_vl

        tmp = tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False)
        try:
            tmp.write(content)
            tmp.close()
            md = parse_file_with_vl(tmp.name)
        finally:
            try:
                os.remove(tmp.name)
            except OSError:
                pass
        if not md:
            raise AdapterError("VL 视觉模型解析失败（模型未配置/调用失败/文件无页），请检查模型配置或改用 auto")
        return ParsedDocument(full_text_md=md, backend=ParseBackend.VL_MODEL)

    if backend == ParseBackend.NATIVE:
        return _finalize(_parse_native(content, filename, ext), filename)

    # ---- AUTO：docling 首选格式（pdf 走扫描件判定，docx/html docling 优先）----
    if ext == "pdf":
        return _parse_pdf_auto(content, filename)
    # .doc（老二进制格式）：native 首选——docling 对 OLE2 老 .doc 产出二进制垃圾
    # （349 实测 279K 乱码），native 分支含 antiword + OLE2 图片提取 + VL 增强
    if ext == "doc":
        parsed = _parse_native(content, filename, ext)
        return _finalize(parsed, filename)
    # docx / html 及其他：docling 首选 → native 兜底
    doc = _parse_docling(content, filename)
    if doc is not None:
        # docx 图文增强：图占位符 → 图内文字（OCR/VL；仅 docx 有图片提取器）
        if ext in ("docx",) and doc.full_text_md:
            doc.full_text_md = _enrich_docx_image_text(doc.full_text_md, content)
        return _finalize(doc, filename)
    return _finalize(_parse_native(content, filename, ext), filename)


def _finalize(doc: ParsedDocument, filename: str) -> ParsedDocument:
    if doc.language is None:
        doc.language = detect_language(doc.full_text_md)
    doc.page_count = doc.page_count or len(doc.pages) or 1
    doc.metadata.setdefault("filename", filename)
    return doc


def _ext_of(filename: str) -> str:
    name = (filename or "").strip()
    if "." not in name:
        return ""
    return name.rsplit(".", 1)[1].lower()


def _normalize_backend(backend: ParseBackend, ext: str) -> ParseBackend:
    if backend is not ParseBackend.AUTO:
        return backend
    # AUTO 下显式分发；PDF 的 scanned 判定在 _parse_pdf_auto 内完成
    return ParseBackend.AUTO


def detect_language(text: str) -> str:
    """轻量语言检测（zh/en/mixed）：按 CJK 与拉丁字母占比判定，不引入 langdetect 依赖。"""
    sample = (text or "")[:4000]
    if not sample:
        return "unknown"
    cjk = sum(1 for ch in sample if "\u4e00" <= ch <= "\u9fff")
    latin = sum(1 for ch in sample if ch.isascii() and ch.isalpha())
    total = cjk + latin
    if total == 0:
        return "unknown"
    ratio = cjk / total
    if ratio > 0.7:
        return "zh"
    if ratio < 0.3:
        return "en"
    return "mixed"


# ---- docling 熔断：环境无 HuggingFace 网络时首次失败即进程级禁用，避免每次解析都等超时 ----
_docling_broken = {"flag": False}


def _docling_convert(content: bytes, filename: str, ocr: bool):
    """返回 markdown 文本；不可用/失败返回 None（调用方兜底）。"""
    if _docling_broken["flag"]:
        return None
    import os
    import tempfile

    suffix = os.path.splitext(filename)[1] or ".bin"
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    try:
        tmp.write(content)
        tmp.close()
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption

        from app.core.config import settings as app_settings

        # 离线模型目录（DOCLING_ARTIFACTS_PATH，内网部署预下载后指过去）；
        # 未设置时 docling 默认行为 = 首次从 HuggingFace 下载到 ~/.cache/docling
        artifacts = (app_settings.DOCLING_ARTIFACTS_PATH or "").strip() or None
        opts = PdfPipelineOptions()
        opts.do_ocr = ocr
        if artifacts:
            opts.artifacts_path = artifacts
        # 2.x 新 API：pipeline 选项经 format_options 传入（直接传 pipeline_options 会 TypeError）；
        # 显式 do_ocr：无 tesseract/easyocr 的机器上默认 True 会因找不到 OCR 引擎抛错
        converter = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)})
        result = converter.convert(tmp.name)
        return result.document.export_to_markdown()
    except Exception as e:  # noqa: BLE001 —— docling 任何失败（网络/格式/内存）都降级 native
        _docling_broken["flag"] = True
        from app.core.logging import logger

        logger.warning(f"[parsing] docling 不可用（{type(e).__name__}: {e}），本次进程内降级 native 解析")
        return None
    finally:
        try:
            os.remove(tmp.name)
        except OSError:
            pass


def _extract_docx_images(content: bytes) -> list:
    """docx 内嵌图片字节列表（文档顺序；inline 优先，缺失时回退包内图片部件）。

    python-docx 读不出内容时返回空列表（调用方保持原 markdown 不动）。"""
    import io as _io

    try:
        from docx import Document as _Doc

        doc = _Doc(_io.BytesIO(content))
        blobs = []
        seen_rids: set[str] = set()
        for shape in doc.inline_shapes:  # 文档顺序
            try:
                rid = shape._inline.graphic.graphicData.pic.blipFill.blip.embed
            except Exception:  # noqa: BLE001 —— 结构异常的形状跳过
                continue
            if rid in seen_rids:
                continue
            seen_rids.add(rid)
            try:
                blobs.append(doc.part.related_parts[rid].blob)
            except (KeyError, AttributeError):
                continue
        if blobs:
            return blobs
        # 浮动图/老格式兜底：包内全部图片部件（顺序近似文档序）
        from docx.opc.constants import RELATIONSHIP_TYPE as _RT

        for rel in doc.part.rels.values():
            if rel.reltype == _RT.IMAGE and not rel.is_external:
                try:
                    blobs.append(rel.target_part.blob)
                except Exception:  # noqa: BLE001
                    continue
        return blobs
    except Exception as e:  # noqa: BLE001 —— 图片提取失败不影响文本解析
        from app.core.logging import logger

        logger.warning(f"[parsing] docx 图片提取失败（跳过图片文字）: {e}")
        return []


def _enrich_docx_image_text(full_text_md: str, content: bytes) -> str:
    """docling 的 `<!-- image -->` 占位符按文档顺序替换为图内文字（OCR 优先，
    识别不出字回退 VL 语义描述）——图文混排 docx 的关键内容（图上的规则/参数）
    此前整体丢失（测试2 实测：门禁规则图 4 条规则全部丢失）。"""
    if "<!-- image -->" not in (full_text_md or ""):
        return full_text_md
    blobs = _extract_docx_images(content)
    if not blobs:
        return full_text_md
    texts: list[str] = []
    _vl_first = _image_vision_first()
    if _vl_first:
        # 所有图片 VL 优先：多模态能读架构图/流程图的箭头与分组；
        # VL 失败/为空时回退 OCR，避免整张图丢失。
        for b in blobs:
            texts.append((_vl_describe_image_blobs([b]) or _ocr_image_bytes(b)) or "")
    else:
        for b, t in zip(blobs, _ocr_images(blobs)):
            if not t:
                t = _vl_describe_image_blobs([b])
            texts.append(t or "")
    out = full_text_md
    idx = 0

    def _repl(_m):
        nonlocal idx
        t = texts[idx] if idx < len(texts) else ""
        idx += 1
        if not t.strip():
            return _m.group(0)  # 无内容的图（装饰图）保留占位
        return "\n\n[图片文字]:\n" + t + "\n"

    import re as _re

    out = _re.sub(r"<!--\s*image\s*-->", _repl, out)
    return out


def _parse_docling(content: bytes, filename: str, ocr: bool = False) -> Optional[ParsedDocument]:
    md = _docling_convert(content, filename, ocr)
    if md is None:
        return None
    return ParsedDocument(full_text_md=md, backend=ParseBackend.DOCLING_OCR if ocr else ParseBackend.DOCLING)


def parse_capability_signature() -> dict:
    """解析能力签名：视觉开关 / VL 模型变化必须让已解析文档失效。

    385 实测：视觉模型接通后重建仍复用旧的纯文本切片，因为旧指纹只含
    sha256/backend/chunk 参数，不包含解析能力配置。
    """
    sig = {"image_vision_first": _image_vision_first()}
    try:
        from app.adapters.provider import ModelPurpose, resolve_provider
        from app.infrastructure.database import SessionLocal

        with SessionLocal() as db:
            vl = resolve_provider(ModelPurpose.VL, db=db)
            sig.update({"vl_model": vl.model_name, "vl_base_url": vl.base_url})
    except Exception:  # noqa: BLE001 —— 无视觉模型时仍用开关状态
        pass
    return sig


def _parse_pdf_vl(content: bytes, filename: str) -> str:
    """VL full-document parse with an outer budget; slow VL must not pin parse forever."""
    import tempfile

    from app.services.vl_parser import parse_file_with_vl

    max_seconds = float(os.getenv("VL_PARSE_MAX_SECONDS", "180") or 180)
    result: dict = {}

    def _run() -> None:
        suffix = os.path.splitext(filename)[1] or ".pdf"
        tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
        try:
            tmp.write(content)
            tmp.close()
            result["md"] = parse_file_with_vl(tmp.name) or ""
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc
        finally:
            try:
                os.remove(tmp.name)
            except OSError:
                pass

    th = threading.Thread(target=_run, name="pdf-vl-parse", daemon=True)
    th.start()
    th.join(max_seconds)
    if th.is_alive():
        logger.warning(f"[parse] PDF VL 解析超过 {max_seconds:.0f}s，回退文本/OCR 路径: {filename}")
        return ""
    if result.get("error"):
        logger.warning(f"[parse] PDF VL 解析失败，回退文本/OCR 路径: {result['error']}")
        return ""
    return str(result.get("md") or "")


def _parse_pdf_auto(content: bytes, filename: str) -> ParsedDocument:
    """PDF（04 §2.2）：pymupdf 每页快速文本层 → 扫描件/图文混排判定 → docling_ocr，纯文本 → docling/native。

    S14：图文混排（图片占比 >0.05 但文字层仍为主）也走 docling OCR——
    OCR 作用于整页位图，页面内嵌图片里的文字（截图条款/表单照片）随之提取；
    纯文本页 OCR 无额外收益但 docling 版式模型本就要跑位图，代价可接受。

    2026-11-23：整页背景图/整页水印（图片铺满但文字层完整）不再当图文混排走 OCR——
    否则 OCR 会把水印文字读进正文、耗时翻倍；这类页面走文本路径即可。
    """
    from app.adapters.errors import AdapterError

    pages_text, image_ratio = _pdf_fast_layer(content)
    scanned = looks_like_scanned(pages_text, image_ratio)
    background = looks_like_background_image(pages_text, image_ratio)
    mixed = (not scanned) and (not background) and image_ratio > 0.05
    # 视觉开关打开且 PDF 确实带图（混合/扫描/整页背景图）时优先 VL。
    # 385 实测：整页图 PDF 文字层完整但 docling 因 CUDA OOM 只保留封面；
    # 只看 scanned/mixed 会漏掉 background 页，仍复用残缺解析。
    if _image_vision_first() and image_ratio > 0.05:
        vl_md = _parse_pdf_vl(content, filename)
        if vl_md.strip():
            doc = ParsedDocument(
                full_text_md=vl_md,
                pages=[ParsedPage(page_no=i + 1, text_md=t)
                       for i, t in enumerate(pages_text)],
                backend=ParseBackend.VL_MODEL,
                page_count=len(pages_text),
            )
            return _finalize(doc, filename)
    if scanned or mixed:
        doc = _parse_docling(content, filename, ocr=True)
        if doc is not None:
            doc.ocr_page_count = len(pages_text)
            doc.pages = [ParsedPage(page_no=i + 1, text_md=t, ocr_used=True)
                         for i, t in enumerate(pages_text)]
            return _finalize(doc, filename)
        if scanned:
            raise AdapterError("扫描件判定命中，但 docling OCR 不可用且 VL 后端未配置（04 §2.2）")
        # 混排但 docling 不可用：降级纯文本路径（文字层完整，图片文字丢失属可接受退化）
    # 文本型：docling 版式优先 → native pymupdf4llm 兜底
    doc = _parse_docling(content, filename)
    if doc is not None:
        doc.pages = [ParsedPage(page_no=i + 1, text_md=t) for i, t in enumerate(pages_text)]
        return _finalize(doc, filename)
    md = _pdf_native_text(content)
    doc = ParsedDocument(
        full_text_md=md,
        pages=[ParsedPage(page_no=i + 1, text_md=t) for i, t in enumerate(pages_text)],
        backend=ParseBackend.NATIVE,
    )
    return _finalize(doc, filename)


def _pdf_fast_layer(content: bytes) -> tuple[list[str], float]:
    """pymupdf 每页可见字符 + 图片面积占比（扫描件判定的输入）。"""

    import pymupdf

    pages_text: list[str] = []
    image_area = page_area = 0.0
    with pymupdf.open(stream=content, filetype="pdf") as doc:
        for page in doc:
            pages_text.append(page.get_text("text") or "")
            page_area += page.rect.width * page.rect.height
            for img in page.get_images(full=True):
                try:
                    rects = page.get_image_rects(img[0])
                    image_area += sum(r.width * r.height for r in rects)
                except Exception:  # noqa: BLE001 —— 单页图片信息失败不致命
                    continue
    return pages_text, (image_area / page_area if page_area else 0.0)


def _pdf_native_text(content: bytes) -> str:
    """native PDF 兜底：优先 pymupdf4llm（Markdown），失败退 pymupdf 纯文本。"""

    import pymupdf

    try:
        import pymupdf4llm

        with pymupdf.open(stream=content, filetype="pdf") as doc:
            return pymupdf4llm.to_markdown(doc) or ""
    except Exception:  # noqa: BLE001
        with pymupdf.open(stream=content, filetype="pdf") as doc:
            return "\n".join(page.get_text("text") or "" for page in doc)


def _decode_text(content: bytes) -> str:
    """文本字节解码：UTF-8 优先，中文老文档常见 GB18030/GBK 兜底。

    旧实现固定 utf-8 + errors='replace'：GBK 编码的 .txt/.md/.json 会整篇乱码，
    下游切片/抽取/问答全部失真。
    """
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return content.decode(enc)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="replace")


def _parse_text(content: bytes, filename: str, ext: str) -> ParsedDocument:
    text = _decode_text(content)
    return ParsedDocument(full_text_md=text, backend=ParseBackend.NATIVE)


def _parse_tabular(content: bytes, filename: str) -> ParsedDocument:
    """XLSX/XLS/CSV → markdown 表格（excel 复用现有 _parse_excel 的合并单元格/表头检测）。"""
    import os
    import tempfile

    ext = _ext_of(filename)
    if ext == "csv":
        md = _parse_csv(content)
    else:
        suffix = os.path.splitext(filename)[1] or ".xlsx"
        tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
        try:
            tmp.write(content)
            tmp.close()
            from app.services.parser import _parse_excel

            md = _parse_excel(tmp.name) or ""
        finally:
            try:
                os.remove(tmp.name)
            except OSError:
                pass
    return ParsedDocument(full_text_md=md, backend=ParseBackend.NATIVE)


def _parse_csv(content: bytes) -> str:
    """CSV → markdown 表格（第一行作表头；编码 utf-8 失败退 gbk）。"""
    import csv as _csv
    import io

    text = None
    encodings = ("utf-16",) if content.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030")
    for enc in encodings:
        try:
            text = content.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = content.decode("utf-8", errors="replace")
    from app.core.config import settings
    from app.services.parser import _cell_flat

    # csv 模块默认只允许单字段 128 KiB。沿用平台上传上限，不在并发请求间反复重置。
    limit = settings.UPLOAD_MAX_SIZE_MB * 1024 * 1024
    if _csv.field_size_limit() < limit:
        _csv.field_size_limit(limit)
    stream = io.StringIO(text, newline="")
    header = next((line for line in stream if line.strip()), "")
    stream.seek(0)
    try:
        delimiter = _csv.Sniffer().sniff(header[:8192], delimiters=",;\t").delimiter
    except _csv.Error:
        delimiter = ","
    rows = [r for r in _csv.reader(stream, delimiter=delimiter) if any(c.strip() for c in r)]
    if not rows:
        return ""
    # 单元格压平：内嵌换行会把 md 表格撕碎（切片拦腰断行）——与 _parse_excel 同口径
    head = [_cell_flat(c) for c in rows[0]]
    body = ([_cell_flat(c) for c in r] for r in rows[1:])
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    lines.extend("| " + " | ".join(r) + " |" for r in body)
    return "\n".join(lines)


# ── PPTX 图文解析（S14）──
# 图片 OCR 引擎（rapidocr PP-OCRv5/6 系）进程内单例：模型加载约 1-2s，懒初始化。
# False = 已探测且不可用（降级纯文本，与旧行为一致）；None = 尚未探测。
_OCR_ENGINE: Any = None


def _get_ocr_engine():
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        try:
            from rapidocr import RapidOCR

            _OCR_ENGINE = RapidOCR()
        except Exception as e:  # noqa: BLE001 —— 无引擎/模型缺失不阻断解析
            from app.core.logging import logger

            logger.warning(f"[parsing] rapidocr 不可用，PPTX 图片跳过 OCR（{type(e).__name__}: {e}）")
            _OCR_ENGINE = False
    return _OCR_ENGINE or None


def _ocr_image_bytes(blob: bytes) -> str:
    """图片字节 → OCR 文本；无引擎/小装饰图/识别不出字返回空串。"""
    engine = _get_ocr_engine()
    if engine is None:
        return ""
    try:
        import io as _io

        import numpy as _np
        from PIL import Image

        img = Image.open(_io.BytesIO(blob))
        w, h = img.size
        if w < 100 or h < 60:  # 小图标/装饰元素：OCR 噪音大于收益
            return ""
        res = engine(_np.array(img.convert("RGB")))
        txts = [t for t in (getattr(res, "txts", None) or []) if t and str(t).strip()]
        if sum(len(t) for t in txts) < 2:
            return ""
        return "\n".join(str(t) for t in txts)
    except Exception as e:  # noqa: BLE001 —— 单图失败不影响整文档
        from app.core.logging import logger

        logger.warning(f"[parsing] PPTX 图片 OCR 失败（跳过）: {e}")
        return ""


def _extract_doc_images_ole(content: bytes) -> list:
    """.doc（OLE2 二进制）内嵌图片提取：流重组 + PNG/JPEG 魔数切分。

    OLE2 分扇区存储会把图片字节打散——先用 olefile 重组完整流再切，
    朴素魔数切分拿到的是碎片（349 实测 14 张全碎）。PIL 校验+尺寸过滤
    （≥300×150，滤小图标/碎片）。不可解码全部返回空（调用方保持原文）。
    """
    import io as _io

    try:
        import olefile as _olefile
    except ImportError:
        return []
    from PIL import Image as _Image

    out: list = []
    try:
        ole = _olefile.OleFileIO(_io.BytesIO(content))
        streams = []
        for entry in ole.listdir():
            path = "/".join(entry)
            try:
                if ole.get_size(path) > 10000:
                    streams.append(ole.openstream(path).read())
            except Exception:
                pass
        ole.close()
    except Exception:
        return []

    for stream in streams:
        pos = 0
        while True:
            s = stream.find(b"\x89PNG\r\n\x1a\n", pos)
            if s < 0:
                break
            e = stream.find(b"IEND\xaeB`\x82", s)
            if e < 0:
                break
            blob = stream[s:e + 8]
            pos = e + 8
            try:
                img = _Image.open(_io.BytesIO(blob))
                img.load()
                if img.size[0] >= 300 and img.size[1] >= 150:
                    out.append(blob)
            except Exception:
                pass
        pos = 0
        while True:
            s = stream.find(b"\xff\xd8\xff", pos)
            if s < 0:
                break
            e = stream.find(b"\xff\xd9", s + 3)
            if e < 0:
                break
            blob = stream[s:e + 2]
            pos = e + 2
            if len(blob) < 3000:
                continue
            try:
                img = _Image.open(_io.BytesIO(blob))
                img.load()
                if img.size[0] >= 300 and img.size[1] >= 150:
                    out.append(blob)
            except Exception:
                pass
    # 去重（同字节重复出现）
    seen, uniq = set(), []
    for b in out:
        if b not in seen:
            seen.add(b)
            uniq.append(b)
    return uniq


def _extract_doc_text_ole(content: bytes) -> str:
    """.doc（OLE2）正文文本提取（antiword 不认 WPS 生成 .doc 的根治，349 实测）：

    WPS 生成的 .doc 把正文以 UTF-16LE 存在 WordDocument 流里——扫描连续
    UTF-16LE 中英文段（≥8 字）拼接即为叙述正文。启发式扫描，不求 piece table
    精确边界；返回空串表示未提取到（调用方走图片描述主体）。"""
    import io as _io

    try:
        import olefile as _olefile
    except ImportError:
        return ""
    out: list = []
    try:
        ole = _olefile.OleFileIO(_io.BytesIO(content))
        streams = []
        for entry in ole.listdir():
            path = "/".join(entry)
            try:
                if "WordDocument" in path or (ole.get_size(path) > 20000):
                    streams.append(ole.openstream(path).read())
            except Exception:
                pass
        ole.close()
    except Exception:
        return ""

    ok_chars = re.compile(
        r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef a-zA-Z0-9，。：；、（）【】\-—\d\.％%]")
    for stream in streams:
        i = 0
        n = len(stream)
        while i < n - 1:
            try:
                ch = stream[i:i + 2].decode("utf-16-le")
            except Exception:
                i += 2
                continue
            if not ok_chars.match(ch):
                i += 2
                continue
            j = i
            buf = []
            while j < n - 1:
                try:
                    c2 = stream[j:j + 2].decode("utf-16-le")
                except Exception:
                    break
                if not ok_chars.match(c2):
                    break
                buf.append(c2)
                j += 2
            if len(buf) >= 8:
                out.append("".join(buf))
            i = max(j, i + 2)
    return "\n".join(out)


def _vl_looks_like_refusal(text: str) -> bool:
    """VL 拒答识别（统一口径见 services/vl_parser.looks_like_refusal）。

    纯文本模型被配成 VL 时会回「我没有收到图片」；这类文本不是识图结果，
    若当有效结果会让下游跳过 OCR 回退，等于用一句废话替换图中内容。
    """
    try:
        from app.services.vl_parser import looks_like_refusal

        return looks_like_refusal(text)
    except Exception:  # noqa: BLE001 —— 判定失败按正常输出处理
        return False


def _vl_describe_image_blobs(blobs: list) -> str:
    """图片字节列表 → 视觉模型语义描述；未配置/失败返回空串（调用方回退 OCR）。"""
    import os
    import tempfile

    try:
        from app.services.vl_parser import describe_images

        paths = []
        for idx, blob in enumerate(blobs):
            f = tempfile.NamedTemporaryFile(suffix=f"_pptimg_{idx}.png", delete=False)
            f.write(blob)
            f.close()
            paths.append(f.name)
        try:
            text = describe_images(paths)
            if _vl_looks_like_refusal(text):
                from app.core.logging import logger

                logger.warning("[parsing] VL 返回拒答（未收到图片），按失败处理并回退 OCR")
                return ""
            return text
        finally:
            for pth in paths:
                try:
                    os.remove(pth)
                except OSError:
                    pass
    except Exception as e:  # noqa: BLE001
        from app.core.logging import logger

        logger.warning(f"[parsing] PPTX 图片 VL 描述失败（回退 OCR）: {e}")
        return ""


def _image_vision_first() -> bool:
    """图片识别模式（系统配置 → 环境配置 → 文档解析 开关）：True=VL 优先。"""
    try:
        from app.infrastructure.database import SessionLocal
        from app.services.env_config_service import get_effective_raw

        with SessionLocal() as db:
            return bool(get_effective_raw(db).get("image_vision_first"))
    except Exception:  # noqa: BLE001 —— DB 不可用时按 .env 默认
        try:
            from app.core.config import settings

            return bool(getattr(settings, "IMAGE_VISION_FIRST", False))
        except Exception:  # noqa: BLE001
            return False


def _ocr_images(blobs: list) -> list[str]:
    """批量图片 OCR：多图并行（RapidOCR/onnxruntime 会话线程安全），保持输入顺序。

    旧实现逐张串行：20 页带图 PPT 实测 95s；并行 4 路可显著缩短解析时间。
    单图失败/引擎异常由 _ocr_image_bytes 吞掉并返回空串，最后回退串行。
    """
    if not blobs:
        return []
    if len(blobs) == 1:
        return [_ocr_image_bytes(blobs[0])]
    try:
        from concurrent.futures import ThreadPoolExecutor

        workers = min(4, len(blobs))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(_ocr_image_bytes, blobs))
    except Exception:  # noqa: BLE001 —— 并发异常回退串行，不影响解析
        return [_ocr_image_bytes(b) for b in blobs]


def _parse_pptx(content: bytes, filename: str, backend: ParseBackend = ParseBackend.AUTO) -> ParsedDocument:
    """PPTX 图文解析（S14）：python-pptx 逐页提取文本框/表格/备注 + 内嵌图片解析。

    图片文字以「[图片文字]:」分节并入所在页（下游切片/抽取/溯源按普通文本消费）；
    OCR 引擎不可用或图片为小装饰图时优雅降级，纯文本行为与旧版一致。
    """
    import os
    import tempfile

    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    suffix = os.path.splitext(filename)[1] or ".pptx"
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    try:
        tmp.write(content)
        tmp.close()
        prs = Presentation(tmp.name)
    finally:
        try:
            os.remove(tmp.name)
        except OSError:
            pass

    def _walk_shapes(shapes, texts: list, images: list) -> None:
        for shape in shapes:
            try:
                if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                    _walk_shapes(shape.shapes, texts, images)
                elif shape.has_table:
                    rows = [" | ".join(cell.text_frame.text.strip()
                                       for cell in r.cells if cell.text_frame)
                            for r in shape.table.rows]
                    rows = [r for r in rows if r.strip()]
                    if rows:
                        texts.append("[表格]:\n" + "\n".join(rows))
                elif shape.has_text_frame:
                    t = shape.text_frame.text.strip()
                    if t:
                        texts.append(t)
                elif shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                    images.append(shape.image.blob)
            except Exception:  # noqa: BLE001 —— 单形状异常不阻断整页
                continue

    pages: list[ParsedPage] = []
    md_parts: list[str] = []
    ocr_pages = 0
    vl_used = False  # 至少一页的图片由视觉模型描述产出（决定 parse_backend 标注）
    # 图片识别模式：显式 vl_model 或 AUTO + 「图片优先用 VL」开关 → 图片先给视觉模型
    # （与 docx 同一开关口径；VL 失败/空/拒答再回退 OCR）
    vl_first = backend == ParseBackend.VL_MODEL or (
        backend == ParseBackend.AUTO and _image_vision_first()
    )
    for i, slide in enumerate(prs.slides):
        texts: list[str] = []
        images: list[bytes] = []
        _walk_shapes(slide.shapes, texts, images)
        # 演讲者备注（04 §2.1 保留项）
        try:
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                nt = slide.notes_slide.notes_text_frame.text.strip()
                if nt:
                    texts.append("[备注]:\n" + nt)
        except Exception:  # noqa: BLE001
            pass
        page_md = "\n".join(texts)
        vl_text = ""
        img_txts = []
        if images and vl_first:
            vl_text = _vl_describe_image_blobs(images)
        if vl_text:
            img_txts.append(vl_text)
        else:
            # VL 未选用/未产出（未配置/失败）→ 回退 OCR（多图并行）
            for t in _ocr_images(images):
                if t:
                    img_txts.append(t)
        if img_txts:
            ocr_pages += 1
            if vl_text:
                vl_used = True
            tag = "[图片·视觉描述]:" if vl_text else "[图片文字]:"
            page_md = (page_md + "\n\n" if page_md else "") + tag + "\n" + "\n".join(img_txts)
        pages.append(ParsedPage(page_no=i + 1, text_md=page_md, ocr_used=bool(img_txts)))
        if page_md:
            md_parts.append(f"[Page {i + 1}]:\n{page_md}")
    # parse_backend 反映实际生效路径：VL 描述走通=vl_model；其余（OCR/纯文本）=native
    eff_backend = ParseBackend.VL_MODEL if vl_used else ParseBackend.NATIVE
    doc = ParsedDocument(full_text_md="\n".join(md_parts),
                         pages=pages, backend=eff_backend)
    doc.ocr_page_count = ocr_pages
    return doc


def _parse_native(content: bytes, filename: str, ext: str) -> ParsedDocument:
    """native 兜底：docx/doc/html 等交给现有 FileParser（04 §2.1 兜底列）。"""
    import os
    import tempfile

    from app.services.parser import FileParser

    suffix = os.path.splitext(filename)[1] or ".bin"
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    try:
        tmp.write(content)
        tmp.close()
        md = FileParser(vl_enabled=False).parse_file(tmp.name) or ""
    finally:
        try:
            os.remove(tmp.name)
        except OSError:
            pass
    return ParsedDocument(full_text_md=md, backend=ParseBackend.NATIVE)


__all__ = ["ParseBackend", "ParsedPage", "ParsedDocument", "looks_like_scanned", "parse_document", "detect_language"]
