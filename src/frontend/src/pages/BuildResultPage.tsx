import IdentityPanel from '../features/builder/graph/IdentityPanel';
import { useExplorerGraph } from '../features/graph-explorer/useExplorerGraph';
import ExplorerCanvas from '../components/OntologyGraph/ExplorerCanvas';
/**
 * 本体图谱查看页（2026-11-05 改版）：`/projects/:id/result` —— 只读图谱。
 * 构建结果明细（类/关系/实例/公理）已在项目详情页直接展示，本页专注图谱呈现：
 * 只读画布（类常显、右键类节点展开实例、点击节点/边看详情）。
 *
 * 2026-11-17 视觉对齐资产中心「已发布本体详情」：
 *   浅色外壳 + 内缩深色台面（.asset-workspace）→ 左栏深色信息面板（.asset-panel：
 *   身份 / 结构概览 / 图例 / 操作）→ 右侧占位工具条 + 类实例列表 + 画布。
 *   原来「白卡头部 + bg-gray-900 圆角块 + 浮在画布中央的工具条」那套是旧版拼装：
 *   头部白卡和深色画布硬切、工具条压在列表头上、列表树箭头和圆点不共线。
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { message, notifyError } from '../shared/feedback';
import { Button, Input, Modal, Tag, Tooltip, Tree } from 'antd';
import type { TreeProps } from 'antd/es/tree';
import {
    ArrowLeftOutlined, DatabaseOutlined,
    ExpandOutlined, SearchOutlined, ShrinkOutlined, UnorderedListOutlined,
} from '@ant-design/icons';

import { pipelineApi } from '../api/pipeline';
import { projectsApi } from '../api/projects';
import dataOntologyApi from '../api/dataOntology';
import StructuredResultPage from '../features/data-ontology/StructuredResultPage';
import { PROJECT_STATUS } from '../shared/projectStatus';
import { findTreeKeysByNodeId, makeInstanceTreeKey, treeNodeId } from '../shared/treeKey';
import { useTreeViewport } from '../shared/useTreeViewport';
import { useImeSafeSearch } from '../shared/useImeSafeSearch';
import { useBuilderStore } from '../features/builder/store';
import { spacingLabel } from '../components/OntologyGraph/graphLabels';
import DetailDrawer from '../features/graph-explorer/DetailDrawer';
// 图谱页外观（台面 / 左栏面板 / 玻璃按钮 / 间距滑杆 / 画布提示）与结构化图谱页共用一份样式
import '../features/graph-explorer/assetGraph.css';
import Navbar from '../components/Layout/Navbar';
import WorkspaceSkeleton from '../components/Layout/WorkspaceSkeleton';
import EmptyState from '../components/EmptyState';


/** 深色面板内部的分隔线：和画布的 #1A2233 同一档（与资产详情页同一个常量语义） */
const AP_DIV = 'rgba(255,255,255,0.07)';

/** 结构概览四个指标各自的色：直接取画布节点/关系的配色（类紫、实例蓝、关系青、属性琥珀），
 *  数字用同色相的浅一档——深底上淡彩数字立得住 */
const AP_STATS = [
    { key: 'classes', label: '类', color: '#B585F2', ink: '#C9AEF8' },
    { key: 'instances', label: '实例', color: '#5B8DEF', ink: '#9BC0F7' },
    { key: 'relations', label: '关系类型', color: '#5AC8FA', ink: '#8BDCF2' },
    { key: 'properties', label: '属性', color: '#F2B950', ink: '#F5D08C' },
] as const;

const fmtDate = (v?: string | null) =>
    v ? new Date(v).toLocaleDateString('zh-CN', { year: 'numeric', month: '2-digit', day: '2-digit' }) : '';

/**
 * 构建结果页入口：结构化项目走数据本体图谱页，其余走文档本体的图谱/构建结果。
 * 两者 URL 相同（`/projects/:id/result?tab=graph`）——用户从项目详情点「查看图谱」
 * 时不用关心这个项目是哪一类本体。
 */
const BuildResultPage: React.FC = () => {
    const { projectId } = useParams<{ projectId: string }>();
    const pid = Number(projectId);
    const [structuredReady, setStructuredReady] = useState<boolean | null>(null);

    useEffect(() => {
        let alive = true;
        dataOntologyApi
            .getStatus(pid)
            .then((value) => {
                if (alive) setStructuredReady(!!value?.has_sources && !!value?.ready);
            })
            .catch(() => {
                if (alive) setStructuredReady(false);
            });
        return () => { alive = false; };
    }, [pid]);

    if (structuredReady === null) return <WorkspaceSkeleton breadcrumbs={[{ title: '构建结果' }]} />;
    if (structuredReady) return <StructuredResultPage />;
    return <DocBuildResultPage />;
};

const DocBuildResultPage: React.FC = () => {
    const { projectId } = useParams<{ projectId: string }>();
    const navigate = useNavigate();
    const pid = Number(projectId);
    const {
        projectId: storeProjectId, projectName, projectStatus, domainName,
        projectDescription, projectUpdatedAt, loadProject,
    } = useBuilderStore();
    // 元数据属于"当前 pid"才算就绪：切换项目后 fetch 回来之前先显示占位而不是上一个项目的名字
    const projectReady = storeProjectId === pid;

    const [summary, setSummary] = useState<import('../api/pipeline').BuildSummary | null>(null);
    const [loading, setLoading] = useState(true);

    // 只读图谱（数据源 = 项目 graph_data）
    const [graphNodes, setGraphNodes] = useState<any[]>([]);
    const [audit, setAudit] = useState<import('../api/projects').ProjectGraphData['fact_audit']>();
    const [fusion, setFusion] = useState<React.ComponentProps<typeof IdentityPanel>['report']>();
    const [identity, setIdentity] = useState<number[] | null>(null);
    const [graphEdges, setGraphEdges] = useState<any[]>([]);
    const [focusRequest, setFocusRequest] = useState<{ nodeId: string; seq: number } | null>(null);
    const [expandedNodeIds, setExpandedNodeIds] = useState<Set<string>>(new Set());
    const [selectedNode, setSelectedNode] = useState<{ type: 'node'; id: string } | null>(null);
    const [selectedEdge, setSelectedEdge] = useState<any>(null);
    // 类/实例列表树（与资产中心同款）+ 展开收起所有实例
    const [summaryOpen, setSummaryOpen] = useState(() => window.innerWidth >= 1280);
    const [isLeftPanelExpanded, setIsLeftPanelExpanded] = useState(false);
    // 列表树搜索（2026-11-25）：输入框即时回显，组字结束/停顿 200ms 后才重算整棵树
    const {
        value: treeSearchValue,
        setValue: setTreeSearchValue,
        query: treeSearchQuery,
        inputProps: treeSearchInputProps,
    } = useImeSafeSearch(200);
    const treeViewport = useTreeViewport();
    const [manualExpandedKeys, setManualExpandedKeys] = useState<Set<string>>(new Set());
    // 节点间距（0–100）：控件摆在工具条里，值由页面持有再传给画布（受控模式）
    const [nodeSpacing, setNodeSpacing] = useState(50);
    // 大图分批加载：首屏仅取类节点与索引；实例按类按稳定 ID 游标懒加载
    const [totalInstanceCount, setTotalInstanceCount] = useState(0);
    const [classCounts, setClassCounts] = useState<Record<string, number>>({});
    const [instanceLoading, setInstanceLoading] = useState(false);
    const bundleRef = useRef(false);
    const classCountsRef = useRef<Record<string, number>>({});
    const loadedClassesRef = useRef<Set<string>>(new Set());
    const loadingClassesRef = useRef<Map<string, Promise<void>>>(new Map());
    const loadAbortRef = useRef<AbortController | null>(null);
    const snapshotRef = useRef<string | undefined>(undefined);

    const mergeGraphDelta = useCallback((nodes: any[], edges: any[]) => {
        if (!nodes.length && !edges.length) return;
        setGraphNodes(prev => {
            if (!prev.length) return nodes;
            const byId = new Map(prev.map(n => [String(n.id), n]));
            let changed = false;
            for (const n of nodes) {
                const key = String(n.id);
                if (!byId.has(key)) { byId.set(key, n); changed = true; }
            }
            return changed ? Array.from(byId.values()) : prev;
        });
        setGraphEdges(prev => {
            if (!prev.length) return edges;
            const byId = new Map(prev.map(e => [String(e.id), e]));
            let changed = false;
            for (const e of edges) {
                const key = String(e.id);
                if (!byId.has(key)) { byId.set(key, e); changed = true; }
            }
            return changed ? Array.from(byId.values()) : prev;
        });
    }, []);

    const loadInstances = useCallback(async (labels: string[], signal = loadAbortRef.current?.signal): Promise<void> => {
        if (!signal || signal.aborted) return;
        const snapshot = snapshotRef.current;
        const pendingClasses = loadingClassesRef.current;
        const wanted = Array.from(new Set(labels.filter(Boolean))).filter(
            label => !loadedClassesRef.current.has(label) && !loadingClassesRef.current.has(label));
        if (!wanted.length) {
            const pending = labels.map(l => loadingClassesRef.current.get(l)).filter(Boolean);
            if (pending.length) await Promise.all(pending.map(p => p!.catch(() => undefined)));
            return;
        }
        const promise = (async () => {
            setInstanceLoading(true);
            setInstanceError(false);
            try {
                const counts = classCountsRef.current;
                if (bundleRef.current && wanted.length > 1 && Object.keys(counts).every(k => !counts[k] || wanted.includes(k))) {
                    try {
                        const bundle = await projectsApi.getInstanceBundle(pid, signal);
                        if (signal.aborted) return;
                        if (snapshot !== bundle.snapshot_id) throw new Error('snapshot_changed');
                        if (bundle.nodes.length !== Object.values(counts).reduce((a, b) => a + b, 0)) {
                            throw new Error('invalid_bundle');
                        }
                        mergeGraphDelta(bundle.nodes, bundle.edges);
                        wanted.forEach(l => loadedClassesRef.current.add(l));
                        return;
                    } catch (e: any) {
                        if (signal.aborted) return;
                        if (![404, 413].includes(e?.response?.status) && e?.message !== 'invalid_bundle') throw e;
                        bundleRef.current = false;
                    }
                }
                // Accumulate pages off-screen. Rebuilding the full graph per page repeatedly
                // restarts layout and can expose incomplete routes on version changes.
                const nodes = new Map<string, any>();
                const edges = new Map<string, any>();
                const fetchGroup = async (group: string[]) => {
                    let cursor: string | null | undefined;
                    const seen = new Set<string>();
                    for (let pageNo = 0; pageNo < 200; pageNo += 1) {
                        if (signal.aborted) return;
                        const page = await projectsApi.getGraphInstances(pid, group, cursor, 2000, signal);
                        if (signal.aborted) return;
                        if (snapshot && snapshot !== page.snapshot_id) throw new Error('snapshot_changed');
                        if (!Array.isArray(page.nodes) || !Array.isArray(page.edges)) throw new Error('invalid_page');
                        for (const n of page.nodes) nodes.set(String(n.id), n);
                        for (const e of page.edges) edges.set(String(e.id), e);
                        if (!page.has_more) return;
                        if (!page.next_cursor || seen.has(page.next_cursor)) throw new Error('invalid_cursor');
                        seen.add(page.next_cursor);
                        cursor = page.next_cursor;
                    }
                    throw new Error('page_limit');
                };
                const groups: string[][] = Array.from({length: wanted.length >= 6 ? 3 : 1}, () => []);
                const sizes = groups.map(() => 0);
                for (const label of wanted.sort((a, b) => (counts[b] || 0) - (counts[a] || 0))) {
                    const i = sizes.indexOf(Math.min(...sizes));
                    groups[i].push(label);
                    sizes[i] += counts[label] || 1;
                }
                const results = await Promise.allSettled(groups.map(fetchGroup));
                if (signal.aborted) return;
                for (const result of results) if (result.status === 'rejected') throw result.reason;
                mergeGraphDelta(Array.from(nodes.values()), Array.from(edges.values()));
                wanted.forEach(l => loadedClassesRef.current.add(l));
            } catch (e: any) {
                if (e?.name === 'CanceledError' || e?.code === 'ERR_CANCELED') return;
                if (!signal.aborted) setInstanceError(true);
                if (!signal.aborted) message.error(e?.message === 'snapshot_changed'
                    ? '图谱版本已更新，请刷新后重新展开' : '实例分批加载失败，请稍后重试');
            } finally {
                wanted.forEach(l => pendingClasses.delete(l));
                if (!signal.aborted) setInstanceLoading(pendingClasses.size > 0);
            }
        })();
        wanted.forEach(l => loadingClassesRef.current.set(l, promise));
        await promise;
    }, [pid, mergeGraphDelta]);
    const load = useCallback(async () => {
        setLoading(true);
        loadAbortRef.current?.abort();
        const controller = new AbortController();
        loadAbortRef.current = controller;
        loadingClassesRef.current = new Map();
        setInstanceLoading(false);
        snapshotRef.current = undefined;
        try {
            // 首屏只取类节点与索引（index）；旧后端不支持时退回 light / 原版 graph-data。
            // 实例随后按类分批加载，避免 14k+ 实例阻塞首屏。
            const metadata = Promise.all([
                projectsApi.getProject(pid, { lean: true }).catch(() => null),
                pipelineApi.buildSummary(pid, { lean: true }).catch((e: any) => {
                    if (e?.name === 'CanceledError' || e?.code === 'ERR_CANCELED') return null;
                    if (!controller.signal.aborted) notifyError(e, '加载构建结果失败');
                    return null;
                }),
            ]);
            let graphData: import('../api/projects').ProjectGraphData | null = null;
            let indexMode = false;
            try {
                graphData = await projectsApi.getGraphIndex(pid, controller.signal);
                if (graphData?.projection === 'index' && Array.isArray(graphData.nodes) && Array.isArray(graphData.edges)) {
                    indexMode = true;
                } else {
                    graphData = null;
                }
            } catch (e: any) {
                if (e?.name === 'CanceledError' || e?.code === 'ERR_CANCELED') return;
                if ([401, 403, 429].includes(e?.response?.status)) throw e;
                if (e?.response?.status !== 404) graphData = null;
            }
            if (controller.signal.aborted) return;
            if (!graphData) {
                try {
                    graphData = await projectsApi.getGraphData(pid, { projection: 'light', signal: controller.signal });
                    if (!Array.isArray(graphData?.nodes) || !Array.isArray(graphData?.edges)) graphData = null;
                } catch (e: any) {
                    if (e?.name === 'CanceledError' || e?.code === 'ERR_CANCELED') return;
                    if ([401, 403, 429].includes(e?.response?.status)) throw e;
                    graphData = null;
                }
            }
            if (controller.signal.aborted) return;
            if (!graphData) {
                graphData = await projectsApi.getGraphData(pid, { signal: controller.signal });
                if (!Array.isArray(graphData?.nodes) || !Array.isArray(graphData?.edges)) {
                    throw new Error('图谱数据格式异常');
                }
            }
            if (controller.signal.aborted) return;
            const [project, summaryData] = await metadata;
            if (controller.signal.aborted) return;
            if (project) {
                snapshotRef.current = graphData.snapshot_id;
                setAudit(graphData?.fact_audit);
                setFusion(graphData?.identity_discovery);
                const ids = graphData?.identity_map;
                const candidates = graphData?.identity_candidates?.total_groups
                    ?? graphData?.identity_candidates?.groups?.length ?? 0;
                setIdentity(ids || candidates ? [ids?.objects?.length ?? 0, ids?.conflicts?.length ?? 0, ids?.missing?.length ?? 0, candidates] : null);
                setGraphNodes(graphData?.nodes || []);
                setGraphEdges(graphData?.edges || []);
                const indexedTotal = Number(graphData?.counts?.instances || 0);
                setTotalInstanceCount(indexedTotal);
                bundleRef.current = indexMode && graphData.instance_bundle === true;
                classCountsRef.current = graphData?.class_counts || {};
                setClassCounts(classCountsRef.current);
                loadedClassesRef.current = new Set();
                if (indexMode) {
                    const classLabels = Object.keys(graphData?.class_counts || {});
                    const classNodeLabels = (graphData?.nodes || [])
                        .map((n: any) => n?.data?.label).filter(Boolean);
                    const labels = classLabels.length ? classLabels : classNodeLabels;
                    // 小图直接补齐实例，保持小图原有交互；大图首屏只画类节点，展开时再分批取。
                    if (indexedTotal > 0 && indexedTotal <= 1000 && labels.length) {
                        await loadInstances(labels, controller.signal);
                        if (controller.signal.aborted) return;
                    }
                }
                void loadProject(pid, project);
            } else {
                void loadProject(pid);   // 兜底：失败也让 store 记录 loadError（左栏提示）
            }
            if (summaryData) setSummary(summaryData);
        } catch (error) {
            if (!controller.signal.aborted) notifyError(error, '图谱加载失败，请重试');
        } finally {
            if (loadAbortRef.current === controller) setLoading(false);
        }
    }, [pid, loadProject, loadInstances]);

    useEffect(() => {
        load();
        return () => loadAbortRef.current?.abort();
    }, [load]);
    // 左栏身份段（知识域 / 更新时间）走共享 store：由上面的 load() 用同一份 getProject 填充

    // 切到别的项目时先清掉上一个项目的摘要与图谱，避免路由参数直切时短暂显示旧数据
    useEffect(() => {
        setSummary(null);
        setIdentity(null);
        setAudit(undefined);
        setFusion(undefined);
        setGraphNodes([]);
        setGraphEdges([]);
        setManualExpandedKeys(new Set());
        setInstanceLoading(false);
        setInstanceError(false);
        setTotalInstanceCount(0);
        setClassCounts({});
        loadedClassesRef.current = new Set();
        loadingClassesRef.current = new Map();
        setExpandedNodeIds(new Set());
        setFocusRequest(null);
        setSelectedNode(null);
        setSelectedEdge(null);
    }, [pid]);

    // 只读画布直接使用展开后的完整视图。
    const { nodeById, classNodes, classToInstances, instanceToClass, displayNodes, displayEdges } =
        useExplorerGraph(graphNodes, graphEdges, expandedNodeIds);

    // ── 左侧列表树（与资产中心同款：类 → 实例）──
    const searching = !!treeSearchQuery.trim();
    const [instanceError, setInstanceError] = useState(false);
    const searchLabels = useMemo(() => Object.keys(classCounts).filter(k => classCounts[k] > 0), [classCounts]);
    const searchPending = searching && searchLabels.some(k => !loadedClassesRef.current.has(k));
    useEffect(() => {
        if (isLeftPanelExpanded && searching && searchLabels.length) void loadInstances(searchLabels);
    }, [isLeftPanelExpanded, treeSearchQuery, searchLabels, loadInstances]);
    const visibleKeys = searching ? null : manualExpandedKeys;
    const treeNodes = useMemo(() => {
        if (!isLeftPanelExpanded) return [];
        return classNodes.map((classNode) => {
            const title = classNode.data?.label || '未命名类';
            const classKey = String(classNode.id);
            // 同一实例可能多类归属（多条 instance_of）：去重 + 组合 key，
            // 否则 antd Tree 会报 "Same 'key' exist in the Tree"
            const ids = classToInstances.get(classKey) || [];
            const children = Array.from(new Set(!visibleKeys || visibleKeys.has(classKey) ? ids : [])).map((iid) => {
                const inst = nodeById.get(String(iid));
                return {
                    title: inst?.data?.label || '未命名实例',
                    key: makeInstanceTreeKey(classKey, String(iid)),
                    dataNodeId: String(iid),
                    icon: <span className="inline-block w-3 h-3 rounded-full" style={{ background: '#5B8DEF' }} />,
                    isLeaf: true,
                    searchableTitle: inst?.data?.label || '未命名实例',
                };
            });
            return {
                title,
                key: classKey,
                dataNodeId: classKey,
                icon: <span className="inline-block w-3 h-3 rounded-full" style={{ background: '#B585F2' }} />,
                children,
                isLeaf: !(ids.length || (classCounts[title] || 0) > 0),
                searchableTitle: title,
            };
        });
    }, [classNodes, classToInstances, nodeById, isLeftPanelExpanded, visibleKeys, classCounts]);

    const listTreeData = useMemo(() => {
        const nodes = treeNodes;
        const q = treeSearchQuery.trim().toLowerCase();
        if (!q) return nodes;
        return nodes
            .map((n: any) => {
                const children = (n.children || []).filter((c: any) => c.searchableTitle?.toLowerCase().includes(q));
                const self = n.searchableTitle?.toLowerCase().includes(q);
                if (!self && children.length === 0) return null;
                return { ...n, children: self ? n.children : children };
            })
            .filter(Boolean);
    }, [treeNodes, treeSearchQuery]);

    useEffect(() => {
        const q = treeSearchQuery.trim().toLowerCase();
        if (!q) return;
        const matches = listTreeData.filter((n: any) =>
            n.children?.some((c: any) => c.searchableTitle?.toLowerCase().includes(q)));
        const next = new Set<string>(matches.map((n: any) => n.key));
        setManualExpandedKeys(prev => prev.size === next.size && [...next].every(k => prev.has(k)) ? prev : next);
    }, [treeSearchQuery, listTreeData]);

    const listExpandableNodes = listTreeData.filter((n: any) => !n.isLeaf);
    const listTreeAllExpanded = listExpandableNodes.length > 0
        && listExpandableNodes.every((n: any) => manualExpandedKeys.has(n.key));

    const onTreeSelect: TreeProps['onSelect'] = (selectedKeys, info) => {
        if (selectedKeys.length === 0) return;
        setSelectedEdge(null);
        // 实例 key 是「类::inst::实例」组合键；选中详情要用真实图节点 id
        const id = treeNodeId(info.node) || String(selectedKeys[0]);
        const owner = instanceToClass.get(id);
        if (owner) setExpandedNodeIds(prev => prev.has(owner) ? prev : new Set([...prev,owner]));
        setFocusRequest(prev => ({nodeId:id, seq:(prev?.seq ?? 0)+1}));
        setSelectedNode({ type: 'node', id });
    };
    const treeSelectedKeys = useMemo(() => {
        if (!selectedNode) return [];
        const keys = findTreeKeysByNodeId(listTreeData as any[], selectedNode.id);
        return keys.length ? keys : [selectedNode.id];
    }, [listTreeData, selectedNode]);

    const applyTreeExpansion = (keys: Set<string>) => {
        setManualExpandedKeys(keys);
        setExpandedNodeIds(new Set(keys));
        const labels = Array.from(keys, k => nodeById.get(k)?.data?.label).filter(Boolean) as string[];
        if (labels.length && searchLabels.length) void loadInstances(labels);
    };
    const expandAllInstances = () => {
        const ids = new Set<string>();
        for (const node of classNodes) {
            const id = String(node.id);
            if (classCounts[node.data?.label] || classToInstances.get(id)?.length) ids.add(id);
        }
        if (!ids.size) message.info('当前没有实例节点');
        applyTreeExpansion(ids);
    };
    const collapseAllInstances = () => applyTreeExpansion(new Set());

    // 面包屑：项目名来自 store，未就绪时用「项目详情」占位，避免标题闪变
    const breadcrumbs = [
        { title: '首页', path: '/' },
        { title: '我的项目', path: '/my-projects' },
        {
            title: projectReady && projectName ? projectName : '项目详情',
            path: `/projects/${pid}`,
        },
        { title: '本体图谱' },
    ];

    if (loading || !summary) {
        // 加载态直接用最终构图（与资产详情同一套骨架），避免深色台面在数据到达时突然出现
        return <WorkspaceSkeleton breadcrumbs={breadcrumbs} />;
    }

    const statusMeta = PROJECT_STATUS[projectStatus] || PROJECT_STATUS.ready;

    // 结构概览：优先用构建摘要（口径与详情页一致），图谱没加载出来时不会掉成 0
    const statValue = (key: typeof AP_STATS[number]['key']) => {
        switch (key) {
            case 'classes': return summary.schema?.classes_total ?? 0;
            case 'instances': return summary.instances?.total ?? 0;
            case 'relations':
                // 关系类型数（与骨架/项目列表同口径），不再把类型边/层级边算成「关系」
                return summary.relation_stats?.relation_types
                    ?? summary.schema?.object_properties_total ?? 0;
            case 'properties':
                // 只数数据属性（与骨架管理/项目列表同口径）：对象属性已单独显示为
                // 「关系类型」，相加会重复计入（66 属性显示成 88，2026-12-09 反馈）
                return summary.schema?.datatype_properties_total ?? 0;
            default: return 0;
        }
    };
    const classCount = summary.schema?.classes_total ?? 0;
    const instanceCount = summary.instances?.total ?? 0;

    return (
        <div className="h-full flex flex-col app-canvas">
            <Navbar breadcrumbs={breadcrumbs} />
            <div className="asset-workspace flex-1 flex relative overflow-hidden m-4 sm:m-5 min-h-0">

                {/* ── 左栏：项目身份 + 结构概览 + 图例 + 操作 ──
                    原来这些（除了图例）挤在页面顶部一张白卡里，和深色画布硬切成两块；
                    并进深色面板后，整页只剩"一块台面"这一个材质 */}
                <div
                    id="graph-summary"
                    className={`${summaryOpen ? '' : 'hidden'} absolute inset-y-0 left-0 z-20 max-w-full w-[344px] xl:static xl:w-[328px] 2xl:w-[360px] flex-shrink-0 overflow-y-auto bg-[#101725] p-4`}
                    style={{ borderRight: '1px solid #1A2233' }}
                >
                    <div className="mb-2 flex justify-end xl:hidden">
                        <button type="button" className="ap-tool" onClick={() => setSummaryOpen(false)}>收起概览</button>
                    </div>
                    <div className="asset-panel">
                        {/* 身份段：名称 + 状态 + 一行元信息（知识域 · 更新时间） */}
                        <div className="border-b px-5 pb-3.5 pt-4" style={{ borderColor: AP_DIV }}>
                            <div className="flex items-start justify-between gap-4">
                                <div className="min-w-0 flex-1">
                                    {/* 项目名只占一行（2026-11-25）：原来 line-clamp-2 长名字会折成两行、
                                        末尾跟着省略号，把「已构建」标签挤在右上角；现在单行截断，
                                        和右侧标签之间留 16px，全名走原生悬停提示 */}
                                    <h1
                                        className="truncate text-[19px] font-semibold leading-7 text-[#F2F6FF]"
                                        title={projectReady ? projectName : undefined}
                                    >
                                        {projectReady && projectName ? projectName : '加载中…'}
                                    </h1>
                                    <div className="mt-1 text-[11.5px] text-[#8B94AB]">本体图谱 · 只读视图</div>
                                </div>
                                <Tag
                                    className="!m-0 shrink-0"
                                    style={{
                                        background: 'rgba(91,141,239,0.18)',
                                        color: '#9EC1FF',
                                        borderColor: 'rgba(91,141,239,0.36)',
                                    }}
                                >
                                    {statusMeta.text}
                                </Tag>
                            </div>
                            <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-[#8B94AB]">
                                {projectReady && domainName && (
                                    <span className="flex items-center gap-1">
                                        <DatabaseOutlined style={{ color: '#6E7B99' }} />{domainName}
                                    </span>
                                )}
                                {projectReady && projectUpdatedAt && (
                                    <span>{`更新 ${fmtDate(projectUpdatedAt)}`}</span>
                                )}
                            </div>
                        </div>

                        {/* 结构概览：类 / 实例 / 关系 / 属性。四项之间走竖向发丝线分列，
                            每项一枚同色小光点 + 浅一档的彩色等宽数字 */}
                        <div className="border-b px-5 py-3.5" style={{ borderColor: AP_DIV }}>
                            <div className="mb-2.5 flex items-center justify-between">
                                <span className="flex items-center gap-2 text-[13px] font-semibold text-[#E6EAF2]">
                                    <span className="ap-mark" aria-hidden />
                                    结构概览
                                </span>
                                <span className="tk-mono text-[10px] uppercase tracking-[0.16em] text-[#6E7B99]">graph</span>
                            </div>
                            <div className="grid grid-cols-4">
                                {AP_STATS.map((k, i) => (
                                    <div
                                        key={k.key}
                                        title={k.key === 'properties' ? '汇总各类与顶层声明的数据属性，按名称去重，不含关系类型' : undefined}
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
                                            {statValue(k.key)}
                                        </div>
                                    </div>
                                ))}
                            </div>
                        </div>

                        <IdentityPanel report={fusion} nodes={graphNodes} />
                        {identity?.some(Boolean) && (
                            <section className="border-b px-5 py-3.5" style={{ borderColor: AP_DIV }}>
                                <h3 className="mb-2 text-[13px] font-semibold text-[#E6EAF2]">对象身份核验</h3>
                                <div className="grid grid-cols-2 gap-x-4 gap-y-1 text-xs text-[#B5C3DD]">
                                    {['按键映射', '冲突组', '缺键记录', '候选组'].map((name, i) =>
                                        <div key={name} className="flex justify-between">{name}<b>{identity[i]}</b></div>)}
                                </div>
                                <p className="mt-2 text-[11px] text-[#94A6C6]">按类定义的身份键映射。候选组仅供核对。</p>
                            </section>
                        )}
                        {audit && (
                            <section className="border-b px-5 py-3.5 text-xs leading-6 text-[#B5C3DD]" style={{ borderColor: AP_DIV }}>
                                <h3 className="text-[13px] font-semibold text-[#E6EAF2]">抽取时关系核验</h3>
                                <div title="两端对象和关系均有引文，且来源切片存在">证据可定位 {audit.anchored} / {audit.total}</div>
                                <div>端点缺失 {audit.missing_endpoints} · 类型不符 {audit.incompatible}</div>
                                <div>基数冲突 {audit.cardinality} · 未声明 {audit.undeclared}</div>
                            </section>
                        )}
                        {summary.path_acceptance && (
                            <div className="border-b px-5 py-3 text-xs text-[#B5C3DD]" style={{ borderColor: AP_DIV }}>
                                最近 CQ 路径验收 {summary.path_acceptance.passed} / {summary.path_acceptance.total} 通过
                            </div>
                        )}
                        {/* 项目描述：有才渲染，没有就整段不出现（不摆"暂无描述"占位） */}
                        {projectReady && projectDescription && (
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



                        {/* 图例：配色与画布一致（深色主题档），圆点上带一层同色荧光。
                            面板最后一段，所以不画下边线（否则面板底部会多一条悬空的发丝线） */}
                        <div className="px-5 py-3.5">
                            <div className="mb-2 flex items-center gap-2 text-[13px] font-semibold text-[#E6EAF2]">
                                <span className="ap-mark" aria-hidden />
                                图例
                            </div>
                            <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-[12px] text-[#C6CEDF]">
                                <span className="flex items-center gap-1.5">
                                    <span
                                        className="h-[11px] w-[11px] rounded-full"
                                        style={{ background: '#B585F2', border: '2px solid #8F5BD9', boxShadow: '0 0 8px rgba(181,133,242,0.55)' }}
                                    />
                                    类
                                </span>
                                <span className="flex items-center gap-1.5">
                                    <span
                                        className="h-[11px] w-[11px] rounded-full"
                                        style={{ background: '#5B8DEF', border: '2px solid #3E6CC7', boxShadow: '0 0 8px rgba(91,141,239,0.55)' }}
                                    />
                                    实例
                                </span>
                                <span className="flex items-center gap-1.5">
                                    <span className="inline-block w-4" style={{ borderTop: '1.5px dashed #5B8DEF' }} />
                                    类型
                                </span>
                                <span className="flex items-center gap-1.5">
                                    <span className="inline-block w-4" style={{ borderTop: '1.5px solid #6E80B0' }} />
                                    关系
                                </span>
                            </div>
                        </div>
                    </div>
                </div>

                {/* ── 右侧：工具条 + 类实例列表 + 画布 ── */}
                <div className="flex-1 flex flex-col min-w-0 relative h-full" style={{ background: '#0F1420' }}>
                    {/* 顶部工具条（占位，不再是浮在画布上的两个簇）：左返回、右操作 */}
                    <div
                        className="flex min-h-12 flex-wrap items-center gap-2 px-3 py-1 flex-shrink-0"
                        style={{ borderBottom: '1px solid #1A2233' }}
                    >
                        <Button
                            icon={<ArrowLeftOutlined />}
                            onClick={() => navigate(`/projects/${pid}`)}
                            className="ap-ghost"
                        >
                            返回项目详情
                        </Button>
                        <Button className="ap-tool" aria-expanded={summaryOpen} aria-controls="graph-summary"
                            onClick={() => setSummaryOpen(open => !open)}>
                            {summaryOpen ? '收起概览' : '项目概览'}
                        </Button>
                        <div className="ml-auto flex flex-wrap items-center gap-3">
                            {/* 节点间距常显滑杆；窄屏整组隐藏，图仍可缩放/拖拽 */}
                            <label className="hidden xl:flex shrink-0 items-center gap-2">
                                <span className="whitespace-nowrap text-[11.5px] text-[#8B94AB]">节点间距</span>
                                <input
                                    type="range"
                                    min={0}
                                    max={100}
                                    value={nodeSpacing}
                                    onChange={(e) => setNodeSpacing(Number(e.target.value))}
                                    className="ap-range shrink-0"
                                    aria-label="节点间距"
                                    style={{
                                        '--ap-range-fill': `linear-gradient(90deg, #5B8DEF 0%, #8B5CF6 ${nodeSpacing}%, #24304A ${nodeSpacing}%, #24304A 100%)`,
                                    } as React.CSSProperties}
                                />
                                <span className="tk-mono w-[30px] shrink-0 whitespace-nowrap text-[11.5px]" style={{ color: '#9BC0F7' }}>
                                    {spacingLabel(nodeSpacing)}
                                </span>
                            </label>
                            <span className="hidden xl:block h-5 w-px" style={{ background: '#1A2233' }} aria-hidden />
                            <div className="flex items-center gap-1.5">
                                {/* 文案自己说明动作（2026-11-19）：展开中显示「收起实例」、收起时显示「展开实例」，
                                    不再靠悬停提示复述按钮要做什么 */}
                                <Button
                                    icon={Array.from(expandedNodeIds).length > 0 ? <ShrinkOutlined /> : <ExpandOutlined />}
                                    loading={instanceLoading && expandedNodeIds.size > 0}
                                    onClick={expandedNodeIds.size > 0 ? collapseAllInstances : expandAllInstances}
                                    className="ap-tool"
                                >
                                    {Array.from(expandedNodeIds).length > 0 ? '收起实例' : '展开实例'}
                                </Button>
                                <Button
                                    icon={<UnorderedListOutlined />}
                                    onClick={() => setIsLeftPanelExpanded((v) => !v)}
                                    className={`ap-tool ${isLeftPanelExpanded ? 'ap-tool-on' : ''}`}
                                >
                                    {isLeftPanelExpanded ? '收起列表' : '展开列表'}
                                </Button>
                            </div>
                        </div>
                    </div>

                    <div className="flex-1 flex overflow-hidden">
                        {/* 左侧列表：内层固定宽度、外层 overflow-hidden——收放时是"滑出/滑入"
                            而不是"挤扁"，否则树里的长标题会在动画中途折成两行 */}
                        <div
                            className={`transition-all duration-300 ease-in-out flex-shrink-0 relative overflow-hidden ${
                                isLeftPanelExpanded ? 'w-[240px] 2xl:w-[280px]' : 'w-0'
                            }`}
                            style={{
                                background: '#131A2A',
                                boxShadow: isLeftPanelExpanded ? '4px 0 12px rgba(0, 0, 0, 0.35)' : 'none',
                                borderRight: isLeftPanelExpanded ? '1px solid #1A2233' : 'none',
                            }}
                        >
                            <div className="h-full flex flex-col overflow-hidden min-w-[240px] 2xl:min-w-[280px]">
                                <div className="p-3 border-b flex-shrink-0" style={{ borderColor: '#1A2233' }}>
                                    <div className="flex items-center justify-between mb-2">
                                        <h3 className="flex items-center gap-2 text-[13px] font-semibold" style={{ color: '#E6EAF2' }}>
                                            <span className="ap-mark" aria-hidden />
                                            类与实例列表
                                        </h3>
                                        <div className="flex items-center gap-0.5">
                                            <Tooltip title={listTreeAllExpanded ? '全部收起' : '全部展开'}>
                                                <Button type="text" size="small" className="ap-icon-btn"
                                                    icon={listTreeAllExpanded ? <ShrinkOutlined /> : <ExpandOutlined />}
                                                    aria-label={listTreeAllExpanded ? '全部收起' : '全部展开'}
                                                    onClick={() => applyTreeExpansion(listTreeAllExpanded
                                                        ? new Set()
                                                        : new Set(listExpandableNodes.map((n: any) => n.key)))} />
                                            </Tooltip>
                                        </div>
                                    </div>
                                    <Input
                                        className="asset-inst-search"
                                        placeholder="搜索类或实例…"
                                        size="small"
                                        value={treeSearchValue}
                                        onChange={(e) => setTreeSearchValue(e.target.value)}
                                        {...treeSearchInputProps}
                                        allowClear
                                        prefix={<SearchOutlined style={{ color: '#6E7B99' }} />}
                                    />
                                </div>
                                <div ref={treeViewport.ref} className="graph-tree-viewport min-h-0 flex-1 overflow-auto p-2">
                                    {searchPending && !instanceError ? (
                                        <div role="status" className="p-4 text-center text-[#9BC0F7]">正在检索全部实例…</div>
                                    ) : searchPending ? (
                                        <Button type="link" onClick={() => void loadInstances(searchLabels)}>实例加载失败，点击重试</Button>
                                    ) : searching && listTreeData.length === 0 ? (
                                        <EmptyState
                                            tone="dark"
                                            className="h-full min-h-[220px]"
                                            title="没有找到匹配的类或实例"
                                            hint="换个关键词试试，或清除搜索查看全部"
                                            actionText="清除搜索"
                                            onAction={() => setTreeSearchValue('')}
                                        />
                                    ) : (
                                        <Tree height={treeViewport.height} virtual
                                            showIcon
                                            expandedKeys={Array.from(manualExpandedKeys)}
                                            onExpand={keys => applyTreeExpansion(new Set(keys.map(String)))}
                                            selectedKeys={treeSelectedKeys}
                                            onSelect={onTreeSelect}
                                            treeData={listTreeData as any}
                                            blockNode
                                            className="asset-inst-tree"
                                        />
                                    )}
                                </div>
                                <div className="p-3 border-t flex-shrink-0" style={{ borderColor: '#1A2233', background: 'rgba(15, 20, 32, 0.6)' }}>
                                    <div className="flex items-center justify-between text-xs" style={{ color: '#8B94AB' }}>
                                        <span className="flex items-center">
                                            <span className="inline-block w-2 h-2 rounded-full mr-1.5" style={{ background: '#B585F2', boxShadow: '0 0 6px rgba(181,133,242,0.7)' }} />
                                            类：<span className="tk-mono ml-1" style={{ color: '#C9AEF8' }}>{classCount}</span>
                                        </span>
                                        <span className="flex items-center">
                                            <span className="inline-block w-2 h-2 rounded-full mr-1.5" style={{ background: '#5B8DEF', boxShadow: '0 0 6px rgba(91,141,239,0.7)' }} />
                                            实例：<span className="tk-mono ml-1" style={{ color: '#9BC0F7' }}>{totalInstanceCount || instanceCount}</span>
                                        </span>
                                    </div>
                                </div>
                            </div>
                        </div>

                        {/* 画布 */}
                        <div className="flex-1 flex flex-col min-w-0 relative h-full">
                            <div className="flex-1 relative min-h-0">
                                <div className="absolute inset-0">
                                    <ExplorerCanvas focusRequest={focusRequest}
                                        spacing={nodeSpacing}
                                        totalInstances={totalInstanceCount || undefined}
                                        nodes={displayNodes}
                                        edges={displayEdges}
                                        onNodeClick={(node: any) => {
                                            setSelectedEdge(null);
                                            setSelectedNode(node ? { type: 'node', id: node.id } : null);
                                        }}
                                        onEdgeClick={(edge: any) => {
                                            setSelectedNode(null);
                                            setSelectedEdge(edge);
                                        }}
                                        onNodeRightClick={(node: any) => {
                                            if (!node) return;
                                            const nid = String(node.id);
                                            const willExpand = !expandedNodeIds.has(nid);
                                            setExpandedNodeIds((prev) => {
                                                const next = new Set(prev);
                                                if (next.has(nid)) next.delete(nid);
                                                else next.add(nid);
                                                return next;
                                            });
                                            if (willExpand && node.data?.label) void loadInstances([String(node.data.label)]);
                                        }}
                                    />
                                </div>
                            </div>
                        </div>
                    </div>
                </div>
            </div>

            {/* 节点详情：与实例探索一致的 DetailDrawer（只读展示） */}
            <DetailDrawer
                projectId={pid}
                selection={selectedNode}
                onClose={() => setSelectedNode(null)}
                onNavigateNode={(nid: string) => setSelectedNode({ type: 'node', id: nid })}
                onExpandNode={(nid: string) => {
                    setExpandedNodeIds((prev) => {
                        const next = new Set(prev);
                        next.add(String(nid));
                        return next;
                    });
                }}
            />

            {/* 边详情：轻量弹窗。与详情抽屉同一套语言——冷蓝底 + 彩条标题 + 细线行 + 等宽 id，
                不再是白底黑字的三行纯文本（padding 归零：.ant-modal-content 自带一圈内边距） */}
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
                        // 冷蓝底由全局 --surface-immersive 统一提供（与详情抽屉同色值）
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
                            {selectedEdge.data?.label || selectedEdge.data?.relation || '未命名关系'}
                        </Tag>
                        {selectedEdge.data?.inferred && <span>规则推导</span>}
                        {selectedEdge.data?.archived && <span>已归档</span>}
                        {selectedEdge.data?.confidence != null && (
                            <span className="tk-mono text-[11.5px] text-[#66738F]">
                                置信 {Number(selectedEdge.data.confidence).toFixed(2)}
                            </span>
                        )}
                    </div>
                    {[
                        {
                            label: '起点',
                            value: graphNodes.find((n) => n.id === selectedEdge.source)?.data?.label
                                || String(selectedEdge.source),
                        },
                        {
                            label: '终点',
                            value: graphNodes.find((n) => n.id === selectedEdge.target)?.data?.label
                                || String(selectedEdge.target),
                        },
                    ].map((r) => (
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
                    {selectedEdge.data?.source_quote && (
                        <div
                            className="mt-2 rounded-lg px-3 py-2 text-[12px] leading-[1.7] text-[#41506F]"
                            style={{ background: 'rgba(255,255,255,0.55)', borderLeft: '3px solid #F2B950' }}
                        >
                            <div className="mb-0.5 text-[11px] text-[#8B94AB]">证据</div>
                            {selectedEdge.data.source_quote}
                        </div>
                    )}
                </Modal>
            )}
        </div>
    );
};

export default BuildResultPage;
