import apiClient, { sharedGet } from './client';
import { ProjectData } from '../types/ontology';
import { KnowledgeDomain } from './domains';
import { resolveFilenameFromDisposition, triggerBlobDownload } from '../utils/blobDownload';

/** 平台支持的导出格式 id（与后端 GET /api/projects/{id}/export?format= 一致） */
export type ExportFormatId = 'turtle' | 'ntriples' | 'rdfxml' | 'jsonld' | 'trig' | 'owl' | 'json';

export const EXPORT_FORMAT_EXT: Record<ExportFormatId, string> = {
    turtle: 'ttl',
    ntriples: 'nt',
    rdfxml: 'rdf',
    jsonld: 'jsonld',
    trig: 'trig',
    owl: 'owl',
    json: 'json',
};

export interface CreateProjectRequest {
    name: string;
    description?: string;
    domain_id?: number;
    domain_name?: string;
    /** R29：新建时应用骨架资产（构建跳过骨架提炼，实例按骨架生成） */
    skeleton_id?: number;
}

export interface UpdateProjectRequest {
    name?: string;
    description?: string;
    graph_data?: {
        nodes: any[];
        edges: any[];
    };
    domain_id?: number;
    domain_name?: string;
}

// 阶段 1: Schema 提取请求参数
export interface SchemaExtractionRequest {
    file: File | File[];
    user_intent?: string;
    chunk_size?: number;
    chunk_overlap?: number;
    request_interval?: number;
    disable_think?: boolean;
}

// 阶段 2: 实例提取请求参数
export interface InstanceExtractionRequest {
    text_content: string;
    schema_graph: {
        classes: any[];
        object_properties: any[];
    };
    chunk_size?: number;
    chunk_overlap?: number;
    request_interval?: number;
    product_code?: string;
    disable_think?: boolean;
}

export interface ProjectGraphData {
    instance_bundle?: boolean;
    projection?: 'index' | 'instances' | 'light' | string;
    schema_version?: string;
    counts?: { nodes: number; edges: number; classes?: number; instances?: number; class_nodes?: number; class_edges?: number };
    class_counts?: Record<string, number>;
    class_labels?: string[];
    returned?: number;
    has_more?: boolean;
    next_cursor?: string | null;
    complete?: boolean;
    snapshot_id?: string;
    graph_version?: number;
    total_groups?: number;
    identity_discovery?: {
        reused_groups?: number; policy_groups?: number; stop_reason?: string;
        groups: number; merged: number; duplicate_edges: number; reused: number; limited?: boolean;
        policies: Record<string, {keys: string[]; scope: string[]; context: string[]; guards: string[]}>;
        paths: string[][][];
        alias_candidates?: number;
        candidate_stats?: { field_groups?: number; alias_span_candidates?: number; nodes_with_span?: number; signature_catalog?: number };
        decisions: {
            members: string[]; canonical?: string; type: string; decision: string; reason: string; conflicts: string[];
            method?: string; counterfactual?: string; reused?: boolean;
            evidence?: {
                model_verdict?: string; final_verdict?: string; method?: string;
                shared_fields?: string[]; conflicting_fields?: string[];
                source_spans?: { document_id?: number | null; chunk_no?: number | null; original_label?: string; quote_excerpt?: string }[];
            };
        }[];
    };
    nodes?: any[];
    edges?: any[];
    schema?: any;
    identity_map?: { objects: unknown[]; conflicts: unknown[]; missing: unknown[] };
    identity_candidates?: { groups: unknown[]; total_groups?: number };
    fact_audit?: {total: number; anchored: number; incompatible: number; cardinality: number; missing_endpoints: number; undeclared: number};
}

export const projectsApi = {
    // 获取我的项目列表
    /** 当前账号可访问的项目：自有 + 被授权成员（问答等页面按权限选择）。 */
    getAccessibleOptions: () => sharedGet<Pick<ProjectData, 'id' | 'name'>[]>('/api/projects/accessible/options'),
    getAccessibleProjects: async (): Promise<ProjectData[]> => {
        const resp = await apiClient.get('/api/projects/accessible');
        return resp.data ?? [];
    },
    getMyProjectCounts: (scope?: 'mine' | 'all') =>
        sharedGet<Record<'draft' | 'scheduled' | 'building' | 'ready' | 'published' | 'total', number>>(
            '/api/projects/my/counts', { params: scope === 'all' ? { scope } : {} }),
    getMyProjects: async (scope?: 'mine' | 'all'): Promise<ProjectData[]> => {
        // scope=all 仅超级管理员（username=admin）可用，返回全部项目（含归属人 owner）
        return sharedGet<ProjectData[]>('/api/projects/my', {
            params: scope === 'all' ? { scope: 'all' } : {},
        });
    },

    // 获取公共已发布项目
    getPublicProjects: async (): Promise<ProjectData[]> => {
        return sharedGet<ProjectData[]>('/api/projects/public');
    },

    // 可选项目列表：我的项目 + 公共已发布项目（问答/报告/PPT/MCP 等工具页共用）
    getSelectableProjects: async (): Promise<ProjectData[]> => {
        const [mine, pub] = await Promise.all([
            projectsApi.getMyProjects(),
            projectsApi.getPublicProjects().catch(() => [] as ProjectData[]),
        ]);
        const seen = new Set(mine.map((p) => p.id));
        return [...mine, ...pub.filter((p) => !seen.has(p.id))];
    },

    // 获取单个项目详情（lean=true 不返回 graph_data / ttl_content：详情页头部只要身份与状态）
    getProject: (projectId: number, opts?: { lean?: boolean }): Promise<ProjectData> =>
        sharedGet<ProjectData>(`/api/projects/${projectId}`, {
            params: opts?.lean ? { lean: true } : {},
        }),

    // 原始 graph_data（画布 Tab 专用）：后端把库里的 JSON 文本直接回传，
    // 不走 ORM/Pydantic 反序列化；大图谱（项目 409 约 34MB）因此能快数倍。
    getGraphData: async (
        projectId: number,
        opts?: { projection?: 'light' | 'index'; signal?: AbortSignal },
    ): Promise<ProjectGraphData> => {
        const r = await apiClient.get(`/api/projects/${projectId}/graph-data`, {
            params: opts?.projection ? { projection: opts.projection } : {},
            signal: opts?.signal,
            timeout: 120_000,
        });
        return (r.data || {}) as ProjectGraphData;
    },
    /** 首屏索引：仅类节点/类边与每类实例计数。 */
    getGraphIndex: async (projectId: number, signal?: AbortSignal): Promise<ProjectGraphData> => {
        const r = await apiClient.get(`/api/projects/${projectId}/graph-data`, {
            params: { projection: 'index' }, signal,
        });
        return (r.data || {}) as ProjectGraphData;
    },
    getInstanceBundle: async (projectId: number, signal: AbortSignal) => {
        const { data } = await apiClient.get(`/api/projects/${projectId}/graph-data`, {
            params: { projection: 'bundle' }, signal,
        });
        if (data?.schema_version !== 'graph.bundle.v1' || !Array.isArray(data.nodes) || !Array.isArray(data.edges)) {
            throw new Error('invalid_bundle');
        }
        return {
            snapshot_id: data.snapshot_id,
            nodes: data.nodes.map(([id, type, position, label, nodeType, classLabel]: any[]) =>
                ({id, type, position, data: {label, type: nodeType, class_label: classLabel}})),
            edges: data.edges.map(([id, source, target, type, label, relation, edgeLabel, flags]: any[]) =>
                ({id, source, target, type, label, data: {relation, label: edgeLabel, ...flags}})),
        };
    },
    /** 实例按类分批加载（稳定 ID 游标）。 */
    getGraphInstances: async (
        projectId: number,
        classes: string[],
        cursor?: string | null,
        limit = 1000,
        signal?: AbortSignal,
    ): Promise<ProjectGraphData> => {
        const r = await apiClient.get(`/api/projects/${projectId}/graph-data`, {
            params: { projection: 'instances', classes: classes.join(','), limit,
                ...(cursor ? { cursor } : {}) },
            signal,
        });
        return (r.data || {}) as ProjectGraphData;
    },

    // 创建新项目
    createProject: async (data: CreateProjectRequest): Promise<ProjectData> => {
        // 构建 URL 参数
        const params: Record<string, string> = {};
        if (data.domain_id) {
            params['domain_id'] = String(data.domain_id);
        }
        if (data.domain_name) {
            params['domain_name'] = data.domain_name;
        }
        
        // 如果有 URL 参数，使用 params 方式传递
        if (Object.keys(params).length > 0) {
            const queryString = new URLSearchParams(params).toString();
            const response = await apiClient.post(`/api/projects?${queryString}`, {
                name: data.name,
                description: data.description,
                ...(data.skeleton_id ? { skeleton_id: data.skeleton_id } : {}),
            });
            return response.data;
        }
        
        const response = await apiClient.post('/api/projects', data);
        return response.data;
    },

    // 更新项目（保存草稿）
    updateProject: async (projectId: number, data: UpdateProjectRequest): Promise<ProjectData> => {
        const response = await apiClient.put(`/api/projects/${projectId}`, data);
        return response.data;
    },

    // 发布项目
    publishProject: async (projectId: number): Promise<ProjectData> => {
        const response = await apiClient.post(`/api/projects/${projectId}/publish`);
        return response.data;
    },

    // 取消发布项目
    unpublishProject: async (projectId: number): Promise<ProjectData> => {
        const response = await apiClient.post(`/api/projects/${projectId}/unpublish`);
        return response.data;
    },

    // 删除项目
    deleteProject: async (projectId: number): Promise<void> => {
        await apiClient.delete(`/api/projects/${projectId}`);
    },

    // 分页列表（后端 /my/paged）：返回 items + total/pages/has_next 等，免额外请求总数
    getMyProjectsPaged: async (params: {
        scope?: 'mine' | 'all';
        page?: number;
        page_size?: number;
        /** 按名称/描述/知识域搜索（超管 scope=all 时也匹配归属人用户名） */
        keyword?: string;
        /** 状态多选：draft/scheduled/building/ready/published，逗号分隔传给后端 */
        status?: string[];
        sort_by?: 'id' | 'name' | 'created_at' | 'updated_at';
        order?: 'asc' | 'desc';
    } = {}): Promise<{
        structured_enabled?: boolean; structured_counts?: Record<number, number>; items: ProjectData[]; total: number; page: number; page_size: number;
        pages: number; has_next: boolean; has_prev: boolean;
    }> => {
        return sharedGet('/api/projects/my/paged', {
            params: {
                ...(params.scope === 'all' ? { scope: 'all' } : {}),
                ...(params.page ? { page: params.page } : {}),
                ...(params.page_size ? { page_size: params.page_size } : {}),
                ...(params.keyword ? { keyword: params.keyword } : {}),
                ...(params.status?.length ? { status: params.status.join(',') } : {}),
                ...(params.sort_by ? { sort_by: params.sort_by } : {}),
                ...(params.order ? { order: params.order } : {}),
            },
        });
    },

    // 批量删除（后端单事务逐项目提交，返回逐项结果便于展示部分成功）
    batchDeleteProjects: async (projectIds: number[]): Promise<{
        requested: number;
        deleted: number[];
        failed: Array<{ project_id: number; reason: string }>;
        neo4j_sync: string;
    }> => {
        const response = await apiClient.post('/api/projects/batch-delete', {
            project_ids: projectIds,
        });
        return response.data;
    },

    // 上传文档并提取本体（旧版兼容接口）
    uploadDocument: async (projectId: number, file: File, params?: { scenario?: string; entities_df?: any }): Promise<any> => {
        const formData = new FormData();
        formData.append('file', file);

        // 添加场景描述（如果存在）
        if (params?.scenario && params.scenario.trim()) {
            formData.append('scenario', params.scenario);
        }

        // 添加结构化规则（如果存在）
        if (params?.entities_df) {
            // 将结构化数据转换为 JSON 字符串
            formData.append('entities_df', JSON.stringify(params.entities_df));
        }

        const response = await apiClient.post(`/api/projects/${projectId}/upload`, formData, {
            headers: { 'Content-Type': 'multipart/form-data' },
            timeout: 600_000, // 大文件上传
        });
        return response.data;
    },

    // 上传 TTL 文件并解析为前端展示要素
    uploadTTLFile: async (projectId: number, ttlFile: File): Promise<any> => {
        const formData = new FormData();
        formData.append('file', ttlFile);

        const response = await apiClient.post(`/api/projects/${projectId}/upload-ttl`, formData, {
            headers: { 'Content-Type': 'multipart/form-data' },
            timeout: 600_000, // 大文件上传
        });
        return response.data;
    },

    // 更新本体数据
    updateOntology: async (projectId: number, data: { nodes: any[], edges: any[] }): Promise<any> => {
        const response = await apiClient.post(`/api/projects/${projectId}/update-ontology`, data);
        return response.data;
    },

    /** R28：导入外部骨架 JSON（LLM/手工），支持预览与锁定 */
    importSchemaJson: async (projectId: number, payload: {
        content?: string;
        schema?: any;
        mode?: 'replace' | 'merge';
        lock?: boolean;
        force?: boolean;
        dry_run?: boolean;
        /** replace 时也保留业务规则/结构映射（在线编辑器用） */
        keep_aux?: boolean;
    }): Promise<any> => {
        const response = await apiClient.post(
            `/api/projects/${projectId}/schema/import-json`, payload, { timeout: 120_000 });
        return response.data;
    },

    /** R28：锁定/解锁骨架 */
    setSchemaLock: async (projectId: number, locked: boolean): Promise<{ locked: boolean }> => {
        const response = await apiClient.patch(
            `/api/projects/${projectId}/schema/lock`, { locked });
        return response.data;
    },

    /** R28 Phase 2：导入骨架文件（JSON / Excel / CSV 模板） */
    importSchemaFile: async (projectId: number, file: File, options?: {
        mode?: 'replace' | 'merge';
        lock?: boolean;
        force?: boolean;
        dry_run?: boolean;
        keep_aux?: boolean;
    }): Promise<any> => {
        const formData = new FormData();
        formData.append('file', file);
        formData.append('mode', options?.mode || 'replace');
        formData.append('lock', String(options?.lock ?? true));
        formData.append('force', String(options?.force ?? false));
        formData.append('dry_run', String(options?.dry_run ?? false));
        formData.append('keep_aux', String(options?.keep_aux ?? false));
        const response = await apiClient.post(
            `/api/projects/${projectId}/schema/import-file`, formData,
            { headers: { 'Content-Type': 'multipart/form-data' }, timeout: 120_000 });
        return response.data;
    },

    /** R28 Phase 2：下载骨架导入模板（xlsx/csv） */
    downloadSchemaTemplate: async (projectId: number, format: 'xlsx' | 'csv' = 'xlsx'): Promise<void> => {
        const response = await apiClient.get(
            `/api/projects/${projectId}/schema/import-template`,
            { params: { format }, responseType: 'blob', timeout: 120_000 });
        const fallback = `骨架导入模板.${format}`;
        const filename = resolveFilenameFromDisposition(response.headers['content-disposition'], fallback);
        triggerBlobDownload(new Blob([response.data]), filename);
    },

    // 统一导出下载（semantica 适配层）：6 种 RDF 序列化 + 平台 JSON（可导回）
    // 文件名以响应头 Content-Disposition 为准——后端每个导出响应都带它（含中文名，
    // RDF/JSON/含推理三分支都设置），所以不必为了"兜底文件名"先取一次 /api/projects/{id}：
    // 那次请求既挡在下载前面（串行多一个往返），又把整份 graph_data 白拉一遍（2026-11-18）
    exportProject: async (projectId: number, format: ExportFormatId): Promise<void> => {
        const response = await apiClient.get(`/api/projects/${projectId}/export`, {
            params: { format },
            responseType: 'blob',
            timeout: 300_000, // 大图导出/含推理时较慢
        });

        const fallback = `ontology_project_${projectId}.${EXPORT_FORMAT_EXT[format]}`;
        const filename = resolveFilenameFromDisposition(response.headers['content-disposition'], fallback);
        triggerBlobDownload(new Blob([response.data]), filename);
    },

    // 旧下载端点的兼容封装（内部已统一走 /export）
    downloadTTL: (projectId: number): Promise<void> => projectsApi.exportProject(projectId, 'turtle'),

    downloadJSON: (projectId: number): Promise<void> => projectsApi.exportProject(projectId, 'json'),

    // ==================== 两阶段提取 API ====================

    // 阶段 1: 提取 Schema（骨架提取）- 支持多文件
    extractSchema: async (
        projectId: number,
        files: File | File[],
        options?: {
            user_intent?: string;
            chunk_size?: number;
            chunk_overlap?: number;
            request_interval?: number;
            async_mode?: boolean;
            save_documents?: boolean;
            disable_think?: boolean;
            vl_enabled?: boolean;
        }
    ): Promise<any> => {
        const formData = new FormData();
        
        // 支持单个或多个文件
        const fileArray = Array.isArray(files) ? files : [files];
        fileArray.forEach((file) => {
            formData.append('files', file);
        });
        
        if (options?.user_intent) {
            formData.append('user_intent', options.user_intent);
        }
        if (options?.chunk_size) {
            formData.append('chunk_size', String(options.chunk_size));
        }
        if (options?.chunk_overlap) {
            formData.append('chunk_overlap', String(options.chunk_overlap));
        }
        if (options?.request_interval) {
            formData.append('request_interval', String(options.request_interval));
        }
        if (options?.async_mode !== undefined) {
            formData.append('async_mode', String(options.async_mode));
        }
        if (options?.save_documents !== undefined) {
            formData.append('save_documents', String(options.save_documents));
        }
        if (options?.disable_think !== undefined) {
            formData.append('disable_think', String(options.disable_think));
        }
        if (options?.vl_enabled !== undefined) {
            formData.append('vl_enabled', String(options.vl_enabled));
        }

        const response = await apiClient.post(
            `/api/projects/${projectId}/extract-schema`,
            formData,
            {
                headers: { 'Content-Type': 'multipart/form-data' },
                timeout: 300_000, // 同步 Schema 抽取可能跑几分钟（与 nginx 300s 对齐）
            }
        );
        return response.data;
    },

    // 阶段 2: 提取实例（带 Schema 约束）
    extractInstances: async (
        projectId: number,
        data: {
            text_content: string;
            schema_graph: {
                classes: any[];
                object_properties: any[];
            };
            chunk_size?: number;
            chunk_overlap?: number;
            request_interval?: number;
            product_code?: string;
            async_mode?: boolean;
            disable_think?: boolean;
            source_name?: string;
        }
    ): Promise<any> => {
        const formData = new FormData();
        formData.append('async_mode', String(data.async_mode || false));
        formData.append('request_body', JSON.stringify({
            text_content: data.text_content,
            schema_graph: data.schema_graph,
            chunk_size: data.chunk_size,
            chunk_overlap: data.chunk_overlap,
            request_interval: data.request_interval,
            product_code: data.product_code,
            disable_think: data.disable_think,
            source_name: data.source_name,
        }));

        const response = await apiClient.post(
            `/api/projects/${projectId}/extract-instances`,
            formData,
            {
                headers: { 'Content-Type': 'multipart/form-data' },
                timeout: 300_000, // 同步实例抽取可能跑几分钟（与 nginx 300s 对齐）
            }
        );
        return response.data;
    },

    // 获取任务进度
    getTaskProgress: async (projectId: number, taskId: string): Promise<any> => {
        const response = await apiClient.get(`/api/projects/${projectId}/task/${taskId}/progress`);
        return response.data;
    },

    // 取消任务
    cancelTask: async (projectId: number, taskId: string): Promise<any> => {
        const response = await apiClient.post(`/api/projects/${projectId}/task/${taskId}/cancel`);
        return response.data;
    },

    // 解析文件获取文本内容（不提取 schema）- 支持多文件
    parseFiles: async (
        projectId: number,
        files: File | File[],
        options?: { vl_enabled?: boolean }
    ): Promise<any> => {
        const formData = new FormData();
        
        // 支持单个或多个文件
        const fileArray = Array.isArray(files) ? files : [files];
        fileArray.forEach((file) => {
            formData.append('files', file);
        });
        if (options?.vl_enabled !== undefined) {
            formData.append('vl_enabled', String(options.vl_enabled));
        }

        const response = await apiClient.post(
            `/api/projects/${projectId}/parse-files`,
            formData,
            {
                headers: { 'Content-Type': 'multipart/form-data' },
                timeout: 300_000, // 大文档解析可能超过默认 120s
            }
        );
        // response.data 已经是后端返回的数据对象
        return response.data;
    },

    // 获取项目已上传的文档列表
    getDocuments: async (projectId: number): Promise<any> => {
        const response = await apiClient.get(`/api/projects/${projectId}/documents`);
        return response.data;
    },

    // 删除项目文档
    deleteDocument: async (projectId: number, docId: number): Promise<any> => {
        const response = await apiClient.delete(`/api/projects/${projectId}/documents/${docId}`);
        return response.data;
    },

    // 清空项目所有文档
    clearAllDocuments: async (projectId: number): Promise<any> => {
        const response = await apiClient.post(`/api/projects/${projectId}/documents/clear-all`);
        return response.data;
    },

    // 基于已上传文档 ID 进行骨架提取
    extractSchemaFromDocuments: async (
        projectId: number,
        documentIds: number[],
        options?: {
            user_intent?: string;
            chunk_size?: number;
            chunk_overlap?: number;
            request_interval?: number;
            async_mode?: boolean;
            disable_think?: boolean;
            vl_enabled?: boolean;
        }
    ): Promise<any> => {
        const formData = new FormData();
        
        // 传递文档 ID 列表（逗号分隔）
        formData.append('document_ids', documentIds.join(','));
        
        if (options?.user_intent) {
            formData.append('user_intent', options.user_intent);
        }
        if (options?.chunk_size) {
            formData.append('chunk_size', String(options.chunk_size));
        }
        if (options?.chunk_overlap) {
            formData.append('chunk_overlap', String(options.chunk_overlap));
        }
        if (options?.request_interval) {
            formData.append('request_interval', String(options.request_interval));
        }
        if (options?.async_mode !== undefined) {
            formData.append('async_mode', String(options.async_mode));
        }
        if (options?.disable_think !== undefined) {
            formData.append('disable_think', String(options.disable_think));
        }
        if (options?.vl_enabled !== undefined) {
            formData.append('vl_enabled', String(options.vl_enabled));
        }

        const response = await apiClient.post(
            `/api/projects/${projectId}/extract-schema-from-documents`,
            formData,
            {
                headers: { 'Content-Type': 'multipart/form-data' },
                timeout: 300_000, // 同步抽取可能跑几分钟
            }
        );
        return response.data;
    },

    // 基于已上传文档 ID 进行实例提取
    extractInstancesFromDocuments: async (
        projectId: number,
        documentIds: number[],
        options?: {
            chunk_size?: number;
            chunk_overlap?: number;
            request_interval?: number;
            async_mode?: boolean;
            disable_think?: boolean;
            vl_enabled?: boolean;
        }
    ): Promise<any> => {
        const formData = new FormData();
        
        // 传递文档 ID 列表（逗号分隔）
        formData.append('document_ids', documentIds.join(','));
        
        if (options?.chunk_size) {
            formData.append('chunk_size', String(options.chunk_size));
        }
        if (options?.chunk_overlap) {
            formData.append('chunk_overlap', String(options.chunk_overlap));
        }
        if (options?.request_interval) {
            formData.append('request_interval', String(options.request_interval));
        }
        if (options?.async_mode !== undefined) {
            formData.append('async_mode', String(options.async_mode));
        }
        if (options?.disable_think !== undefined) {
            formData.append('disable_think', String(options.disable_think));
        }
        if (options?.vl_enabled !== undefined) {
            formData.append('vl_enabled', String(options.vl_enabled));
        }

        const response = await apiClient.post(
            `/api/projects/${projectId}/extract-instances-from-documents`,
            formData,
            {
                headers: { 'Content-Type': 'multipart/form-data' },
                timeout: 300_000, // 同步抽取可能跑几分钟
            }
        );
        return response.data;
    },

    // ==================== GraphRAG 问答 API ====================

    // GraphRAG 问答接口
    qaQuery: async (
        projectId: number,
        question: string,
        options?: {
            selected_domains?: string;
            top_k?: number;
        }
    ): Promise<any> => {
        const formData = new FormData();
        formData.append('question', question);
        
        if (options?.selected_domains) {
            formData.append('selected_domains', options.selected_domains);
        }
        if (options?.top_k !== undefined) {
            formData.append('top_k', String(options.top_k));
        }

        const response = await apiClient.post(
            `/api/projects/${projectId}/qa`,
            formData,
            {
                headers: { 'Content-Type': 'multipart/form-data' },
                timeout: 300_000, // 非流式 LLM 问答可能超过默认 120s
            }
        );
        return response.data;
    },

    // ==================== RAGFlow 注入 API ====================

    getInjectConfig: async (projectId: number): Promise<any> => {
        const response = await apiClient.get(`/api/projects/${projectId}/inject-config`);
        return response.data;
    },

    saveInjectConfig: async (projectId: number, config: Record<string, any>): Promise<any> => {
        const response = await apiClient.post(`/api/projects/${projectId}/inject-config`, config);
        return response.data;
    },

    testInjectConnection: async (projectId: number): Promise<any> => {
        const response = await apiClient.post(`/api/projects/${projectId}/test-inject-connection`);
        return response.data;
    },

    injectToRagflow: async (projectId: number): Promise<any> => {
        const response = await apiClient.post(`/api/projects/${projectId}/inject-to-ragflow`);
        return response.data;
    },

    ragflowFetchInfo: async (projectId: number, ragflowHost: string, ragflowApiKey: string): Promise<any> => {
        const response = await apiClient.post(`/api/projects/${projectId}/ragflow-fetch-info`, {
            ragflow_host: ragflowHost,
            ragflow_api_key: ragflowApiKey,
        });
        return response.data;
    },
};
