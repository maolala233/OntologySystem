# app/infrastructure/vector_client.py - 向量库客户端
# 功能：封装Milvus向量库操作，提供向量存储、检索和管理功能

import json
import hashlib
import os
import httpx
from typing import List, Dict, Optional
from openai import OpenAI
from pymilvus import connections, Collection, FieldSchema, CollectionSchema, DataType, utility
from app.core.config import settings

# 通过 settings 对象访问配置值
from app.core.logging import logger


class VectorStoreManager:
    def __init__(self, collection_name: str = None, create_if_missing: bool = True):
        # 获取动态配置
        self._load_dynamic_config()
        
        self.collection_name = collection_name if collection_name else self.milvus_collection_name
        self.embedding_dim = self.embedding_dim
        self.emb_model = self.embedding_model

        # 构建兼容仓颉等平台的默认 headers
        self._emb_default_headers = {"Content-Type": "application/json"}
        if self.embedding_api_key:
            self._emb_default_headers["Authorization"] = f"Bearer {self.embedding_api_key}"
            self._emb_default_headers["apikey"] = self.embedding_api_key

        # 判断是否为外部API
        is_external_api = self.embedding_base_url and ('openai' in self.embedding_base_url.lower() or 'api.' in self.embedding_base_url.lower() or 
                                                  'http' in self.embedding_base_url and 'localhost' not in self.embedding_base_url and 
                                                  '127.0.0.1' not in self.embedding_base_url and '.lan' not in self.embedding_base_url)
        
        if is_external_api:
            # 对于外部API，可能需要代理
            try:
                import httpx
                from urllib.parse import urlparse
                
                # 获取环境中的代理设置
                http_proxy = os.environ.get('http_proxy') or os.environ.get('HTTP_PROXY')
                https_proxy = os.environ.get('https_proxy') or os.environ.get('HTTPS_PROXY')
                
                proxy_to_use = https_proxy or http_proxy
                from urllib.request import proxy_bypass
                if proxy_bypass(urlparse(self.embedding_base_url).hostname or ""):
                    proxy_to_use = None
                
                if proxy_to_use:
                    # 检查是否为 SOCKS 代理
                    if 'socks' in proxy_to_use.lower():
                        try:
                            # type: ignore - httpx_socks 是可选依赖
                            from httpx_socks import SyncProxyTransport  # type: ignore
                            parsed = urlparse(proxy_to_use)
                            if parsed.scheme.startswith('socks'):
                                proxy_transport = SyncProxyTransport.from_url(proxy_to_use)
                                http_client = httpx.Client(transport=proxy_transport)
                                self.client = OpenAI(
                                    api_key=self.embedding_api_key,
                                    base_url=self.embedding_base_url,
                                    http_client=http_client,
                                    default_headers=self._emb_default_headers
                                )
                            else:
                                # 对于非SOCKS代理，使用标准方式
                                http_client = httpx.Client(proxy=proxy_to_use)
                                self.client = OpenAI(
                                    api_key=self.embedding_api_key,
                                    base_url=self.embedding_base_url,
                                    http_client=http_client,
                                    default_headers=self._emb_default_headers
                                )
                        except ImportError:
                            # 如果没有安装httpx_socks，记录警告并直接连接
                            logger.warning("httpx_socks not installed for SOCKS proxy support. Install with: pip install httpx[socks]")
                            # 移除环境变量中的代理设置来创建客户端
                            original_env = {}
                            proxy_vars = ['http_proxy', 'https_proxy', 'HTTP_PROXY', 'HTTPS_PROXY']
                            
                            # 临时移除代理环境变量
                            for var in proxy_vars:
                                if var in os.environ:
                                    original_env[var] = os.environ[var]
                                    del os.environ[var]
                            
                            try:
                                self.client = OpenAI(
                                    api_key=self.embedding_api_key,
                                    base_url=self.embedding_base_url,
                                    default_headers=self._emb_default_headers
                                )
                            finally:
                                # 恢复环境变量
                                for var in proxy_vars:
                                    if var in original_env:
                                        os.environ[var] = original_env[var]
                                    elif var in os.environ:
                                        del os.environ[var]
                        except Exception as e:
                            # 处理URL格式错误或其他与代理相关的异常
                            logger.warning(f"Failed to create proxy client for embedding: {e}. Falling back to no proxy.")
                            # 移除环境变量中的代理设置来创建客户端
                            original_env = {}
                            proxy_vars = ['http_proxy', 'https_proxy', 'HTTP_PROXY', 'HTTPS_PROXY']
                            
                            # 临时移除代理环境变量
                            for var in proxy_vars:
                                if var in os.environ:
                                    original_env[var] = os.environ[var]
                                    del os.environ[var]
                            
                            try:
                                self.client = OpenAI(
                                    api_key=self.embedding_api_key,
                                    base_url=self.embedding_base_url,
                                    default_headers=self._emb_default_headers
                                )
                            finally:
                                # 恢复环境变量
                                for var in proxy_vars:
                                    if var in original_env:
                                        os.environ[var] = original_env[var]
                                    elif var in os.environ:
                                        del os.environ[var]
                    else:
                        # 对于HTTP代理，使用httpx的proxy参数
                        http_client = httpx.Client(proxy=proxy_to_use)
                        self.client = OpenAI(
                            api_key=self.embedding_api_key,
                            base_url=self.embedding_base_url,
                            http_client=http_client,
                            default_headers=self._emb_default_headers
                        )
                else:
                    # 没有代理设置，直接创建客户端
                    self.client = OpenAI(
                        api_key=self.embedding_api_key,
                        base_url=self.embedding_base_url,
                        default_headers=self._emb_default_headers
                    )
            except Exception as e:
                logger.warning(f"Embedding客户端代理配置失败: {e}，尝试直接连接")
                self.client = OpenAI(
                    api_key=self.embedding_api_key,
                    base_url=self.embedding_base_url,
                    default_headers=self._emb_default_headers
                )
        else:
            # 对于内部服务，移除代理环境变量
            original_env = {}
            proxy_vars = ['http_proxy', 'https_proxy', 'HTTP_PROXY', 'HTTPS_PROXY']
            
            # 临时移除代理环境变量
            for var in proxy_vars:
                if var in os.environ:
                    original_env[var] = os.environ[var]
                    del os.environ[var]
            
            try:
                self.client = OpenAI(
                    api_key=self.embedding_api_key,
                    base_url=self.embedding_base_url,
                    default_headers=self._emb_default_headers
                )
            finally:
                # 恢复环境变量
                for var in proxy_vars:
                    if var in original_env:
                        os.environ[var] = original_env[var]
                    elif var in os.environ:
                        del os.environ[var]

        # 连接 Milvus
        self.is_enabled = False
        self.collection = None
        try:
            self._connect_milvus()
            if create_if_missing:
                self.collection = self._get_or_create_collection()
            else:
                # 仅尝试加载已存在的集合，不创建
                if utility.has_collection(self.collection_name):
                    self.collection = Collection(self.collection_name)
                    self.collection.load()
            
            # 只要连接成功，就认为可用（至少可以执行 list_collections）
            self.is_enabled = True
        except Exception as e:
            logger.warning(f"Milvus 初始化跳过 (非阻塞): {e}")

    def _force_check_milvus_config(self):
        """强制检查并更新 Milvus 配置状态"""
        try:
            from app.infrastructure.database import get_db, SystemConfig
            db = next(get_db())
            # M2：Milvus 开关/连接参数属平台级杂项，改读 platform_config（导入脚本拆分自 llm_config）
            config = db.query(SystemConfig).filter(SystemConfig.key == 'platform_config').first()

            if config and config.value:
                new_milvus_enabled = config.value.get('milvus_enabled', True)
                # 强制更新状态
                old_enabled = self.milvus_enabled
                self.milvus_enabled = new_milvus_enabled
                self.is_enabled = new_milvus_enabled and self.collection is not None
                
                if old_enabled != new_milvus_enabled:
                    logger.info(f"Milvus 状态变更: {old_enabled} -> {new_milvus_enabled}")
                    if not new_milvus_enabled:
                        logger.info("Milvus 已禁用，停止写入操作")
            
            db.close()
        except Exception as e:
            logger.debug(f"强制检查配置失败: {e}")
    
    def _check_milvus_enabled(self):
        """动态检查 Milvus 是否启用"""
        try:
            from app.infrastructure.database import get_db, SystemConfig
            db = next(get_db())
            # M2：platform_config（见上）
            config = db.query(SystemConfig).filter(SystemConfig.key == 'platform_config').first()

            if config and config.value:
                # 更新启用状态
                self.milvus_enabled = config.value.get('milvus_enabled', True)
                # 如果状态改变，相应更新 is_enabled
                if not self.milvus_enabled:
                    self.is_enabled = False
                    logger.info("Milvus 动态禁用")
                elif self.milvus_enabled and not self.is_enabled:
                    # 如果之前禁用现在启用，重新连接
                    self._connect_milvus()
                    self.collection = self._get_or_create_collection()
                    self.is_enabled = True
                    logger.info("Milvus 动态启用")
            
            db.close()
        except Exception as e:
            logger.debug(f"动态检查配置失败: {e}")
    
    def _load_dynamic_config(self):
        """加载动态配置（M2：Milvus 参数读 platform_config；嵌入模型读 model_configs 表）"""
        try:
            from app.infrastructure.database import get_db, SystemConfig
            from app.adapters.provider import ModelPurpose, resolve_provider
            db = next(get_db())
            platform = db.query(SystemConfig).filter(SystemConfig.key == 'platform_config').first()
            platform_cfg = platform.value if platform and platform.value else {}

            # 嵌入模型：model_configs 表（provider 解析，失败回落 env 默认）
            try:
                emb = resolve_provider(ModelPurpose.EMBEDDING, db=db)
                # openai SDK 将空串视为缺失凭据 → 无密钥 provider（Ollama）用 EMPTY 占位
                self.embedding_api_key = emb.api_key or "EMPTY"
                self.embedding_base_url = emb.base_url
                self.embedding_model = emb.model_name
                self.embedding_dim = (emb.params or {}).get('embedding_dim') or emb.dims or settings.EMBEDDING_DIM
            except Exception as emb_err:
                logger.debug(f"嵌入模型解析失败，使用 env 默认: {emb_err}")
                self.embedding_api_key = settings.EMBEDDING_API_KEY
                self.embedding_base_url = settings.EMBEDDING_BASE_URL
                self.embedding_model = settings.EMBEDDING_MODEL
                self.embedding_dim = settings.EMBEDDING_DIM

            # Milvus 开关与连接参数：platform_config（回退 env）
            self.milvus_enabled = platform_cfg.get('milvus_enabled', True)
            self.milvus_host = platform_cfg.get('milvus_host', settings.MILVUS_HOST)
            self.milvus_port = platform_cfg.get('milvus_port', settings.MILVUS_PORT)
            self.milvus_collection_name = platform_cfg.get('milvus_collection', settings.MILVUS_COLLECTION_NAME)
            
            db.close()
        except Exception as e:
            logger.warning(f"加载动态配置失败，使用默认配置：{e}")
            # 回退到默认配置
            self.milvus_enabled = True
            self.milvus_host = settings.MILVUS_HOST
            self.milvus_port = settings.MILVUS_PORT
            self.milvus_collection_name = settings.MILVUS_COLLECTION_NAME
            self.embedding_api_key = settings.EMBEDDING_API_KEY
            self.embedding_base_url = settings.EMBEDDING_BASE_URL
            self.embedding_model = settings.EMBEDDING_MODEL
            self.embedding_dim = settings.EMBEDDING_DIM
    
    # 添加属性别名，支持小写访问
    @property
    def EMBEDDING_BASE_URL(self):
        return self.embedding_base_url if hasattr(self, 'embedding_base_url') else settings.EMBEDDING_BASE_URL
    
    @property
    def EMBEDDING_API_KEY(self):
        return self.embedding_api_key if hasattr(self, 'embedding_api_key') else settings.EMBEDDING_API_KEY
    
    @property
    def EMBEDDING_MODEL(self):
        return self.embedding_model if hasattr(self, 'embedding_model') else settings.EMBEDDING_MODEL
    
    @property
    def EMBEDDING_DIM(self):
        return self.embedding_dim if hasattr(self, 'embedding_dim') else settings.EMBEDDING_DIM
    
    def _connect_milvus(self):
        try:
            if not connections.has_connection("default"):
                connections.connect("default", host=self.milvus_host, port=self.milvus_port, timeout=5)
                logger.info(f"✅ Milvus connected: {self.milvus_host}:{self.milvus_port}")
        except Exception as e:
            raise Exception(f"连接失败: {e}")

    def list_collections(self) -> List[str]:
        """列出所有可用的 Milvus 集合"""
        if not self.is_enabled:
            return []
        try:
            return utility.list_collections()
        except Exception as e:
            logger.warning(f"获取集合列表失败: {e}")
            return []

    def _get_or_create_collection(self):
        try:
            if utility.has_collection(self.collection_name):
                col = Collection(self.collection_name)
                col.load()
                return col

            logger.info(f"创建新集合：{self.collection_name} (dim={self.embedding_dim})")
            # ★ 双路溯源 Schema（支持知识域隔离和完整溯源信息）：
            # - project_id (INT64): 项目 ID，用于按项目隔离数据
            # - domain (VARCHAR): 知识域名称，用于按知识域过滤
            # - source_file (VARCHAR): 源文件名，用于溯源
            # - source_quote (VARCHAR): 原文引用，用于前端高亮展示
            # - chunk_text (VARCHAR): 完整段落文本，用于 QA 上下文
            # - source_type (VARCHAR): 来源类型 (graph_node/graph_edge/vector_chunk)
            fields = [
                FieldSchema(name="id", dtype=DataType.INT64, is_primary=True, auto_id=True),
                FieldSchema(name="vector", dtype=DataType.FLOAT_VECTOR, dim=self.embedding_dim),
                FieldSchema(name="text", dtype=DataType.VARCHAR, max_length=65535),  # 用于向量检索的核心文本
                FieldSchema(name="metadata", dtype=DataType.VARCHAR, max_length=65535),  # 完整元数据 JSON
                FieldSchema(name="content_hash", dtype=DataType.VARCHAR, max_length=64),  # 用于去重
                FieldSchema(name="project_id", dtype=DataType.INT64),  # ★ 项目 ID，用于逻辑隔离
                FieldSchema(name="domain", dtype=DataType.VARCHAR, max_length=255),  # ★ 知识域，用于过滤
                FieldSchema(name="source_file", dtype=DataType.VARCHAR, max_length=255),  # ★ 源文件名
                FieldSchema(name="source_quote", dtype=DataType.VARCHAR, max_length=65535),  # ★ 原文引用（精准锚点）
                FieldSchema(name="chunk_text", dtype=DataType.VARCHAR, max_length=65535),  # ★ 完整段落（充足上下文）
                FieldSchema(name="source_type", dtype=DataType.VARCHAR, max_length=50),  # ★ 来源类型 (graph_node/graph_edge/vector_chunk)
            ]
            schema = CollectionSchema(fields, "Knowledge Graph RAG Collection with Domain Isolation")
            collection = Collection(self.collection_name, schema)

            index_params = {
                "metric_type": "COSINE",
                "index_type": "IVF_FLAT",
                "params": {"nlist": 128}
            }
            collection.create_index(field_name="vector", index_params=index_params)
            
            # ★ 为 project_id 和 domain 创建标量索引，加速过滤查询
            collection.create_index(field_name="project_id", index_name="idx_project_id")
            collection.create_index(field_name="domain", index_name="idx_domain")
            collection.create_index(field_name="source_file", index_name="idx_source_file")
            
            collection.load()
            return collection
        except Exception as e:
            logger.warning(f"集合创建/加载失败：{e}")
            return None

    def get_embedding(self, text: str, timeout: float | None = None) -> List[float]:
        """
        获取文本的 Embedding 向量，支持 OpenAI 标准格式和自定义格式。
        
        兼容的响应格式：
        1. OpenAI 标准格式：{"data": [{"embedding": [...]}]}
        2. 其他响应格式
        timeout（秒）用于智能体交互式检索快速失败，缺省沿用 15s/30s。
        """
        try:
            text = text.replace("\n", " ")
            
            # 首先尝试使用 OpenAI SDK
            try:
                client = self.client
                if timeout is not None:
                    client = client.with_options(timeout=timeout, max_retries=0)
                resp = client.embeddings.create(input=[text], model=self.emb_model,
                                                timeout=timeout or 15.0)
                
                # 尝试标准 OpenAI 格式
                if hasattr(resp, 'data') and resp.data and len(resp.data) > 0:
                    embedding = resp.data[0].embedding
                    if embedding and len(embedding) > 0:
                        logger.debug(f"Embedding 获取成功 (OpenAI 格式): 维度={len(embedding)}")
                        return embedding
                
                # 如果 SDK 返回的是其他格式，尝试从响应对象中提取
                resp_dict = self._extract_response_dict(resp)
                embedding = self._parse_embedding_response(resp_dict)
                if embedding and len(embedding) > 0:
                    logger.debug(f"Embedding 获取成功 (自定义格式): 维度={len(embedding)}")
                    return embedding
                    
            except Exception as sdk_error:
                # OpenAI SDK 调用失败，使用 requests 直接调用
                logger.debug(f"OpenAI SDK 调用失败，尝试使用 requests: {sdk_error}")
                embedding = self._get_embedding_by_requests(text, timeout=timeout)
                if embedding and len(embedding) > 0:
                    return embedding
            
            logger.warning(f"Embedding 响应解析失败，返回空向量")
            return [0.0] * self.embedding_dim
            
        except Exception as e:
            logger.warning(f"Embedding error: {e}")
            return [0.0] * self.embedding_dim
    
    def _extract_response_dict(self, resp) -> dict:
        """从响应对象中提取字典数据"""
        if resp is None:
            return {}
        
        # 如果已经是字典，直接返回
        if isinstance(resp, dict):
            return resp
        
        # 尝试 __dict__ 属性
        if hasattr(resp, '__dict__'):
            return resp.__dict__
        
        # 尝试 _attributes 属性（某些 SDK 响应对象）
        if hasattr(resp, '_attributes'):
            return resp._attributes
        
        # 尝试 data 属性
        if hasattr(resp, 'data'):
            return {'data': resp.data}
        
        return {}
    
    def _parse_embedding_response(self, result: dict) -> List[float]:
        """
        解析 Embedding API 响应，支持多种格式。
        
        支持的格式：
        1. OpenAI 标准：{"data": [{"embedding": [...]}]}
        2. 自定义格式 1：{"embeddings": [[...]]}
        3. 自定义格式 2：{"embedding": [...]}
        4. 自定义格式 3：{"status_code": 200, "embeddings": [[...]]}
        """
        if not result:
            return []
        
        # 格式 1: OpenAI 标准格式
        if 'data' in result and result['data'] and len(result['data']) > 0:
            first_item = result['data'][0]
            if isinstance(first_item, dict) and 'embedding' in first_item:
                return first_item['embedding']
            elif hasattr(first_item, 'embedding'):
                return first_item.embedding
        
        # 格式 2: {"embeddings": [[...]]}
        if 'embeddings' in result and result['embeddings']:
            emb_list = result['embeddings']
            # 如果是嵌套列表，取第一个
            if isinstance(emb_list, list) and len(emb_list) > 0:
                if isinstance(emb_list[0], list):
                    return emb_list[0]
                return emb_list
        
        # 格式 3: {"embedding": [...]}
        if 'embedding' in result and result['embedding']:
            emb = result['embedding']
            if isinstance(emb, list):
                return emb
        
        # 格式 4: 某些 API 返回的嵌套格式
        if 'result' in result and result['result']:
            return self._parse_embedding_response(result['result'])
        
        return []
    
    def _get_embedding_by_requests(self, text: str, timeout: float | None = None) -> List[float]:
        """
        使用 requests 直接调用 Embedding API，绕过 OpenAI SDK。
        用于兼容非标准 OpenAI API 格式的服务（如仓颉平台）。
        """
        headers = {
            "Content-Type": "application/json"
        }

        # 如果有 API Key，同时设置 Authorization Bearer 和 apikey header，兼容仓颉等平台
        if self.embedding_api_key:
            headers["Authorization"] = f"Bearer {self.embedding_api_key}"
            headers["apikey"] = self.embedding_api_key

        # 构建请求体：同时包含 input 和 texts 字段，兼容 OpenAI 标准和仓颉平台
        payload = {
            "model": self.embedding_model,
            "input": [text],
            "texts": [text]
        }
        
        logger.debug("Embedding 请求字符数: %d", len(text))

        # 发送请求
        response = httpx.post(
            f"{self.embedding_base_url}/embeddings",
            headers=headers,
            json=payload,
            timeout=timeout or 30.0
        )
        response.raise_for_status()
        result = response.json()
        
        logger.info(f"[Embedding 响应] Status: {response.status_code}")
        
        # 解析响应
        embedding = self._parse_embedding_response(result)
        
        if not embedding or len(embedding) == 0:
            logger.warning("Embedding 响应中未找到有效数据")
            return [0.0] * self.embedding_dim
        
        return embedding

    def get_embeddings(self, texts: List[str]) -> List[List[float]]:
        """批量 embedding（2026-11-19）：优先一次请求多条，失败回退逐条。

        旧实现逐条 get_embedding：330 切片=330 次 HTTP 往返，是解析/入库的主要耗时。
        """
        texts = list(texts or [])
        if not texts:
            return []
        if self.client is not None:
            try:
                resp = self.client.embeddings.create(input=texts, model=self.emb_model,
                                                     timeout=60.0)
                data = getattr(resp, "data", None) or []
                out: list[list[float]] = []
                for item in data:
                    emb = getattr(item, "embedding", None)
                    if emb is None and isinstance(item, dict):
                        emb = item.get("embedding")
                    if not emb:
                        return [self.get_embedding(t) for t in texts]
                    out.append(list(emb))
                if len(out) == len(texts):
                    return out
            except Exception as e:  # noqa: BLE001 —— 批量接口不支持/维度不一致，回退逐条
                logger.warning(f"[Embedding] 批量请求失败，回退逐条: {e}")
        return [self.get_embedding(t) for t in texts]

    def _get_content_hash(self, text: str, metadata: Dict) -> str:
        """生成内容哈希，用于去重"""
        content = f"{text}_{json.dumps(metadata, sort_keys=True)}"
        return hashlib.sha256(content.encode()).hexdigest()

    def insert_data(
        self, 
        texts: List[str], 
        metadatas: List[Dict],
        project_id: Optional[int] = None,
        domain: Optional[str] = None,
        chunk_texts: Optional[List[str]] = None,  # ★ 新增：完整 chunk 文本
        source_types: Optional[List[str]] = None,  # ★ 新增：来源类型 (graph_node/graph_edge/vector_chunk)
    ) -> int:
        """
        插入数据到向量库，支持知识域隔离和溯源信息。
        
        参数:
        - texts: 文本内容列表 (用于向量检索的核心文本)
        - metadatas: 元数据列表（每个 Dict 可包含 source_file, source_quote, chunk_text 等）
        - project_id: 项目 ID（可选），用于逻辑隔离
        - domain: 知识域名称（可选），用于按知识域过滤
        - chunk_texts: 完整 chunk 文本列表（可选，用于 QA 上下文）
        - source_types: 来源类型列表（可选，用于标记数据来源）
        """
        # 强制重新检查 Milvus 配置状态
        self._force_check_milvus_config()
        logger.info(f"insert_data called - is_enabled: {self.is_enabled}, has_collection: {self.collection is not None}, texts_count: {len(texts) if texts else 0}")
        if not self.is_enabled or not self.collection or not texts:
            logger.info("Milvus 已禁用或无数据，跳过写入")
            return 0

        # 1) 规整输入（旧实现逐条 query + 逐条 embedding；这里先批量去重、再批量嵌入）
        items: list[dict] = []
        for i, (t, m) in enumerate(zip(texts, metadatas)):
            try:
                safe_text = t[:65000] if len(t) > 65000 else t
                meta_str = json.dumps(m, ensure_ascii=False)
                safe_meta = meta_str[:65000] if len(meta_str) > 65000 else meta_str
                chunk_text = m.get("chunk_text", "")
                if chunk_texts and i < len(chunk_texts):
                    chunk_text = chunk_texts[i]
                source_type = m.get("type", "")
                if source_types and i < len(source_types):
                    source_type = source_types[i]
                items.append({
                    "text": safe_text,
                    "embedding_text": (m["record_context"] + "\n" + safe_text
                                       if m.get("record_context") else safe_text),
                    "meta": safe_meta,
                    "hash": self._get_content_hash(safe_text, m),
                    "project_id": project_id if project_id is not None else m.get("project_id", 0),
                    "domain": domain if domain is not None else m.get("domain", ""),
                    "source_file": m.get("source_file", ""),
                    "source_quote": m.get("source_quote", safe_text),
                    "chunk_text": chunk_text[:65000] if chunk_text else "",
                    "source_type": source_type,
                })
            except Exception as e:  # noqa: BLE001 —— 单条异常不阻断整批
                logger.warning(f"数据处理失败：{e}")
        if not items:
            return 0

        # 2) 批量去重：一次查询多个 content_hash；失败回退逐条（兼容旧 Milvus/字段缺失）
        existing: set[str] = set()
        uniq_hashes = list(dict.fromkeys(x["hash"] for x in items))
        try:
            for i in range(0, len(uniq_hashes), 200):
                b_hashes = uniq_hashes[i:i + 200]
                expr = "content_hash in [" + ",".join(
                    json.dumps(h, ensure_ascii=False) for h in b_hashes) + "]"
                rows = self.collection.query(expr=expr, output_fields=["content_hash"])
                for row in rows or []:
                    h = row.get("content_hash") if isinstance(row, dict) else None
                    if h:
                        existing.add(str(h))
        except Exception as e:  # noqa: BLE001 —— 集合句柄失效/表达式不支持
            logger.warning(f"[Milvus] 批量去重查询失败，回退逐条: {e}")
            if "collection not found" in str(e).lower():
                try:
                    self.collection = self._get_or_create_collection()
                except Exception:  # noqa: BLE001
                    return 0
            for x in items:
                try:
                    if self.collection.query(expr=f'content_hash == "{x["hash"]}"',
                                             output_fields=["id"]):
                        existing.add(x["hash"])
                except Exception:  # noqa: BLE001
                    continue
        items = [x for x in items if x["hash"] not in existing]
        if not items:
            logger.info(f"Milvus 去重后无可写入记录 (project_id={project_id})")
            return 0

        # 3) 分批 embedding（32 条/次），维度不符的条目丢弃
        vectors: list[list[float]] = []
        valid: list[dict] = []
        for i in range(0, len(items), 32):
            batch = items[i:i + 32]
            try:
                vecs = self.get_embeddings([x["embedding_text"] for x in batch])
            except Exception as e:  # noqa: BLE001 —— 单批失败不阻断其余批
                logger.warning(f"[Embedding] 批 {i // 32 + 1} 失败: {e}")
                continue
            for x, v in zip(batch, vecs):
                if v and len(v) == self.embedding_dim and any(v):
                    vectors.append(v)
                    valid.append(x)

        # 4) 分批写入（100 条/批），最后 flush 一次
        written = 0
        if vectors:
            batch_size = 100
            for i in range(0, len(vectors), batch_size):
                b = valid[i:i + batch_size]
                try:
                    self.collection.insert([
                        vectors[i:i + batch_size],
                        [x["text"] for x in b],
                        [x["meta"] for x in b],
                        [x["hash"] for x in b],
                        [x["project_id"] for x in b],
                        [x["domain"] for x in b],
                        [x["source_file"] for x in b],
                        [x["source_quote"] for x in b],
                        [x["chunk_text"] for x in b],
                        [x["source_type"] for x in b],
                    ])
                    written += len(b)
                    logger.info(f"Milvus 写入成功：{len(b)} 条记录 (project_id={project_id}, domain={domain})")
                except Exception as e:  # noqa: BLE001
                    logger.error(f"Milvus 写入失败：{e}")
            self.collection.flush()
        return written

    def count_by_source(self, project_id: int, source_file: str) -> Optional[int]:
        """统计某项目某源文件当前的向量条数（解析复用判定用）。

        返回 None = 无法判断（Milvus 关闭/连不上），调用方按“保持不变”处理；
        返回 0 = 连接正常但集合/记录不存在（集合被重建时即此情形）。
        """
        if not getattr(self, "milvus_enabled", True):
            return None
        if not self.is_enabled:
            return None
        if not self.collection:
            return 0
        expr = (f"project_id == {int(project_id)} and "
                f"source_file == {json.dumps(source_file, ensure_ascii=False)}")
        try:
            rows = self.collection.query(expr=expr, output_fields=["count(*)"])
            for row in rows or []:
                for k, v in row.items():
                    if str(k).startswith("count"):
                        return int(v)
        except Exception as e:  # noqa: BLE001 —— 聚合查询在旧版 Milvus 不支持时退化为取样
            logger.debug(f"count(*) 查询失败，退化为 id 取样: {e}")
        try:
            ids = self.collection.query(expr=expr, output_fields=["id"], limit=16384)
            return len(ids or [])
        except Exception as e:  # noqa: BLE001 —— 查询失败按无法判断处理
            logger.warning(f"向量条数查询失败（按无法判断处理）: {e}")
            return None

    def delete_document_vectors(self, project_id: int, filename: str, document_id: int):
        """metadata 为 VARCHAR，按来源筛选后只删除目标版本的主键。"""
        expr = (f"project_id == {int(project_id)} and "
                f"source_file == {json.dumps(filename, ensure_ascii=False)}")
        cursor = self.collection.query_iterator(
            expr=expr, output_fields=["id", "metadata"], batch_size=256,
            consistency_level="Strong")
        try:
            while rows := cursor.next():
                ids = []
                for row in rows:
                    try:
                        meta = json.loads(row["metadata"])
                    except (ValueError, TypeError):
                        continue
                    if isinstance(meta, dict) and str(meta.get("source_document_id")) == str(document_id):
                        ids.append(int(row["id"]))
                if ids:
                    self.collection.delete(f"id in {ids}")
        finally:
            cursor.close()

    def delete_by_expr(self, expr: str):
        """根据表达式删除记录"""
        if not self.is_enabled or not self.collection:
            return
        try:
            self.collection.delete(expr)
            self.collection.flush()
            logger.info(f"Milvus 记录已删除: {expr}")
        except Exception as e:
            logger.error(f"Milvus 删除失败: {e}")

    def search(
        self, 
        query_text: str, 
        top_k: int = 5,
        project_id: Optional[int] = None,
        domain: Optional[str] = None,
        source_file: Optional[str] = None,
    ):
        """
        搜索向量库，支持按项目/知识域/源文件过滤。
        
        参数:
        - query_text: 查询文本
        - top_k: 返回结果数量
        - project_id: 项目 ID（可选），用于按项目过滤
        - domain: 知识域名称（可选），用于按知识域过滤
        - source_file: 源文件名（可选），用于按文件过滤
        
        返回:
        - 搜索结果列表，每个结果包含 text, metadata, distance, source_file, source_quote
        """
        if not self.is_enabled or not self.collection:
            return []
        
        # 确保 top_k 是整数类型
        try:
            top_k_int = int(top_k)
        except (ValueError, TypeError):
            logger.warning(f"top_k 参数 '{top_k}' 无法转换为整数，使用默认值 5")
            top_k_int = 5
        
        # 构建过滤表达式
        filter_expr = ""
        if project_id is not None:
            filter_expr = f"project_id == {project_id}"
        if domain:
            if filter_expr:
                filter_expr += f" and domain == \"{domain}\""
            else:
                filter_expr = f"domain == \"{domain}\""
        if source_file:
            if filter_expr:
                filter_expr += f" and source_file == \"{source_file}\""
            else:
                filter_expr = f"source_file == \"{source_file}\""
        
        query_vec = self.get_embedding(query_text)
        search_params = {"metric_type": "COSINE", "params": {"nprobe": 10}}
        
        # ★ 使用 expr 参数进行过滤
        results = self.collection.search(
            data=[query_vec],
            anns_field="vector",
            param=search_params,
            limit=top_k_int,
            expr=filter_expr if filter_expr else None,
            output_fields=["text", "metadata", "project_id", "domain", "source_file", "source_quote"]
        )
        
        hits = []
        for hit in results[0]:
            hits.append({
                "text": hit.entity.get("text"),
                "metadata": json.loads(hit.entity.get("metadata")),
                "distance": hit.distance,
                "project_id": hit.entity.get("project_id"),
                "domain": hit.entity.get("domain"),
                "source_file": hit.entity.get("source_file"),
                "source_quote": hit.entity.get("source_quote"),
            })
        return hits

    def search_with_expr(
        self, 
        query_text: str, 
        expr: str,
        top_k: int = 5,
        timeout: float | None = None,
    ):
        """
        使用表达式搜索向量库，支持复杂的过滤条件。
        
        参数:
        - query_text: 查询文本
        - expr: 过滤表达式（Milvus 表达式语法）
        - top_k: 返回结果数量
        
        返回:
        - 搜索结果列表，每个结果包含 text, metadata, distance, source_file, source_quote
        """
        if not self.is_enabled or not self.collection:
            return []
        
        # 确保 top_k 是整数类型
        try:
            top_k_int = int(top_k)
        except (ValueError, TypeError):
            logger.warning(f"top_k 参数 '{top_k}' 无法转换为整数，使用默认值 5")
            top_k_int = 5
        
        logger.info(f"[search_with_expr] 使用表达式：{expr}")
        
        query_vec = self.get_embedding(query_text, timeout=timeout)
        search_params = {"metric_type": "COSINE", "params": {"nprobe": 10}}
        
        # 使用 expr 参数进行过滤
        results = self.collection.search(
            data=[query_vec],
            anns_field="vector",
            param=search_params,
            limit=top_k_int,
            expr=expr if expr else None,
            output_fields=["text", "metadata", "project_id", "domain", "source_file", "source_quote"]
        )
        
        hits = []
        for hit in results[0]:
            hits.append({
                "text": hit.entity.get("text"),
                "metadata": json.loads(hit.entity.get("metadata")),
                "distance": hit.distance,
                "project_id": hit.entity.get("project_id"),
                "domain": hit.entity.get("domain"),
                "source_file": hit.entity.get("source_file"),
                "source_quote": hit.entity.get("source_quote"),
            })
        return hits












def get_vector_signature() -> dict:
    """当前向量化配置签名（不连接 Milvus / 不加载集合）。

    解析复用判定用：嵌入模型、维度、集合名任一变化，旧向量都不可再用
    （同文本换模型后必须重嵌入）。解析口径与 _load_dynamic_config 保持一致：
    嵌入模型走 model_configs（resolve_provider），Milvus 集合名走 platform_config。
    base_url 不参与签名——同一模型换服务地址产出的向量相同，避免误判。
    """
    try:
        from app.infrastructure.database import get_db, SystemConfig
        from app.adapters.provider import ModelPurpose, resolve_provider

        db = next(get_db())
        try:
            platform = db.query(SystemConfig).filter(SystemConfig.key == "platform_config").first()
            platform_cfg = platform.value if platform and platform.value else {}
            try:
                emb = resolve_provider(ModelPurpose.EMBEDDING, db=db)
                model = emb.model_name or ""
                dim = (emb.params or {}).get("embedding_dim") or emb.dims or settings.EMBEDDING_DIM
            except Exception:  # noqa: BLE001 —— 无嵌入配置时回落 env 默认
                model = settings.EMBEDDING_MODEL
                dim = settings.EMBEDDING_DIM
            return {
                "model": str(model or ""),
                "dim": int(dim or 0),
                "collection": str(platform_cfg.get("milvus_collection",
                                                   settings.MILVUS_COLLECTION_NAME) or ""),
            }
        finally:
            db.close()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取向量配置签名失败，回落 env 默认: {e}")
        return {
            "model": settings.EMBEDDING_MODEL,
            "dim": int(settings.EMBEDDING_DIM or 0),
            "collection": settings.MILVUS_COLLECTION_NAME,
        }
