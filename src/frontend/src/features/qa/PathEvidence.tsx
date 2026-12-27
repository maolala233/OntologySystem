import { Pagination, Popover, Spin } from 'antd';
import { ArrowDownOutlined, ArrowUpOutlined, CopyOutlined, FileSearchOutlined } from '@ant-design/icons';
import { useState } from 'react';
import type { QaSource } from '../../api/qa';
import { documentsApi } from '../../api/documents';
import MarkdownAnswer from './MarkdownAnswer';
import { toCitationMarkdown } from './quoteText';

// 切片原文缓存：同一条引用多次 hover 不重复请求（文档重建后 key 变化需刷新页面）
const chunkTextCache = new Map<string, string>();

const KIND_CLS: Record<string, string> = {
    微服务: 'bg-[#eaf2ff] text-[#2f5fb3]',
    虚拟机: 'bg-[#f2edff] text-[#6b4cb0]',
    宿主机: 'bg-[#eef7f2] text-[#2f7a58]',
    容器Pod: 'bg-[#e9f7f8] text-[#1f7a86]',
    容器Node节点: 'bg-[#eef4ff] text-[#3d63a8]',
    SAN交换机: 'bg-[#fff4e6] text-[#a05a12]',
    交换机: 'bg-[#fff4e6] text-[#a05a12]',
    SAN存储: 'bg-[#fff8e1] text-[#8a650d]',
    负载均衡: 'bg-[#fdf0f5] text-[#a1436b]',
};

function KindChip({ kind }: { kind: string }) {
    return (
        <span className={`inline-flex shrink-0 items-center rounded-[4px] px-1.5 py-[1px] text-[10px] font-medium ${KIND_CLS[kind] || 'bg-[#f1f4f9] text-[#62718a]'}`}>
            {kind || '对象'}
        </span>
    );
}

function Stat({ label, value }: { label: string; value: string | number }) {
    return (
        <span className="inline-flex items-baseline gap-1 rounded-full bg-white/80 px-2 py-[2px] text-[11px] text-[#687b99]">
            <span className="text-[#3d557d]">{label}</span>
            <strong className="tk-mono text-[11.5px] font-medium text-[#2d4a76]">{value}</strong>
        </span>
    );
}

function EdgeEvidence({ projectId, edge }: { projectId?: number; edge: any }) {
    const [loading, setLoading] = useState(false);
    const [loaded, setLoaded] = useState(false);
    const [items, setItems] = useState<{ chunk: number; text: string; error?: string }[]>([]);
    const chunks: number[] = Array.from(new Set(
        [edge.chunk, ...(edge.parts ?? [])].filter((n: any) => typeof n === 'number'),
    )) as number[];

    const load = async () => {
        if (loaded || loading || edge.quote || !projectId || !chunks.length) return;
        setLoading(true);
        const out: { chunk: number; text: string; error?: string }[] = [];
        for (const c of chunks.slice(0, 4)) {
            const key = `${edge.doc}:${c}`;
            const cached = chunkTextCache.get(key);
            if (cached != null) {
                out.push({ chunk: c, text: cached });
                continue;
            }
            try {
                const r = await documentsApi.chunkContext(projectId, edge.doc, c);
                const text = r?.chunk?.text ?? '';
                chunkTextCache.set(key, text);
                out.push({ chunk: c, text });
            } catch {
                out.push({ chunk: c, text: '', error: '该切片已重建或不可读' });
            }
        }
        setItems(out);
        setLoaded(true);
        setLoading(false);
    };

    const content = (
        <div className="max-w-[560px] space-y-2 text-xs">
            <div className="flex flex-wrap items-center gap-2 border-b border-slate-100 pb-2 text-[11px] text-[#627597]">
                <span className="inline-flex items-center gap-1 font-medium text-[#2d4a76]"><FileSearchOutlined /> 原文依据</span>
                <span className="truncate">{edge.file}</span>
                {chunks.length > 0 && <span className="tk-mono text-[10.5px] text-[#8b9bb4]">切片 {chunks.join('、')}</span>}
            </div>
            {edge.quote && (
                <blockquote className="max-h-[320px] overflow-auto whitespace-pre-wrap rounded-lg bg-[#f7f9fd] p-2.5 leading-6 text-[#3b506e]">
                    {edge.quote}
                </blockquote>
            )}
            {loading && <div className="flex items-center gap-2 text-[#8A94AB]"><Spin size="small" />加载切片原文…</div>}
            {!projectId && !edge.quote && (
                <div className="text-amber-700">缺少项目上下文，无法加载切片原文</div>
            )}
            {items.map((it) => (
                <div key={it.chunk} className="rounded-lg border border-[#e6edf8] p-2">
                    <div className="mb-1 flex items-center gap-2 text-[10.5px] text-[#8A94AB]">
                        <span className="tk-mono">切片 {it.chunk}</span>
                        {it.error && <span className="text-amber-700">（不可读）</span>}
                    </div>
                    {it.error ? (
                        <div className="text-amber-700">{it.error}</div>
                    ) : it.text ? (
                        <div className="max-h-[300px] overflow-auto">
                            <MarkdownAnswer content={toCitationMarkdown(it.text)}
                                            sourceCount={0} onCite={() => {}} dense citations={false} />
                        </div>
                    ) : (
                        <div className="text-[#8A94AB]">（空切片）</div>
                    )}
                </div>
            ))}
        </div>
    );

    return (
        <Popover content={content} trigger={['hover', 'click']} placement="right"
                 mouseEnterDelay={0.15} onOpenChange={(v) => { if (v) void load(); }}
                 styles={{ body: { padding: 12 } }}>
            <button type="button"
                    className="inline-flex items-center gap-1 rounded-full border border-[#dce7fa] bg-white px-1.5 py-[1px] text-[10.5px] text-[#315db0] transition-colors hover:border-[#9dbcf0] hover:bg-[#f4f8ff]">
                {edge.reverse ? <ArrowUpOutlined className="text-[9px]" /> : <ArrowDownOutlined className="text-[9px]" />}
                <span>{edge.predicate || '关系'}</span>
                <span className="text-[#a4b1c6]">依据</span>
            </button>
        </Popover>
    );
}

export default function PathEvidence({ source, projectId, onLocateNode }: { source: QaSource; projectId?: number; onLocateNode?: (name: string) => void }) {
    const [filter, setFilter] = useState('');
    const [limit, setLimit] = useState(4);
    const [claimPage, setClaimPage] = useState(1);
    const pageSize = 6;
    const [copy, setCopy] = useState('复制引用');
    const [summary, ...legacy] = source.quote.split('\n');
    const paths = source.path_details ?? [];
    const groups = new Map<number, typeof paths>();
    paths.forEach((path, index) => {
        const key = path.group ?? index + 1;
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key)!.push(path);
    });
    const shown = Array.from(groups.entries()).filter(([, rows]) =>
        rows.some(p => [p.basis, ...p.nodes.map(n => n.kind + ' ' + n.name)].join(' ')
            .toLowerCase().includes(filter.trim().toLowerCase())));
    const claims = source.verified_claims;
    const term = filter.trim().toLowerCase();
    const filteredClaims = (claims?.groups ?? []).filter(g =>
        !term || [...(g.peers ?? []), ...(g.meetings ?? []), g.basis ?? '']
            .some(value => value.toLowerCase().includes(term)));
    const page = Math.min(claimPage, Math.max(1, Math.ceil(filteredClaims.length / pageSize)));

    return <section className="space-y-2.5 text-[13px] leading-relaxed text-[#334563] [overflow-wrap:anywhere]">
        <p className="pl-0.5 text-[12.5px] leading-6 text-[#415777]">{summary}</p>

        {!!claims && (claims.groups_total ?? 0) > 0 && (
            <div className="rounded-xl border border-[rgba(91,141,239,0.18)] bg-[#f7faff] p-2.5">
                <div className="mb-2 flex flex-wrap items-center gap-1.5">
                    <span className="mr-1 text-[12px] font-semibold text-[#234679]">共同关系</span>
                    <Stat label="对象组" value={claims.groups_total ?? 0} />
                    <Stat label="目标" value={claims.targets_total ?? 0} />
                    {claims.confirmed_total != null && <Stat label="已核验" value={claims.confirmed_total} />}
                    {claims.candidate_total != null && <Stat label="待核验" value={claims.candidate_total} />}
                    <Stat label="路径" value={claims.paths_total ?? 0} />
                    {claims.groups_truncated && <span className="text-[10.5px] text-amber-700">仅展示前 {claims.groups?.length ?? 0} 组</span>}
                </div>
                <div className="grid gap-1.5">
                    {filteredClaims.slice((page - 1) * pageSize, page * pageSize).map((g) => (
                        <div key={g.group} className="rounded-lg border border-[#e7eefb] bg-white px-2.5 py-2">
                            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                                <span className="tk-chip tk-chip--quiet !px-1.5">组{g.group}</span>
                                {g.confirmed != null && (
                                    <span className={`text-[10.5px] ${g.confirmed ? 'text-emerald-700' : 'text-amber-700'}`}>
                                        {g.confirmed ? '已核验' : '待核验'}
                                    </span>
                                )}
                                {g.basis && <span className="text-[11px] text-[#687b99]">{g.basis}</span>}
                                {!!g.direction_label && <span className="tk-chip tk-chip--quiet !px-1.5">{g.direction_label}</span>}
                                {(g.peer_count ?? 0) > (g.peers?.length ?? 0) && (
                                    <span className="text-[10.5px] text-[#9aa8bf]">共 {g.peer_count} 个目标</span>
                                )}
                                {g.direct_edges != null && (
                                    <span className="tk-chip tk-chip--quiet !px-1.5">直接关系 {g.direct_edges} 条</span>
                                )}
                            </div>
                            {!!g.peers?.length && (
                                <div className="mt-1 text-[12px] text-[#415777]">
                                    <span className="text-[#8a99b0]">目标：</span>
                                    <strong className="font-medium text-[#234679]">{g.peers.join('、')}</strong>
                                </div>
                            )}
                            {!!g.meetings?.length && (
                                <div className="mt-0.5 text-[11.5px] text-[#5d7293]">
                                    <span className="text-[#8a99b0]">共同对象：</span>{g.meetings.join(' / ')}
                                </div>
                            )}
                            {!!g.paths?.length && (
                                <div className="mt-1 rounded-md bg-[#f7f9fd] px-2 py-1 text-[10.5px] leading-5 text-[#6b7f9c]">
                                    {g.paths.map((p, i) => <div key={i}>{p.from} → {p.edges.join(' → ')} → {p.to}</div>)}
                                </div>
                            )}
                        </div>
                    ))}
                </div>
                {filteredClaims.length > pageSize && (
                    <Pagination size="small" current={page} pageSize={pageSize}
                        showSizeChanger={false} total={filteredClaims.length} onChange={setClaimPage} />
                )}
            </div>
        )}

        <div className="flex flex-wrap items-center gap-2 text-[11px] text-[#687b99]">
            {paths.length > 0 && <span className="font-medium text-[#234679]">图谱路径</span>}
            {paths.length > 0 && <span>{paths.length} 条</span>}
            {!!source.path_chunks?.length && <span>涉及 {source.path_chunks.length} 个切片</span>}
            <button type="button"
                    className="ml-auto inline-flex items-center gap-1 rounded-md px-1.5 py-[2px] text-[#315db0] hover:bg-[#eef4ff]"
                    onClick={async () => {
                        try { await navigator.clipboard.writeText(source.quote); setCopy('已复制'); }
                        catch { setCopy('请展开原文复制'); }
                    }}>
                <CopyOutlined className="text-[10px]" />{copy}
            </button>
        </div>

        {groups.size > 1 && (
            <input type="search" aria-label="筛选已展示路径"
                   placeholder="在已展示路径中查找节点、类型或匹配依据"
                   className="w-full rounded-lg border border-[#e1e9f5] bg-white px-2.5 py-1.5 text-xs outline-none placeholder:text-[#a6b3c6] focus:border-[#9dbcf0]"
                   value={filter} onChange={e => { setFilter(e.target.value); setLimit(4); }} />
        )}

        <div className="max-h-[520px] space-y-2 overflow-auto pr-0.5">
            {shown.slice(0, limit).map(([id, rows], i) =>
                <details key={id} open={i === 0} className="overflow-hidden rounded-xl border border-[#e2eaf7] bg-white">
                    <summary className="flex cursor-pointer flex-wrap items-center gap-x-2 gap-y-1 bg-[#f8fbff] px-3 py-2 text-[12px] text-[#315179]">
                        <span className="font-medium">{rows[0].group ? '匹配组' : '路径'} {id}</span>
                        <span className="min-w-0 flex-1 truncate text-[11px] text-[#7b8ca7]">
                            {rows[0].basis || rows[0].nodes[rows[0].nodes.length - 1]?.name}
                        </span>
                        <span className="tk-mono text-[10px] text-[#93a2b8]">{rows.length} 条</span>
                    </summary>
                    <div className="space-y-3 px-3 py-2.5">
                        {rows.map((path, j) => (
                            <ol key={j} className="relative border-l border-[#dbe6f8] pl-4">
                                {path.nodes.map((n, k) => {
                                    const edge = path.edges[k - 1];
                                    return (
                                        <li key={k} className="relative pb-3 last:pb-0">
                                            <span className="absolute -left-[21px] top-1 h-2.5 w-2.5 rounded-full border-2 border-white bg-[#7ea4e6]" />
                                            {edge && (
                                                <div className="mb-1">
                                                    <EdgeEvidence projectId={projectId} edge={edge} />
                                                </div>
                                            )}
                                            <div className="flex flex-wrap items-center gap-1.5">
                                                <KindChip kind={n.kind} />
                                                {onLocateNode ? (
                                                    <button type="button" onClick={() => onLocateNode(n.name)}
                                                        className="text-[12.5px] font-medium text-[#2d466d] underline decoration-dotted underline-offset-2 hover:text-[#1f5bb5]">
                                                        {n.name}
                                                    </button>
                                                ) : <strong className="text-[12.5px] font-medium text-[#2d466d]">{n.name}</strong>}
                                            </div>
                                        </li>
                                    );
                                })}
                            </ol>
                        ))}
                    </div>
                </details>)}
            {!paths.length && legacy.map((line, i) => (
                <p key={i} className="rounded-lg bg-[#f7f9fd] px-2.5 py-2 text-[12px] leading-6 text-[#415777]">{line}</p>
            ))}
            {!!paths.length && !shown.length && <p className="text-[12px] text-[#8A94AB]">已展示的路径中没有匹配项。</p>}
            {shown.length > limit && (
                <button type="button" className="text-[12px] text-[#315db0] hover:underline"
                        onClick={() => setLimit(limit + 4)}>
                    显示更多路径
                </button>
            )}
        </div>

        {!!paths.length && (
            <details className="rounded-lg border border-[#e7eef8] bg-[#fbfcff] px-2.5 py-1.5">
                <summary className="cursor-pointer text-[11px] text-[#6f809a]">查看完整引用文本</summary>
                <p className="mt-1 max-h-60 overflow-auto whitespace-pre-wrap text-[11.5px] leading-6 text-[#4c607e]">{source.quote}</p>
            </details>
        )}
    </section>;
}
