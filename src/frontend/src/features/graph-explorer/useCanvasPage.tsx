import { useEffect, useMemo, useState } from 'react';
import { Button, Space } from 'antd';

const isInstanceNode = (n: any) => n?.data?.type === 'owl:NamedIndividual';

export function useCanvasPage(expandedGraph: { displayNodes: any[]; displayEdges: any[] }, focus?: string | null) {
    const [canvasPage, setCanvasPage] = useState(0);
    // SVG 只渲染当前页。编辑、保存和左侧检索仍使用完整图。
    const pageSize = 250;
    const pageData = useMemo(() => {
        const instances = expandedGraph.displayNodes.filter(isInstanceNode);
        const pages = Math.max(1, Math.ceil(instances.length / pageSize));
        return { instances, pages };
    }, [expandedGraph]);
    const page = Math.min(canvasPage, pageData.pages - 1);
    useEffect(() => { setCanvasPage(0); }, [pageData.instances.length]);
    const { displayNodes, displayEdges } = useMemo(() => {
        if (pageData.pages === 1) return expandedGraph;
        const ids = new Set(pageData.instances.slice(page * pageSize, (page + 1) * pageSize).map(n => String(n.id)));
        if (focus) {
            ids.add(focus);
            // 让跨页邻居随聚焦对象出现。限制额外邻居数，避免高度数节点撑满画布。
            if (pageData.instances.some(n => String(n.id) === focus)) {
                for (const edge of expandedGraph.displayEdges) {
                    if (ids.size >= pageSize + 51) break;
                    if (String(edge.source) === focus) ids.add(String(edge.target));
                    if (String(edge.target) === focus) ids.add(String(edge.source));
                }
            }
        }
        const nodes = expandedGraph.displayNodes.filter(n => !isInstanceNode(n) || ids.has(String(n.id)));
        nodes.forEach(n => ids.add(String(n.id)));
        return { displayNodes: nodes, displayEdges: expandedGraph.displayEdges.filter(e =>
            ids.has(String(e.source)) && ids.has(String(e.target))) };
    }, [expandedGraph, pageData, page, focus]);

    const pageControls = pageData.pages > 1 ? <Space size={4}>
        <Button size="small" disabled={!page} onClick={() => setCanvasPage(page - 1)}>上一页</Button>
        <span title="保留类节点和当前页内的连线，完整实例可在列表检索">实例 {page + 1}/{pageData.pages} 页</span>
        <Button size="small" disabled={page + 1 >= pageData.pages} onClick={() => setCanvasPage(page + 1)}>下一页</Button>
    </Space> : null;
    return { displayNodes, displayEdges, pageControls };
}
