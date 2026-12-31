import { useEffect, useState } from 'react';
import { Button, message } from 'antd';
import { ApartmentOutlined, ClusterOutlined, DeploymentUnitOutlined, PartitionOutlined, ArrowRightOutlined } from '@ant-design/icons';
import { AnswerNetwork } from './SystemTopology';
import type { QaSource } from '../../api/qa';

const actions = [
    [ApartmentOutlined, '系统间拓扑', '整个项目有哪些系统间的横向关联？请展示代表链路和汇合节点。'],
    [ClusterOutlined, '共享资源', '所有系统之间共享哪些资源？请按两侧的实际链路说明。'],
    [DeploymentUnitOutlined, '链路追踪', '请选择一条有原文证据的多跳链路，逐步说明每一段关系。'],
    [PartitionOutlined, '规则推导', '哪些关系由规则推导得到？请列出前提、规则与推导结论。'],
] as const;

export function OpsHome({ name, choose }: { name?: string; choose: (q:string)=>void }) {
    return <section className="max-w-3xl mx-auto py-8">
        <div className="relative overflow-hidden rounded-2xl bg-gradient-to-br from-[#10264a] to-[#134b72] p-7 text-white">
            <svg viewBox="0 0 240 155" className="absolute right-0 top-0 h-full opacity-60" aria-hidden>
                <path d="M15 105L94 72L155 25L208 72L155 134L94 72H208M94 72L93 153" stroke="#7dd3fc" fill="none"/>
                {[[15,105],[94,72],[155,25],[208,72],[155,134],[93,153]].map(([x,y])=><g key={x+'-'+y}>
                    <circle cx={x} cy={y} r="13" fill="#38bdf8" opacity=".22"/><circle cx={x} cy={y} r="5" fill="#99f6e4"/></g>)}
            </svg>
            <div className="relative max-w-[75%]">
                <div className="text-xs text-cyan-200 tracking-widest">科运问答　 /　 系统拓扑</div>
                <h2 className="my-3 text-2xl font-semibold break-words">{name || '请选择项目'}</h2>
                <p className="text-blue-100 text-sm">输入一个系统查看关联对象，输入两个系统追踪共同节点。</p>
            </div>
        </div>
        <div className="grid sm:grid-cols-2 gap-3 mt-4">
            {actions.map(([Icon,title,q])=><button key={title} disabled={!name} onClick={()=>choose(q)}
                className="group rounded-xl border border-slate-200 bg-white/90 p-4 text-left transition hover:border-blue-400 hover:shadow-md disabled:opacity-60">
                <span className="flex items-center gap-2 font-semibold text-slate-800"><Icon className="text-blue-600"/>{title}
                    <ArrowRightOutlined className="ml-auto text-slate-400 group-hover:text-blue-600"/></span>
                <span className="mt-2 block text-xs leading-5 text-slate-500">{q}</span>
            </button>)}
        </div>
    </section>
}

let serial = 0;
export function OpsDiagram({ code }: { code: string }) {
    const [svg,setSvg] = useState('');
    const [failed,setFailed] = useState(false);
    useEffect(()=>{
        let active = true;
        setFailed(false);
        setSvg('');
        import('mermaid').then(async ({default: engine})=>{
            if (!active) return;
            engine.initialize({startOnLoad:false,securityLevel:'strict',htmlLabels:false,
                theme:'base',themeVariables:{primaryColor:'#edf5ff',primaryTextColor:'#153761',
                    primaryBorderColor:'#72a5df',lineColor:'#478e9b',edgeLabelBackground:'#ffffff',fontSize:'13px'}});
            const rendered = await engine.render('opsFlow'+(++serial),code);
            if (active) setSvg('data:image/svg+xml;charset=utf-8,'+encodeURIComponent(rendered.svg));
        }).catch(()=>{ if(active) setFailed(true); });
        return ()=>{active=false;};
    },[code]);
    return <div className="mt-3 mb-4 rounded-xl border border-slate-200 bg-white p-3">
        <div className="flex items-center justify-between text-xs text-slate-500">
            <span>关系方向图 · 按记录方向展示</span>
            <Button size="small" onClick={async()=>{try {await navigator.clipboard.writeText(code);message.success('已复制 Mermaid');}
                catch {message.info('当前浏览器不支持复制，请在安全连接下打开');}}}>复制 Mermaid</Button>
        </div>
        {svg ? <img className="mx-auto max-h-[460px] w-full object-contain" src={svg} alt="关联路径方向图"/> :
            <p className="py-3 text-xs">{failed?'图形加载失败，请查看关系明细。':'正在绘制关系图…'}</p>}
    </div>
}

export function OpsEvidence({sources,cite,answer}:{sources:QaSource[];answer:string;cite:(n:number)=>void}) {
    const horizontal=sources.filter(s=>s.predicate==='拓扑链路' && s.topology?.routes.length);
    if(horizontal.length)return <AnswerNetwork sources={sources} cite={cite}/>;
    const rows = new Map<string,{a:string;b:string;p:string;ref:number;left:string;right:string}>();
    const ids = new Map<string,number>();
    const node = (key:string,name:string)=>{
        if (!ids.has(key)) ids.set(key,ids.size);
        return 'n'+ids.get(key)+'["'+safe(name)+'"]';
    };
    const safe = (s:string)=>s.replace(/[^\p{L}\p{N} _./-]/gu,' ').slice(0,70);
    for (const [i,source] of sources.entries()) {
        const t=source.topology;
        if(!t || t.schema_only || t.context_only) continue;
        const nodes=new Map(t.nodes.map(n=>[n.id,n]));
        // Prefer the actual examples named in the answer over unrelated page neighbours.
        const named = t.routes.filter(route=>{
            const target = nodes.get(route.target);
            return route.target !== t.anchor && target && target.name.length >= 2 && answer.includes(target.name)
                && route.edges.some(idx=>idx!=null) && !['candidate','identity','scope'].includes(route.kind);
        });
        for(const route of named.length ? named : t.routes) {
            if(['candidate','identity','scope'].includes(route.kind)) continue;
            for(const idx of route.edges) {
                if(idx==null) continue;
                const edge=t.edges[idx];
                if(!edge) continue;
                const a=nodes.get(edge.src), b=nodes.get(edge.dst);
                if(!a || !b) continue;
                const key=JSON.stringify([a.id,edge.predicate,b.id]);
                if(!rows.has(key)) rows.set(key,{a:a.name,b:b.name,p:edge.predicate,ref:i+1,left:String(a.id),right:String(b.id)});
                if(rows.size>=12) break;
            }
            if(rows.size>=12) break;
        }
        if(rows.size>=12) break;
    }
    const data=[...rows.values()];
    if(!data.length) return null;
    const code=['flowchart LR',...data.map(r=>node(r.left,r.a)+' -->|'+safe(r.p)+'| '+node(r.right,r.b))].join('\n');
    return <div className="mt-4 border-t pt-3">
        <div className="font-semibold text-sm text-slate-700">代表链路 · 展示 {data.length} 条连接</div>
        <OpsDiagram code={code}/>
        <details><summary className="cursor-pointer text-xs text-blue-700">逐条查看连接与出处</summary>
            <div className="overflow-auto"><table className="w-full text-xs text-left mt-2">
                <thead><tr>{['起点','关系','终点','依据'].map(s=><th key={s} className="bg-slate-50 p-2">{s}</th>)}</tr></thead>
                <tbody>{data.map((r,i)=><tr key={i} className="border-b"><td className="p-2">{r.a}</td><td>{r.p}</td>
                    <td>{r.b}</td><td><button className="text-blue-600" onClick={()=>cite(r.ref)}>[{r.ref}]</button></td></tr>)}</tbody>
            </table></div>
        </details>
    </div>
}
