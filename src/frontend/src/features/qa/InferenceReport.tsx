import { useEffect, useRef, useState } from 'react';
import { Button, Input, Pagination, Spin } from 'antd';
import { DownloadOutlined, ApartmentOutlined, ReloadOutlined } from '@ant-design/icons';
import apiClient from '../../api/client';
import type { InferenceSummary, QaTopology } from '../../api/qa';
import { triggerBlobDownload } from '../../utils/blobDownload';
import ConnectionMap from './ConnectionMap';

interface Row {
    composition?: boolean; shared_target?: boolean; meaning?: string; rule_id?: string; id: number; category: string; subject: string; predicate: string; object: string;
    reason: string; count: number; object_id: number; topology?: QaTopology;
    evidence?: { quote?: string; document_id?: number; chunk?: number; file?: string }[];
    premises: { file: string; chunk?: number; fact_id?: number; predicate: string; quote?: string }[];
}
interface Page { summary: InferenceSummary; total: number; items: Row[] }
interface Props {
    projectId: number; builder?: boolean; initial?: InferenceSummary;
    historical?: boolean; onQuery?: (value: string) => void;
}
const pageSize = 10;
const explanations: Record<string, string> = {
    rule: '由已核实的事实和规则推出，可展开查看前提与原文。',
    constraint: '这些记录与规则要求不一致，需结合原文核查，系统不会自动合并对象。',
    shared: '至少两个对象直接指向同一目标，点击查看成员可核对所有来源。',
    type: '沿生效的父子类关系推导出的对象类型。',
    template: '按相同的关系顺序和真实中间对象匹配到的路径。',
    path: '每对端点展示一条最短有向路径，不能据此断定直接联系。',
    impact: '图中能沿箭头到达目标的对象，不代表实际影响。',
    statistics: '按关系类型分别统计两端对象，只计算参与该关系的对象。统计结果不代表业务规定。',
};
type SavePicker = (options: { suggestedName: string }) => Promise<{
    createWritable: () => Promise<WritableStream<Uint8Array>>;
}>;

export default function InferenceReport({ projectId, builder, initial, historical, onQuery }: Props) {
    const url = '/api/projects/' + projectId + (builder ? '/reasoning' : '/qa') + '/inference-report';
    const [open, setOpen] = useState(false);
    const [summary, setSummary] = useState(initial);
    const [data, setData] = useState<Page>();
    const [category, setCategory] = useState('');
    const [target, setTarget] = useState<Row>();
    const [term, setTerm] = useState('');
    const [input, setInput] = useState('');
    const [page, setPage] = useState(1);
    const [selectedRule, setSelectedRule] = useState<string>();
    const [expanded, setExpanded] = useState<number>();
    const [error, setError] = useState('');
    const [loading, setLoading] = useState(false);
    const [saving, setSaving] = useState(false);
    const [reload, setReload] = useState(0);
    const exportRef = useRef<AbortController | null>(null);
    useEffect(() => () => exportRef.current?.abort(), [url]);
    const snapshot = summary?.snapshot;
    const params = { snapshot, report_id: summary?.report_id, term, category, target: target?.object_id, direct_only: target?.category === 'shared' };
    useEffect(() => {
        if (!open || historical) return;
        const controller = new AbortController();
        setLoading(true); setError(''); setData(undefined); setExpanded(undefined);
        apiClient.get<Page>(url, { params: { ...params, offset: (page - 1) * pageSize, limit: pageSize },
            signal: controller.signal }).then(({data: response}) => {
            if (controller.signal.aborted) return;
            setSummary(response.summary);
            setData(response);
        }).catch(err => {
            if (!controller.signal.aborted) setError(err.response?.status === 409
                ? '图谱或规则已更新，请刷新报告或重新提问。' : '暂时无法读取报告，请检查项目权限或稍后重试。');
        }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
        return () => controller.abort();
    }, [open, historical, url, category, term, page, target, reload, initial?.snapshot]);

    const select = (key: string, row?: Row) => {
        setSelectedRule(undefined); setCategory(key); setTarget(row); setTerm(''); setInput(''); setPage(1); setOpen(true);
    };
    const download = async () => {
        const controller = new AbortController();
        exportRef.current = controller;
        setSaving(true); setError('');
        try {
            const file = '推理报告-' + projectId + '-' + (snapshot ?? 'current') + '.ndjson';
            const picker = (window as Window & { showSaveFilePicker?: SavePicker }).showSaveFilePicker;
            const options = { params: { ...params, export: true }, timeout: 600000, signal: controller.signal };
            if (picker) {
                const handle = await picker.call(window, { suggestedName: file });
                const response = await apiClient.get<ReadableStream<Uint8Array>>(url, {
                    ...options, adapter: 'fetch', responseType: 'stream',
                });
                await response.data.pipeTo(await handle.createWritable(), { signal: controller.signal });
            } else {
                const response = await apiClient.get<Blob>(url, { ...options, responseType: 'blob' });
                triggerBlobDownload(response.data, file);
            }
        } catch (err) {
            if (!controller.signal.aborted && !(err instanceof DOMException && err.name === 'AbortError'))
                setError('导出失败，请检查保存位置、图谱版本及访问权限。');
        } finally {
            exportRef.current = null;
            setSaving(false);
        }
    };

    return <section className="my-3 min-w-0 rounded-xl border border-indigo-100 bg-white p-4 text-sm text-slate-700">
        <div className="flex flex-wrap items-center gap-2">
            <strong className="mr-auto text-indigo-900"><ApartmentOutlined /> 全图推理报告</strong>
            {summary && <span className="text-xs text-slate-500">
                {summary.facts.toLocaleString()} 条原始关系 · {(summary.counts ? Object.values(summary.counts).filter(n => n > 0).length : 0)} 类结果
                · {summary.templates} 个关联模板
            </span>}
            {!historical && <Button size="small" onClick={() => setOpen(!open)}>{open ? '收起明细' : summary ? '查看明细' : '生成报告'}</Button>}
            {builder && open && <Button size="small" icon={<ReloadOutlined />} onClick={() => {
                setSummary(undefined); select(''); setReload(n => n+1);
            }}>刷新</Button>}
        </div>
        {summary && (() => {
            const order = ['rule', 'type', 'template', 'path', 'shared', 'impact', 'constraint', 'statistics'];
            const entries = Object.entries(summary.labels)
                .sort(([ka], [kb]) => {
                    const ia = order.indexOf(ka), ib = order.indexOf(kb);
                    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
                })
                .map(([key, label]) => [key, label, summary.counts[key] ?? 0] as [string, string, number])
                .filter(([, , n]) => n > 0);
            return <>
            <div className="mt-3 rounded-lg border border-indigo-100 bg-white px-3 py-2 text-sm leading-6 text-slate-700">
                <strong className="text-indigo-900">{summary.rules_complete || summary.complete ? '本次' : '已分析部分'}规则推导新增 {(summary.counts.rule ?? 0).toLocaleString()} 条关系</strong>
                <span className="ml-2 text-xs text-slate-500">新增类型归属 {summary.counts.type ?? 0} 条</span>
                <div className="text-xs text-slate-600">
                    {summary.governance && <div className="mb-1 text-indigo-700">
                        本次可用的模型分类公理 {summary.governance.concepts} 条 · 快照约束 {summary.governance.snapshots} 条
                        {!!summary.governance.drift_checks && <p className="text-amber-800">与上次快照对比 {summary.governance.drift_checks} 条约束，存在 {summary.governance.drift_violations ?? 0} 项差异。差异需结合数据变化解释。</p>}
                        {summary.governance.paused > 0 && <span className="ml-2 text-amber-700">关系数据已变化，暂停 {summary.governance.paused} 条约束</span>}
                    </div>}
                    {summary.implications_executable != null && (summary.rules_executable ?? summary.rules) > 0 &&
                        <div>可执行规则 {summary.rules_executable ?? summary.rules} 条，其中条件推导规则 {summary.implications_executable} 条。约束检查只用于发现不符合规定的记录。</div>}
                    {(summary.rules_executable ?? summary.rules) === 0 ? '当前没有可执行的已确认规则。' :
                        !summary.counts.rule ? '已启用的规则未推导出额外关系。' : ''}
                    {!!summary.composed && <div className="font-medium text-teal-700">其中 {summary.composed.toLocaleString()} 条为规则推导的间接关联，未写入原始图谱。</div>}
                    普通路径和共同关联单独统计，不能与推导结果相加。
                </div>
            </div>
            {!!summary.rule_groups?.length && <details className="mt-3 rounded-lg bg-slate-50 px-3 py-2 text-xs" open={builder || undefined}>
                <summary className="cursor-pointer font-medium text-indigo-900">按规则查看推导依据 · 共 {summary.rule_groups.length} 组</summary>
                <div className="mt-1 max-h-64 overflow-auto">
                    {summary.rule_groups.map((g,i) => <button type="button" key={i} disabled={historical}
                        onClick={() => { select('rule'); setSelectedRule(g.rule_id); setPage(Math.floor(g.first / pageSize) + 1); }}
                        className="flex w-full items-center justify-between gap-4 border-t border-slate-200 py-2 text-left hover:bg-indigo-50">
                        <span className="min-w-0 break-words"><b className="text-indigo-800">{g.predicate}</b>
                            <span className="block text-slate-600">{g.reason}</span></span>
                        <span className="shrink-0 tabular-nums text-teal-700">{g.count.toLocaleString()} 条 {!historical && '→'}</span>
                    </button>)}
                </div>
            </details>}
            {entries.length > 0 ? <div className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-3">
                {entries.map(([key, label, n]) =>
                    <button key={key} disabled={historical} aria-pressed={open && category === key && !target} onClick={() => select(category === key && open && !target ? '' : key)}
                        className={'min-h-[64px] rounded-lg border px-3 py-2 text-left transition-colors focus-visible:ring-2 focus-visible:ring-indigo-400 ' + (category === key && !target && open
                            ? 'border-indigo-400 bg-indigo-50' : 'border-slate-100 bg-slate-50 hover:border-indigo-200')}>
                        <div className="flex items-center gap-1.5 text-xs text-slate-600">
                            <span className={'h-1.5 w-1.5 rounded-full ' + (key === 'constraint' ? 'bg-amber-500' : key === 'rule' ? 'bg-teal-500' : 'bg-indigo-400')} />
                            {label}
                        </div>
                        <div className="mt-1 text-lg font-semibold tabular-nums text-indigo-800">{n.toLocaleString()}</div>
                    </button>)}
            </div> : <div className="mt-3 rounded-lg bg-slate-50 px-3 py-3 text-xs text-slate-500">本次全图分析暂无推理结果。</div>}
            <p className="mt-2 text-xs leading-5 text-slate-500">
                {open && category ? explanations[category] : '各类结果可能重叠，不能直接相加。'}
                {!historical && !open && ' 点击分类查看明细与依据。'}
            </p>
            {!!summary.incomplete_records && <p className="mt-2 text-xs text-amber-700">
                原始资料有 {summary.incomplete_records} 条记录不完整，已部分恢复 {summary.recovered_records ?? 0} 条。本报告仅统计已入图事实。
            </p>}
            {!!summary.fusion?.pending && <p className="text-xs text-amber-700">尚有 {summary.fusion.pending} 组身份未确认，按当前图谱分别统计。</p>}
            {!summary.complete && <p className="text-xs text-amber-700">部分结果 · {summary.limits.join('，')}，未列出的关系不能据此排除。</p>}
            {historical && <p className="text-xs text-amber-700">历史快照仅保留摘要和引用。重新提问可查看当前版本明细。</p>}
            </>; })()}
        {open && !historical && <>
            <div className="my-3 flex flex-wrap items-center gap-2">
                <Button size="small" onClick={() => select(target ? category : '')}>{target ? '返回分组' : '全部类别'}</Button>
                <Input.Search size="small" className="min-w-44 flex-1" value={input} maxLength={120}
                    onChange={e => setInput(e.target.value)} onSearch={v => { setTerm(v.trim()); setPage(1); }}
                    placeholder="搜索对象、谓词或规则" allowClear />
                <Button size="small" disabled={!data?.total || loading} loading={saving}
                    onClick={download} title="按当前筛选条件保存 NDJSON 文件" icon={<DownloadOutlined />}>导出明细</Button>
                {saving && <Button size="small" onClick={() => exportRef.current?.abort()}>取消导出</Button>}
            </div>
            {target && <div className="mb-2 text-xs text-indigo-700">{target.object} · {target.category === 'shared' ? '直接上游' : '全部可达上游'}</div>}
            {loading && <div className="py-4 text-center"><Spin size="small" /> 正在核对关系与推理前提…</div>}
            {error && <div role="alert" className="text-xs text-rose-700">{error}</div>}
            {data && !data.total && <div className="py-3 text-center text-slate-500">当前范围内没有匹配项</div>}
            {data?.items.map(row => <article key={row.id}
                className={selectedRule && selectedRule === row.rule_id
                    ? 'rounded-lg border border-indigo-200 bg-indigo-50/50 p-3' : 'border-t border-slate-100 py-3'}>
                <div className="flex flex-wrap items-center gap-2">
                    <span className="rounded bg-indigo-50 px-2 py-1 text-xs text-indigo-700">{row.shared_target ? '规则推导 · 共同目标' : row.composition ? '规则推导 · 间接关联' : data.summary.labels[row.category] ?? '直接关系'}</span>
                    <span className="min-w-40 flex-1 break-words">{row.shared_target
                        ? <>{row.subject} 与 {row.object} <b className="text-blue-700">{row.predicate}</b></>
                        : <>{row.subject} <b className="text-blue-700">{row.predicate}</b> {row.object}</>}</span>
                    {['shared','impact'].includes(row.category) && <Button size="small" onClick={() => select(category,row)}>查看成员</Button>}
                    <Button type="link" size="small" onClick={() => setExpanded(expanded === row.id ? undefined : row.id)}>
                        {expanded === row.id ? '收起' : '查看依据'}</Button>
                </div>
                {row.category === 'statistics' ? <div className="mt-2 rounded-lg bg-slate-50 px-3 py-2 text-sm leading-6 text-slate-700">
                    {row.reason.split('。').filter(Boolean).map((line, i) => <div key={i}>{line}</div>)}
                </div> : <div className="mt-1 break-words text-xs text-slate-500">{row.reason}</div>}
                {expanded === row.id && <div className="mt-2 rounded-lg bg-slate-50 p-2">
                    {row.composition && <p className="mb-2 text-xs text-indigo-800">通过以下原始关系推导「{row.meaning}」。请沿中间对象核对，不能视为两端直连。</p>}
                    {row.topology && <ConnectionMap data={row.topology} onQuery={onQuery} />}
                    {row.evidence?.map((ev, i) => ev.quote && <blockquote key={i} className="my-2 border-l-2 border-indigo-300 bg-white px-3 py-2 text-xs leading-5">
                        <div className="mb-1 text-indigo-700">{ev.file || (ev.document_id ? '文档 #' + ev.document_id : '规则依据')}{ev.chunk != null && ' · 切片 ' + ev.chunk}</div>
                        {ev.quote}
                    </blockquote>)}
                    {!row.premises.length && !row.evidence?.some(e => e.quote) && <span className="text-xs text-slate-600">{explanations[row.category] ?? row.reason}</span>}
                    {row.premises.map((e, i) => <div key={i} className="mt-2 break-words text-xs">
                        {e.file} · {e.predicate} {e.chunk != null && ' · 切片 ' + e.chunk} {e.fact_id && ' · 事实 #' + e.fact_id}
                        {e.quote && <p className="mt-1 text-slate-500">{e.quote}</p>}
                    </div>)}
                </div>}
            </article>)}
            {!!data?.total && <Pagination size="small" showSizeChanger={false} current={page} total={data.total}
                pageSize={pageSize} onChange={setPage} showTotal={n => '共 ' + n.toLocaleString() + ' 项'} />}
        </>}
    </section>;
}
