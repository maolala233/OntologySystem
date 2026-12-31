// src/api/qa.ts - 本体问答 API（M5，docs/design/03 §15 / 07 §4）
// SSE 流式（POST fetch + ReadableStream 解析 token/sources/done/error 事件）
// + 历史 / 引用溯源详情端点。鉴权与 401 刷新复用 client.ts 的 token 约定。
import { API_BASE_URL, refreshSessionOnce, forceLogout } from './client';
import type { QaAnswer } from './dataOntology';

// ───────────────────────── 类型（03 §15 契约）

export interface EvidencePath {
    group: number | null;
    basis: string;
    nodes: { id: number; name: string; kind: string; doc: number; chunk: number | null }[];
    edges: { predicate: string; reverse: boolean; doc: number; file: string; chunk: number | null; parts: number[]; quote: string }[];
}

/** 共享关系结构化事实包（后端 verified_claims，指南 §5.1）：目标/共同对象/路径。 */
export interface VerifiedClaimGroup {
    group: number;
    /** up=共同下游资源；down=共同上游依赖；pair=显式双端点 */
    direction?: 'up' | 'down' | 'pair' | string;
    direction_label?: string;
    basis?: string;
    meetings?: string[];
    peers?: string[];
    confirmed?: boolean;
    peer_count?: number;
    path_count?: number;
    anchors?: string[];
    /** 两个端点之间的原始有向边数（共享不能替代直接调用证据） */
    direct_edges?: number;
    paths?: { from: string; to: string; length: number; edges: string[] }[];
}

export interface InferenceSummary {
    incomplete_records?: number;
    report_id?: string;
    snapshot: string;
    facts: number;
    total: number;
    rules: number;
    rules_declared?: number;
    rules_executable?: number;
    implications_executable?: number | null;
    governance?: { concepts: number; snapshots: number; paused: number; drift_checks?: number; drift_violations?: number } | null;
    composed?: number;
    recovered_records?: number;
    fusion?: { groups?: number; reviewed?: number; pending?: number; stop_reason?: string };
    rules_complete?: boolean;
    rule_groups?: { rule_id: string; predicate: string; reason: string; composition: boolean; count: number; first: number }[];
    quarantined_rules?: number;
    rule_states?: Record<string, number>;
    statistics_candidates?: number;
    structural_patterns?: number;
    skipped_rules: number;
    derived?: number;
    types?: number;
    constraints?: number;
    constraint_violations?: number;
    templates: number;
    counts: Record<string, number>;
    labels: Record<string, string>;
    complete: boolean;
    limits: string[];
    audit?: { rules_added?: number; rejected?: number; reasons?: string[];
        patterns?: { mined?: number; validated?: number; rejected?: number } };
}

export interface Inventory {
    title: string; columns: string[]; rows: string[][]; locations: string[];
    total: number; empty: number; issues: number; missing: number;
}

export interface VerifiedClaims {
    inventory?: Inventory;
    report?: InferenceSummary;
    premises?: { file?: string; chunk?: number; predicate: string; from_label?: string; to_label?: string }[];
    operation?: string;
    count?: number;
    members?: { id: number; name: string; hops: number }[];
    incomplete_scan?: boolean;
    heading?: string;
    entity_id?: number;
    anchor_chunk?: number;
    partial?: boolean;
    groups_total?: number;
    meetings_total?: number;
    targets_total?: number;
    confirmed_total?: number;
    candidate_total?: number;
    endpoints_total?: number;
    paths_total?: number;
    groups_truncated?: boolean;
    groups?: VerifiedClaimGroup[];
    direct_relation?: unknown;
    rule?: string;
    rule_id?: number;
    src?: number;
    dst?: number;
    premise?: string;
    conclusion?: string;
}

export interface TopologyNode {
    id: number;
    name: string;
    kind: string;
    code: string;
    ip: string;
    doc: number;
    chunk: number | null;
}
export interface TopologyRoute {
    evidenceRef?: number;
    target: number;
    nodes: number[];
    // null marks a cross-record comparison. It must never become a directed graph edge.
    edges: (number | null)[];
    kind: 'direct' | 'chain' | 'mixed' | 'shared' | 'upstream' | 'identity' | 'candidate' | 'scope';
    via: number | null;
    basis: string;
}
export interface QaTopology {
    evidence_only?: boolean;
    schema_only?: boolean;
    restored?: boolean;
    context_only?: boolean;
    historical?: boolean;
    mode: 'pair' | 'peers' | 'neighborhood';
    anchor: number;
    nodes: TopologyNode[];
    edges: (Omit<EvidencePath['edges'][number], 'reverse'> & {src: number; dst: number})[];
    routes: TopologyRoute[];
    targets_total: number;
    candidate_only: number;
    partial: boolean;
    truncated: boolean;
}

export interface QaSource {
    topology?: QaTopology | null;
    path_chunks?: number[];
    path_details?: EvidencePath[];
    verified_claims?: VerifiedClaims | null;
    doc_file: string;
    quote: string;
    char_start: number | null;
    char_end: number | null;
    ref_type: 'vector_chunk' | 'graph_edge' | 'graph_node' | 'keyword_chunk' | 'inference' | 'axiom' | 'tool_query' | 'entity_evidence';
    chunk_index?: number | null;
    score: number;
    source_document_id: number | null;
    /** 展示层业务分层（2026-12-02）：fact/rule/inference/document/tool */
    evidence_kind?: 'fact' | 'rule' | 'inference' | 'document' | 'tool' | null;
    /** 关系事实的结构化三元组（证据卡标题行用） */
    subject?: string | null;
    predicate?: string | null;
    object?: string | null;
    /** 聚合关系事实的对象总数 */
    object_count?: number | null;
    class_label?: string | null;
    /** 该条引用涉及的业务实体（答案卡「涉及实体」chips） */
    entities?: string[];
    /** 溯源详情端点附加字段 */
    doc_name?: string;
    doc_url?: string;
    /** 文档已删除/不在当前项目/当前权限不可见时为 false */
    available?: boolean;
    unavailable_reason?: string;
}

export interface TopologyContractEdge {
    src: string;
    dst: string;
    src_id?: string;
    dst_id?: string;
    predicate: string | null;
    kind?: string;
    non_factual?: boolean;
    basis?: string;
    doc?: number | null;
    file?: string;
    chunk?: number | null;
    fact_id?: number | null;
    status?: string | null;
    refs: number[];
}
export interface TopologyContractRoute {
    kind: string;
    basis?: string;
    target?: string | null;
    target_id?: string | null;
    via?: string | null;
    via_id?: string | null;
    nodes: string[];
    node_ids: string[];
    edges: TopologyContractEdge[];
    refs: number[];
}
export interface TopologyContractInference {
    rule_id?: number | null;
    rule?: string;
    premise_ids: (string | number)[];
    conclusion: { src?: string; dst?: string; src_id?: string | null; dst_id?: string | null; predicate?: string };
    refs: number[];
}
export interface TopologyContract {
    schema_version: string;
    snapshot_id: string;
    status: 'ok' | 'ambiguous' | 'object_not_found' | 'no_match_in_scope' | 'partial' | 'unavailable' | 'forbidden' | string;
    intent: string;
    scope: { anchor?: string | null; anchor_id?: string | null; anchors?: string[]; resource_type?: string | null; max_hops?: number | null };
    targets: string[];
    target_ids?: string[];
    total: number;
    complete: boolean;
    routes_complete: boolean;
    next_cursor: string | null;
    truncated_reason: string | null;
    routes: TopologyContractRoute[];
    inferences: TopologyContractInference[];
    quality?: QaQuality;
    trace_id?: string | null;
    evidence_count?: number;
}

export interface QaTraceStep {
    budget?: { total_s: number; call_s: number; reserve_s: number; target_s: number; automatic: boolean };

    origin?: 'model' | 'platform' | string;
    diagnostics?: {
        inference_enabled?: boolean; rules_loaded?: number | null; rules_usable?: number | null;
        rules_declared?: number | null; rules_executable?: number | null;
        rule_states?: Record<string, number> | null;
        request_id: string; reason?: string | null; graph_generation?: string | null;
        status: 'running' | 'stopped' | 'failed' | 'complete' | 'partial' | 'fallback';
        elapsed_ms: number; tool_ms: number; source_count: number;
    };
    state?: 'running' | 'done' | 'retry' | 'error' | 'partial';
    tool?: string;
    rows?: string[];
    elapsed_ms?: number;
    stage: string;
    what: string;
    count: number;
    refs: number[];
    sample: string;
}

export type QaQuality = 'complete' | 'partial' | 'fallback' | 'failed' | 'stopped';

export interface QaDonePayload {
    quality?: QaQuality;
    failed?: boolean;
    answer: string;
    confidence: number;
    reasoning_path: string[];
    retrieval_trace?: QaTraceStep[];
    model: string | null;
    latency_ms: number;
    history_id: number;
    conversation_id?: string;
    result?: TopologyContract | null;
}

export interface QaHistoryItem {
    quality?: QaQuality;
    id: number;
    question: string;
    answer: string;
    sources: QaSource[];
    retrieval_trace?: QaTraceStep[];
    model: string | null;
    latency_ms: number;
    confidence: number | null;
    /** ok / repaired / failed / stopped（R45：用户中途停止生成也会留痕） */
    status?: string | null;
    result?: TopologyContract | null;
    /** 保存该轮回答时的图谱快照与当前快照；不同表示历史版本 */
    snapshot_id?: string | null;
    current_snapshot_id?: string | null;
    is_historical?: boolean;
    /** 结构化问答整包结果（步骤 / SQL / 结果表）：回看时按结构化答案卡渲染（R46） */
    structured?: QaAnswer | null;
    created_at: string | null;
}

// ───────────────────────── 鉴权头（含单次刷新）

async function authHeaders(): Promise<HeadersInit> {
    const token = localStorage.getItem('access_token');
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    if (token) headers.Authorization = `Bearer ${token}`;
    return headers;
}

// ───────────────────────── SSE 流式问答（07 §4：token → sources → done）

export interface AskStreamHandlers {
    onMeta?: (meta: { source_count: number }) => void;
    onTrace?: (trace: QaTraceStep[]) => void;
    onToken: (delta: string) => void;
    onSources?: (sources: QaSource[]) => void;
    onDone?: (payload: QaDonePayload) => void;
    onError?: (message: string) => void;
}

export interface AskOptions {
    ops_view?: boolean;
    top_k?: number;
    use_graph?: boolean;
    use_inferred?: boolean;
    include_candidates?: boolean;
    /** 兼容旧参数；未传时由服务端 QA_DEFAULT_MODE（缺省 agent）决定 */
    graph_agent?: boolean;
    /** 显式执行策略，优先于 graph_agent */
    qa_mode?: 'grounded' | 'agent';
    knowledge_domain?: string | null;
    conversation_id?: string | null;
    model_config_id?: number | null;
    signal?: AbortSignal;
}

export async function askQuestionStream(
    projectId: number,
    question: string,
    handlers: AskStreamHandlers,
    options?: AskOptions,
    retried = false,
): Promise<void> {
    const resp = await fetch(`${API_BASE_URL}/api/projects/${projectId}/qa`, {
        method: 'POST',
        headers: await authHeaders(),
        body: JSON.stringify({
            question,
            stream: true,
            ...(options?.ops_view ? { ops_view: true } : {}),
            top_k: options?.top_k ?? 12,
            use_graph: options?.use_graph ?? true,
            use_inferred: options?.use_inferred ?? true,
            include_candidates: options?.include_candidates ?? true,
            ...(options?.graph_agent !== undefined ? { graph_agent: options.graph_agent } : {}),
            ...(options?.qa_mode ? { qa_mode: options.qa_mode } : {}),
            ...(options?.knowledge_domain ? { knowledge_domain: options.knowledge_domain } : {}),
            ...(options?.conversation_id ? { conversation_id: options.conversation_id } : {}),
            ...(options?.model_config_id ? { model_config_id: options.model_config_id } : {}),
        }),
        signal: options?.signal,
    });

    if (resp.status === 401) {
        // 只重试一次：避免「刷新成功但接口仍 401」时无限递归重发
        if (retried) {
            forceLogout();
            return;
        }
        const outcome = await refreshSessionOnce();
        if (outcome.ok) {
            return askQuestionStream(projectId, question, handlers, options, true);
        }
        if (outcome.failure === 'expired') forceLogout();
        else handlers.onError?.('网络连接失败，请检查网络后重试');
        return;
    }
    if (resp.status === 403) {
        handlers.onError?.('未开通问答模块或无该项目访问权限');
        return;
    }
    if (!resp.ok || !resp.body) {
        let detail = `HTTP ${resp.status}`;
        try {
            const err = await resp.json();
            detail = err?.error?.message || err?.detail || detail;
        } catch { /* 保留 HTTP 状态码 */ }
        handlers.onError?.(detail);
        return;
    }

    // 解析 text/event-stream：事件以空行分隔，行格式 `event: <name>` / `data: <json>`
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const blocks = buffer.split('\n\n');
        buffer = blocks.pop() ?? '';
        for (const block of blocks) {
            const parsed = parseSseBlock(block);
            if (!parsed) continue;
            const { event, data } = parsed;
            if (event === 'token') handlers.onToken(data.delta ?? '');
            else if (event === 'meta') handlers.onMeta?.(data);
            else if (event === 'sources') handlers.onSources?.(data.sources ?? []);
            else if (event === 'trace') handlers.onTrace?.(data);
            else if (event === 'done') handlers.onDone?.(data);
            else if (event === 'error') handlers.onError?.(data.message ?? '问答服务异常');
        }
    }
}

function parseSseBlock(block: string): { event: string; data: any } | null {
    let event = '';
    let dataRaw = '';
    for (const line of block.split('\n')) {
        if (line.startsWith('event: ')) event = line.slice(7).trim();
        else if (line.startsWith('data: ')) dataRaw += line.slice(6);
        else if (line.startsWith('data:')) dataRaw += line.slice(5);
    }
    if (!event) return null;
    try {
        return { event, data: JSON.parse(dataRaw) };
    } catch {
        return { event, data: {} };
    }
}

// ───────────────────────── 历史 / 溯源详情（非流式走 axios 拦截器）

import apiClient from './client';

export async function getQaHistory(projectId: number, limit = 20): Promise<QaHistoryItem[]> {
    const resp = await apiClient.get(`/api/projects/${projectId}/qa/history`, { params: { limit } });
    return resp.data.items ?? [];
}

export async function askQuestionJson(
    projectId: number,
    question: string,
    options?: AskOptions,
): Promise<{ answer: string; sources: QaSource[]; confidence: number; reasoning_path: string[]; model: string | null; latency_ms: number; history_id: number }> {
    const resp = await apiClient.post(`/api/projects/${projectId}/qa`, {
        question,
        stream: false,
        top_k: options?.top_k ?? 12,
        use_graph: options?.use_graph ?? true,
        use_inferred: options?.use_inferred ?? true,
        include_candidates: options?.include_candidates ?? true,
        ...(options?.graph_agent !== undefined ? { graph_agent: options.graph_agent } : {}),
        ...(options?.qa_mode ? { qa_mode: options.qa_mode } : {}),
        ...(options?.knowledge_domain ? { knowledge_domain: options.knowledge_domain } : {}),
        model_config_id: options?.model_config_id,
        conversation_id: options?.conversation_id,
        ops_view: options?.ops_view,
    }, { timeout: 0, signal: options?.signal });
    return resp.data;
}

export interface QaSourceDetail {
    id: number;
    question: string;
    answer: string;
    sources: QaSource[];
    created_at: string | null;
}

export async function getQaSourceDetail(projectId: number, refId: number): Promise<QaSourceDetail> {
    const resp = await apiClient.get(`/api/projects/${projectId}/qa/sources/${refId}`);
    return resp.data;
}

// ───────────────────────── 对话分组与模型选择（R8：QA 独立页面）

export interface QaConversationItem {
    id: string;
    title: string;
    message_count: number;
    first_time: string | null;
    last_time: string | null;
    last_answer: string;
}

export interface QaConversationDetail {
    id: string;
    title: string;
    messages: QaHistoryItem[];
}

export interface QaModelItem {
    id: number;
    name: string;
    provider: string;
    model_name: string;
    scope: 'global' | 'project';
    is_default: boolean;
}

export async function listQaConversations(projectId: number, limit = 50, ops = false): Promise<QaConversationItem[]> {
    const resp = await apiClient.get(`/api/projects/${projectId}/qa/conversations`, { params: { limit, ops_view: ops } });
    return resp.data.items ?? [];
}

export async function getQaConversation(projectId: number, conversationId: string, ops = false): Promise<QaConversationDetail> {
    const resp = await apiClient.get(`/api/projects/${projectId}/qa/conversations/${conversationId}`, { params: { ops_view: ops } });
    return resp.data;
}

export async function deleteQaConversation(projectId: number, conversationId: string, ops = false): Promise<void> {
    await apiClient.delete(`/api/projects/${projectId}/qa/conversations/${conversationId}`, { params: { ops_view: ops } });
}

/**
 * 记录一条由其它链路算出的问答轮次（2026-12-11）。
 *
 * 结构化数据本体问答不经过 /qa 的 SSE，答案原本只落 data_query_history，
 * 左侧「历史问答」读的是 QaHistory，于是问完就看不到（用户反馈）。
 * 这里补一个显式落库入口；同一 conversation_id 的多轮仍归一个会话。
 */
export async function recordQaTurn(
    projectId: number,
    body: {
        ops_view?: boolean;
        question: string;
        answer?: string | null;
        conversation_id?: string;
        sources?: Partial<QaSource>[];
        model?: string | null;
        latency_ms?: number | null;
        kind?: string;
        /** ok：正常完成；stopped：用户中途停止生成（会话照样落库） */
        status?: 'ok' | 'stopped';
        /** 结构化链路的结果（步骤 / SQL / 结果表），回看时用来还原答案卡 */
        structured?: QaAnswer | null;
    },
): Promise<{ history_id: number; conversation_id: string }> {
    const resp = await apiClient.post(`/api/projects/${projectId}/qa/turns`, body);
    return resp.data;
}

export async function listQaModels(projectId: number): Promise<QaModelItem[]> {
    const resp = await apiClient.get(`/api/projects/${projectId}/qa/models`);
    return resp.data.items ?? [];
}
