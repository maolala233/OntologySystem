import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Button, Empty, Input, Modal, Tag } from 'antd';
import {
    ArrowLeftOutlined,
    DatabaseOutlined,
    SearchOutlined,
} from '@ant-design/icons';
import { useNavigate, useParams } from 'react-router-dom';
import Navbar from '../../components/Layout/Navbar';
import WorkspaceSkeleton from '../../components/Layout/WorkspaceSkeleton';
import D3ForceGraph, { spacingLabel } from '../../components/OntologyGraph/D3ForceGraph';
import type { OntologyEdge, OntologyNode } from '../../types/ontology';
import { projectsApi } from '../../api/projects';
import dataOntologyApi, {
    type GraphData,
    type Metric,
    type Relationship,
    type StructuredStatus,
    type Term,
} from '../../api/dataOntology';
import StructuredNodeDrawer from './StructuredNodeDrawer';
import {
    KIND_META,
    KIND_ORDER,
    METHOD_LABEL,
    readableEdgeLabel,
    shortLabel,
    type Kind,
} from './graphLabels';
// 台面 / 左栏面板 / 玻璃按钮 / 间距滑杆 / 画布提示：与文档本体图谱页共用一份样式
import '../graph-explorer/assetGraph.css';

/**
 * 结构化数据本体的图谱页：`/projects/:id/result?tab=graph`。
 *
 * 2026-12-11 改成与文档本体同一个页面骨架（3820 与 3833 的「查看」不再两套）：
 *   浅色外壳 → 内缩深色台面 → 左栏 360px 信息面板（身份 / 结构概览 / 图例筛选 / 说明）
 *   → 右侧 D3 力导向画布（同一件 `D3ForceGraph`，深色主题）
 *   → 点节点开右侧「节点详情」抽屉（与 `DetailDrawer` 同一套样式与分区语言）。
 */

/**
 * 画布只画「类 + 关系」（2026-12-11 用户要求，与文档本体图谱页一致）：
 * 一个类一个节点（优先业务术语，没有术语的表用表名），连线只留表间关系（外键）。
 * 属性 / 指标 / 表示 这些节点和边不再上图——它们进「类详情」抽屉看，图上不该被它们挤满。
 */
type ClassGraph = {
    nodes: GraphData['nodes'];
    edges: GraphData['edges'];
};

const STATS = [
    { key: 'classes', label: '类', color: '#B585F2', ink: '#C9AEF8' },
    { key: 'attributes', label: '属性', color: '#5AC8FA', ink: '#8BDCF2' },
    { key: 'relations', label: '关系', color: '#34C3A4', ink: '#7FE0CD' },
    { key: 'metrics', label: '指标', color: '#F2B950', ink: '#F5D08C' },
] as const;

const AP_DIV = 'rgba(255,255,255,0.07)';

const StructuredResultPage: React.FC = () => {
    const { projectId } = useParams<{ projectId: string }>();
    const pid = Number(projectId);
    const navigate = useNavigate();

    const [status, setStatus] = useState<StructuredStatus | null>(null);
    const [projectName, setProjectName] = useState<string>('');
    const [projectDescription, setProjectDescription] = useState<string>('');
    const [loading, setLoading] = useState(true);
    const [graph, setGraph] = useState<GraphData | null>(null);
    const [terms, setTerms] = useState<Term[]>([]);
    const [metrics, setMetrics] = useState<Metric[]>([]);
    const [relations, setRelations] = useState<Relationship[]>([]);

    const [hidden, setHidden] = useState<Set<Kind>>(new Set());
    const [query, setQuery] = useState('');
    const [selectedId, setSelectedId] = useState<string | null>(null);
    /** 点中的连线（表间关系）：开「关系详情」弹窗，与文档图谱页同一个 */
    const [selectedEdge, setSelectedEdge] = useState<OntologyEdge | null>(null);
    const [spacing, setSpacing] = useState(50);
    const [focusRequest, setFocusRequest] = useState<{ nodeId: string; seq: number } | null>(null);
    const [pinId, setPinId] = useState<string | null>(null);
    const seqRef = useRef(0);

    const load = useCallback(async () => {
        setLoading(true);
        try {
            const [value, project] = await Promise.all([
                dataOntologyApi.getStatus(pid).catch(() => null),
                projectsApi.getProject(pid).catch(() => null),
            ]);
            setStatus(value);
            setProjectName(project?.name || '');
            setProjectDescription((project as any)?.description || '');
            const sid = value?.default_source_id ?? value?.sources?.[0]?.id;
            if (!sid) return;
            const [g, t, m, r] = await Promise.all([
                dataOntologyApi.getGraph(pid, sid).catch(() => null),
                dataOntologyApi.listTerms(pid, sid).catch(() => []),
                dataOntologyApi.listMetrics(pid, sid).catch(() => []),
                dataOntologyApi.listRelationships(pid, sid).catch(() => []),
            ]);
            setGraph(g);
            setTerms(t);
            setMetrics(m);
            setRelations(r);
        } finally {
            setLoading(false);
        }
    }, [pid]);

    useEffect(() => {
        void load();
    }, [load]);

    // 大图先收起属性；换数据源重判，用户手动展开后不再自动收
    const autoCollapsedRef = useRef<number | null>(null);

    const source = useMemo(
        () => status?.sources?.find((s) => s.id === (status.default_source_id ?? status.sources[0]?.id)) ?? null,
        [status],
    );

    /** 原图（类 + 属性 + 指标 + 术语）→ 只保留类与类之间的关系 */
    const classGraph = useMemo<ClassGraph>(() => {
        const rawNodes = graph?.nodes || [];
        const rawEdges = graph?.edges || [];
        // table:x → term:y（「表示」边就是这张对照表）
        const termOfTable = new Map<string, string>();
        rawEdges.forEach((e) => {
            if (e.kind === 'represents') termOfTable.set(e.source, e.target);
        });
        const kept = new Map<string, GraphData['nodes'][number]>();
        const classIdOf = new Map<string, string>();
        rawNodes.forEach((n) => {
            if (n.kind === 'term') {
                kept.set(n.id, n);
                classIdOf.set(n.id, n.id);
            }
        });
        rawNodes.forEach((n) => {
            if (n.kind !== 'table') return;
            const termId = termOfTable.get(n.id);
            // 有业务术语就用术语节点当这个类（业务名字更像"类"），没有就用表名
            if (termId && kept.has(termId)) classIdOf.set(n.id, termId);
            else {
                kept.set(n.id, n);
                classIdOf.set(n.id, n.id);
            }
        });
        const edges = rawEdges
            .filter((e) => e.kind === 'fk')
            .map((e) => ({
                ...e,
                source: classIdOf.get(e.source) ?? e.source,
                target: classIdOf.get(e.target) ?? e.target,
            }))
            .filter((e) => e.source !== e.target && kept.has(e.source) && kept.has(e.target));
        return { nodes: [...kept.values()], edges };
    }, [graph]);

    const counts = useMemo(() => {
        const out: Record<string, number> = {};
        classGraph.nodes.forEach((n) => {
            out[n.kind] = (out[n.kind] || 0) + 1;
        });
        return out;
    }, [classGraph]);

    const nodes = useMemo<OntologyNode[]>(() => {
        const q = query.trim().toLowerCase();
        return classGraph.nodes
            .filter((n) => !hidden.has(n.kind as Kind))
            .filter((n) => !q || n.label.toLowerCase().includes(q))
            .map((n) => ({
                id: n.id,
                position: { x: 0, y: 0 },
                data: {
                    label: shortLabel(n.kind as Kind, n.label),
                    type: KIND_META[n.kind as Kind]?.owlType || 'owl:Class',
                },
            }));
    }, [classGraph, hidden, query]);

    const visibleIds = useMemo(() => new Set(nodes.map((n) => n.id)), [nodes]);

    const edges = useMemo<OntologyEdge[]>(
        () => classGraph.edges
            .filter((e) => visibleIds.has(e.source) && visibleIds.has(e.target))
            .map((e, index) => ({
                id: e.id || `${e.source}-${e.target}-${index}`,
                source: e.source,
                target: e.target,
                data: { label: readableEdgeLabel(e) },
            })),
        [classGraph, visibleIds],
    );

    /** 换了数据源（节点数变了）就把图例筛选清空，避免上一次的隐藏状态套到新图上 */
    useEffect(() => {
        const total = classGraph.nodes.length;
        if (!total || autoCollapsedRef.current === total) return;
        autoCollapsedRef.current = total;
        setHidden(new Set<Kind>());
    }, [classGraph]);

    const attributeCount = terms.reduce((sum, term) => sum + term.attributes.length, 0);
    const statValue = (key: (typeof STATS)[number]['key']) => {
        switch (key) {
            // 类 = 画布上的类节点数（有术语的按术语、没术语的表也算一个类），
            // 不能直接取 terms.length——没有业务术语的表会被漏算
            case 'classes': return classGraph.nodes.length;
            case 'attributes': return attributeCount;
            case 'relations': return relations.length;
            case 'metrics': return metrics.length;
            default: return 0;
        }
    };

    const selectedNode = useMemo(
        () => (selectedId ? (graph?.nodes || []).find((n) => n.id === selectedId) ?? null : null),
        [graph, selectedId],
    );

    const focus = useCallback((nodeId: string) => {
        seqRef.current += 1;
        setSelectedId(nodeId);
        setFocusRequest({ nodeId, seq: seqRef.current });
    }, []);

    const toggleKind = (kind: Kind) => {
        setHidden((prev) => {
            const next = new Set(prev);
            if (next.has(kind)) next.delete(kind);
            else next.add(kind);
            return next;
        });
    };

    /** 连线（表间关系）→ 关系实体：边 id 是 `fk:{rel_id}`，拿它回 relations 里找 */
    const edgeRelation = useMemo<Relationship | null>(() => {
        if (!selectedEdge) return null;
        const rid = String(selectedEdge.id || '').split(':')[1];
        if (!rid) return null;
        return relations.find((r) => String(r.id) === rid) ?? null;
    }, [selectedEdge, relations]);

    const edgeLabelOf = (edge: OntologyEdge) => String((edge.data as any)?.label || '');

    /** 节点 id → 画布上显示的名字（类的标签） */
    const classLabel = (nodeId: string) =>
        nodes.find((n) => n.id === nodeId)?.data?.label
        || String((graph?.nodes || []).find((n) => n.id === nodeId)?.label || nodeId);

    const breadcrumbs = [
        { title: '首页', path: '/' },
        { title: '我的项目', path: '/my-projects' },
        { title: projectName || '项目详情', path: `/projects/${pid}` },
        { title: '本体图谱' },
    ];

    if (loading) {
        return <WorkspaceSkeleton breadcrumbs={breadcrumbs} />;
    }

    const hasGraph = (graph?.nodes?.length ?? 0) > 0;

    return (
        <div className="h-full flex flex-col app-canvas">
            <Navbar breadcrumbs={breadcrumbs} />
            <div className="asset-workspace flex-1 flex relative overflow-hidden m-4 sm:m-5 min-h-0">
                {/* ── 左栏：身份 + 结构概览 + 项目描述 + 图例 ──
                    与文档本体图谱页同一套（样式在 features/graph-explorer/assetGraph.css） */}
                <div
                    className="w-[360px] 2xl:w-[400px] flex-shrink-0 overflow-y-auto p-4"
                    style={{ borderRight: '1px solid #1A2233' }}
                >
                    <div className="asset-panel">
                        <div className="border-b px-5 pb-3.5 pt-4" style={{ borderColor: AP_DIV }}>
                            <div className="flex items-start justify-between gap-4">
                                <div className="min-w-0 flex-1">
                                    <h1
                                        className="truncate text-[19px] font-semibold leading-7 text-[#F2F6FF]"
                                        title={projectName || undefined}
                                    >
                                        {projectName || '数据本体图谱'}
                                    </h1>
                                    <div className="mt-1 text-[11.5px] text-[#8B94AB]">数据本体图谱 · 只读视图</div>
                                </div>
                                <Tag
                                    className="!m-0 shrink-0"
                                    style={{
                                        background: 'rgba(91,141,239,0.18)',
                                        color: '#9EC1FF',
                                        borderColor: 'rgba(91,141,239,0.36)',
                                    }}
                                >
                                    {source?.compiled ? '已构建' : '未构建'}
                                </Tag>
                            </div>
                            <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-[#8B94AB]">
                                {source && (
                                    <span className="flex items-center gap-1">
                                        <DatabaseOutlined style={{ color: '#6E7B99' }} />{source.name}
                                    </span>
                                )}
                                {source && <span>{source.tables ?? 0} 张表</span>}
                                {source && <span>{source.dialect}</span>}
                            </div>
                        </div>

                        {/* 结构概览：类 / 属性 / 关系 / 指标（四格竖排发丝线，与文档图谱同款） */}
                        <div className="border-b px-5 py-3.5" style={{ borderColor: AP_DIV }}>
                            <div className="mb-2.5 flex items-center justify-between">
                                <span className="flex items-center gap-2 text-[13px] font-semibold text-[#E6EAF2]">
                                    <span className="ap-mark" aria-hidden />
                                    结构概览
                                </span>
                                <span className="tk-mono text-[10px] uppercase tracking-[0.16em] text-[#6E7B99]">graph</span>
                            </div>
                            <div className="grid grid-cols-4">
                                {STATS.map((k, i) => (
                                    <div
                                        key={k.key}
                                        className={i > 0 ? 'border-l pl-3' : ''}
                                        style={i > 0 ? { borderColor: AP_DIV } : undefined}
                                    >
                                        <div className="flex items-center gap-1.5 text-[11px] text-[#8B94AB]">
                                            <span
                                                className="h-[5px] w-[5px] shrink-0 rounded-full"
                                                style={{ background: k.color, boxShadow: `0 0 6px ${k.color}` }}
                                            />
                                            {k.label}
                                        </div>
                                        <div className="tk-mono mt-1 text-[20px] font-semibold leading-6" style={{ color: k.ink }}>
                                            {statValue(k.key).toLocaleString('zh-CN')}
                                        </div>
                                    </div>
                                ))}
                            </div>
                        </div>

                        {/* 项目描述：有才渲染，没有就整段不出现（与文档图谱一致） */}
                        {projectDescription && (
                            <div className="border-b px-5 py-3.5" style={{ borderColor: AP_DIV }}>
                                <div className="mb-1.5 flex items-center gap-2 text-[13px] font-semibold text-[#E6EAF2]">
                                    <span className="ap-mark" aria-hidden />
                                    项目描述
                                </div>
                                <p className="m-0 line-clamp-6 text-[13px] leading-6 text-[#A9B7D9]">
                                    {projectDescription}
                                </p>
                            </div>
                        )}

                        {/* 图例：与画布同一套配色；点一下隐藏/显示对应的一类节点（面板最后一段，不画下边线） */}
                        <div className="px-5 py-3.5">
                            <div className="mb-2 flex items-center gap-2 text-[13px] font-semibold text-[#E6EAF2]">
                                <span className="ap-mark" aria-hidden />
                                图例 · 点一下隐藏
                            </div>
                            <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-[12px] text-[#C6CEDF]">
                                {KIND_ORDER.filter((kind) => counts[kind]).map((kind) => {
                                    const meta = KIND_META[kind];
                                    const off = hidden.has(kind);
                                    const label = kind === 'term' ? '类 · 业务术语' : kind === 'table' ? '类 · 按表名' : meta.label;
                                    return (
                                        <button
                                            key={kind}
                                            type="button"
                                            onClick={() => toggleKind(kind)}
                                            className="flex items-center gap-1.5 transition-opacity"
                                            style={{ color: off ? '#5A6780' : '#C6CEDF', opacity: off ? 0.65 : 1 }}
                                        >
                                            <span
                                                className="h-[11px] w-[11px] rounded-full"
                                                style={{
                                                    background: off ? '#37455F' : meta.color,
                                                    border: `2px solid ${off ? '#2A3550' : meta.color}`,
                                                    boxShadow: off ? 'none' : `0 0 8px ${meta.color}8c`,
                                                }}
                                            />
                                            {label}
                                            <span className="tk-mono text-[11px]" style={{ color: off ? '#3F4C66' : '#8B94AB' }}>
                                                {counts[kind]}
                                            </span>
                                        </button>
                                    );
                                })}
                                <span className="flex items-center gap-1.5">
                                    <span className="inline-block w-4" style={{ borderTop: '1.5px solid #6E80B0' }} />
                                    关系
                                </span>
                            </div>
                            <p className="mb-0 mt-2 text-[11.5px] leading-[1.7] text-[#8C99B4]">
                                一个节点 = 一个类；属性、指标、字段说明不上图，点开类在右侧详情里看。
                            </p>
                        </div>
                    </div>
                </div>

                {/* ── 右：工具条 + 画布（工具条布局与文档图谱页一致：左返回、右间距） ── */}
                <div className="flex-1 flex flex-col min-w-0 relative h-full" style={{ background: '#0F1420' }}>
                    <div
                        className="flex h-12 items-center gap-2 px-3 flex-shrink-0"
                        style={{ borderBottom: '1px solid #1A2233' }}
                    >
                        <Button
                            icon={<ArrowLeftOutlined />}
                            onClick={() => navigate(`/projects/${pid}`)}
                            className="ap-ghost"
                        >
                            返回项目详情
                        </Button>
                        <Input
                            className="asset-inst-search ml-1"
                            size="small"
                            allowClear
                            value={query}
                            onChange={(e) => setQuery(e.target.value)}
                            prefix={<SearchOutlined style={{ color: '#6E7B99' }} />}
                            placeholder="搜索类…"
                            style={{ width: 220 }}
                        />
                        <div className="ml-auto flex items-center gap-3">
                            {/* 节点间距常显滑杆；窄屏整组隐藏，图仍可缩放/拖拽 */}
                            <label className="hidden xl:flex shrink-0 items-center gap-2">
                                <span className="whitespace-nowrap text-[11.5px] text-[#8B94AB]">节点间距</span>
                                <input
                                    type="range"
                                    min={0}
                                    max={100}
                                    value={spacing}
                                    onChange={(e) => setSpacing(Number(e.target.value))}
                                    className="ap-range shrink-0"
                                    aria-label="节点间距"
                                    style={{
                                        '--ap-range-fill': `linear-gradient(90deg, #5B8DEF 0%, #8B5CF6 ${spacing}%, #24304A ${spacing}%, #24304A 100%)`,
                                    } as React.CSSProperties}
                                />
                                <span className="tk-mono w-[30px] shrink-0 whitespace-nowrap text-[11.5px]" style={{ color: '#9BC0F7' }}>
                                    {spacingLabel(spacing)}
                                </span>
                            </label>
                        </div>
                    </div>

                    <div className="flex-1 relative min-h-0">
                        <div className="absolute inset-0">
                            {hasGraph ? (
                                <D3ForceGraph
                                    nodes={nodes}
                                    edges={edges}
                                    theme="dark"
                                    labelMaxLength={12}
                                    showLegend={false}
                                    spacingControl="none"
                                    spacing={spacing}
                                    onSpacingChange={setSpacing}
                                    highlightNodeId={selectedId}
                                    neighborhoodPinId={pinId}
                                    focusRequest={focusRequest}
                                    onNodeClick={(node) => {
                                        setSelectedEdge(null);
                                        setSelectedId(node ? node.id : null);
                                    }}
                                    // 连线也能点：开「关系详情」，与文档图谱页同一个弹窗
                                    onEdgeClick={(edge) => {
                                        setSelectedId(null);
                                        setSelectedEdge(edge ?? null);
                                    }}
                                />
                            ) : (
                                <div className="flex h-full items-center justify-center" style={{ background: '#0F1420' }}>
                                    <Empty
                                        image={Empty.PRESENTED_IMAGE_SIMPLE}
                                        description={<span style={{ color: '#8B94AB' }}>构建完成后生成图谱</span>}
                                    />
                                </div>
                            )}
                        </div>
                        {/* 操作提示：深色玻璃胶囊，压在画布左下角（与文档图谱页同一个位置与样式） */}
                        <div className="pointer-events-none absolute bottom-3 left-3 asset-canvas-hint">
                            只读 · 点击类看详情 · 点连线看关系 · 滚轮缩放拖拽平移
                        </div>
                    </div>
                </div>
            </div>

            <StructuredNodeDrawer
                node={selectedNode}
                graph={graph}
                terms={terms}
                metrics={metrics}
                relations={relations}
                onClose={() => setSelectedId(null)}
                onNavigate={(nodeId) => setSelectedId(nodeId)}
                onFocus={(nodeId) => focus(nodeId)}
                onExpand={(nodeId) => { focus(nodeId); setPinId(nodeId); }}
            />

            {/* 关系详情：与文档图谱页同一个弹窗语言（冷蓝底 + 彩条标题 + 细线行） */}
            {selectedEdge && (
                <Modal
                    open
                    onCancel={() => setSelectedEdge(null)}
                    footer={null}
                    width={440}
                    rootClassName="tk-surface-immersive tk-surface-deco tk-title-marked"
                    title={
                        <span className="flex items-center gap-2 text-[15px] font-semibold text-[#0F172A]">
                            <span className="ap-mark" aria-hidden />
                            关系详情
                        </span>
                    }
                    styles={{
                        content: { padding: 0 },
                        header: { background: 'transparent', borderBottom: '1px solid #E1EAF8', marginBottom: 0, padding: '12px 18px' },
                        body: { padding: '14px 18px 16px' },
                    }}
                >
                    <div className="mb-2 flex items-center gap-2">
                        <Tag
                            className="!m-0"
                            style={{ background: 'rgba(139,92,246,0.12)', color: '#6D3FD8', borderColor: 'rgba(139,92,246,0.30)' }}
                        >
                            {edgeLabelOf(selectedEdge) || '未命名关系'}
                        </Tag>
                        {edgeRelation?.join_verified != null && (
                            <span className="tk-mono text-[11.5px] text-[#66738F]">
                                join 验证 {edgeRelation.join_verified ? '通过' : '未通过'}
                            </span>
                        )}
                    </div>
                    {[
                        { label: '起点', value: classLabel(selectedEdge.source) },
                        { label: '终点', value: classLabel(selectedEdge.target) },
                        ...(edgeRelation
                            ? [
                                  { label: '判定方式', value: METHOD_LABEL[edgeRelation.method] || edgeRelation.method },
                                  {
                                      label: '关联字段',
                                      value: [edgeRelation.source_column, edgeRelation.target_column].filter(Boolean).join(' → '),
                                  },
                              ]
                            : []),
                    ]
                        .filter((r) => r.value)
                        .map((r) => (
                            <div
                                key={r.label}
                                className="flex items-baseline gap-3 py-1.5 text-[13px]"
                                style={{ borderTop: '1px solid rgba(47, 98, 216, 0.10)' }}
                            >
                                <span className="w-[52px] shrink-0 text-[#66738F]">{r.label}</span>
                                <span className="min-w-0 break-all text-[#1F2A44]" style={{ fontSize: 12 }}>
                                    {r.value}
                                </span>
                            </div>
                        ))}
                    {edgeRelation?.rationale && (
                        <div
                            className="mt-2 rounded-lg px-3 py-2 text-[12px] leading-[1.7] text-[#41506F]"
                            style={{ background: 'rgba(255,255,255,0.55)', borderLeft: '3px solid #F2B950' }}
                        >
                            <div className="mb-0.5 text-[11px] text-[#8B94AB]">判定说明</div>
                            {edgeRelation.rationale}
                        </div>
                    )}
                </Modal>
            )}
        </div>
    );
};

export default StructuredResultPage;
