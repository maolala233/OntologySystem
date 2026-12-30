"""本机 dev API。读取运行中 backend 的配置，只把容器地址映射到宿主机端口。"""

import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit


def main():
    os.chdir(Path(__file__).resolve().parent)
    service = os.getenv("DEV_BACKEND_CONTAINER", "ontology-backend")
    raw = subprocess.check_output(["docker", "inspect", service], text=True)
    env = dict(v.split("=", 1) for v in json.loads(raw)[0]["Config"]["Env"])
    prefixes = (
        "DATA_ONTOLOGY_",
        "MYSQL_",
        "REDIS_",
        "CELERY_",
        "MINIO_",
        "NEO4J_",
        "MILVUS_",
        "VECTOR_STORE_",
        "JWT_",
        "SECRET_",
        "VLLM_",
        "LLM_",
        "EMBEDDING_",
        "MODEL_",
    )
    for key, value in env.items():
        if key.startswith(prefixes):
            os.environ[key] = value.replace("host.docker.internal", "127.0.0.1") if key.endswith("_URL") else value
    # 使用本仓库 docker-compose-middleware 中暴露的端口，保留认证、库号和桶名。
    for key in ("REDIS_URL", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND", "NEO4J_URI"):
        if key in env:
            url = urlsplit(env[key])
            if url.hostname in {"redis", "neo4j"}:
                auth = url.netloc[: -len(url.netloc.split("@")[-1])]
                os.environ[key] = url._replace(netloc=f"{auth}127.0.0.1:{url.port}").geturl()
    os.environ.update(
        MYSQL_HOST="127.0.0.1",
        MYSQL_PORT="3309",
        MINIO_ENDPOINT="127.0.0.1:9010",
        MILVUS_HOST="127.0.0.1",
        VECTOR_STORE_MILVUS_HOST="127.0.0.1",
        ONTOLOGY_DEV_INLINE="1",
        PRESTART_INIT_DONE="1",
    )
    # 共享库可能仍停留在容器镜像的旧版本。迁移失败时中止启动。
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
    os.execv(
        sys.executable,
        [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", os.getenv("PORT", "3001")],
    )


if __name__ == "__main__":
    main()
