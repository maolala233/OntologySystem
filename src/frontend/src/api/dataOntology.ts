// 数据本体 API（独立于文档本体接口，前缀 /api/data-ontology）
import { useAuthStore } from '../shared/auth/authStore';
import apiClient, { sharedGet } from './client';

export interface DataSourceBrief {
    id: number;
    name: string;
    kind: string;
    dialect: string;
    status: string;
    last_scan_at: string | null;
    created_at: string | null;
}

export interface CatalogColumn {
    id: number;
    name: string;
    data_type: string;
    is_nullable: boolean | null;
    sample_values: string[];
    is_unique: boolean | null;
    distinct_ratio: number | null;
    format: string | null;
    description: string | null;
    fk_target: string | null;
}

export interface CatalogTable {
    id: number;
    schema: string;
    table: string;
    type: string;
    pk: string[];
    row_count: number | null;
    is_junction: boolean;
    columns: CatalogColumn[];
}

export interface CatalogResponse {
    source: DataSourceBrief;
    tables: CatalogTable[];
}

export interface TermAttribute {
    id: number;
    name: string;
    display_name: string | null;
    source_column: string;
    table_id: number;
    datatype: string | null;
    description: string | null;
    certified: boolean;
}

export interface Term {
    id: string;
    name: string;
    source_id: number;
    source_name: string | null;
    description: string | null;
    synonyms: string[];
    concept_uri: string;
    class_id: number | null;
    generation_status: string;
    certified: boolean;
    attributes: TermAttribute[];
}

export interface Relationship {
    id: number;
    source_column_id: number;
    source_table: string | null;
    source_column: string | null;
    target_attribute_id: number;
    target_attribute: string | null;
    target_column: string | null;
    target_table: string | null;
    method: string;
    containment: number | null;
    join_verified: boolean | null;
    rationale: string | null;
}

export interface Metric {
    id: number;
    name: string;
    description: string | null;
    expression: string;
    source: string;
    owner_term_id: string | null;
    certified: boolean;
}

export interface CompileResult {
    tables: number;
    terms: number;
    attributes: number;
    skipped_tables: number;
    fallback_terms: number;
    relationships: number;
    metrics: number;
    run_id: number;
    version_no: number;
}

export interface TermFamily {
    id: number;
    schema: string;
    prefix: string;
    members: Array<{
        table: string | null;
        base_name: string;
        term_id: string | null;
        term_name: string | null;
    }>;
}

export interface ReviewItem {
    id: number;
    item_type: string;
    payload: Record<string, any>;
    reason: string | null;
    priority: string;
    status: string;
    created_at: string | null;
}

/** 编译阶段（stages 里的一项） */
export interface CompileStage {
    name: string;
    state: string;
    count?: number;
    version?: number;
    details?: Record<string, any>;
    /** 该阶段耗时（毫秒，2026-12-11 起后端记录；旧运行没有这个字段） */
    ms?: number;
    /** 阶段结束时刻（UTC-naive ISO） */
    finished_at?: string;
}

export interface CompileRun {
    id: number;
    source_id: number;
    project_id: number;
    status: string;
    stages: CompileStage[];
    stats: Record<string, any>;
    error: string | null;
    started_at: string | null;
    finished_at: string | null;
}

export interface GraphData {
    nodes: Array<{ id: string; label: string; kind: string; [key: string]: any }>;
    edges: Array<{ id: string; source: string; target: string; label: string; kind: string }>;
}

/** 结构化数据本体问答（对齐 auto-ontology：术语解析 → 连接路径 → SQL → 核对 → 执行） */
export interface QaStep {
    name: string;
    status: 'ok' | 'warn' | 'error';
    detail?: string;
    data?: Record<string, any>;
    /** 该步骤耗时（毫秒），前端用来显示"生成 SQL 13.5s"这类信息 */
    ms?: number;
}

export interface QaAnswer {
    question: string;
    answer: string;
    language: string;
    sql: string;
    columns: string[];
    rows: Array<Array<string | number | null>>;
    row_count: number;
    elapsed_ms: number;
    dialect: string;
    source: { id: number; name: string };
    project_id: number;
    terms: Array<{ table: string; term: string | null }>;
    steps: QaStep[];
    /** 各阶段耗时，便于排查"哪一步慢" */
    timings?: {
        plan_ms: number;
        sql_ms: number;
        validate_ms: number;
        exec_ms: number;
        answer_ms: number;
        total_ms: number;
    };
}

/** 后台问答任务的快照（POST /ask/jobs + 轮询 GET /ask/jobs/{id}） */
export interface QaJobSnapshot {
    job_id: string;
    status: 'running' | 'done' | 'error' | 'cancelled';
    question: string;
    steps: QaStep[];
    result: QaAnswer | null;
    error: string | null;
    cancelled?: boolean;
    elapsed_ms: number;
}

export interface StructuredSourceStatus {
    id: number;
    name: string;
    kind: string;
    dialect: string;
    status: string;
    tables: number | null;
    terms: number;
    relationships: number;
    metrics: number;
    compiled: boolean;
    last_run: { id: number; status: string; finished_at: string | null } | null;
}

export interface StructuredStatus {
    project_id: number;
    has_sources: boolean;
    ready: boolean;
    default_source_id: number | null;
    sources: StructuredSourceStatus[];
}

async function structuredEnabled() {
    const allowed = () => {
        const { user, modules } = useAuthStore.getState();
        return user && (user.role === 'admin' || modules.includes('data_ontology')) ? user.id : null;
    };
    const uid = allowed();
    if (uid == null) return false;
    // 只合并进行中的请求，切换账号或更新授权后重新判断。
    const { enabled } = await sharedGet<{ enabled: boolean }>('/api/projects/structured-enabled');
    return enabled && uid === allowed();
}

const base = (projectId: number) => `/api/data-ontology/projects/${projectId}`;

export const dataOntologyApi = {
    listSources: (projectId: number) =>
        apiClient.get<DataSourceBrief[]>(`${base(projectId)}/sources`).then((r) => r.data),

    uploadSource: (projectId: number, file: File) => {
        const form = new FormData();
        form.append('file', file);
        return apiClient
            .post(`${base(projectId)}/sources/upload`, form, {
                headers: { 'Content-Type': 'multipart/form-data' },
                timeout: 300_000,
            })
            .then((r) => r.data as { id: number; name: string; tables: number });
    },

    createDbSource: (
        projectId: number,
        payload: {
            name?: string;
            host: string;
            port: number;
            user: string;
            password: string;
            database: string;
            dialect?: 'mysql' | 'postgres';
            schema?: string;
        },
    ) =>
        apiClient
            .post(`${base(projectId)}/sources/db`, payload, { timeout: 120_000 })
            .then((r) => r.data as { id: number; name: string; dialect: string; tables: number }),

    getStatus: async (projectId: number): Promise<StructuredStatus> => {
        if (!await structuredEnabled()) {
            return { project_id: projectId, has_sources: false, ready: false, default_source_id: null, sources: [] };
        }
        return sharedGet<StructuredStatus>(`${base(projectId)}/status`);
    },

    ask: (projectId: number, payload: { question: string; source_id?: number; max_rows?: number }) =>
        apiClient
            .post<QaAnswer>(`${base(projectId)}/ask`, payload, { timeout: 180_000 })
            .then((r) => r.data),

    /** 提交问答任务（后台跑），返回 job_id；用 askJob 轮询进度 */
    askSubmit: (
        projectId: number,
        payload: { question: string; source_id?: number; max_rows?: number },
    ) =>
        apiClient
            .post<{ job_id: string; status: string; question: string }>(
                `${base(projectId)}/ask/jobs`,
                payload,
            )
            .then((r) => r.data),

    askJob: (projectId: number, jobId: string) =>
        apiClient
            .get<QaJobSnapshot>(`${base(projectId)}/ask/jobs/${jobId}`)
            .then((r) => r.data),

    /** 停止一次结构化问答：让后台链路在下一步骤边界退出，别继续占模型额度 */
    cancelAsk: (projectId: number, jobId: string) =>
        apiClient
            .post<{ cancelled: boolean }>(`${base(projectId)}/ask/jobs/${jobId}/cancel`)
            .then((r) => r.data),

    scanSource: (sourceId: number) =>
        apiClient
            .post(`/api/data-ontology/sources/${sourceId}/scan`, null, { timeout: 300_000 })
            .then((r) => r.data as { tables: number; columns: number; profiled: number }),

    compileSource: (sourceId: number, runMetrics = true) =>
        apiClient
            .post<CompileResult>(
                `/api/data-ontology/sources/${sourceId}/compile`,
                null,
                { params: { run_metrics: runMetrics }, timeout: 1_800_000 },
            )
            .then((r) => r.data),

    compileSourceAsync: (sourceId: number, runMetrics = true) =>
        apiClient
            .post<{ task_id: string; run_id: number; status: string }>(
                `/api/data-ontology/sources/${sourceId}/compile`,
                null,
                { params: { run_metrics: runMetrics, async: true } },
            )
            .then((r) => r.data),

    getRun: (runId: number) =>
        apiClient
            .get<CompileRun>(`/api/data-ontology/runs/${runId}`)
            .then((r) => r.data),

    getLatestRun: (sourceId: number) =>
        apiClient
            .get<CompileRun | null>(`/api/data-ontology/sources/${sourceId}/runs/latest`)
            .then((r) => r.data),

    getGraph: (projectId: number, sourceId?: number) =>
        apiClient
            .get<GraphData>(`${base(projectId)}/graph`, {
                params: sourceId ? { source_id: sourceId } : {},
            })
            .then((r) => r.data),

    getTask: (taskId: string) =>
        apiClient
            .get<{ task_id: string; state: string; result?: any }>(
                `/api/data-ontology/tasks/${taskId}`,
            )
            .then((r) => r.data),

    deleteSource: (sourceId: number) =>
        apiClient.delete(`/api/data-ontology/sources/${sourceId}`).then((r) => r.data),

    getCatalog: (sourceId: number) =>
        apiClient
            .get<CatalogResponse>(`/api/data-ontology/sources/${sourceId}/catalog`)
            .then((r) => r.data),

    listTerms: (projectId: number, sourceId?: number) =>
        apiClient
            .get<Term[]>(`${base(projectId)}/terms`, {
                params: sourceId ? { source_id: sourceId } : {},
            })
            .then((r) => r.data),

    listRelationships: (projectId: number, sourceId?: number) =>
        apiClient
            .get<Relationship[]>(`${base(projectId)}/relationships`, {
                params: sourceId ? { source_id: sourceId } : {},
            })
            .then((r) => r.data),

    listMetrics: (projectId: number, sourceId?: number) =>
        apiClient
            .get<Metric[]>(`${base(projectId)}/metrics`, {
                params: sourceId ? { source_id: sourceId } : {},
            })
            .then((r) => r.data),

    listFamilies: (projectId: number, sourceId?: number) =>
        apiClient
            .get<TermFamily[]>(`${base(projectId)}/families`, {
                params: sourceId ? { source_id: sourceId } : {},
            })
            .then((r) => r.data),

    listReviews: (projectId: number, status?: string) =>
        apiClient
            .get<ReviewItem[]>(`${base(projectId)}/reviews`, {
                params: status ? { status } : {},
            })
            .then((r) => r.data),

    decideReview: (projectId: number, itemId: number, action: 'approve' | 'reject') =>
        apiClient
            .post(`${base(projectId)}/reviews/${itemId}/decide`, { action })
            .then((r) => r.data),

    resetSource: (sourceId: number) =>
        apiClient
            .post(`/api/data-ontology/sources/${sourceId}/reset`, null)
            .then((r) => r.data),

    certifyTerm: (projectId: number, termId: string) =>
        apiClient
            .post(`${base(projectId)}/terms/${termId}/certify`, null)
            .then((r) => r.data),

    getBundle: (projectId: number, sourceId?: number) =>
        apiClient
            .get(`${base(projectId)}/mapping-bundle`, {
                params: sourceId ? { source_id: sourceId } : {},
            })
            .then((r) => r.data),

    listVersions: (projectId: number) =>
        apiClient.get(`${base(projectId)}/versions`).then((r) => r.data),

    exportR2rml: (projectId: number, sourceId?: number) =>
        apiClient
            .get<{ format: string; content: string }>(`${base(projectId)}/export/r2rml`, {
                params: sourceId ? { source_id: sourceId } : {},
            })
            .then((r) => r.data),

    exportModel: (projectId: number, sourceId?: number) =>
        apiClient
            .get<{ format: string; content: string }>(`${base(projectId)}/export/model`, {
                params: sourceId ? { source_id: sourceId } : {},
            })
            .then((r) => r.data),

    exportOssie: (projectId: number, sourceId?: number) =>
        apiClient
            .get<{ format: string; content: string }>(`${base(projectId)}/export/ossie`, {
                params: sourceId ? { source_id: sourceId } : {},
            })
            .then((r) => r.data),

    importDocument: (
        projectId: number,
        payload: { format: 'model' | 'ossie' | 'r2rml'; content: string },
        sourceId?: number,
    ) =>
        apiClient
            .post(`${base(projectId)}/import`, payload, {
                params: sourceId ? { source_id: sourceId } : {},
            })
            .then((r) => r.data),
};

export default dataOntologyApi;
