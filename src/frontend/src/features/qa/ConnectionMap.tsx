import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { DownloadOutlined, NodeIndexOutlined, SwapOutlined } from '@ant-design/icons';
import { Button, Pagination, Select } from 'antd';
import type { QaSource, QaTopology, TopologyNode, TopologyRoute } from '../../api/qa';

const kinds: Record<string, string> = {
    direct: '直接关系', chain: '多跳关系', mixed: '多向路径', shared: '共同下游',
    upstream: '共同上游', identity: '身份已核验', candidate: '记录匹配', scope: '范围核对',
};
const blue = '#315dcc', amber = '#a65513', ink = '#203960';
const pageSize = 6;
const cut = (label: string, n: number) => label.length > n ? label.slice(0, n - 1) + '…' : label;

function NodeBox({ n, x, y, primary, width, onClick }: {
    n: TopologyNode; x: number; y: number; primary?: boolean; width: number; onClick?: () => void;
}) {
    const name = n.name;
    const limit = Math.floor((width - 14) / (/^[ -~]+$/.test(name) ? 8 : 13));
    const space = name.lastIndexOf(' ', limit);
    const split = space > 0 ? space : limit;
    const lines = name.length <= limit ? [name] : [name.slice(0, split), cut(name.slice(split).trim(), limit)];
    const desc = [n.kind, n.ip || n.code].filter(Boolean).join(' · ');
    return <g transform={`translate(${x},${y})`} role={onClick ? 'button' : undefined}
        aria-label={onClick ? `查看到${name}的路径` : undefined}
        style={{cursor: onClick ? 'pointer' : 'default'}} tabIndex={onClick ? 0 : undefined}
        onClick={onClick} onKeyDown={e => { if (onClick && ['Enter', ' '].includes(e.key)) {e.preventDefault(); onClick();} }}>
        <title>{name} · {desc} · #{n.id}</title>
        <rect x={-width / 2} y={-32} width={width} height="64" rx="10"
            fill={primary ? blue : '#fff'} stroke={primary ? blue : '#bdcfe9'} />
        {lines.map((s, k) => <text key={k} y={k * 17 - (lines.length === 1 ? 3 : 11)}
            fontSize="13" fill={primary ? '#fff' : ink} fontWeight="600">{s}</text>)}
        <text y={lines.length === 1 ? 17 : 22} fontSize="11.5" fill={primary ? '#dceaff' : '#566e93'}>
            {cut(desc, Math.floor((width - 14) / 7.2))}
        </text>
    </g>;
}

export default function ConnectionMap({ data, onQuery, focusNode, onLocateSource }: { data: QaTopology; onQuery?: (value: string) => void; focusNode?: string; onLocateSource?: (ref?: number) => void }) {
    const svg = useRef<SVGSVGElement>(null);
    const marker = 'arrow' + useId().replace(/:/g, '');
    const nodes = useMemo(() => new Map(data.nodes.map(n => [n.id, n])), [data]);
    const byTarget = useMemo(() => {
        const grouped = new Map<number, TopologyRoute[]>();
        for (const r of data.routes) {
            if (!grouped.has(r.target)) grouped.set(r.target, []);
            grouped.get(r.target)!.push(r);
        }
        return grouped;
    }, [data]);
    const targets = Array.from(byTarget.keys());
    const [selected, setSelected] = useState<number | null>(targets.length === 1 ? targets[0] : null);
    const [routeIndex, setRoute] = useState(0);
    const [page, setPage] = useState(1);
    const [from, setFrom] = useState(data.anchor);
    const [to, setTo] = useState(targets[0]);
    const [picking, setPicking] = useState(false);
    const select = (id: number | null) => {
        setSelected(id);
        setRoute(0);
        if (id != null) setTo(id);
    };
    useEffect(() => {
        if (!focusNode) return;
        for (const r of data.routes) {
            if (r.nodes.some(id => nodes.get(id)?.name === focusNode)) {
                const routesFor = byTarget.get(r.target) ?? [];
                const idx = routesFor.indexOf(r);
                setSelected(r.target);
                setRoute(idx >= 0 ? idx : 0);
                setTo(r.target);
                return;
            }
        }
    }, [focusNode, data, nodes, byTarget]);
    const independent = data.routes.some(r => r.nodes[0] !== data.anchor);
    const routes = selected == null ? [] : byTarget.get(selected) ?? [];
    const route = routes[routeIndex];
    const anchor = nodes.get(route?.nodes[0] ?? data.anchor)!;
    useEffect(() => {
        if (route) setFrom(route.nodes[0]);
    }, [route]);
    const visible = targets.slice((page - 1) * pageSize, page * pageSize);
    const w = 820;
    const columns = route && [2, 4].includes(route.nodes.length) ? 2 : 3;
    const height = route ? 140 * Math.ceil(route.nodes.length / columns) + 16 : visible.length * 78 + 36;
    // Zig-zag rows let long paths fit the chat column without shrinking individual labels.
    const point = (i: number) => {
        const row = Math.floor(i / columns);
        const pos = row % 2 ? columns - 1 - i % columns : i % columns;
        return { x: columns === 2 ? 180 + 460 * pos : 108 + 302 * pos, y: 80 + 140 * row };
    };
    const download = () => {
        if (!svg.current) return;
        const copy = svg.current.cloneNode(true) as SVGSVGElement;
        copy.setAttribute('width', String(w));
        copy.setAttribute('height', String(height));
        const url = URL.createObjectURL(new Blob([new XMLSerializer().serializeToString(copy)],
            { type: 'image/svg+xml;charset=utf-8' }));
        const link = document.createElement('a');
        link.href = url;
        link.download = route ? '连接路径.svg' : `关联总览-${page}.svg`;
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    };
    const options = data.nodes.map(n => ({value: n.id, label: `${n.name} · ${n.kind} #${n.id}`}));
    const title = route ? kinds[route.kind] : '关联总览';
    return <section aria-label="连接拓扑" className="mt-3 min-w-0 rounded-2xl border border-[#ceddf8] bg-white p-3 text-[13px] text-[#415677]">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <strong className="text-sm text-[#183970]"><NodeIndexOutlined className="mr-1.5" />连接拓扑</strong>
            <span>{data.partial ? '已找到 ' : ''}{data.targets_total} 个对端 · {data.routes.length} 条代表路线</span>
            {onQuery && !data.schema_only && <Button className="ml-auto" type="text" size="small" icon={<SwapOutlined />} onClick={() => setPicking(!picking)}>查询两点</Button>}
            <Button size="small" type="text" icon={<DownloadOutlined />} onClick={download}>导出当前图</Button>
        </div>
        <div className="mt-2 flex flex-wrap gap-2">
            {onQuery && !independent && !data.schema_only && <Button size="small" onClick={() => onQuery(`请逐项介绍「${anchor.name}」(#${anchor.id}) 的这些关联路径，说明每个对端的依据。`)}>逐项介绍</Button>}
            {onQuery && !independent && !data.schema_only && targets.length > 1 && <Button size="small" onClick={() => onQuery(`请比较「${anchor.name}」(#${anchor.id}) 的这些对端路径，说明异同。`)}>比较路径</Button>}
            {onQuery && route && !data.schema_only && <Button size="small" onClick={() => onQuery(`请展开「${anchor.name}」(#${anchor.id}) 到「${nodes.get(route.target)!.name}」(#${route.target}) 的这条路径，逐跳说明。`)}>展开两点路径</Button>}
            {route && onLocateSource && <Button size="small" type="link" onClick={() => onLocateSource(route.evidenceRef)}>定位到溯源</Button>}
        </div>
        {data.context_only && <p className="mt-2 text-xs text-[#506784]">展示所查对象的相邻关系（最多 24 条），仅供了解上下文。</p>}
        {data.restored && <p className="mt-1 text-xs text-[#506784]">已按相同版本的图谱补充路线，原回答未改动。</p>}
        {data.historical && <p className="mt-1 text-xs text-[#506784]">根据历史引用中保存的路径还原，原回答保持不变。</p>}
        {(data.partial || data.truncated) && <p className="mt-1 text-xs text-amber-700">
            {data.partial ? '仅展示本次已核实的路线。' : '路线较多，仅展示部分代表路线。'} 当前图涵盖 {targets.length} 个对端。
        </p>}
        {onQuery && picking && <div className="mt-2 flex flex-wrap items-center gap-1.5 rounded-lg bg-slate-50 p-2">
            <Select aria-label="起点" className="min-w-[150px] flex-1" showSearch optionFilterProp="label"
                value={from} onChange={setFrom} options={options} />
            <span>到</span>
            <Select aria-label="终点" className="min-w-[150px] flex-1" showSearch optionFilterProp="label"
                value={to} onChange={setTo} options={options} />
            <Button type="primary" disabled={from === to} onClick={() => {
                const endpoint = (i: number) => `「${nodes.get(i)!.name}」(#${i})`;
                onQuery(`${endpoint(from)} 到 ${endpoint(to)} 之间如何连接？请展示逐跳拓扑图。`);
            }}>填入问题</Button>
        </div>}
        <div className="my-2 flex flex-wrap items-center gap-2">
            {targets.length > 1 && <>
                <Button type={route ? 'default' : 'primary'} size="small" onClick={() => select(null)}>总览</Button>
                <Select size="small" className="min-w-[175px] max-w-full flex-1" value={selected ?? undefined}
                    placeholder="搜索或点击对端，展开路径" showSearch optionFilterProp="label" aria-label="选择对端"
                    onChange={select} options={targets.map(id => ({value: id,
                        label: `${nodes.get(id)!.name} · ${byTarget.get(id)!.length} 条`}))} />
            </>}
            {routes.length > 1 && <Select aria-label="切换路线" size="small" className="min-w-[180px] max-w-full flex-1"
                value={routeIndex} onChange={setRoute} options={routes.map((r, index) => ({
                    value: index,
                    label: `${index + 1} · ${kinds[r.kind]} · ${r.via != null ? nodes.get(r.via)!.name : r.edges.length + ' 跳'}`,
                }))} />}
        </div>
        <div className="overflow-x-auto rounded-xl bg-[#f5f8ff]">
            <svg ref={svg} role="group" aria-label={title} viewBox={`0 0 ${w} ${height}`}
                style={{ display: 'block', minWidth: 640, width: '100%' }}
                textAnchor="middle" fontFamily="system-ui, sans-serif">
                <title>{title} · {anchor.name}</title>
                <defs><marker id={marker} viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6"
                    orient="auto-start-reverse"><path d="M0 0 L8 4 L0 8Z" fill={blue} /></marker></defs>
                <rect width={w} height={height} rx="12" fill="#f5f8ff" />
                <text x="14" y="19" textAnchor="start" fontSize="12" fill="#506784">
                    {route ? `${title}${route.kind === 'scope' ? '' : ' · 箭头为原始方向'}${route.basis ? ' · ' + route.basis : ''}` :
                        independent ? '各行对应独立记录 · 点击右侧对象查看逐跳关系' : '关联总览 · 连线汇总两端路径，不表示直接关系 · 虚线为记录匹配'}
                </text>
                {!route ? <>
                    {visible.map((id, k) => {
                        const list = byTarget.get(id)!;
                        const r = list[0];
                        const y = 65 + k * 78;
                        const candidate = r.kind === 'candidate';
                        const color = candidate ? amber : blue;
                        return <g key={id}>
                            {independent && <NodeBox n={nodes.get(r.nodes[0])!} x={129} y={y} width={228} primary />}
                            <path d={`M243 ${independent ? y : height/2+10} C312 ${independent ? y : height/2+10} 270 ${y} 346 ${y} H548`}
                                fill="none" stroke={color} strokeDasharray={candidate ? '5 4' : undefined} strokeWidth="1.6" />
                            <rect x="355" y={y-13} rx="12" width="150" height="26" fill={candidate ? '#fff1df' : '#e4eeff'} />
                            <text x="430" y={y+4} fill={color} fontSize="12.5">{kinds[r.kind]} · {list.length === 1 ? r.edges.length + ' 跳' : list.length + ' 条'}</text>
                            <NodeBox n={nodes.get(id)!} x={675} y={y} width={254} onClick={() => select(id)} />
                        </g>;
                    })}
                    {!independent && <NodeBox n={anchor} x={129} y={height/2+10} width={228} primary />}
                </> : <>
                    {route.edges.map((idx, i) => {
                        const a = point(i), b = point(i + 1);
                        const dx = Math.sign(b.x - a.x);
                        const dy = Math.sign(b.y - a.y);
                        const edge = idx == null ? null : data.edges[idx];
                        const forward = edge?.src === route.nodes[i];
                        const label = edge?.predicate ?? (route.kind === 'identity' ? '已核验同一对象' : '字段匹配');
                        const src = edge && nodes.get(edge.src);
                        const dst = edge && nodes.get(edge.dst);
                        const short = src && dst && label.startsWith(src.kind) && label.endsWith(dst.kind)
                            ? label.slice(src.kind.length, -dst.kind.length) || label : label;
                        const tx = (a.x + b.x) / 2 + (dy ? (a.x > w/2 ? -78 : 78) : 0);
                        return <g key={i}>
                            <title>{edge ? edge.predicate : route.basis}</title>
                            <line x1={a.x + dx*94} x2={b.x - dx*94} y1={a.y + dy*33} y2={b.y - dy*33}
                                markerStart={edge && !forward ? `url(#${marker})` : undefined}
                                markerEnd={edge && forward ? `url(#${marker})` : undefined}
                                stroke={edge ? blue : amber} strokeWidth="1.8" strokeDasharray={edge ? undefined : '5 4'} />
                            <text x={tx} y={(a.y + b.y) / 2 - 7} fontSize="12" fill={edge ? blue : amber}>
                                {cut(short, columns === 2 && dx ? 20 : 9)}
                            </text>
                        </g>;
                    })}
                    {route.nodes.map((id, i) => <NodeBox key={id} n={nodes.get(id)!} {...point(i)}
                        width={186} primary={i === 0 || i === route.nodes.length - 1} />)}
                </>}
            </svg>
        </div>
        {!route && targets.length > pageSize && <Pagination className="mt-2" size="small" pageSize={pageSize}
            total={targets.length} current={page} onChange={setPage} showSizeChanger={false} />}
        {route ? <>
            {route.kind === 'candidate' && <p className="mt-2 text-xs text-amber-800">
                虚线表示两条记录的字段匹配，不代表原文连接或物理身份已确认。</p>}
            {route.kind === 'scope' ? <p className="mt-2 text-xs text-[#617390]">
                当前查询范围内未找到符合条件的已核验关系，仅展示相关节点；这不等同于图中不存在该类关系。</p> : <details className="mt-2 text-xs leading-6">
                <summary className="cursor-pointer text-[#2859b6]">逐跳依据 · {route.edges.filter(i => i != null).length} 条关系</summary>
                {route.edges.map((index, k) => {
                    if (index == null) return <div key={k} className="text-amber-800">
                        {nodes.get(route.nodes[k])!.name} ⋯ {nodes.get(route.nodes[k+1])!.name} · {route.basis}
                    </div>;
                    const edge = data.edges[index];
                    return <div key={k} className="my-1 rounded-lg bg-slate-50 px-2 py-1 [overflow-wrap:anywhere]">
                        <b>{nodes.get(edge.src)!.name} —{edge.predicate}→ {nodes.get(edge.dst)!.name}</b>
                        <div>{edge.file}{edge.chunk != null && ' · 切片 ' + [...new Set([edge.chunk, ...edge.parts])].join('、')}</div>
                        {edge.quote && <blockquote>{edge.quote}</blockquote>}
                    </div>;
                })}
            </details>}
        </> : <p className="mt-2 text-xs text-[#617390]">点击右侧对端查看中间节点与原文依据。仅记录匹配的对端有 {data.candidate_only} 个。</p>}
    </section>;
}

export function ConnectionMaps({sources, cited, onQuery, focusRef, focusNode, onLocateSource}: {
    sources: QaSource[]; cited?: Set<number>; onQuery: (q: string) => void;
    focusRef?: number; focusNode?: string; onLocateSource?: (ref: number) => void;
}) {
    const items = useMemo(() => {
        const all = sources.flatMap((s, index) => s.topology?.routes?.length && (!cited || cited.has(index + 1)) ? [{index, data: s.topology}] : []);
        const records = all.filter(t => sources[t.index].predicate === '记录归属字段');
        if (records.length < 2) return all;
        // Preserve every original node ID. Grouping the view must not fuse records.
        const data: QaTopology = { ...records[0].data, edges: [], nodes: [], routes: [] };
        for (const row of records) {
            const offset = data.edges.length;
            data.nodes.push(...row.data.nodes);
            data.edges.push(...row.data.edges);
            data.routes.push(...row.data.routes.map(r => ({ ...r, evidenceRef: row.index + 1,
                edges: r.edges.map(id => id == null ? null : offset + id) })));
        }
        data.nodes = Array.from(new Map(data.nodes.map(n => [n.id, n])).values());
        data.targets_total = new Set(data.routes.map(r => r.target)).size;
        return [{index: records[0].index, data}, ...all.filter(t => !records.includes(t))];
    }, [sources, cited]);
    const [choice, setChoice] = useState<number | null>(null);
    useEffect(() => {
        const hit = items.find(t => t.index + 1 === focusRef || (focusRef != null && t.data.routes.some(r => r.evidenceRef === focusRef)))
            ?? items.find(t => focusNode && t.data.nodes.some(n => n.name === focusNode));
        if (hit) setChoice(hit.index);
    }, [focusRef, focusNode, items]);
    const item = items.find(t => t.index === choice) ?? items.find(t => sources[t.index].predicate === '关联分组') ?? [...items].reverse().find(t => !t.data.evidence_only) ?? items[0];
    if (!item) return null;
    const focused = focusRef == null ? undefined : item.data.routes.find(r => r.evidenceRef === focusRef);
    const proofs = sources.filter(s => {
        const c = s.verified_claims;
        return c?.operation === 'rule_proof' && item.data.edges.some(e =>
            e.src === c.src && e.dst === c.dst && e.predicate === c.premise);
    });
    return <div className="min-w-0">
        {items.length > 1 && <Select showSearch optionFilterProp="label" className="mt-2 w-full" size="small" value={item.index}
            onChange={setChoice} aria-label="切换检索结果" options={items.map(t => ({
                value: t.index, label: `证据 [${t.index + 1}] · ${sources[t.index].verified_claims?.heading || sources[t.index].subject || sources[t.index].predicate} · ${t.data.targets_total} 个对端`,
            }))} />}
        <ConnectionMap key={item.index} data={item.data} onQuery={onQuery} focusNode={focusNode ?? item.data.nodes.find(n => n.id === focused?.target)?.name}
            onLocateSource={onLocateSource ? ref => onLocateSource(ref ?? item.index + 1) : undefined} />
        {proofs.length > 0 && <div className="mt-2 rounded-lg bg-[#f4f1ff] p-2 text-xs leading-6 text-[#5d448e]">
            <strong>图中原文关系触发的规则</strong>
            {proofs.map((s,i) => <p key={i}>{s.quote}</p>)}
        </div>}
    </div>;
}
