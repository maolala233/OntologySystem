import { useState } from 'react';
import type { QaSource } from '../../api/qa';

// Historical aggregates contain only a rendered list. Never treat a partial list as complete.
export function relationList(source: QaSource) {
    if (source.ref_type !== 'graph_edge' || !source.object_count || !source.subject || !source.predicate) return;
    const match = source.quote.match(/共\s*(\d+)\s*个(主体|对象)：([\s\S]+)/);
    if (!match || Number(match[1]) !== source.object_count) return;
    const text = match[3].split(/（证据样例：|（共\d+个，完整清单/)[0];
    const names = text.split('、').map(s => s.trim()).filter(Boolean);
    if (names.length !== source.object_count || text.endsWith('…')) return;
    return { names, incoming: match[2] === '主体' };
}

export default function RelationEvidence({ source, list }: {
    source: QaSource;
    list: NonNullable<ReturnType<typeof relationList>>;
}) {
    const [filter, setFilter] = useState('');
    const [limit, setLimit] = useState(6);
    const hits = list.names.filter(n => n.toLowerCase().includes(filter.trim().toLowerCase()));
    return <section className="space-y-2 text-[13px] leading-relaxed text-[#334563] [overflow-wrap:anywhere]">
        <div className="flex flex-wrap items-center gap-2 font-medium">
            <strong>{source.subject}</strong>
            <span className="rounded-md bg-blue-50 px-2 py-0.5 text-[#2454bc]">
                {list.incoming && '← '}{source.predicate}{!list.incoming && ' →'}
            </span>
            <span>{list.names.length} 个{list.incoming ? '主体' : '对象'}</span>
        </div>
        {list.names.length > 6 && <input type="search" placeholder="筛选关联对象" aria-label="筛选关联对象"
            className="w-full rounded-md border border-slate-200 px-2 py-1.5 text-xs"
            value={filter} onChange={e => { setFilter(e.target.value); setLimit(6); }} />}
        <ol className="grid max-h-72 list-none gap-1 overflow-auto sm:grid-cols-2">
            {hits.slice(0,limit).map((name,i) => <li key={i} className="rounded-md bg-slate-50 px-2 py-1.5">
                <span className="mr-2 text-xs text-slate-500">{i+1}</span>{name}
            </li>)}
        </ol>
        {!hits.length && <p>未匹配到关联对象</p>}
        {hits.length > limit && <button type="button" className="text-[#2454bc]" onClick={() => setLimit(hits.length)}>
            展开其余 {hits.length-limit} 项
        </button>}
        <details><summary className="cursor-pointer text-xs">查看引用原文及证据样例</summary>
            <p className="max-h-60 overflow-auto whitespace-pre-wrap">{source.quote}</p>
        </details>
    </section>;
}
