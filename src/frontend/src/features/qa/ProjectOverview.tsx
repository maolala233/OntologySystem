import { useEffect, useRef, useState } from 'react';
import { Button, Drawer, message, Alert, Skeleton } from 'antd';
import { FileTextOutlined, DownloadOutlined } from '@ant-design/icons';
import { useAuthStore } from '../../shared/auth/authStore';
import api from '../../api/client';
import MarkdownAnswer from './MarkdownAnswer';

import { OpsDiagram } from './OpsEvidence';
import { createPortal } from 'react-dom';

import SystemTopology from './SystemTopology';
import { InstanceLinks, RulePaths, type Asset } from './ReportExplorer';

type Report = {
    version: string;
    snapshot: string;
    hubs: Asset[];
    token?: string;
    analyzed?: boolean;
    analysis_error?: string;
    metrics: number[];
    name: string;
    generated: string;
    chapters: [string, string][];
    routes: [string, string, string, number][];
};

function diagram(rows: Report['routes']) {
    const ids = new Map<string, number>();
    const label = (s: string) => s.replace(/[^\p{L}\p{N} _-]/gu, ' ');
    const node = (s: string) => {
        if (!ids.has(s)) ids.set(s, ids.size);
        return 'n' + ids.get(s) + '["' + label(s) + '"]';
    };
    return ['flowchart LR', ...rows.map(([a, p, b, n]) =>
        '  ' + node(a) + ' -->|' + label(p) + ' × ' + n + '| ' + node(b))].join('\n');
}

function download(r: Report) {
    const md = ['# ' + r.name.replace(/[^\p{L}\p{N} _-]/gu, ' ') + ' · 项目全景报告', r.generated,
        ...r.chapters.map(([title, body], i) => '## ' + title + '\n\n' +
            (i === 2 && r.routes.length ? '前 12 组关系\n\n```mermaid\n' + diagram(r.routes) + '\n```\n\n' : '') + body)];
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([md.join('\n\n')], { type: 'text/markdown;charset=utf-8' }));
    a.download = r.name + '-项目全景报告.md';
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

export default function ProjectOverview({ id }: { id: number | null }) {
    const { user, modules } = useAuthStore();
    const [focus, setFocus] = useState({section:-1,stamp:0});
    function jump(section:number){
        setFocus({section,stamp:Date.now()});
        requestAnimationFrame(()=>document.getElementById('ops-section-'+section)?.scrollIntoView({block:'start'}));
    }
    const [current, setCurrent] = useState<Asset>();
    const [report, setReport] = useState<Report>();
    const [analyzing, setAnalyzing] = useState(false);
    const [printing, setPrinting] = useState(false);
    const [word, setWord] = useState(false);
    const [busy, setBusy] = useState(false);
    const request = useRef<AbortController | null>(null);
    useEffect(() => () => request.current?.abort(), []);
    if (user?.role !== 'admin' && !modules.includes('report')) return null;
    async function analyze(snapshot: Report) {
        if (!snapshot.token || request.current) return;
        const controller = new AbortController();
        request.current = controller;
        setAnalyzing(true);
        try {
            const {data} = await api.post<Report>(`/api/projects/${id}/reports/overview/${snapshot.token}/analyze`,
                {}, {timeout:315000, signal:controller.signal});
            if(!controller.signal.aborted) setReport({...data,token:snapshot.token});
        } catch {
            if(!controller.signal.aborted) message.warning('模型分析未完成，项目统计与核查清单仍可使用');
        } finally {
            if(request.current === controller) {request.current=null;setAnalyzing(false);}
        }
    }
    async function exportWord(snapshot: Report) {
        setWord(true);
        try {
            const {data} = await api.post<Blob>(`/api/projects/${id}/reports/overview/${snapshot.token}/word`, {}, {responseType:'blob'});
            const link=document.createElement('a');
            link.href=URL.createObjectURL(data);
            link.download=snapshot.name+'-项目全景报告.docx';
            link.click();
            setTimeout(()=>URL.revokeObjectURL(link.href),1000);
        } catch {message.error('导出失败，请重新打开报告后重试');}
        finally {setWord(false);}
    }
    async function viewReport() {
        if (!id || request.current) return;
        const controller = new AbortController();
        request.current = controller;
        setBusy(true);
        try {
            const { data } = await api.get<Report>('/api/projects/' + id + '/reports/overview', { signal: controller.signal });
            if (!controller.signal.aborted) {
                setReport(data);
                setCurrent(data.hubs?.[0]);
                setFocus({section:-1,stamp:0});

            }
        } catch {
            if (!controller.signal.aborted) message.error('暂时无法查看报告，请确认项目已构建完成且有报告权限');
        } finally {
            if(request.current===controller) {request.current = null; setBusy(false); }
        }
    }
    const render = (body:string) => <MarkdownAnswer content={body} citations={false} sourceCount={0} onCite={()=>{}}/>;
    return <>
        <Button type="primary" icon={<FileTextOutlined />} disabled={!id} onClick={viewReport}>查看项目报告</Button>
        <Drawer width="min(1280px, 100vw)" title="项目全景报告" open={busy || !!report} onClose={()=>{
            request.current?.abort();request.current=null;setBusy(false);setAnalyzing(false);setReport(undefined);
        }} destroyOnHidden>
            {busy && <Skeleton active paragraph={{rows:9}}/>}
            {report && <>
                <div className="rounded-2xl bg-gradient-to-r from-slate-900 to-blue-900 p-6 text-white">
                    <div className="text-xs tracking-widest text-blue-200">科运问答　/　全项目　·　{new Date(report.generated).toLocaleString()}</div>
                    <h2 className="my-2 text-xl font-semibold">{report.name}</h2>
                    <p className="text-sm text-blue-100">从系统间关联进入两端的实际连接路径，沿原始箭头核对共同资源。</p>
                </div>
                <div className="flex flex-wrap items-center gap-2 my-4">
                    <span className="text-xs mr-auto text-slate-500">{analyzing?'模型正在分析各章摘要，当前导出仅含统计与核查建议':report.analyzed?'已包含模型分析 · 见第九章':'项目数据概览'}</span>
                    {!analyzing && !report.analyzed && report.token && <Button onClick={()=>analyze(report)}>{report.analysis_error ? '重试分析' : '补充模型分析'}</Button>}
                    <Button onClick={()=>download(report)} icon={<DownloadOutlined/>}>导出 Markdown</Button>
                    <Button disabled={!report.token} loading={word} onClick={()=>exportWord(report)}>Word</Button>
                    <Button onClick={()=>{
                        setPrinting(true);
                        requestAnimationFrame(()=>requestAnimationFrame(()=>{window.print();setPrinting(false);}));
                    }}>打印 / 存为 PDF</Button>
                </div>
                {report.analysis_error && !analyzing && <Alert type="warning" message={report.analysis_error}/>}
                {!report.token && <Alert type="warning" message="快照未保存，暂时无法生成模型分析和 Word 文档"/>}
                <div className="grid lg:grid-cols-[145px_minmax(0,1fr)] gap-5 mt-4">
                    <nav aria-label="报告目录" className="sticky top-0 self-start z-10 bg-white flex lg:flex-col overflow-auto border-b lg:border-b-0 lg:border-r border-slate-100 py-2">
                        {report.chapters.map(([title],i)=><button key={title}
                            className="shrink-0 rounded-lg py-2.5 px-2 text-left text-sm text-slate-700 hover:bg-blue-50 hover:text-blue-700"
                            onClick={()=>document.getElementById('ops-section-'+i)?.scrollIntoView({block:'start'})}>
                            <span className="mr-2 text-xs text-slate-400">{String(i+1).padStart(2,'0')}</span>{title}</button>)}
                    </nav>
                    <div className="min-w-0">
                    {report.chapters.map(([title,body],i)=><section id={'ops-section-'+i} key={title}
                        className="scroll-mt-16 lg:scroll-mt-3 pb-8 mb-6 border-b border-slate-200">
                        <h3 className="mb-4 text-lg font-semibold text-slate-800"><span className="mr-3 text-blue-600">{String(i+1).padStart(2,'0')}</span>{title}</h3>
                        {id && i===0 && <SystemTopology project={id} version={report.version} current={current} visit={n=>{setCurrent(n);jump(1);}}/>}
                        {current && id && i===1 && <InstanceLinks scope={{...report,project:id}} current={current} visit={setCurrent} jump={jump}/>}
                        {current && id && (i===2||i===6) && <RulePaths key={current.id+":"+(focus.section===i?focus.stamp:0)} focused={focus.section===i} scope={{...report,project:id}} node={current} paths={i===2}/>}
                        {i===2 && !!report.routes.length && <details className="mb-4">
                            <summary className="cursor-pointer text-blue-700 text-sm">查看类型方向图 · 关系数量前 12 组</summary>
                            <OpsDiagram code={diagram(report.routes)}/></details>}
                        {i===0 ? <details><summary className="cursor-pointer text-sm text-slate-500">项目统计与数据范围</summary>{render(body)}</details> : <div className="overflow-x-auto">{render(body)}</div>}
                    </section>)}
                    </div>
                </div>
                {printing && createPortal(<article id="ops-print">
                    <style>{`@media screen {#ops-print{display:none}} @media print {
                        body > :not(#ops-print){display:none!important} html,body,#ops-print,#ops-print *{overflow:visible!important;max-height:none!important;height:auto!important}
                        #ops-print table{width:100%;table-layout:fixed} #ops-print td{white-space:normal;overflow-wrap:anywhere}
                        #ops-print h2{break-before:page} #ops-print tr{break-inside:avoid} }`}</style>
                    <h1>{report.name} · 项目全景报告</h1>{new Date(report.generated).toLocaleString()}
                    {report.chapters.map(([title,body],i)=><section key={i}><h2>{i+1}　{title}</h2>{render(body)}</section>)}
                </article>,document.body)}
            </>}
        </Drawer>
    </>;
}
