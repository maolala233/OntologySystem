import os
import threading
import time
from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    DATA_ONTOLOGY_ENABLED: bool = False
    NEO4J_URI: str = "bolt://localhost:7687"
    NEO4J_USERNAME: str = "neo4j"
    NEO4J_PASSWORD: str = "password"

    MYSQL_HOST: str = "localhost"
    MYSQL_PORT: int = 3309
    MYSQL_USER: str = "root"
    MYSQL_PASSWORD: str = "password"
    MYSQL_DATABASE: str = "ontology_db"
    MYSQL_URL: Optional[str] = None

    SQLITE_PATH: Optional[str] = "./ontology_system.db"

    JWT_SECRET_KEY: str = "your_super_secret_jwt_key_here"
    # 运行环境：production 时启动阶段拒绝默认 JWT/游标签名密钥。
    APP_ENV: str = "development"
    # topology_query 游标签名使用独立受管密钥（生产必填，至少 32 字符）。
    # 轮换：设置新 TOPOLOGY_CURSOR_SECRET / TOPOLOGY_CURSOR_KEY_ID，把旧密钥放入
    # TOPOLOGY_CURSOR_PREVIOUS（kid:secret,kid2:secret2），旧游标在轮换窗口内可验签；
    # 窗口由 TOPOLOGY_CURSOR_ROTATION_WINDOW_SECONDS 控制且不超过游标 TTL 余量。
    TOPOLOGY_CURSOR_SECRET: str = ""
    TOPOLOGY_CURSOR_KEY_ID: str = "c1"
    TOPOLOGY_CURSOR_PREVIOUS: str = ""
    TOPOLOGY_CURSOR_ROTATION_WINDOW_SECONDS: int = 3600
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 120   # M1：2h（01 §8），refresh 负责续期
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    LLM_API_KEY: str = ""
    LLM_MODEL_NAME: str = "z-ai/glm-4.5-air:free"
    LLM_BASE_URL: str = "https://openrouter.ai/api/v1"
    LLM_THINK_MODE: str = "auto"
    # 全后端 chat-completion 调用并发上限（跨进程 Redis 信号量；Redis 不可用回落进程内）。
    # 唯一并发开关：抽取/缝合等并行阶段的线程预算也统一取该值，不再有独立并行度配置。
    LLM_MAX_CONCURRENCY: int = 16
    # 抽取切片上限（字符）：模型配置里的 chunk_size 可能是旧默认 15000，中文长切片
    # 会让单次抽取 prompt 过大、输出被截断。默认配置读取时夹到该上限；显式请求
    # chunk_params 仍可覆盖（高级用户）。
    EXTRACT_CHUNK_SIZE_MAX: int = 4000
    # 发起速率上限（次/60 秒，0=关闭；与并发上限叠加生效）。对齐模型服务的
    # RPM 配额用：只限在途数时，短调用会以远高于配额的速度打过去。
    LLM_MAX_RPM: int = 0

    VLLM_API_KEY: str = "EMPTY"
    VLLM_BASE_URL: str = "http://localhost:9080/v1/chat/completions"
    VLLM_MODEL: str = "qwen2.5-7B"

    EMBEDDING_API_KEY: str = "ollama"
    EMBEDDING_BASE_URL: str = "http://localhost:11434/v1"
    EMBEDDING_MODEL: str = "nomic-embed-text:latest"
    EMBEDDING_DIM: int = 768

    # docling 离线模型目录（内网部署）：docling-tools models download 预下载后指过去，
    # 解析 PDF 不再联网拉 HuggingFace；留空 = 默认行为（首次联网下载到 ~/.cache/docling）
    DOCLING_ARTIFACTS_PATH: str = ""
    # 图片识别模式：False=OCR 优先（识别不出字才回退 VL）；True=所有内嵌图片 VL 优先，
    # VL 失败/为空再回退 OCR。可在「系统配置 → 环境配置」切换，worker 读 DB 覆盖值。
    IMAGE_VISION_FIRST: bool = False

    MILVUS_HOST: str = "127.0.0.1"
    MILVUS_PORT: str = "19530"
    MILVUS_COLLECTION_NAME: str = "knowledge_graph_rag"

    UPLOAD_DIR: str = "uploads"
    UPLOAD_PROJECTS_DIR: str = "uploads/projects"
    TEMP_DIR: str = "temp"
    UPLOAD_MAX_SIZE_MB: int = 100

    # ===== M0 新增（docs/design/01 §4.2 / 02 §3.8 / 03 §2）=====
    # 队列：Celery broker/backend 缺省回落 Redis
    REDIS_URL: str = "redis://localhost:6379/0"
    CELERY_BROKER_URL: Optional[str] = None
    CELERY_RESULT_BACKEND: Optional[str] = None

    # 业务对象存储（健康检查 M0；文件链路 M3 起使用）
    MINIO_ENDPOINT: str = "localhost:9010"
    MINIO_ACCESS_KEY: str = "minioadmin"
    MINIO_SECRET_KEY: str = "minioadmin"
    MINIO_SECURE: bool = False
    # 预签名 URL 浏览器改写前缀（方案C同域反代）：容器栈设 /minio（nginx 反代回内网 MinIO），
    # 空串=不改写（本地 dev 直连宿主 9010 的场景）。签名 host 仍是 MINIO_ENDPOINT，由 nginx 原样回传。
    MINIO_PUBLIC_PATH_PREFIX: str = ""
    MINIO_BUCKET_UPLOADS: str = "ontology-uploads"
    MINIO_BUCKET_PARSED: str = "ontology-parsed"
    MINIO_BUCKET_EXPORTS: str = "ontology-exports"

    # 模型密钥加密主密钥（model_configs.api_key 落库加密，M2 起使用）。
    # 未配置时回退派生自 JWT_SECRET_KEY（仅限开发，生产必须显式设置）。
    SECRET_MASTER_KEY: str = ""

    # CORS 白名单（替代以前的 "*"）
    CORS_ORIGINS: str = (
        "http://localhost:5173,http://127.0.0.1:5173,"
        "http://localhost:3080,http://127.0.0.1:3080"
    )

    # 嵌入式 RDF 存储（M4 接入；RocksDB 独占锁 → 仅 worker-rdf 写）
    OXIGRAPH_PATH: str = "./data/oxigraph"

    # ===== O2 抽取质量开关（docs/design/09 O2-B10/B11；.env 可关）=====
    COREF_ENABLED: bool = True            # B10 指代消解 L0（每 chunk 一次 LLM 指代链）
    PATTERN_LAYER_ENABLED: bool = True    # B11 pattern 层（结构化属性直抽补全+校准）

    # ===== 一键构建管线耗时剖析（2026-11）=====
    # 每次 /pipeline/run 生成一个本地 JSON：阶段耗时/总耗时对账 + 每次 LLM 调用
    # 耗时与 token。目录相对路径按 src/backend 解析；logs/ 已在 .gitignore。
    PIPELINE_PROFILE_ENABLED: bool = True
    PIPELINE_PROFILE_DIR: str = "logs/pipeline_profiles"
    # 逐次 LLM 调用采样：每次调用一个 JSON（完整入参/出参/耗时/序号），后台
    # 线程异步落盘，不阻塞管线。默认只抓骨架抽取阶段（含该阶段内 CQ 生成）；
    # 逗号分隔可扩展，如 "schema,instances"。
    PIPELINE_LLM_DUMP_ENABLED: bool = True
    PIPELINE_LLM_DUMP_STAGES: str = "schema"

    @property
    def cors_origins_list(self) -> list:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @property
    def celery_broker(self) -> str:
        return self.CELERY_BROKER_URL or self.REDIS_URL

    @property
    def celery_backend(self) -> str:
        return self.CELERY_RESULT_BACKEND or self.REDIS_URL

    @property
    def DATABASE_URL(self) -> str:
        if self.MYSQL_URL:
            return self.MYSQL_URL
        host = os.getenv('MYSQL_HOST', self.MYSQL_HOST)
        port = os.getenv('MYSQL_PORT', str(self.MYSQL_PORT))
        user = os.getenv('MYSQL_USER', self.MYSQL_USER)
        password = os.getenv('MYSQL_PASSWORD', self.MYSQL_PASSWORD)
        database = os.getenv('MYSQL_DATABASE', self.MYSQL_DATABASE)
        return f"mysql+pymysql://{user}:{password}@{host}:{port}/{database}"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()

_DEFAULT_JWT_SECRETS = {
    "", "your_super_secret_jwt_key_here", "change-me", "changeme", "secret",
    "ontology-local", "dev-secret",
}


def is_production() -> bool:
    return str(getattr(settings, "APP_ENV", "development") or "").strip().lower() in (
        "prod", "production", "staging", "release")


def validate_security_settings() -> None:
    """Fail closed on production boot if signing keys are absent/default/weak."""
    if not is_production():
        return
    jwt_secret = str(getattr(settings, "JWT_SECRET_KEY", "") or "")
    if jwt_secret.strip().lower() in _DEFAULT_JWT_SECRETS or len(jwt_secret) < 32:
        raise RuntimeError("生产环境拒绝默认或过弱的 JWT_SECRET_KEY（至少 32 字符随机密钥）")
    cursor_secret = str(getattr(settings, "TOPOLOGY_CURSOR_SECRET", "") or "")
    if cursor_secret.strip().lower() in _DEFAULT_JWT_SECRETS or len(cursor_secret) < 32:
        raise RuntimeError(
            "生产环境必须独立配置 TOPOLOGY_CURSOR_SECRET（至少 32 字符，且不得与 JWT 密钥相同）")
    if cursor_secret == jwt_secret:
        raise RuntimeError("TOPOLOGY_CURSOR_SECRET 必须与 JWT_SECRET_KEY 独立管理")


def ensure_dirs():
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    os.makedirs(settings.UPLOAD_PROJECTS_DIR, exist_ok=True)
    os.makedirs(settings.TEMP_DIR, exist_ok=True)


def get_dir_size_mb(dir_path: str) -> float:
    total = 0
    if not os.path.exists(dir_path):
        return 0.0
    for dirpath, _, filenames in os.walk(dir_path):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            if os.path.isfile(fp):
                total += os.path.getsize(fp)
    return total / (1024 * 1024)


def cleanup_dir_if_exceeded(dir_path: str, max_size_mb: int):
    size_mb = get_dir_size_mb(dir_path)
    if size_mb <= max_size_mb:
        return
    from app.core.logging import logger
    logger.warning(f"[cleanup] 目录 {dir_path} 大小 {size_mb:.1f}MB 超过限制 {max_size_mb}MB，开始清理")
    file_list = []
    for dirpath, _, filenames in os.walk(dir_path):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            if os.path.isfile(fp):
                file_list.append((fp, os.path.getmtime(fp), os.path.getsize(fp)))
    file_list.sort(key=lambda x: x[1])
    freed = 0
    target_free = (size_mb - max_size_mb) * 1024 * 1024
    for fp, mtime, fsize in file_list:
        try:
            os.remove(fp)
            freed += fsize
            if freed >= target_free:
                break
        except Exception:
            pass
    for dirpath, dirnames, filenames in os.walk(dir_path, topdown=False):
        for d in dirnames:
            full = os.path.join(dirpath, d)
            try:
                if not os.listdir(full):
                    os.rmdir(full)
            except Exception:
                pass
    logger.info(f"[cleanup] 清理完成，释放 {freed / (1024*1024):.1f}MB")


def start_periodic_cleanup(interval_seconds: int = 600):
    def _worker():
        while True:
            time.sleep(interval_seconds)
            try:
                cleanup_dir_if_exceeded(settings.UPLOAD_DIR, settings.UPLOAD_MAX_SIZE_MB)
                cleanup_dir_if_exceeded(settings.TEMP_DIR, settings.UPLOAD_MAX_SIZE_MB)
            except Exception:
                pass
    t = threading.Thread(target=_worker, daemon=True)
    t.start()
