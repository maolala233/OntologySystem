/**
 * M3-6 审核/版本/发布 API（03 §10-§12）——审核工作台与时间轴 Tab 数据源。
 */
import apiClient, { sharedGet } from './client';

// ── 审核 ──

export type ReviewItemType =
    | 'entity_merge' | 'new_class' | 'new_predicate' | 'low_confidence_entity' | 'low_confidence_relation'
    | 'conflict_value' | 'conflict_type' | 'conflict_relationship' | 'missing_evidence'
    | 'conflict_axiom' | 'axiom_suggestion' | 'schema_match_suggestion' | 'cq_suggestion'
    | 'mapping_issue' | 'schema_change';
export type ReviewPriority = 'low' | 'medium' | 'high' | 'critical';
export type ReviewStatus = 'pending' | 'claimed' | 'approved' | 'rejected' | 'edited';

export interface ReviewItem {
    id: number;
    project_id: number;
    /** 所隶属项目名称（列表/详情返回；项目已删除时为 null，展示处回退 #id） */
    project_name?: string | null;
    item_type: ReviewItemType;
    status: ReviewStatus;
    priority: ReviewPriority;
    reason: string | null;
    payload: Record<string, any>;
    suggested_action: Record<string, any> | null;
    assigned_to: number | null;
    decided_by: number | null;
    decided_at: string | null;
    result_ref: Record<string, any> | null;
    created_at: string | null;
}

export const reviewsApi = {
    listByProject: async (projectId: number, filters?: {
        auto_only?: boolean;
        status?: string; type?: string; priority?: string;
        limit?: number; offset?: number;
    }): Promise<{ items: ReviewItem[]; total: number; limit?: number; offset?: number }> => {
        const response = await apiClient.get(`/api/projects/${projectId}/reviews`, { params: filters || {} });
        return response.data;
    },

    detail: async (reviewId: number): Promise<ReviewItem> => {
        const response = await apiClient.get(`/api/reviews/${reviewId}`);
        return response.data;
    },

    claim: async (reviewId: number): Promise<{ id: number; status: string }> => {
        const response = await apiClient.post(`/api/reviews/${reviewId}/claim`);
        return response.data;
    },

    decide: async (reviewId: number, body: {
        action: 'approve' | 'reject' | 'edit';
        edited_payload?: Record<string, any>;
        note?: string;
    }): Promise<{ id: number; status: string; effect: Record<string, any> }> => {
        const response = await apiClient.post(`/api/reviews/${reviewId}/decide`, body);
        return response.data;
    },

    batchDecide: async (projectId: number, ids: number[], action: 'approve' | 'reject' | 'edit', note?: string) => {
        const response = await apiClient.post(`/api/projects/${projectId}/reviews/batch-decide`,
            { ids, action, note });
        return response.data;
    },
};

// ── 版本/时间轴 ──

export interface VersionRow {
    id: number;
    version_no: number;
    label: string | null;
    kind: 'schema' | 'full' | 'publication' | 'rollback';
    stats: Record<string, any> | null;
    checksum: string;
    parent_version_id: number | null;
    created_by: number;
    description: string | null;
    created_at: string | null;
    is_current: boolean;
}

export interface InstanceBrief { id: string; label: string; class_label: string | null }
export interface InstanceModified extends InstanceBrief {
    class_from: string | null;
    class_to: string | null;
    props_added: string[];
    props_removed: string[];
    props_changed: { key: string; from: any; to: any }[];
}
export interface RelationRow {
    subject: string; subject_label: string; subject_class: string;
    predicate: string;
    object: string; object_label: string; object_class: string;
}
/** 类字段级变化（versioning.diff_graphs）：属性增删/类型变化/父类调整/定义调整 */
export interface ClassModified {
    label: string;
    from: string; to: string;
    props_added?: { name: string; data_type: string }[];
    props_removed?: { name: string; data_type: string }[];
    props_changed?: { name: string; from: string; to: string }[];
    parent_from?: string | null; parent_to?: string | null;
    definition_changed?: boolean;
}
export interface DiffResult {
    classes: { added: string[]; removed: string[]; modified: ClassModified[] };
    properties: { added: string[]; removed: string[]; modified: { label: string; from: string; to: string }[] };
    instances: { added: InstanceBrief[]; removed: InstanceBrief[]; modified: InstanceModified[] };
    relations: { added: RelationRow[]; removed: RelationRow[]; modified: any[] };
}

export const versionsApi = {
    list: (projectId: number): Promise<{ items: VersionRow[]; total: number; current_version_id: number | null }> =>
        sharedGet<{ items: VersionRow[]; total: number; current_version_id: number | null }>(
            `/api/projects/${projectId}/versions`,
        ),

    diff: async (projectId: number, a: number, b: number): Promise<DiffResult> => {
        const response = await apiClient.get(`/api/projects/${projectId}/versions/${a}/diff/${b}`);
        return response.data;
    },

    snapshotUrl: async (projectId: number, vid: number): Promise<{ url: string; checksum: string }> => {
        const response = await apiClient.get(`/api/projects/${projectId}/versions/${vid}/snapshot`);
        return response.data;
    },

    restore: async (projectId: number, vid: number): Promise<{
        restored_from: number; new_version_no: number; pre_rollback_key: string;
    }> => {
        const response = await apiClient.post(`/api/projects/${projectId}/versions/${vid}/restore`, {});
        return response.data;
    },

    /** 手动打版（框架复用：把调整后的框架存为可回滚/可选用的快照） */
    create: async (projectId: number, body?: { label?: string; description?: string; kind?: 'schema' | 'full' }): Promise<VersionRow> => {
        const response = await apiClient.post(`/api/projects/${projectId}/versions`, body || {});
        return response.data;
    },

    timeline: async (projectId: number, options?: {
        entity_uri?: string; time_axis?: 'valid' | 'transaction' | 'both';
    }): Promise<{ events: Record<string, any>[]; time_axis: string }> => {
        const response = await apiClient.get(`/api/projects/${projectId}/timeline`, { params: options || {} });
        return response.data;
    },

    entityHistory: async (projectId: number, entityId: number) => {
        const response = await apiClient.get(`/api/projects/${projectId}/entities/${entityId}/history`);
        return response.data;
    },
};

// ── 发布/公共区 ──

export const publishApi = {
    publish: async (projectId: number, body?: { note?: string; label?: string; unacceptable_regressions?: boolean; domain_id?: number; domain_name?: string }) => {
        const response = await apiClient.post(`/api/projects/${projectId}/publish`, body || {});
        return response.data as {
            publication_id: number; version_no: number; status: string; warnings: string[];
        };
    },

    unpublish: async (projectId: number) => {
        const response = await apiClient.post(`/api/projects/${projectId}/unpublish`, {});
        return response.data;
    },

    assets: async (): Promise<{ groups: { domain: string; items: any[] }[]; total: number }> => {
        const response = await apiClient.get('/api/assets');
        return response.data;
    },

    assetDetail: async (projectId: number) => {
        const response = await apiClient.get(`/api/assets/${projectId}`);
        return response.data;
    },
};

// ── 本体健康记分卡（O2-F7，口径见 docs/design/09 §3） ──

export interface ScorecardTrendPoint {
    month: string;
    approved: number;
    rejected: number;
    pass_rate: number | null;
}

export interface Scorecard {
    consistency_violations: number;
    cycles: number;
    dangling_refs: number;
    dangling_domain_range: string[];
    naming_consistency: number;
    naming_bad: string[];
    evidence_closure_rate: number;
    evidence_dangling: string[];
    evidence_missing_count: number;
    instance_coverage: number;
    /** 数据落地覆盖率：可实例化类（表格主体类∪已有实例类）中有实例的占比 */
    data_coverage?: number;
    table_subject_count?: number;
    orphan_classes: string[];
    orphan_count: number;
    schema_checks: { passed: boolean; error_count: number; warning_count: number };
    review_trend: ScorecardTrendPoint[];
    pending_reviews: number;
    class_count: number;
    instance_count: number;
    // R27（qOntology 对齐）：抽取期 issues / 列规则 / 目标覆盖
    issues_total?: number;
    issues_by_severity?: Record<string, number>;
    issues_by_code?: Record<string, number>;
    evidence_gap?: number;
    unmapped_columns?: number;
    orphan_relations?: number;
    data_rules_total?: number;
    data_rule_violations?: number;
    cq_total?: number;
    cq_covered?: number;
    cq_coverage_rate?: number;
    archived_count?: number;
    /** 构建期 AI 对建议级警告的处理记录（高风险动作需复核） */
    warning_repairs?: Array<{
        action: 'set_parent' | 'merge_alias' | 'remove_parent' | 'keep' | string;
        label?: string;
        parent?: string;
        into?: string;
        risk?: 'low' | 'medium' | 'high' | string;
        confidence?: number;
        reason?: string;
        applied?: boolean;
        skipped_reason?: string;
        at?: string;
    }>;
    /** qOntology 风格质量验证（2026-11-30） */
    validation?: {
        overall_score: number;
        rating: string;
        items_total: number;
        items_passed: number;
        pass_rate: number;
        target_coverage_rate: number;
        issues_severe: number;
        issues_moderate: number;
        issues_minor: number;
        panels: Array<{
            key: 'structure' | 'target' | 'constraint' | string;
            label: string;
            score: number;
            checked: number;
            problems: number;
            failed_rules?: string[];
            items?: Array<{ name: string; passed: boolean }>;
        }>;
    };
}

export const scorecardApi = {
    get: async (projectId: number): Promise<Scorecard> => {
        const response = await apiClient.get(`/api/projects/${projectId}/scorecard`);
        return response.data;
    },
};
