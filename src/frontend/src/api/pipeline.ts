/**
 * 一键构建管线 API（新手简化 2026-11）：run/status/cancel + 撤销（合并拆分）。
 * 公理撤销复用 reasoningApi.removeAxiom（api/reasoning.ts）。
 */
import apiClient, { sharedGet } from './client';
import { authAPI } from './auth';

export type PipelineStageKey = 'parse' | 'schema' | 'instances' | 'resolution'
    | 'conflicts' | 'selfcheck' | 'axioms' | 'adjudicate';

export interface BuildDecisions {
    total: number;
    models: number;
    legacy: boolean;
    items: {
        id: number; kind: string; subject: string; outcome: string; reason: string;
        actor: 'model' | 'rule'; model?: string; at?: string; stage?: string;
        details?: [string, string][];
    }[];
}

export interface PipelineStageState {
    same_type_predicates?: number;
    peak_rss_mb?: number;
    worker_peak_mb?: number;
    owl_check?: { batches?: number; batch_limit?: number; scope?: string; deferred?: number; checked?: number; closures?: number; cache_hits?: number; seconds?: number; incomplete?: boolean; skipped?: string; rejected?: number };
    report_write?: { state: 'running' | 'failed' | 'done'; seconds?: number };
    identity_summary?: {
        delta?: Record<string, { reused: number; inserted: number; updated: number; deleted: number }> | null;
        arrays_reused?: boolean; fusion_seconds?: number; write_seconds?: number;
        reviewed?: number; unreviewed?: number; stop_reason?: string; groups: number; merged_groups: number; different: number; pending: number; missing_evidence: number; model_decisions?: number};
    key: PipelineStageKey;
    label: string;
    status: 'pending' | 'running' | 'done' | 'skipped' | 'failed' | 'cancelled';
    detail: string;
    task_id: string | null;
    /** 阶段起止时间与耗时（UTC ISO / 秒）：后端 8c3f0ca 起下发，旧任务为空 */
    started_at?: string | null;
    finished_at?: string | null;
    duration_seconds?: number | null;
}

/** 阶段内子步骤（后端 build_sub_steps 摊平百分比区间得到） */
export interface PipelineSubStep {
    key: string;
    label: string;
    state: 'pending' | 'running' | 'done' | 'skipped' | 'failed' | 'cancelled';
    percent: number;
    /** 该小步完成后的结果摘要（如 "12 个对象 / 8 种关系"） */
    result?: string;
    /** 是否有可点开的中间产物明细（读资料/保存数据这类没有） */
    detail_available?: boolean;
}

export interface PipelineReviewScope {
    pending_by_priority: Record<string, number>;
    pending_total: number;
    need_human: number;
    auto_handled: number;
    baseline_id?: number | null;
    task_id?: string | null;
}

export interface PipelineReviews extends PipelineReviewScope {
    scope?: 'project';
    project?: PipelineReviewScope;
    current?: PipelineReviewScope | null;
    review_baseline_id?: number | null;
    task_id?: string | null;
}

export type BuildDepth = 'fast' | 'standard' | 'deep';

export const DEPTH_OPTIONS = [
    { value: 'fast', label: '快速（结构自检 1 轮，跳过公理扫描）' },
    { value: 'standard', label: '标准（结构自检 2 轮，含公理扫描）' },
    { value: 'deep', label: '深度（结构自检 3 轮，含公理扫描，最慢）' },
] as const;

export interface PipelineStatus {
    status: 'idle' | 'running' | 'queued' | 'scheduled' | 'cancelling' | 'completed' | 'failed' | 'cancelled';
    task_id: string | null;
    stage?: string;
    percent?: number;
    message?: string;
    stages: PipelineStageState[];
    reviews: PipelineReviews;
    scheduled_at?: string;
    stats?: Record<string, any>;
    /** SSE 注入的当前阶段子任务帧：切片级进度 + 阶段内子步骤（steps，2026-11-16） */
    sub?: {
        stage?: string;
        percent?: number;
        message?: string;
        status?: string;
        stats?: Record<string, any>;
        steps?: PipelineSubStep[];
    };
    /**
     * 各阶段子步骤回放（后端 2026-11-17 方案 A）：status 一次性把每个阶段的
     * 子进度键读出来下发。定时构建晚进入 / 刷新 / 换浏览器时，前端缓存里
     * 没有早期阶段在线收到过的帧，靠这份回放补上。
     */
    stage_subs?: Record<string, {
        percent?: number | null;
        status?: string;
        message?: string;
        steps: PipelineSubStep[];
    }>;
}

export interface ClassSummary {
    label: string;
    definition: string;
    aliases: string[];
    parents: string[];
    /** 类目属性（结构化抽取：表格列名=属性名） */
    properties?: Array<{ name: string; data_type: string; description: string }>;
}

export interface ClassRelation {
    predicate: string;
    domain: string | null;
    range: string | null;
    functional: boolean;
    transitive: boolean;
    symmetric: boolean;
    inverse_of: string | null;
}

export interface InstanceItem {
    id: number;
    label: string;
    class_label: string;
    props: Record<string, any>;
}

export interface InstanceRelation {
    subject_id: number;
    object_id: number;
    predicate: string;
    subject_label: string;
    object_label: string;
}

/** 公理申报留痕：从哪来（document/statistical/derived/schema/manual）+ 依据什么 */
export interface AxiomItem {
    key: string;
    kind: string;
    origin?: string;
    evidence?: Record<string, any>;
    summary?: string;
    derived_from?: string[];
    declared_at?: string;
    predicate?: string;
    predicates?: string[];
    classes?: string[];
    value?: string;
    min?: number | null;
    max?: number | null;
    [k: string]: any;
}

export interface BuildSummary {
    path_acceptance?: { total: number; passed: number };
    schema: {
        classes_total: number;
        archived_total?: number;
        quality?: Record<string, any> | null;
        object_properties_total: number;
        datatype_properties_total: number;
        classes: ClassSummary[];
        class_relations: ClassRelation[];
    };
    instances: {
        total: number;
        by_class: Record<string, number>;
        items: InstanceItem[];
    };
    instance_relations: InstanceRelation[];
    relations_total: number;
    /** 关系口径拆分：relation_types=TBox 关系类型；fact_relations=业务事实关系；
     * total_edges=含 instance_of/subclass_of/类间关系的全部边。 */
    relation_stats?: {
        relation_types: number;
        fact_relations: number;
        tbox_relation_edges: number;
        object_property_edges: number;
        type_edges: number;
        hierarchy_edges: number;
        total_edges: number;
    };
    /** 解析质量报告（构建结果页展示） */
    automation?: {
        fusion: { rule_samples?: {label: string; keys: string[]; scope: string[]; examples: number}[];
            learned?: number; resumed_groups?: number; parallel_limit?: number; parallel_peak?: number; avg_seconds?: number; calls?: number; groups?: number; pending?: number; reused_groups?: number; policy_groups?: number; screened_groups?: number; choice_groups?: number; reviewed?: number;
            stop_reason?: string; continuations?: number; merged?: number;
            recovered?: { document_id: number; offset: number; nodes: number; edges: number }[] };
        semantic: { structure?: {
            parallel_peak?: number; eligible: number; evaluated: number; proposed: number; approved: number; enabled: number;
            failed: number; unavailable?: boolean; storage_error?: boolean;
            examples: { name: string; path: string[]; roles?: string[]; shared?: boolean; conclusion: string; count: number; review: string }[];
            rejected: { id?: number; reason: string }[];
        }; scanned?: number; compiled?: number; calls?: number; failed?: number; unavailable?: boolean };
        shadow: { checked?: number; ok?: boolean; reason?: string };
    };
    parse_quality?: {
        total: number;
        grades: Record<string, number>;
        high_count: number;
        medium_count: number;
        low_count: number;
        table_lines: number;
        empty_chunks: number;
        documents: Array<{
            document_id: number; filename: string; parse_status: string;
            backend?: string | null; grade: string; chars: number; lines: number;
            chunks: number; table_lines: number; heading_lines: number;
            incomplete_records?: number; incomplete_offsets?: number[]; incomplete_locations?: string[];
            empty_chunks: number; cjk_ratio?: number | null;
            avg_chunk_chars?: number | null;
        }>;
    };
    axioms: { effective?: EffectiveRule[]; round?: { processed: number; approved: number; unconfirmed: number; observed: number; rejected: number } | null; total: number; pending?: number; observations?: number; items: AxiomItem[] };
    reviews: PipelineReviews;
    checks: { passed: boolean; error_count: number; warning_count: number; issues: Array<Record<string, any>> };
    pipeline: {
        task_id: string | null; status: string; message: string;
        depth?: string; selfcheck?: Record<string, any>; stages?: PipelineStageState[];
    } | null;
    is_published: boolean;
    /** 已发布版本号（2026-11-19）：build/summary 直接下发，省掉一次 /versions；未发布为 null */
    published_version_no?: number | null;
    // ── R27（qOntology 对齐）：抽取期 issues / 模板 / 列规则 / 目标覆盖 ──
    issues_summary?: {
        total?: number;
        by_severity?: Record<string, number>;
        by_code?: Record<string, number>;
    };
    mapping_template_hits?: number;
    structure_map_calls?: number;
    mapping_templates?: { created?: number; activated?: number; skipped?: number };
    data_rules?: number;
    cq_coverage?: {
        total_cq?: number;
        covered_cq?: number;
        coverage_rate?: number;
        class_linked?: number;
        class_total?: number;
        uncovered_cq?: number;
    };
    /** R28：骨架锁定 + 最近一次增量演化 */
    schema_locked?: boolean;
    evolution?: {
        at?: string;
        changed_doc_ids?: number[];
        deleted_doc_ids?: number[];
        added?: { classes?: string[]; relations?: string[]; properties?: string[] };
        kept?: { classes?: number; relations?: number };
        conflicts?: Array<Record<string, any>>;
        removal_candidates?: Array<Record<string, any>>;
    } | null;
    /** R29：当前项目应用的骨架资产快照（null = AI 自动抽取） */
    skeleton?: {
        id: number;
        name: string;
        applied_at: number;
        class_count: number;
        relation_count: number;
        property_count: number;
        usage_count: number;
        stale: boolean;
        exists: boolean;
        asset_updated_at?: string | null;
    } | null;
}

/** R30：AI 处理记录（构建后可见，非专家模式） */
export interface AiActionItem {
    id: number;
    kind: 'merge' | 'schema' | 'rule' | 'conflict' | string;
    lane: 'high' | 'normal';
    title: string;
    detail: string;
    impact: string;
    /** 归属的业务小步（用于点小步看明细） */
    step_key?: string | null;
    status: string;
    at: string | null;
    auto_rule?: string | null;
    /** 聚合卡片包含的底层条目数（如一次删除 10 个失效元素） */
    count?: number;
}

export interface AiActionsPayload {
    summary: {
        total: number;
        high_impact: number;
        by_kind: Record<string, number>;
        labels?: Record<string, string>;
        closed_alerts: number;
    };
    items: AiActionItem[];
}

export interface StepDetailItem {
    title: string;
    detail?: string;
    /** 结论徽标：新增 / 调整 / 保留 / 已处理 … */
    badge?: string;
    /** 分组标题（属性 / 列 / 提到该实例的资料 …） */
    section?: string;
    /** 结构化明细（对象属性、数据表列、跨资料提及） */
    table?: { columns: string[]; rows: string[][] };
}

export interface StepDetails {
    notice?: string | null;
    title: string;
    total: number;
    items: StepDetailItem[];
    truncated?: boolean;
}

export const pipelineApi = {
    report: async (projectId: number): Promise<{ markdown: string | null; generated_at: string | null }> => {
        const response = await apiClient.get(`/api/projects/${projectId}/pipeline/report`);
        return response.data;
    },
    /** 发起一键管线（幂等：进行中返回其 task_id，already_running=true）
     *  options.depth: fast|standard|deep；options.schedule_at: ISO 未来时间=定时构建；options.restart: 重头开始 */
    run: async (projectId: number, options?: Record<string, any>): Promise<{
        mode: string; task_id: string | null; already_running?: boolean;
        already_scheduled?: boolean; scheduled_at?: string; error?: string;
    }> => {
        const response = await apiClient.post(`/api/projects/${projectId}/pipeline/run`,
            options ? { options } : {});
        return response.data;
    },

    /** R30 停止后续跑（2026-12-02 用户反馈）：run 撞到「停止中(cancelling)」时，
     * 旧任务仍持锁，直接返回 already_running，前端会误以为已经重新构建。
     * 这里等旧任务落终态后再自动发起一次；onWait 用于 UI 提示。
     * 旧任务正常 running（非停止中）时不打扰，原样返回 already_running。 */
    runWhenIdle: async (projectId: number, options?: Record<string, any>,
                        onWait?: () => void): Promise<{
        mode: string; task_id: string | null; already_running?: boolean;
        already_scheduled?: boolean; scheduled_at?: string; error?: string;
        queued_after_stop?: boolean;
    }> => {
        const first = await pipelineApi.run(projectId, options);
        if (!first?.already_running) return first;
        const tid = first.task_id || undefined;
        let st: PipelineStatus | null = null;
        try {
            st = await pipelineApi.status(projectId, tid, { lean: true });
        } catch {
            return first;
        }
        if (st?.status !== 'cancelling') return first;
        onWait?.();
        for (let i = 0; i < 45; i += 1) { // 最多等 90s（后端取消兜底 60s）
            await new Promise((resolve) => setTimeout(resolve, 2000));
            try {
                st = await pipelineApi.status(projectId, tid, { lean: true });
            } catch {
                continue;
            }
            if (['cancelled', 'stopped', 'failed', 'completed', 'idle'].includes(st?.status || '')) {
                const rerun = await pipelineApi.run(projectId, options);
                return { ...rerun, queued_after_stop: true };
            }
        }
        return first;
    },

    /** 管线进度聚合（stages 实时计数 + 审核统计）；taskId 缺省读项目当前管线。
     *  opts.lean：不返回 stats（详情页只用阶段/子进度，SSE 帧里才有它的需要） */
    status: (projectId: number, taskId?: string, opts?: { lean?: boolean }): Promise<PipelineStatus> =>
        sharedGet<PipelineStatus>(`/api/projects/${projectId}/pipeline/status`, {
            params: {
                ...(taskId ? { task_id: taskId } : {}),
                ...(opts?.lean ? { lean: true } : {}),
            },
        }),

    /** R30：指定小步的明细（点“检查了 104 个对象”看具体清单） */
    buildDetails: (projectId: number, stage: string, step: string,
                   limit = 200): Promise<StepDetails> =>
        sharedGet<StepDetails>(`/api/projects/${projectId}/build-details`, {
            params: { stage, step, limit },
        }),

    /** R30：AI 处理记录（构建结束后展示"做了什么"） */
    aiActions: (projectId: number, limit = 80): Promise<AiActionsPayload> =>
        sharedGet<AiActionsPayload>(`/api/projects/${projectId}/ai-actions`, {
            params: { limit },
        }),

    /** SSE 事件流 URL（一次性 ticket 鉴权，EventSource 不支持 header）。
     *  lastTask：运行锁过期后兜底展示历史终态；服务端以运行锁为准，新构建免重连。 */
    eventsUrl: async (projectId: number, lastTask?: string): Promise<string> => {
        const { ticket } = await authAPI.getSseTicket(`pipeline:${projectId}`);
        const base = apiClient.defaults.baseURL || '';
        const q = new URLSearchParams({ ticket });
        if (lastTask) q.set('last_task', lastTask);
        return `${base}/api/projects/${projectId}/pipeline/events?${q.toString()}`;
    },

    /** 取消：普通构建返回 stopping=true（进入「停止中」，等 worker 退出后才落 cancelled）；定时构建返回 kind=scheduled */
    decisions: async (projectId: number, taskId: string, stage: string, page: number): Promise<BuildDecisions> =>
        (await apiClient.get(`/api/projects/${projectId}/pipeline/decisions`, {
            params: { task_id: taskId, stage, page },
        })).data,

    cancel: async (projectId: number): Promise<{ cancelled: boolean; kind?: string; task_id?: string; stopping?: boolean }> => {
        const response = await apiClient.post(`/api/projects/${projectId}/pipeline/cancel`);
        return response.data;
    },

    /** 构建结果页数据源：骨架/实例/公理/审核四区 + 机检结论（零 LLM 调用）。
     *  opts.lean：类/实例/关系/公理明细置空，只留计数与机检结论（详情页用） */
    buildSummary: (projectId: number, opts?: { lean?: boolean }): Promise<BuildSummary> =>
        sharedGet<BuildSummary>(`/api/projects/${projectId}/pipeline/build/summary`, {
            params: opts?.lean ? { lean: true } : {},
        }),

    /** 撤销 AI 自动合并（resolution/split：被并成员拆回独立实体） */
    undoMerge: async (projectId: number, canonicalId: number, splitIds: number[]): Promise<void> => {
        await apiClient.post(`/api/projects/${projectId}/resolution/split`,
            { canonical_id: canonicalId, split_ids: splitIds });
    },
};

export interface EffectiveRule {
    id: string; name: string; group: string; basis: string; premises: string[]; conclusion: string;
}
