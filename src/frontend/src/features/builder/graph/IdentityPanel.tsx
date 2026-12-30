import { useMemo, useState } from 'react';
import { Drawer, Input, Pagination, Tag } from 'antd';
import type { ProjectGraphData } from '../../../api/projects';

type Props = { report?: ProjectGraphData['identity_discovery']; nodes: NonNullable<ProjectGraphData['nodes']> };

export default function IdentityPanel({ report, nodes }: Props) {
    const [open, setOpen] = useState(false);
    const [filter, setFilter] = useState('');
    const [page, setPage] = useState(1);
    const entries = useMemo(() => {
        if (!report || !open) return [];
        const byId = new Map(nodes.map(node => [node.id, node.data]));
        const query = filter.trim().toLowerCase();
        return report.decisions.map(d => {
            const records = d.canonical ? byId.get(d.canonical)?.identity_records || []
                : d.members.map(id => byId.get(id)).filter(Boolean);
            const name = byId.get(d.canonical)?.label || records[0]?.label || d.type;
            return { d, records, name };
        }).filter(({ d, records, name }) => !query || [d.type, name, ...records.map((r: RecordData) =>
            [r.label, r.source_document].join(' '))].join(' ').toLowerCase().includes(query));
    }, [open, report, nodes, filter]);
    if (!report) return null;
    const merged = report.decisions.filter(d => d.canonical).length;
    const separate = report.decisions.filter(d => d.decision === 'DIFFERENT').length;
    const pending = Math.max(0, report.groups - merged - separate);
    return <>
        <button type="button" onClick={() => setOpen(true)}
            className="my-2 flex w-full items-center justify-between rounded-lg border border-indigo-400/25 bg-indigo-400/10 px-3 py-2 text-xs text-indigo-200 hover:bg-indigo-400/20">
            <span>身份融合 · {merged} 组</span><span>判断依据 ›</span>
        </button>
        <Drawer open={open} width="min(540px, 96vw)" title="实体身份与来源" onClose={() => setOpen(false)}>
            <div className="grid grid-cols-3 gap-2">
                {['已统一', '不同对象', '保留待定'].map((label, n) =>
                    <div key={label} className="rounded-xl bg-slate-50 p-3 text-xs text-slate-500">{label}
                        <div className="mt-1 text-xl font-semibold text-slate-900">{[merged, separate, pending][n]} 组</div>
                    </div>)}
            </div>
            <p className="my-3 text-xs leading-6 text-slate-600">
                合并重复实例 {report.merged} 条 · 合并重复关系 {report.duplicate_edges} 条
                <br />已分析 {report.decisions.length} / {report.groups} 组 · 复用 {report.reused_groups ?? 0} 组 · 按模型身份规则匹配 {report.policy_groups ?? 0} 组
            </p>
            {report.limited && <p className="rounded-lg bg-amber-50 p-3 text-xs text-amber-900">{report.stop_reason || '本次分析未全部完成'}，未处理 {Math.max(0, report.groups - report.decisions.length)} 组。未确认的记录保持独立。</p>}
            {!!Object.keys(report.policies).length && <details className="mb-4 text-sm">
                <summary className="cursor-pointer">身份字段与作用域</summary>
                {Object.entries(report.policies).map(([cls, policy]) => <div key={cls} className="mt-2 rounded-lg bg-slate-50 p-3 text-xs leading-6">
                    <strong>{cls}</strong>
                    <div>身份键 · {policy.keys.join('、')}</div>
                    {!!policy.scope.length && <div>适用范围 · {policy.scope.join('、')}</div>}
                    {!!policy.context.length && <div>来源上下文 · {policy.context.join('、')}</div>}
                    {!!policy.guards.length && <div>冲突检查 · {policy.guards.join('、')}</div>}
                </div>)}
            </details>}
            {!!report.paths.length && <details className="mb-4 text-sm">
                <summary className="cursor-pointer">组合路径模板 · {report.paths.length} 条</summary>
                {report.paths.map((path, i) => <p key={i} className="my-2 rounded-lg bg-indigo-50 p-2 text-xs leading-6">
                    {path.map(([a, p, b]) => a + ' —' + p + '→ ' + b).join('，')}
                </p>)}
            </details>}
            <Input allowClear placeholder="搜索对象、类型或来源文档" value={filter}
                onChange={e => { setFilter(e.target.value); setPage(1); }} />
            {entries.slice((page - 1) * 10, page * 10).map(({ d, name, records }) =>
                <article key={d.members.join('|')} className="border-b border-slate-100 py-4 text-sm [overflow-wrap:anywhere]">
                    <Tag color={d.canonical ? 'blue' : 'default'}>{d.canonical ? '已统一' : d.decision === 'DIFFERENT' ? '不同对象' : '保留待定'}</Tag>
                    {d.reused && <Tag>复用已有判断</Tag>}
                    {d.method === 'policy' && <Tag color="cyan">模型身份规则</Tag>}
                    <strong>{name}</strong>
                    <p className="my-2 leading-6 text-slate-600">{d.reason}</p>
                    {d.counterfactual && <p className="my-1 rounded-md bg-slate-50 px-2 py-1 text-xs leading-5 text-slate-600">{d.counterfactual}</p>}
                    {!!d.evidence?.shared_fields?.length && <p className="text-xs text-slate-600">一致字段 · {d.evidence.shared_fields.join('、')}</p>}
                    {!!d.conflicts.length && <p className="text-amber-800">冲突或缺失字段 · {d.conflicts.join('、')}</p>}
                    {!!d.evidence?.source_spans?.length && <details className="mt-1 text-xs text-slate-600">
                        <summary className="cursor-pointer text-indigo-700">原文位置与模型判定 · {d.evidence.source_spans.length} 条跨度</summary>
                        <div className="mt-1 space-y-1">
                            {d.evidence.source_spans.map((span, si) => <div key={si} className="rounded bg-slate-50 px-2 py-1">
                                {span.original_label || '—'} · 文档 {span.document_id ?? '—'} · 切片 {span.chunk_no ?? '—'}
                                {span.quote_excerpt ? ' · ' + span.quote_excerpt : ''}
                            </div>)}
                            <div>模型原始判定：{d.evidence.model_verdict || '—'} · 方法：{d.evidence.method || d.method || '—'}</div>
                        </div>
                    </details>}
                    <details><summary className="cursor-pointer text-xs text-indigo-700">{d.type} · {records.length} 条来源记录</summary>
                        {records.map((r: RecordData, i: number) => <div key={i} className="mt-2 rounded-lg bg-slate-50 p-3 text-xs leading-6">
                            <b>{r.label}</b> · {r.source_document} {r.source_chunk_no != null && ' · 切片 ' + r.source_chunk_no}
                            <div>{Object.entries(r.properties || {}).map(([k, v]) => k + ' = ' + String(v)).join(' · ')}</div>
                            {r.source_quote && <blockquote className="mt-1 border-l-2 border-indigo-200 pl-2">{r.source_quote}</blockquote>}
                        </div>)}
                    </details>
                </article>)}
            {!entries.length && <p className="py-4 text-sm text-slate-500">当前没有匹配的判断记录。</p>}
            <Pagination size="small" className="mt-4" current={page} pageSize={10} total={entries.length}
                hideOnSinglePage showSizeChanger={false} onChange={setPage} />
        </Drawer>
    </>;
}

type RecordData = { label: string; source_document?: string; source_chunk_no?: number; source_quote?: string; properties?: Record<string, unknown> };
