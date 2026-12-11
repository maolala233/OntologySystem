import React, { useMemo } from 'react';
import { Button, Drawer, Table, Tag, Typography } from 'antd';
import { ExpandOutlined, SendOutlined } from '@ant-design/icons';
import { DETAIL_CSS } from '../graph-explorer/DetailDrawer';
import type { GraphData, Metric, Relationship, Term } from '../../api/dataOntology';
import { KIND_META, METHOD_LABEL, kindOf, readableEdgeLabel } from './graphLabels';

/**
 * 结构化数据本体的「节点详情」抽屉（2026-12-11）。
 *
 * 版式复用文档本体 `DetailDrawer` 的同一套样式（`DETAIL_CSS`：彩条小标题 + 细线描述表 +
 * 透底表格 + 冷蓝底抽屉 + 右上「在画布中聚焦 / 邻域展开」），这样 3820 与 3833 的
 * 「查看」是同一个东西，只有分区内容不同：
 *   业务术语 → 基本信息 / 属性 / 指标 / 表间关系
 *   数据表   → 基本信息 / 语义 / 表间关系
 *   属性     → 基本信息 / 字段说明
 *   指标     → 基本信息 / 口径 SQL
 *   术语家族 → 基本信息 / 成员
 */

function Section({ title, extra, children }: { title: React.ReactNode; extra?: React.ReactNode; children: React.ReactNode }) {
    return (
        <section className="mb-5">
            <div className="dd-section-head">
                <span className="dd-mark" aria-hidden />
                <Typography.Text strong className="text-[13px] text-[#1F2A44]">{title}</Typography.Text>
                {extra && <span className="ml-auto">{extra}</span>}
            </div>
            {children}
        </section>
    );
}

const Row: React.FC<{ label: string; children: React.ReactNode }> = ({ label, children }) => (
    <div className="flex gap-3 border-b py-1.5 text-[12.5px] last:border-b-0" style={{ borderColor: 'rgba(47,98,216,0.10)' }}>
        <span className="w-[88px] flex-none" style={{ color: '#66738F' }}>{label}</span>
        <span className="min-w-0 break-words" style={{ color: '#1F2A44' }}>{children}</span>
    </div>
);

interface Props {
    node: { id: string; label: string; kind: string; [key: string]: any } | null;
    graph: GraphData | null;
    terms: Term[];
    metrics: Metric[];
    relations: Relationship[];
    onClose: () => void;
    onNavigate: (nodeId: string) => void;
    onFocus: (nodeId: string) => void;
    onExpand: (nodeId: string) => void;
}

const StructuredNodeDrawer: React.FC<Props> = ({
    node, graph, terms, metrics, relations, onClose, onNavigate, onFocus, onExpand,
}) => {
    const kind = node ? kindOf(node.id) : 'term';
    const rawId = node ? node.id.split(':').slice(1).join(':') : '';

    const term = useMemo(
        () => (kind === 'term' ? terms.find((t) => String(t.id) === rawId) : undefined),
        [kind, rawId, terms],
    );
    const metric = useMemo(
        () => (kind === 'metric' ? metrics.find((m) => String(m.id) === rawId) : undefined),
        [kind, rawId, metrics],
    );
    const attribute = useMemo(() => {
        if (kind !== 'attribute') return undefined;
        for (const t of terms) {
            const hit = t.attributes.find((a) => String(a.id) === rawId);
            if (hit) return { term: t, attr: hit };
        }
        return undefined;
    }, [kind, rawId, terms]);

    const degree = useMemo(() => {
        if (!node) return 0;
        return (graph?.edges || []).filter((e) => e.source === node.id || e.target === node.id).length;
    }, [graph, node]);

    const neighbors = useMemo(() => {
        if (!node) return [] as Array<{ id: string; label: string; edge: string }>;
        const nodes = new Map((graph?.nodes || []).map((n) => [n.id, n]));
        const out: Array<{ id: string; label: string; edge: string }> = [];
        (graph?.edges || []).forEach((e) => {
            const otherId = e.source === node.id ? e.target : e.target === node.id ? e.source : null;
            if (!otherId) return;
            out.push({ id: otherId, label: nodes.get(otherId)?.label || otherId, edge: readableEdgeLabel(e) });
        });
        return out;
    }, [graph, node]);

    /** 该术语对应的数据表（表→术语 的「表示」边） */
    const tables = useMemo(() => {
        if (!node) return [] as string[];
        const nodes = new Map((graph?.nodes || []).map((n) => [n.id, n]));
        return (graph?.edges || [])
            .filter((e) => e.target === node.id && kindOf(e.source) === 'table')
            .map((e) => nodes.get(e.source)?.label || e.source);
    }, [graph, node]);

    const termRelations = useMemo(() => {
        if (!term) return [] as Relationship[];
        const tableNames = new Set(tables.map((t) => t.split('.').pop() || t));
        return relations.filter(
            (r) => tableNames.has(r.source_table || '') || tableNames.has(r.target_table || ''),
        );
    }, [relations, tables, term]);

    const termMetrics = useMemo(() => {
        if (!node) return [] as Metric[];
        const owned = (graph?.edges || [])
            .filter((e) => e.source === node.id && kindOf(e.target) === 'metric')
            .map((e) => e.target.split(':').slice(1).join(':'));
        return metrics.filter((m) => owned.includes(String(m.id)));
    }, [graph, metrics, node]);

    return (
        <>
            <style>{DETAIL_CSS}</style>
            <Drawer
                open={!!node}
                onClose={onClose}
                width={560}
                rootClassName="dd-drawer tk-surface-immersive"
                title={
                    <span className="flex items-center gap-2 text-[15px] font-semibold text-[#0F172A]">
                        <span className="dd-mark" aria-hidden />
                        节点详情
                    </span>
                }
                extra={node ? (
                    <span className="flex items-center gap-1.5">
                        <Button size="small" className="dd-action" icon={<SendOutlined />}
                                onClick={() => onFocus(node.id)}>
                            在画布中聚焦
                        </Button>
                        <Button size="small" className="dd-action dd-action-primary" icon={<ExpandOutlined />}
                                onClick={() => onExpand(node.id)}>
                            邻域展开
                        </Button>
                    </span>
                ) : undefined}
            >
                {node && (
                    <div>
                        <div className="flex flex-wrap items-center gap-2">
                            <span className="text-[17px] font-semibold text-[#0F172A]">{node.label}</span>
                            <Tag color="purple" style={{ marginInlineEnd: 0 }}>{KIND_META[kind].label}</Tag>
                            <Tag style={{ marginInlineEnd: 0 }}>度数 {degree}</Tag>
                        </div>

                        <div className="mt-4">
                            <Section title="基本信息">
                                {term && (
                                    <>
                                        <Row label="业务术语">{term.name}</Row>
                                        <Row label="对应数据表">{tables.length ? tables.join('、') : '—'}</Row>
                                        <Row label="属性数">{term.attributes.length}</Row>
                                        <Row label="说明">{term.description || '—'}</Row>
                                    </>
                                )}
                                {kind === 'table' && (
                                    <>
                                        <Row label="数据表">{node.label}</Row>
                                        <Row label="数据行">
                                            {node.row_count != null ? Number(node.row_count).toLocaleString('zh-CN') : '未统计'}
                                        </Row>
                                        <Row label="类型">{node.is_junction ? '连接表（全外键）' : '实体表'}</Row>
                                    </>
                                )}
                                {attribute && (
                                    <>
                                        <Row label="属性">{attribute.attr.display_name || attribute.attr.name}</Row>
                                        <Row label="源字段">
                                            <span className="tk-mono">{attribute.attr.source_column}</span>
                                        </Row>
                                        <Row label="数据类型">{attribute.attr.datatype || '—'}</Row>
                                        <Row label="所属术语">
                                            <a onClick={() => onNavigate(`term:${attribute.term.id}`)}>{attribute.term.name}</a>
                                        </Row>
                                    </>
                                )}
                                {metric && (
                                    <>
                                        <Row label="指标">{metric.name}</Row>
                                        <Row label="来源">{metric.source}</Row>
                                        <Row label="说明">{metric.description || '—'}</Row>
                                    </>
                                )}
                                {kind === 'family' && (
                                    <>
                                        <Row label="家族">{node.label}</Row>
                                        <Row label="成员数">{neighbors.length}</Row>
                                    </>
                                )}
                            </Section>

                            {term && term.attributes.length > 0 && (
                                <Section title={`属性（${term.attributes.length}）`}>
                                    <Table
                                        size="small"
                                        className="dd-table"
                                        rowKey="id"
                                        pagination={false}
                                        dataSource={term.attributes}
                                        columns={[
                                            { title: '属性', dataIndex: 'name', width: 180, render: (_: unknown, a) => a.display_name || a.name },
                                            { title: '源字段', dataIndex: 'source_column', ellipsis: true },
                                            { title: '类型', dataIndex: 'datatype', width: 96, render: (v: string | null) => v || '—' },
                                        ]}
                                    />
                                </Section>
                            )}

                            {attribute?.attr.description && (
                                <Section title="字段说明">
                                    <div className="text-[12.5px] leading-[1.7]" style={{ color: '#3D4B66' }}>
                                        {attribute.attr.description}
                                    </div>
                                </Section>
                            )}

                            {metric && (
                                <Section title="口径 SQL">
                                    <pre
                                        className="tk-mono whitespace-pre-wrap break-all rounded-md p-2 text-[11px] leading-[1.6]"
                                        style={{ background: 'rgba(255,255,255,0.72)', border: '1px solid rgba(47,98,216,0.12)', color: '#3D4B66' }}
                                    >
                                        {metric.expression}
                                    </pre>
                                </Section>
                            )}

                            {termMetrics.length > 0 && (
                                <Section title={`指标（${termMetrics.length}）`}>
                                    <div className="flex flex-col gap-1.5">
                                        {termMetrics.map((m) => (
                                            <a key={m.id} className="text-[12.5px]" onClick={() => onNavigate(`metric:${m.id}`)}>
                                                {m.name}
                                            </a>
                                        ))}
                                    </div>
                                </Section>
                            )}

                            {termRelations.length > 0 && (
                                <Section title={`表间关系（${termRelations.length}）`}>
                                    <div className="flex flex-col gap-1 text-[12.5px]">
                                        {termRelations.slice(0, 12).map((r) => (
                                            <span key={r.id} style={{ color: '#3D4B66' }}>
                                                {r.source_table}.{r.source_column} → {r.target_table}.{r.target_column}
                                                <Tag style={{ marginInlineStart: 6, marginInlineEnd: 0 }}>
                                                    {METHOD_LABEL[r.method] || r.method}
                                                </Tag>
                                            </span>
                                        ))}
                                    </div>
                                </Section>
                            )}

                            {neighbors.length > 0 && (
                                <Section title={`关联（${neighbors.length}）`}>
                                    <div className="flex flex-col gap-1 text-[12.5px]">
                                        {neighbors.slice(0, 16).map((n, i) => (
                                            <div key={`${n.id}-${i}`} className="flex items-center gap-2">
                                                <Tag style={{ marginInlineEnd: 0 }}>{n.edge || '关联'}</Tag>
                                                <a onClick={() => onNavigate(n.id)} className="truncate">{n.label}</a>
                                            </div>
                                        ))}
                                    </div>
                                </Section>
                            )}
                        </div>
                    </div>
                )}
            </Drawer>
        </>
    );
};

export default StructuredNodeDrawer;
