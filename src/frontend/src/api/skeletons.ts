/**
 * R29 骨架资产 API（非专家模式「骨架管理」）。
 * 骨架 = 可复用 TBox；项目应用后复制快照并锁定，构建跳过骨架提炼。
 */
import apiClient from './client';

export interface SkeletonSchema {
    classes: any[];
    object_properties: any[];
    datatype_properties: any[];
}

export interface SkeletonTemplate {
    id: number;
    name: string;
    description: string | null;
    class_count: number;
    relation_count: number;
    property_count: number;
    source: string | null;
    usage_count: number;
    created_at: string | null;
    updated_at: string | null;
    schema?: SkeletonSchema;
}

export interface ProjectSkeletonMeta {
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
}

export const skeletonsApi = {
    list: async (): Promise<{ items: SkeletonTemplate[] }> => {
        const r = await apiClient.get('/api/skeletons');
        return r.data;
    },
    get: async (id: number): Promise<SkeletonTemplate> => {
        const r = await apiClient.get(`/api/skeletons/${id}`);
        return r.data;
    },
    create: async (body: {
        name: string; description?: string; schema?: SkeletonSchema; content?: string;
    }): Promise<SkeletonTemplate> => {
        const r = await apiClient.post('/api/skeletons', body, { timeout: 120_000 });
        return r.data;
    },
    importFile: async (file: File, options?: { name?: string; description?: string }): Promise<SkeletonTemplate> => {
        const fd = new FormData();
        fd.append('file', file);
        if (options?.name) fd.append('name', options.name);
        if (options?.description) fd.append('description', options.description);
        const r = await apiClient.post('/api/skeletons/import-file', fd,
            { headers: { 'Content-Type': 'multipart/form-data' }, timeout: 120_000 });
        return r.data;
    },
    /** 骨架模板（带示例）：JSON 对象 / Excel 文件流 */
    templateJson: async (): Promise<any> => {
        const r = await apiClient.get('/api/skeletons/template/json');
        return r.data;
    },
    templateXlsx: async (): Promise<Blob> => {
        const r = await apiClient.get('/api/skeletons/template/xlsx', { responseType: 'blob' });
        return r.data as Blob;
    },
    update: async (id: number, body: {
        name?: string; description?: string; schema?: SkeletonSchema; content?: string;
    }): Promise<SkeletonTemplate> => {
        const r = await apiClient.put(`/api/skeletons/${id}`, body, { timeout: 120_000 });
        return r.data;
    },
    duplicate: async (id: number, name?: string): Promise<SkeletonTemplate> => {
        const r = await apiClient.post(`/api/skeletons/${id}/duplicate`, { name });
        return r.data;
    },
    remove: async (id: number, force = false): Promise<{ deleted: boolean; detached_projects: number }> => {
        const r = await apiClient.delete(`/api/skeletons/${id}`, { params: { force } });
        return r.data;
    },
};

export const projectSkeletonApi = {
    status: async (projectId: number): Promise<{
        skeleton: ProjectSkeletonMeta | null; schema_locked: boolean;
    }> => {
        const r = await apiClient.get(`/api/projects/${projectId}/skeleton`);
        return r.data;
    },
    apply: async (projectId: number, skeletonId: number, options?: {
        rebuild_instances?: boolean; lock?: boolean;
    }): Promise<any> => {
        const r = await apiClient.post(`/api/projects/${projectId}/skeleton/apply`, {
            skeleton_id: skeletonId,
            rebuild_instances: options?.rebuild_instances ?? true,
            lock: options?.lock ?? true,
        });
        return r.data;
    },
    clear: async (projectId: number, clearInstances = true): Promise<any> => {
        const r = await apiClient.delete(`/api/projects/${projectId}/skeleton`, {
            params: { clear_instances: clearInstances },
        });
        return r.data;
    },
    saveAs: async (projectId: number, name: string): Promise<SkeletonTemplate> => {
        const r = await apiClient.post(`/api/projects/${projectId}/skeleton/save-as`, { name });
        return r.data;
    },
};
