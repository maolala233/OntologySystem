import React, { useMemo, useState } from 'react';
import { Button, Checkbox, Input, Pagination } from 'antd';
import type { Inventory } from '../../api/qa';

export default function RecordInventory({ data }: { data: Inventory }) {
    const [search, setSearch] = useState('');
    const [missing, setMissing] = useState(false);
    const [page, setPage] = useState(1);
    const size = 10;
    const rows = useMemo(() => {
        const term = search.trim().toLowerCase();
        return data.rows.map((values, i) => ({ values, i }))
            .filter(({ values }) => (!missing || values.some(v => !v.trim()))
                && (!term || values.some(v => v.toLowerCase().includes(term))));
    }, [data, search, missing]);
    function download() {
        const escape = (s: string) => '"' + (/^\s*[=+@-]/.test(s) ? "'" : '') + s.replace(/"/g, '""') + '"';
        const csv = [[...data.columns, '原文位置'], ...rows.map(({ values, i }) => [...values, data.locations[i]])]
            .map(row => row.map(escape).join(',')).join('\r\n');
        const url = URL.createObjectURL(new Blob(['\ufeff', csv], { type: 'text/csv;charset=utf-8' }));
        const link = document.createElement('a');
        link.href = url;
        link.download = '问答清单.csv';
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
    return <section className="my-3 min-w-0 overflow-hidden rounded-xl border border-indigo-100 bg-white text-sm">
        <header className="flex flex-wrap items-center gap-2 bg-indigo-50/60 px-4 py-3">
            <strong className="mr-auto text-indigo-950">{data.title} · {data.rows.length} 项</strong>
            <Button size="small" disabled={!rows.length} onClick={download}>导出 {rows.length} 项</Button>
        </header>
        <div className="flex flex-wrap items-center gap-3 px-4 py-2">
            <Input allowClear size="small" style={{ width: 220 }} placeholder="搜索名称或属性值" value={search}
                onChange={e => { setSearch(e.target.value); setPage(1); }} />
            {!!data.empty && <Checkbox checked={missing} onChange={e => { setMissing(e.target.checked); setPage(1); }}>
                仅看原文缺值（{data.empty}）
            </Checkbox>}
        </div>
        {(data.missing > 0 || data.issues > 0) && <p className="px-4 text-amber-800">
            未完整读取 {data.issues} 条记录，另有 {data.missing} 项未展示。导出范围为当前筛选结果。
        </p>}
        <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
                <thead className="bg-slate-50 text-slate-600"><tr>
                    {data.columns.map((c,i) => <th key={i} className="whitespace-nowrap px-3 py-2">{c}</th>)}
                    <th className="whitespace-nowrap px-3 py-2">原文位置</th>
                </tr></thead>
                <tbody>{rows.slice((page-1)*size, page*size).map(({ values, i }) =>
                    <tr key={i} className="border-t border-slate-100 hover:bg-indigo-50/40">
                        {values.map((v,j) => <td key={j} className="max-w-xs break-words px-3 py-2 tabular-nums">
                            {v.trim() ? v : <span className="whitespace-nowrap text-amber-700">原文未提供</span>}
                        </td>)}
                        <td className="px-3 py-2 text-slate-500">{data.locations[i]}</td>
                    </tr>)}</tbody>
            </table>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 p-3 text-xs text-slate-500">
            {rows.length ? '匹配 ' + rows.length + ' 项' : '未找到匹配项'}
            <Pagination size="small" hideOnSinglePage showSizeChanger={false} current={page} pageSize={size}
                total={rows.length} onChange={setPage} />
        </div>
    </section>;
}
