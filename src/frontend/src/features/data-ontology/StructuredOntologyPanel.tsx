import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Button, Card, Drawer, Empty, Select, Space, Table, Tag, Tooltip, message } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import {
    ApartmentOutlined,
    FundOutlined,
    NodeIndexOutlined,
    PartitionOutlined,
    ReloadOutlined,
    SyncOutlined,
    TagsOutlined,
} from '@ant-design/icons';
import { useNavigate } from 'react-router-dom';
import DecoConstellation from '../../components/DecoConstellation';
import dataOntologyApi, {
    type CompileRun,
    type Metric,
    type Relationship,
    type StructuredStatus,
    type Term,
} from '../../api/dataOntology';
import StageProgress from './StageProgress';
import { fmtServerTime, serverTime } from './time';

const RUNNING_STATES = ['queued', 'running', 'pending'];

/** 构建状态 → 中文（与向导口径一致） */
const STAGE_RUN_LABEL: Record<string, string> = {
    completed: '已完成',
    running: '进行中',
    queued: '排队中',
    pending: '等待中',
    failed: '失败',
};

/** 结果抽屉的四种明细（点统计格子打开） */
type ResultDrawer = 'terms' | 'attributes' | 'relations' | 'metrics' | null;

interface Props {
    projectId: number;
    /** 数据本体就绪/状态变化时通知外层（比如隐藏文档构建区） */
    onStatus?: (status: StructuredStatus | null) => void;
}

/**
 * 项目详情页里的「数据本体」板块（2026-12-11 重排）。
 *
 * 版面与文档本体的「本体构建」一致：上面是构建过程（只讲这次跑了什么），
 * 下面是构建结果（类=业务术语 / 属性 / 关系 / 指标 四格统计），
 * 明细点格子开抽屉看；图谱另开一页（/projects/:id/result?tab=graph），
 * 与文档构建结果的「查看图谱」同一个入口，不再在详情页里塞 92vw 弹层。
 *
 * 数据本体是独立模块——这个组件只调 /api/data-ontology，不碰文档本体的任何接口。
 */
const StructuredOntologyPanel: React.FC<Props> = ({ projectId, onStatus }) => {
    const navigate = useNavigate();
    const [status, setStatus] = useState<StructuredStatus | null>(null);
    const [sourceId, setSourceId] = useState<number | undefined>();
    const [run, setRun] = useState<CompileRun | null>(null);
    const [terms, setTerms] = useState<Term[]>([]);
    const [relations, setRelations] = useState<Relationship[]>([]);
    const [metrics, setMetrics] = useState<Metric[]>([]);
    const [drawer, setDrawer] = useState<ResultDrawer>(null);
    const [busy, setBusy] = useState(false);
    const pollRef = useRef<number | null>(null);

    const loadStatus = useCallback(async () => {
        try {
            const value = await dataOntologyApi.getStatus(projectId);
            setStatus(value);
            onStatus?.(value);
            setSourceId((current) => {
                if (current && value.sources.some((s) => s.id === current)) return current;
                return value.default_source_id ?? value.sources[0]?.id;
            });
        } catch {
            setStatus(null);
            onStatus?.(null);
        }
    }, [projectId, onStatus]);

    const loadRun = useCallback(async (sid: number) => {
        try {
            setRun(await dataOntologyApi.getLatestRun(sid));
        } catch {
            setRun(null);
        }
    }, []);

    const loadSemantic = useCallback(
        async (sid: number) => {
            const [t, r, m] = await Promise.all([
                dataOntologyApi.listTerms(projectId, sid).catch(() => []),
                dataOntologyApi.listRelationships(projectId, sid).catch(() => []),
                dataOntologyApi.listMetrics(projectId, sid).catch(() => []),
            ]);
            setTerms(t);
            setRelations(r);
            setMetrics(m);
        },
        [projectId],
    );

    useEffect(() => {
        void loadStatus();
    }, [loadStatus]);

    useEffect(() => {
        if (!sourceId) {
            setRun(null);
            setTerms([]);
            setRelations([]);
            setMetrics([]);
            return;
        }
        void loadRun(sourceId);
        void loadSemantic(sourceId);
    }, [sourceId, loadRun, loadSemantic]);

    // 构建中：3 秒轮询进度；跑到终态就停并补一次语义数据
    useEffect(() => {
        const stop = () => {
            if (pollRef.current !== null) {
                window.clearInterval(pollRef.current);
                pollRef.current = null;
            }
        };
        stop();
        if (!sourceId || !run || !RUNNING_STATES.includes(run.status)) return stop;
        pollRef.current = window.setInterval(() => {
            void dataOntologyApi
                .getRun(run.id)
                .then((value) => {
                    setRun(value);
                    if (!RUNNING_STATES.includes(value.status)) {
                        stop();
                        void loadStatus();
                        void loadSemantic(sourceId);
                    }
                })
                .catch(() => undefined);
        }, 3000);
        return stop;
    }, [run, sourceId, loadStatus, loadSemantic]);

    const source = useMemo(
        () => status?.sources.find((s) => s.id === sourceId) ?? null,
        [status, sourceId],
    );

    const rebuild = async () => {
        if (!sourceId) return;
        setBusy(true);
        try {
            const started = await dataOntologyApi.compileSourceAsync(sourceId, true);
            message.success('已开始重新构建，进度会在这里实时更新');
            if (started?.run_id) {
                setRun(await dataOntologyApi.getRun(started.run_id).catch(() => null));
            } else {
                await loadRun(sourceId);
            }
        } catch (error: any) {
            message.error(error?.response?.data?.detail || '启动构建失败');
        } finally {
            setBusy(false);
        }
    };

    if (!status?.has_sources) {
        return (
            <Card size="small">
                <Empty description="该项目还没有接入结构化数据源（在「我的项目 → 新建项目」里选「使用结构化数据构建」接入）" />
            </Card>
        );
    }

    const running = !!run && RUNNING_STATES.includes(run.status);
    const completed = run?.status === 'completed';

    // 属性数：术语下的字段累加最准（run.stats.attributes 在增量/老运行里常常是 0）
    const attributeCount = terms.reduce((sum, term) => sum + term.attributes.length, 0);
    const tableCount = source?.tables ?? 0;

    // 四格统计（与文档构建结果同一套视觉：色彩 + 淡底图标块，点击看明细）
    const statCards = [
        {
            key: 'terms' as ResultDrawer,
            title: '类（业务术语）',
            value: terms.length,
            c: '#6D3FD8',
            t: 'rgba(139,92,246,0.16)',
            icon: <TagsOutlined />,
            hint: '每张表映射成一个业务对象',
        },
        {
            key: 'attributes' as ResultDrawer,
            title: '属性',
            value: attributeCount,
            c: '#0E8A6D',
            t: 'rgba(52,195,164,0.16)',
            icon: <ApartmentOutlined />,
            hint: '字段落到类上，可展开查看',
        },
        {
            key: 'relations' as ResultDrawer,
            title: '关系',
            value: relations.length,
            c: '#1B87AD',
            t: 'rgba(27,135,173,0.14)',
            icon: <PartitionOutlined />,
            hint: '表与表之间的连接方向',
        },
        {
            key: 'metrics' as ResultDrawer,
            title: '指标',
            value: metrics.length,
            c: '#B8790F',
            t: 'rgba(242,185,80,0.24)',
            icon: <FundOutlined />,
            hint: '可直接查询的业务口径',
        },
    ];

    const termColumns: ColumnsType<Term> = [
        { title: '业务术语', dataIndex: 'name', width: 200 },
        { title: '说明', dataIndex: 'description', ellipsis: true },
        {
            title: '属性',
            width: 380,
            render: (_: unknown, term: Term) => (
                <Space size={[4, 4]} wrap>
                    {term.attributes.slice(0, 6).map((attr) => (
                        <Tooltip key={attr.id} title={attr.source_column}>
                            <Tag>{attr.display_name || attr.name}</Tag>
                        </Tooltip>
                    ))}
                    {term.attributes.length > 6 && <Tag>…共 {term.attributes.length}</Tag>}
                </Space>
            ),
        },
    ];

    const attributeColumns: ColumnsType<{ key: number; term: string; name: string; column: string; datatype: string | null }> = [
        { title: '类（业务术语）', dataIndex: 'term', width: 180 },
        { title: '属性', dataIndex: 'name', width: 200 },
        { title: '源字段', dataIndex: 'column', ellipsis: true },
        { title: '类型', dataIndex: 'datatype', width: 120, render: (v: string | null) => v || '—' },
    ];

    const relationColumns: ColumnsType<Relationship> = [
        {
            title: '从',
            width: 300,
            render: (_: unknown, rel: Relationship) => (
                <span className="text-[12.5px]">{rel.source_table}.{rel.source_column}</span>
            ),
        },
        {
            title: '到',
            width: 300,
            render: (_: unknown, rel: Relationship) => (
                <span className="text-[12.5px]">{rel.target_table}.{rel.target_column}</span>
            ),
        },
        { title: '方式', dataIndex: 'method', width: 130, render: (v: string) => <Tag>{v}</Tag> },
        {
            title: 'join 验证',
            dataIndex: 'join_verified',
            width: 100,
            render: (v: boolean | null) => (v ? <Tag color="green">通过</Tag> : '—'),
        },
    ];

    const metricColumns: ColumnsType<Metric> = [
        { title: '指标', dataIndex: 'name', width: 200 },
        { title: '说明', dataIndex: 'description', ellipsis: true },
        { title: 'SQL', dataIndex: 'expression', ellipsis: true },
        { title: '来源', dataIndex: 'source', width: 100 },
    ];

    const attributeRows = terms.flatMap((term) =>
        term.attributes.map((attr) => ({
            key: attr.id,
            term: term.name,
            name: attr.display_name || attr.name,
            column: attr.source_column,
            datatype: attr.datatype,
        })),
    );

    const drawerTitle: Record<Exclude<ResultDrawer, null>, string> = {
        terms: `类（业务术语）· ${terms.length} 个`,
        attributes: `属性 · ${attributeRows.length} 个`,
        relations: `关系 · ${relations.length} 条`,
        metrics: `指标 · ${metrics.length} 个`,
    };

    return (
        <Card
            size="small"
            title={
                <Space size={8}>
                    <span>数据本体</span>
                    {source && (
                        <>
                            <Tag color="blue">{source.name}</Tag>
                            <Tag>{source.dialect}</Tag>
                            {source.compiled ? <Tag color="green">已构建</Tag> : <Tag>未构建</Tag>}
                        </>
                    )}
                    {running && <Tag color="processing">构建中</Tag>}
                </Space>
            }
            extra={
                <Space size={8}>
                    {(status?.sources.length ?? 0) > 1 && (
                        <Select
                            size="small"
                            style={{ width: 220 }}
                            value={sourceId}
                            onChange={(v) => setSourceId(v)}
                            options={(status?.sources || []).map((s) => ({
                                value: s.id,
                                label: `${s.name}（${s.terms} 术语）`,
                            }))}
                        />
                    )}
                    <Button size="small" icon={<SyncOutlined />} loading={busy || running}
                            disabled={!sourceId || running} onClick={() => void rebuild()}>
                        {source?.compiled ? '重新构建' : '开始构建'}
                    </Button>
                    <Tooltip title="刷新状态">
                        <Button size="small" icon={<ReloadOutlined />}
                                onClick={() => { void loadStatus(); if (sourceId) { void loadRun(sourceId); void loadSemantic(sourceId); } }} />
                    </Tooltip>
                </Space>
            }
        >
            {/* ── 上：构建过程 ─────────────────────────────────────────── */}
            <div className="text-[12.5px] font-semibold text-[#2B3A55]">构建过程</div>
            <div className="mb-1.5 mt-0.5 text-[11.5px] text-[#8A94AB]">
                {run ? (
                    <>
                        {running ? '正在构建，进度实时更新' : '最近一次构建'}
                        <span className="mx-1.5">·</span>
                        任务 <span className="tk-mono">#{run.id}</span>
                        <span className="mx-1.5">·</span>
                        {STAGE_RUN_LABEL[run.status] || run.status}
                        {run.finished_at && (
                            <>
                                <span className="mx-1.5">·</span>
                                完成 {fmtServerTime(run.finished_at)}
                            </>
                        )}
                    </>
                ) : (
                    '还没有构建记录：点右上角「开始构建」'
                )}
            </div>
            {run ? (
                <StageProgress
                    stages={run.stages}
                    finished={!running}
                    error={run.status === 'failed' ? run.error : null}
                    listMaxHeight={380}
                    startedAtMs={run.started_at ? serverTime(run.started_at) : undefined}
                    finishedAtMs={run.finished_at ? serverTime(run.finished_at) : undefined}
                />
            ) : (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description=" " styles={{ image: { height: 40 } }}>
                    <Button type="primary" size="small" icon={<SyncOutlined />} loading={busy}
                            disabled={!sourceId} onClick={() => void rebuild()}>
                        开始构建
                    </Button>
                </Empty>
            )}

            {/* ── 下：构建结果 ─────────────────────────────────────────── */}
            {completed && (
                <div className="mt-4">
                    <div className="flex flex-wrap items-center gap-2">
                        <span className="text-[12.5px] font-semibold text-[#2B3A55]">构建结果</span>
                        <span className="text-[11.5px] text-[#8A94AB]">
                            共 {tableCount.toLocaleString('zh-CN')} 张表 · 点格子看明细
                        </span>
                        <Button
                            size="small"
                            type="primary"
                            ghost
                            className="ml-auto"
                            icon={<NodeIndexOutlined />}
                            onClick={() => navigate(`/projects/${projectId}/result?tab=graph`)}
                        >
                            查看图谱
                        </Button>
                    </div>
                    <div
                        className="relative mt-2 overflow-hidden rounded-[12px] border border-[rgba(91,141,239,0.18)]"
                        style={{
                            background:
                                'radial-gradient(520px 220px at 100% 0%, rgba(91,141,239,0.16), transparent 72%),'
                                + 'radial-gradient(420px 240px at 0% 100%, rgba(139,92,246,0.09), transparent 74%),'
                                + 'linear-gradient(150deg, #FBFDFF 0%, #F1F7FF 58%, #EDF3FE 100%)',
                        }}
                    >
                        <DecoConstellation
                            id="sdb-stats"
                            className="pointer-events-none absolute -bottom-5 -right-6 h-[170px] w-[440px] opacity-70"
                            style={{ transform: 'scaleY(-1)' }}
                        />
                        <div className="sdb-stat-grid relative">
                            {statCards.map((st) => (
                                <button
                                    key={st.title}
                                    type="button"
                                    className="flex items-center justify-between gap-2 px-3.5 py-3 text-left transition-colors hover:bg-[rgba(91,141,239,0.05)]"
                                    onClick={() => setDrawer(st.key)}
                                    title={st.hint}
                                >
                                    <span className="min-w-0">
                                        <span className="flex items-center gap-1.5 text-[11.5px] text-[#8A94AB]">
                                            <span
                                                className="h-[6px] w-[6px] flex-none rounded-full"
                                                style={{ background: st.c, boxShadow: `0 0 0 3px ${st.t}` }}
                                            />
                                            {st.title}
                                        </span>
                                        <span
                                            className="tk-mono mt-1.5 block text-[23px] font-semibold leading-none"
                                            style={{ color: st.c }}
                                        >
                                            {Number(st.value ?? 0).toLocaleString('zh-CN')}
                                        </span>
                                    </span>
                                    <span
                                        className="flex h-8 w-8 flex-none items-center justify-center rounded-[9px] text-[15px]"
                                        style={{ background: st.t, color: st.c }}
                                    >
                                        {st.icon}
                                    </span>
                                </button>
                            ))}
                        </div>
                    </div>
                </div>
            )}

            {/* 指标带分列（与 BuildResultsPanel 的 .br-stat-grid 同一套规则）：
                四格透明，竖/横发丝线分列；窄屏两列、宽屏四列 */}
            <style>{`
                .sdb-stat-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
                .sdb-stat-grid > button { position: relative; }
                .sdb-stat-grid > button::before {
                    content: ''; position: absolute; left: 0; top: 12px; bottom: 12px;
                    width: 1px; background: rgba(91, 141, 239, 0.14);
                }
                .sdb-stat-grid > button:nth-child(2n + 1)::before { display: none; }
                .sdb-stat-grid > button:nth-child(n + 3)::after {
                    content: ''; position: absolute; left: 14px; right: 14px; top: 0; height: 1px;
                    background: rgba(91, 141, 239, 0.14);
                }
                @media (min-width: 900px) {
                    .sdb-stat-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }
                    .sdb-stat-grid > button::before { display: block; }
                    .sdb-stat-grid > button:first-child::before { display: none; }
                    .sdb-stat-grid > button::after { display: none !important; }
                }
            `}</style>

            <Drawer
                open={drawer !== null}
                onClose={() => setDrawer(null)}
                width={drawer === 'attributes' || drawer === 'terms' ? 860 : 960}
                title={drawer ? drawerTitle[drawer] : ''}
                destroyOnHidden
            >
                {drawer === 'terms' && (
                    <Table size="small" rowKey="id" dataSource={terms} columns={termColumns}
                           pagination={{ pageSize: 10, size: 'small' }} />
                )}
                {drawer === 'attributes' && (
                    <Table size="small" rowKey="key" dataSource={attributeRows} columns={attributeColumns}
                           pagination={{ pageSize: 15, size: 'small' }} />
                )}
                {drawer === 'relations' && (
                    <Table size="small" rowKey="id" dataSource={relations} columns={relationColumns}
                           pagination={{ pageSize: 10, size: 'small' }} />
                )}
                {drawer === 'metrics' && (
                    <Table size="small" rowKey="id" dataSource={metrics} columns={metricColumns}
                           pagination={{ pageSize: 10, size: 'small' }} />
                )}
            </Drawer>
        </Card>
    );
};

export default StructuredOntologyPanel;
