import { useEffect, useMemo, useState } from 'react';
import { Button, Space } from 'antd';

const isInstanceNode = (n: any) => n?.data?.type === 'owl:NamedIndividual';

export function useCanvasPage(expandedGraph: { displayNodes: any[]; displayEdges: any[] }, focus?: string | null) {
    const [canvasPage, setCanvasPage] = useState(0);
    // SVG 只渲染当前页。编辑、保存和左侧检索仍使用完整图。
    const pageSize = 120;
    const pageData = useMemo(() => {
        const instances = expandedGraph.displayNodes.filter(isInstanceNode);
        const pages = Math.max(1, Math.ceil(instances.length / pageSize));
        const byId = new Map(expandedGraph.displayNodes.map(n => [String(n.id), n]));
        const classes = expandedGraph.displayNodes.filter(n => !isInstanceNode(n));
        // Page changes visit incident edges only; retain source order for parallel edges.
        const classEdges: number[] = [];
        const incident = new Map<string, number[]>();
        if (pages > 1) expandedGraph.displayEdges.forEach((edge, index) => {
            let attached = false;
            for (const endpoint of [edge.source, edge.target]) {
                const key = String(endpoint);
                if (!isInstanceNode(byId.get(key))) continue;
                attached = true;
                const list = incident.get(key);
                if (list) list.push(index);
                else incident.set(key, [index]);
            }
            if (!attached) classEdges.push(index);
        });
        return { instances, pages, byId, classes, incident, classEdges };
    }, [expandedGraph]);
    const page = Math.min(canvasPage, pageData.pages - 1);
    useEffect(() => { setCanvasPage(0); }, [pageData.instances.length]);
    const { displayNodes, displayEdges } = useMemo(() => {
        if (pageData.pages === 1) return expandedGraph;
        const ids = new Set(pageData.instances.slice(page * pageSize, (page + 1) * pageSize).map(n => String(n.id)));
        const { byId, classes, incident } = pageData;
        if (focus && isInstanceNode(byId.get(String(focus)))) {
            ids.add(String(focus));
            for (const index of incident.get(String(focus)) || []) {
                if (ids.size >= pageSize + 25) break;
                const edge = expandedGraph.displayEdges[index];
                ids.add(String(edge.source) === String(focus) ? String(edge.target) : String(edge.source));
            }
        }
        const instances = [...ids].map(id => byId.get(id)).filter(isInstanceNode);
        const nodes = [...classes, ...instances];
        classes.forEach(n => ids.add(String(n.id)));
        const indices = new Set(pageData.classEdges);
        for (const id of ids) for (const index of incident.get(id) || []) {
            const edge = expandedGraph.displayEdges[index];
            if (ids.has(String(edge.source)) && ids.has(String(edge.target))) indices.add(index);
        }
        return { displayNodes: nodes, displayEdges: [...indices].sort((a,b)=>a-b)
            .map(i => expandedGraph.displayEdges[i]) };
    }, [expandedGraph, pageData, page, focus]);

    const pageControls = pageData.pages > 1 ? <Space size={4}>
        <Button size="small" disabled={!page} onClick={() => setCanvasPage(page - 1)}>上一页</Button>
        <span title="保留类节点和当前页内的连线，完整实例可在列表检索">实例 <select aria-label="跳转实例页" value={page}
            style={{background:'#19263e',color:'#bcd4ff',borderRadius:5,padding:'3px 4px'}}
            onChange={event=>setCanvasPage(Number(event.target.value))}>
            {Array.from({length:pageData.pages},(_,i)=><option key={i} value={i}>{i+1}/{pageData.pages}</option>)}
        </select> 页</span>
        <Button size="small" disabled={page + 1 >= pageData.pages} onClick={() => setCanvasPage(page + 1)}>下一页</Button>
    </Space> : null;
    return { displayNodes, displayEdges, pageControls };
}
