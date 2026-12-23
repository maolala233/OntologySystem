# app/api/documents.py - 文档上传/秒传/预签名下载（docs/design/03 §7，M3-1）
# 权限：[M:documents] 模块码 + [PR:editor/viewer] 项目角色（core/deps）。
# 存储：原件落 MinIO ontology-uploads，storage_key={project}/{uuid8}.{ext}；
#       秒传 = 服务端 SHA-256 命中同项目未删文档 → 409 DUPLICATE_UPLOAD（带既有 doc）。
# 解析执行（parse 队列/SSE/text_key 回填）为 M3-2，本文件只落数据面：parse_status='uploaded'。
import hashlib
import io
import mimetypes
import os
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.deps import get_current_user, require_module, require_project_role
from app.core.exceptions import APIError, NotFoundError
from app.core.logging import logger
from app.infrastructure.database import DocumentChunk, UploadedDocument, User, get_db
from app.infrastructure.minio_client import get_minio_client

router = APIRouter(prefix="/api/projects/{project_id}/documents", tags=["documents"])

# M3-1 可接收的格式（与 04 §2.1 矩阵一致；解析执行在 M3-2）
ALLOWED_EXTS = {"txt", "md", "pdf", "doc", "docx", "xls", "xlsx", "csv", "ppt", "pptx", "html", "json"}
MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # 200MB


def _ext_of(filename: str) -> str:
    name = (filename or "").strip()
    if "." not in name:
        return ""
    return name.rsplit(".", 1)[1].lower()


def _reject_if_building(project_id: int, action: str, *,
                        allow_stopping: bool = False) -> None:
    """构建进行中禁止改文档集合（2026-11-16）。

    管线各阶段按阶段开头的文档/切片快照推进：运行中上传的文档只会出现在
    后续阶段的切片查询里（骨架没见过它、实例却抽到了它的实体）；删除则会把
    正在铺的切片凭空抽走，甚至让后续阶段直接报「没有可用的已解析切片」。
    一律 409 拒绝，等构建结束（或先停止构建）再改。

    allow_stopping：用户已经点过「停止」、任务正在收尾（cancelling）时，允许
    继续上传新增文档（2026-12-02 用户反馈：停止后立刻重传会撞 409，被误判成
    "构建进行中"）。删除/清空仍保持拒绝——老任务可能正在读切片，删文档风险更高。
    """
    from app.tasks.pipeline_tasks import pipeline_build_active

    if pipeline_build_active(project_id, allow_stopping=allow_stopping):
        stopping = False
        try:
            from app.tasks.pipeline_tasks import get_task_progress, pipeline_running_task_id

            tid = pipeline_running_task_id(project_id)
            prog = get_task_progress(tid) if tid else None
            stopping = bool(prog and prog.get("status") == "cancelling")
        except Exception:  # noqa: BLE001
            stopping = False
        hint = ("上次构建正在停止，请稍等几秒再试" if stopping
                else "请等待本次构建结束，或先停止构建再操作")
        raise APIError(
            f"构建进行中，暂不能{action}。{hint}",
            code="PIPELINE_RUNNING", http_status=409)


def _load_doc_or_404(project_id: int, doc_id: int, db: Session, include_deleted: bool = False) -> UploadedDocument:
    doc = db.query(UploadedDocument).filter(
        UploadedDocument.id == doc_id,
        UploadedDocument.project_id == project_id,
    ).first()
    if doc is None or (doc.deleted_at is not None and not include_deleted):
        raise NotFoundError(f"文档不存在: {doc_id}")
    return doc


def _doc_out(doc: UploadedDocument, chunk_count: int | None = None) -> dict:
    out = {
        "id": doc.id,
        "filename": doc.filename,
        "file_size": doc.file_size,
        "file_type": doc.file_type,
        "sha256": doc.sha256,
        "storage_key": doc.storage_key,
        "text_key": doc.text_key,
        "parse_status": doc.parse_status,
        "parse_error": doc.parse_error,
        "page_count": doc.page_count,
        "language": doc.language,
        "parse_backend": doc.parse_backend,
        "deleted_at": doc.deleted_at.isoformat() if doc.deleted_at else None,
        "created_at": (doc.created_at.replace(tzinfo=timezone.utc).isoformat() if (doc.created_at and doc.created_at.tzinfo is None) else doc.created_at.isoformat() if doc.created_at else None),
    }
    if chunk_count is not None:
        out["chunk_count"] = chunk_count
    return out


@router.post("/upload", dependencies=[Depends(require_module("documents"))])
async def upload_documents(
    project_id: int,
    files: list[UploadFile] = File(...),
    auto_parse: bool = Query(False, description="上传后自动触发解析（parse 队列，SSE 订阅 parse-events）"),
    parse_backend: str = Query("auto", description="解析后端 auto/docling_ocr/docling/vl_model/native（auto_parse=true 时生效）"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """多文件上传：服务端算 sha256 → 同项目命中即 409（带既有 doc，整批拒绝不落半批）→ MinIO → 记录 →（可选）parse 队列。"""
    require_project_role(project_id, "editor", current_user, db)
    _reject_if_building(project_id, "上传文档", allow_stopping=True)
    if not files:
        raise APIError("请至少上传一个文件", code="EMPTY_UPLOAD", http_status=400)
    allowed_backends = {"auto", "docling_ocr", "docling", "vl_model", "native"}
    if parse_backend not in allowed_backends:
        raise APIError(f"未知 backend: {parse_backend}", code="INVALID_BACKEND", http_status=400,
                       detail={"allowed": sorted(allowed_backends)})

    minio = get_minio_client()
    os.makedirs(settings.TEMP_DIR, exist_ok=True)

    staged = []  # (tmp_path, filename, ext, size, sha)
    try:
        for f in files:
            ext = _ext_of(f.filename)
            if ext not in ALLOWED_EXTS:
                raise APIError(f"不支持的文件类型: {f.filename}", code="UNSUPPORTED_FILE_TYPE", http_status=400,
                               detail={"filename": f.filename, "ext": ext, "allowed": sorted(ALLOWED_EXTS)})
            tmp_path = os.path.join(settings.TEMP_DIR, f"m3up_{uuid.uuid4().hex}_{os.path.basename(f.filename)}")
            sha = hashlib.sha256()
            size = 0
            with open(tmp_path, "wb") as buf:
                while chunk := await f.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise APIError(f"文件超过大小上限 200MB: {f.filename}", code="FILE_TOO_LARGE", http_status=413)
                    buf.write(chunk)
                    sha.update(chunk)
            staged.append({"tmp": tmp_path, "filename": f.filename, "ext": ext,
                           "size": size, "sha": sha.hexdigest()})

        if len({s["filename"] for s in staged}) != len(staged):
            raise APIError("同一批次包含同名文件，请只保留需要的版本", code="AMBIGUOUS_VERSION", http_status=400)

        # 秒传判重：同项目、未删、同 sha256 → 整批 409（03 §7）
        shas = {s["sha"] for s in staged}
        existing = (db.query(UploadedDocument)
                    .filter(UploadedDocument.project_id == project_id,
                            UploadedDocument.sha256.in_(shas),
                            UploadedDocument.deleted_at.is_(None))
                    .all())
        if existing:
            raise APIError("存在内容相同的文档（秒传命中）", code="DUPLICATE_UPLOAD", http_status=409,
                           detail={"duplicates": [_doc_out(d) for d in existing],
                                   "uploaded_filenames": [s["filename"] for s in staged
                                                          if s["sha"] in {e.sha256 for e in existing}]})

        # 同名文件更新（2026-12-03 用户要求）：文件名不变、内容变化 → 视为新版本。
        # 旧版本软删并清理分块/向量（与删除接口同口径），新文件按 uploaded 重新解析；
        # 这样不会出现同一份资料新旧两版同时参与抽取。
        replaced: list[str] = []
        _names = {s["filename"] for s in staged}
        _new_shas = {s["sha"] for s in staged}
        _old_same_name = (db.query(UploadedDocument)
                          .filter(UploadedDocument.project_id == project_id,
                                  UploadedDocument.deleted_at.is_(None),
                                  UploadedDocument.filename.in_(_names),
                                  (UploadedDocument.sha256.is_(None) | UploadedDocument.sha256.notin_(list(_new_shas))))
                          .with_for_update()
                          .all())
        now = datetime.utcnow()
        for old in _old_same_name:
            _purge_document_derived(db, old)
            old.deleted_at = now
            replaced.append(old.filename)
        if replaced:
            db.flush()

        saved = []
        for s in staged:
            key = minio.build_key(project_id, s["filename"])
            content_type = mimetypes.guess_type(s["filename"])[0] or "application/octet-stream"
            minio.put_file(settings.MINIO_BUCKET_UPLOADS, key, s["tmp"], content_type=content_type)
            doc = UploadedDocument(
                project_id=project_id,
                filename=s["filename"],
                file_path=key,  # 兼容期：新上传 file_path 记 MinIO 键，旧本地解析路径不再使用
                file_size=s["size"],
                file_type=s["ext"],
                sha256=s["sha"],
                storage_key=key,
                parse_status="uploaded",
            )
            db.add(doc)
            saved.append(doc)
        db.commit()
        for d in saved:
            db.refresh(d)
        # M3-2：auto_parse → 派发解析（优先 Celery parse 队列；无 worker 时进程内执行，
        # 保证单进程部署上传后也能解析，失败隔离 04 §2.4）
        task_ids: dict[int, str] = {}
        inline_count = 0
        if auto_parse:
            from app.tasks.parse_tasks import dispatch_parse_many

            # 一次探测 + 批量派发：旧实现对每个文档调用 dispatch_parse，
            # 每个都 ping/active_queues 一次，批量上传会同步多等 N×2s+。
            try:
                results = dispatch_parse_many(
                    [d.id for d in saved], backend=parse_backend)
                for res in results:
                    task_ids[res["document_id"]] = res["task_id"]
                    if res["mode"] == "inline":
                        inline_count += 1
            except Exception as e:  # noqa: BLE001 —— 派发兜底不阻断上传
                logger.warning(f"[documents] 解析任务批量派发失败（可手动 POST parse 重试）: {e}")
        logger.info(f"[documents] 项目 {project_id} 上传 {len(saved)} 个文档 by user {current_user.id}"
                    + (f"，派发 {len(task_ids)} 个解析任务（{inline_count} 个进程内执行）" if auto_parse else ""))
        if not auto_parse:
            msg = f"已存储 {len(saved)} 个文档（未自动解析，可在列表点「解析」开始）"
        elif saved and inline_count == len(saved):
            msg = f"已存储 {len(saved)} 个文档，未检测到解析 worker，已在本服务进程内自动解析"
        elif inline_count:
            msg = f"已存储 {len(saved)} 个文档，解析任务已派发（{inline_count} 个进程内执行）"
        else:
            msg = f"已存储 {len(saved)} 个文档，解析任务已派发"
        if replaced:
            msg += f"；同名文件已更新 {len(replaced)} 个，旧版本已停用"
            msg += "并重新解析" if auto_parse else "，请手动解析新版本"
        return {
            "status": "success",
            "saved": [{**_doc_out(d), "task_id": task_ids.get(d.id)} for d in saved],
            "replaced": sorted(set(replaced)),
            "auto_parse": auto_parse,
            "message": msg,
        }
    finally:
        for s in staged:
            try:
                os.remove(s["tmp"])
            except OSError:
                pass


@router.get("", dependencies=[Depends(require_module("documents"))])
def list_documents(
    project_id: int,
    parse_status: str | None = Query(None),
    include_deleted: bool = Query(False),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """文档列表：parse_status/语言/页数/分块数（03 §7）。"""
    require_project_role(project_id, "viewer", current_user, db)
    q = db.query(UploadedDocument).filter(UploadedDocument.project_id == project_id)
    if not include_deleted:
        q = q.filter(UploadedDocument.deleted_at.is_(None))
    if parse_status:
        q = q.filter(UploadedDocument.parse_status == parse_status)
    docs = q.order_by(UploadedDocument.id.desc()).all()
    from sqlalchemy import func
    rows = (db.query(DocumentChunk.document_id, func.count(DocumentChunk.id))
            .join(UploadedDocument, UploadedDocument.id == DocumentChunk.document_id)
            .filter(UploadedDocument.project_id == project_id)
            .group_by(DocumentChunk.document_id).all())
    counts = dict(rows)
    return {"status": "success", "total": len(docs),
            "documents": [_doc_out(d, chunk_count=counts.get(d.id, 0)) for d in docs]}


@router.get("/parse-events")
def parse_events(
    project_id: int,
    task_id: str = Query(...),
    ticket: str = Query(..., description="一次性 SSE ticket（GET /api/auth/sse-ticket 签发）"),
):
    """SSE：parse 队列进度（Redis 进度键 → text/event-stream，03 §7）。

    EventSource 无法携带 Authorization 头，鉴权靠 ticket（M1 auth.sse-ticket，60s 一次性）。

    会话短作用域（2026-11-10）：db 只用于流前的 ticket/用户/模块校验，流内只读
    Redis。不走请求级 Depends(get_db)——生成器依赖的清理要等响应结束，流挂多久
    连接就被钉多久（每开一个文档页漏一个池连接，连接池被钉满后全站接口超时）。
    """
    import json as _json
    import time

    from fastapi.responses import StreamingResponse

    from app.core.config import settings
    from app.infrastructure.database import SessionLocal, User

    from app.services.env_config_service import get_redis_client
    client = get_redis_client(decode_responses=True)
    raw = client.get(f"sse:ticket:{ticket}")
    if not raw:
        raise APIError("SSE ticket 无效或已过期", code="TICKET_INVALID", http_status=401)
    client.delete(f"sse:ticket:{ticket}")  # 一次性
    payload = _json.loads(raw)
    with SessionLocal() as db:
        user = db.query(User).filter(User.id == payload.get("user_id")).first()
        if user is None or not user.is_active:
            raise APIError("SSE ticket 用户无效", code="TICKET_INVALID", http_status=401)
        # ticket 已证明身份；这里补模块码校验（admin 直通）
        if user.role != "admin":
            from app.core.deps import _user_module_context
            from app.core.permissions import resolve_user_modules

            grants, default_on, all_codes = _user_module_context(db, user)
            if "documents" not in resolve_user_modules("user", grants, default_on, all_codes):
                raise APIError("未开通模块: documents", code="MODULE_NOT_GRANTED", http_status=403)

    from app.tasks.progress import get_task_progress

    def _stream():
        started = time.time()
        last_sent = ""
        heartbeat_at = time.time()
        while time.time() - started < 600:  # 上限 10 分钟
            prog = get_task_progress(task_id)
            if prog is None:
                if last_sent:
                    yield "event: gone\ndata: {}\n\n"
                    return
                # 任务尚未写入进度（排队中）：继续等，不发事件
            else:
                line = _json.dumps(prog, ensure_ascii=False)
                if line != last_sent:
                    last_sent = line
                    yield f"data: {line}\n\n"
                if prog.get("status") in ("completed", "failed", "cancelled"):
                    return
            if time.time() - heartbeat_at > 15:
                heartbeat_at = time.time()
                yield ": heartbeat\n\n"
            time.sleep(1.0)
        yield "event: timeout\ndata: {}\n\n"

    return StreamingResponse(_stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/{doc_id}/chunks/{chunk_index}")
def get_chunk_context(
    project_id: int,
    doc_id: int,
    chunk_index: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """切片原文上下文（溯源"查看原文"用，04 §8）：返回切片全文 + 文档级偏移。

    详情抽屉拿切片文本后在 source_char_start/end（切片内偏移）处高亮证据原句；
    char_start/char_end 是切片在原文档中的绝对偏移，可用于将来跳转原文档定位。
    """
    require_project_role(project_id, "viewer", current_user, db)
    doc = _load_doc_or_404(project_id, doc_id, db)
    if chunk_index < 0:
        raise APIError("chunk_index 不能为负", code="INVALID_CHUNK_INDEX", http_status=400)
    chunk = (db.query(DocumentChunk)
             .filter(DocumentChunk.document_id == doc.id,
                     DocumentChunk.chunk_index == chunk_index)
             .first())
    if chunk is None:
        raise NotFoundError(f"切片不存在: 文档 {doc.id} chunk {chunk_index}")
    return {"status": "success", "chunk": {
        "document_id": doc.id,
        "document_name": doc.filename,
        "chunk_index": chunk.chunk_index,
        "text": chunk.text,
        "char_start": chunk.char_start,
        "char_end": chunk.char_end,
    }}


@router.post("/{doc_id}/parse", dependencies=[Depends(require_module("documents"))])
def reparse_document(
    project_id: int,
    doc_id: int,
    body: dict | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """手动（重）解析：body 可指定 backend（auto/docling_ocr/docling/vl_model/native）与 chunk 参数（03 §7）。"""
    require_project_role(project_id, "editor", current_user, db)
    _reject_if_building(project_id, "重新解析文档")
    doc = _load_doc_or_404(project_id, doc_id, db)
    if not doc.storage_key:
        raise NotFoundError("该文档无 MinIO 原件（历史本地文档请重新上传）")
    if doc.parse_status == "parsing":
        raise APIError("该文档正在解析中", code="PARSE_IN_PROGRESS", http_status=409)
    body = body or {}
    backend = body.get("backend", "auto")
    allowed_backends = {"auto", "docling_ocr", "docling", "vl_model", "native"}
    if backend not in allowed_backends:
        raise APIError(f"未知 backend: {backend}", code="INVALID_BACKEND", http_status=400,
                       detail={"allowed": sorted(allowed_backends)})
    chunk_params = {k: v for k, v in (("chunk_size", body.get("chunk_size")),
                                      ("overlap_ratio", body.get("overlap_ratio"))) if v is not None}
    from app.tasks.parse_tasks import dispatch_parse

    try:
        res = dispatch_parse(doc_id, backend=backend, chunk_params=chunk_params or None)
    except Exception as e:  # noqa: BLE001 —— 兜底
        logger.error(f"[documents] 文档 {doc_id} 解析任务派发失败: {e}")
        raise APIError("解析任务派发失败（任务队列不可用）", code="TASK_DISPATCH_FAILED", http_status=503)
    return {"status": "success", "task_id": res["task_id"], "mode": res["mode"],
            "message": ("解析任务已派发；进度请订阅 parse-events" if res["mode"] == "celery"
                        else "未检测到解析 worker，已在本服务进程内执行解析")}


@router.get("/{doc_id}/chunks", dependencies=[Depends(require_module("documents"))])
def list_chunks(
    project_id: int,
    doc_id: int,
    cursor: int | None = Query(None, ge=0, description="上一页最后一个 chunk_index；缺省从第 0 块开始"),
    limit: int = Query(50, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """分块列表（游标分页，供溯源定位与人工查看）。"""
    require_project_role(project_id, "viewer", current_user, db)
    _load_doc_or_404(project_id, doc_id, db)
    q = db.query(DocumentChunk).filter(DocumentChunk.document_id == doc_id)
    if cursor is not None:
        q = q.filter(DocumentChunk.chunk_index > cursor)
    # 多取 1 行判断是否有下一页（03 §7 游标分页契约：末页 next_cursor=null）
    rows = (q.order_by(DocumentChunk.chunk_index.asc()).limit(limit + 1).all())
    has_more = len(rows) > limit
    chunks = rows[:limit]
    next_cursor = chunks[-1].chunk_index if has_more and chunks else None
    return {
        "status": "success",
        "chunks": [{"chunk_index": c.chunk_index, "text": c.text,
                    "char_start": c.char_start, "char_end": c.char_end,
                    "token_count": c.token_count, "meta": c.meta} for c in chunks],
        "next_cursor": next_cursor,
    }


@router.get("/{doc_id}/download", dependencies=[Depends(require_module("documents"))])
def download_document(
    project_id: int,
    doc_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """原件下载（2026-11-06 改为后端流式代理，不再 302 预签名）。

    旧方案 302 直跳 MinIO 预签名 URL——MINIO_PUBLIC_PATH_PREFIX 未配置时浏览器
    拿到的是容器内网名（minio-business:9000），其他计算机访问直接
    ERR_NAME_NOT_RESOLVED；同域反代方案也依赖部署侧 nginx 的 /minio 段与 Host
    回传配置。流式代理同源直出：无 CORS、无 DNS 依赖、任何客户端可下载；
    文件上限 200MB，单机部署代理成本与 nginx /minio 反代相同。"""
    require_project_role(project_id, "viewer", current_user, db)
    doc = _load_doc_or_404(project_id, doc_id, db)
    if not doc.storage_key:
        raise NotFoundError("该文档无 MinIO 原件（历史本地文档）")
    content = get_minio_client().get_bytes(settings.MINIO_BUCKET_UPLOADS, doc.storage_key)
    media_type = mimetypes.guess_type(doc.filename or "")[0] or "application/octet-stream"
    quoted = quote(doc.filename or f"document_{doc_id}")
    return StreamingResponse(
        io.BytesIO(content),
        media_type=media_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quoted}",
            "Cache-Control": "no-store",
        },
    )


def _purge_document_derived(db: Session, doc: UploadedDocument) -> int:
    """删除文档的派生数据：MySQL 分块硬删（同步）+ Milvus 向量清理（后台线程，best-effort）。

    与解析写回共用文档行锁，后台仅清理该版本的向量。
    """
    import threading

    db.query(UploadedDocument.id).filter_by(id=doc.id).with_for_update().one()
    n = (db.query(DocumentChunk)
         .filter(DocumentChunk.document_id == doc.id)
         .delete(synchronize_session=False))
    pid, fname, doc_id = doc.project_id, doc.filename, doc.id

    def _drop_vectors() -> None:
        try:
            from app.infrastructure.vector_client import VectorStoreManager
            vm = VectorStoreManager()
            if vm.is_enabled and vm.collection is not None:
                vm.delete_document_vectors(pid, fname, doc_id)
        except Exception as e:  # noqa: BLE001 —— 向量库抖动不阻断删除
            logger.warning(f"[documents] 文档向量清理失败（best-effort，project={pid} file={fname}）: {e}")

    from sqlalchemy import event

    # 替换文件若在写入对象存储时失败，旧版本仍有效，不能提前删除向量。
    def _after_commit(_session):
        threading.Thread(target=_drop_vectors, name=f"purge-vectors-{doc_id}", daemon=True).start()

    event.listen(db, "after_commit", _after_commit, once=True)
    return n


@router.post("/clear-all", dependencies=[Depends(require_module("documents"))])
def clear_all_documents(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """清空项目文档（旧 ontology.py 路由收编，03 §18）：软删全部未删文档 + 清派生数据。"""
    require_project_role(project_id, "editor", current_user, db)
    _reject_if_building(project_id, "清空文档")
    now = datetime.utcnow()
    docs = (db.query(UploadedDocument)
            .filter(UploadedDocument.project_id == project_id,
                    UploadedDocument.deleted_at.is_(None)).all())
    purged = 0
    for d in docs:
        purged += _purge_document_derived(db, d)
    count = (db.query(UploadedDocument)
             .filter(UploadedDocument.project_id == project_id,
                     UploadedDocument.deleted_at.is_(None))
             .update({"deleted_at": now}, synchronize_session=False))
    db.commit()
    logger.info(f"[documents] 项目 {project_id} 清空 {count} 个文档（软删，清 {purged} 条分块）by user {current_user.id}")
    return {"message": f"已清空 {count} 个文档", "deleted_count": count, "purged_chunks": purged}


@router.delete("/{doc_id}", dependencies=[Depends(require_module("documents"))])
def delete_document(
    project_id: int,
    doc_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """软删：置 deleted_at；分块与向量一并清理（已抽取的图谱数据不受影响）。"""
    require_project_role(project_id, "editor", current_user, db)
    _reject_if_building(project_id, "删除文档")
    doc = _load_doc_or_404(project_id, doc_id, db)
    purged = _purge_document_derived(db, doc)
    doc.deleted_at = datetime.utcnow()
    db.commit()
    logger.info(f"[documents] 文档 {doc_id} 软删（清 {purged} 条分块+向量）by user {current_user.id}")
    return {"status": "success", "id": doc_id, "deleted": True, "purged_chunks": purged}
