// shared/treeKey.ts - 类→实例树的安全 key（2026-12-05）
// antd Tree 要求 key 全局唯一；同一实例可能通过多条 instance_of 归属多个类，
// 直接把实例 id 当 key 会触发 "Same 'key' exist in the Tree" 警告。这里用
// 「类 key + 实例 id」组合 key，并在节点上保留真实节点 id 供选中回调使用。
export const makeInstanceTreeKey = (classKey: string, instanceId: string): string =>
    `${classKey}::inst::${instanceId}`;

/** 树节点的真实图节点 id（选中时用它打开详情，而不是组合 key） */
export const treeNodeId = (node: any): string | undefined => {
    const id = node?.dataNodeId;
    return id == null ? undefined : String(id);
};

/** 找出当前选中节点在树中的所有 key（多类归属时可能不止一个） */
export function findTreeKeysByNodeId(treeData: any[], nodeId?: string | null): string[] {
    if (!nodeId) return [];
    const out: string[] = [];
    const walk = (nodes: any[]) => {
        for (const n of nodes || []) {
            if (n == null) continue;
            if (n.dataNodeId != null && String(n.dataNodeId) === String(nodeId)) {
                out.push(String(n.key));
            }
            if (Array.isArray(n.children) && n.children.length) walk(n.children);
        }
    };
    walk(treeData);
    return out;
}
