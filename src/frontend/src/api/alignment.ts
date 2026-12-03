/**
 * R27（qOntology 对齐）：抽取期 issues / 映射模板 / 列级数据规则。
 * 对应后端 app/api/alignment.py。
 */
import apiClient from './client';

// ── issues ──

export interface PipelineIssueRow {
    id: number;
    task_id: string | null;
    stage: string | null;
    code: string;
    severity: 'info' | 'warning' | 'error';
    target: Record<string, any> | null;
    detail: string | null;
    evidence: Record<string, any> | null;
    created_at: string | null;
}

export const issuesApi = {
    list: async (projectId: number, params?: {
        severity?: string; stage?: string; code?: string; limit?: number; offset?: number;
    }): Promise<{ items: PipelineIssueRow[]; total: number }> => {
        const response = await apiClient.get(`/api/projects/${projectId}/issues`, { params });
        return response.data;
    },
};

// ── 映射模板 ──

export interface MappingTemplateRow {
    id: number;
    scope: 'global' | 'domain' | 'project';
    project_id: number | null;
    domain_id: number | null;
    signature: string;
    subject_class: string;
    key_column: string | null;
    columns: { column: string; kind: string; predicate?: string; target_class?: string; attribute_name?: string }[];
    status: 'active' | 'candidate' | 'disabled';
    source: 'llm' | 'manual';
    hit_count: number;
    fingerprint: { column_count?: number; sample_tokens?: string[] } | null;
    last_used_at: string | null;
    created_at: string | null;
}

export const mappingTemplatesApi = {
    list: async (projectId: number): Promise<{ items: MappingTemplateRow[] }> => {
        const response = await apiClient.get(`/api/projects/${projectId}/mapping-templates`);
        return response.data;
    },
    setStatus: async (projectId: number, templateId: number,
                       status: 'active' | 'candidate' | 'disabled') => {
        const response = await apiClient.patch(
            `/api/projects/${projectId}/mapping-templates/${templateId}`, { status });
        return response.data;
    },
    remove: async (projectId: number, templateId: number) => {
        const response = await apiClient.delete(
            `/api/projects/${projectId}/mapping-templates/${templateId}`);
        return response.data;
    },
};

// ── 列级数据规则 ──

export interface DataRuleRow {
    id: number;
    rule_type: 'REQUIRED' | 'ENUM' | 'RANGE' | 'FORMAT';
    target_class: string | null;
    target_column: string;
    operator: string | null;
    value: string | null;
    level: 'INFO' | 'WARNING' | 'ERROR';
    failure_message: string | null;
    status: 'candidate' | 'active' | 'disabled';
    source: 'column_profile' | 'llm' | 'manual';
    violation_count: number;
    evidence: Record<string, any> | null;
    last_evaluated_at: string | null;
    created_at: string | null;
}

export const dataRulesApi = {
    list: async (projectId: number): Promise<{ items: DataRuleRow[] }> => {
        const response = await apiClient.get(`/api/projects/${projectId}/data-rules`);
        return response.data;
    },
    setStatus: async (projectId: number, ruleId: number,
                       status: 'active' | 'candidate' | 'disabled') => {
        const response = await apiClient.patch(
            `/api/projects/${projectId}/data-rules/${ruleId}`, { status });
        return response.data;
    },
};

export const ISSUE_CODE_LABELS: Record<string, string> = {
    missing_evidence: '缺证据',
    evidence_unlocatable: '证据无法定位',
    orphan_relation: '孤立关系',
    prop_type_mismatch: '属性类型不符',
    prop_enum_mismatch: '枚举值越界',
    prop_required_missing: '必填缺失',
    dangling_domain: 'domain 悬空',
    dangling_range: 'range 悬空',
    dangling_parent: '父类悬空',
    duplicate_class: '类名重复',
    unmapped_column: '列未映射',
    unmapped_signature: '表无映射',
    template_conflict: '模板冲突',
    data_rule_violation: '列规则违例',
    unknown_class: '未知类',
    unknown_predicate: '未知谓词',
    domain_range_mismatch: 'domain/range 不符',
    low_confidence: '低置信',
    empty_class_label: '空类名',
};

export const issueCodeLabel = (code: string) => ISSUE_CODE_LABELS[code] || code;
