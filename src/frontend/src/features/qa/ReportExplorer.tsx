import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Input, Pagination, Select, Spin } from 'antd';
import type { QaTopology } from '../../api/qa';
import api from '../../api/client';
import ConnectionMap from './ConnectionMap';

export type Asset = { id:number; name:string; kind:string; degree?:number };
export type Scope = { project:number; version:string; snapshot:string; hubs:Asset[] };
type Link = Asset & { edge:number; predicate:string; status:string };
type Proof = {id:number; subject:string; object:string; subject_id:number; object_id:number;
    reason:string; predicate:string; topology?:QaTopology; premises:{file?:string;chunk?:number;quote?:string;predicate:string}[]};
type Page<T> = {items:T[]; total:number; more?:boolean; summary?:{counts:Record<string,number>; limits:string[];
    rule_groups:{rule_id:string;predicate:string;reason:string;count:number}[]}};
function usePage<T>(scope:Scope, mode:string,node=0, page=1,term='',rule='') {
    const [result,setResult]=useState<Page<T>>();
    const [error,setError]=useState('');
    const [retry,setRetry]=useState(0);
    const {project,version,snapshot}=scope;
    useEffect(()=>{
        setResult(undefined);setError('');
        if(!mode)return;
        const c=new AbortController();
        const t=setTimeout(()=>{
            api.get<Page<T>>('/api/projects/'+project+'/reports/explore',{
                params:{version,snapshot,mode,node,offset:(page-1)*10,term,rule},
                signal:c.signal,timeout:110000
            }).then(({data})=>{if(!c.signal.aborted)setResult(data);}).catch(e=>{
                if(!c.signal.aborted)setError(e.response?.status===409?'项目已更新，请重新打开报告。':'暂时无法读取链路，请重试。');
            });
        },term ? 320 : 0);
        return ()=>{clearTimeout(t);c.abort();};
    },[project,version,snapshot,mode,node,page,term,rule,retry]);
    return {result,notice:error?<Alert type="warning" message={error} action={<Button size="small" onClick={()=>setRetry(retry+1)}>重试</Button>}/>:null};
}

export function InstanceLinks({scope,current,visit,jump}:{scope:Scope;current:Asset;visit:(a:Asset)=>void;jump:(section:number)=>void}) {
    const [search,setSearch]=useState('');
    const [index,setIndex]=useState(1);
    const [page,setPage]=useState(1);
    const [filter,setFilter]=useState('');
    const [direction,setDirection]=useState('out');
    const [trail,setTrail]=useState<{from:Asset;to:Asset;predicate:string;back:boolean}[]>([]);
    const matches=usePage<Asset>(scope,search?'search':'',0,index,search);
    const outgoing=usePage<Link>(scope,'out',current.id,direction==='out'?page:1,direction==='out'?filter:'');
    const incoming=usePage<Link>(scope,'in',current.id,direction==='in'?page:1,direction==='in'?filter:'');
    const {result,notice}=direction==='out'?outgoing:incoming;
    useEffect(()=>{
        if(!filter && direction==='out' && outgoing.result?.total===0 && incoming.result?.total) setDirection('in');
    },[current.id,outgoing.result,incoming.result,filter,direction]);
    function choose(n:Asset,steps:typeof trail=[]){
        setSearch('');setIndex(1);setTrail(steps);setFilter('');setPage(1);setDirection('out');visit(n);
    }
    return <div className="my-4 rounded-xl border border-blue-100 bg-slate-50 p-4">
        <div className="flex flex-wrap items-center gap-3 mb-3">
            <strong className="text-slate-800">实例链路</strong>
            <Input allowClear maxLength={120} className="flex-1 min-w-52" placeholder="搜索实例名称、类型、别名、IP 或其他属性"
                value={search} onChange={e=>{setSearch(e.target.value);setIndex(1);}}/>
            <Button onClick={()=>{setSearch(' ');setIndex(1);}}>全部实例</Button>
        </div>
        {search ? <div className="mb-3 rounded-lg bg-white p-2">
            {matches.notice || (!matches.result?<Spin/>:matches.result.items.length===0?'没有匹配的实例':matches.result.items.map(n=>
                <button key={n.id} className="block w-full text-left hover:bg-blue-50 p-1.5 text-blue-800" onClick={()=>choose(n)}>{n.name}　<span className="text-xs text-slate-500">{n.kind} · #{n.id}</span></button>))}
            <div className="flex items-center gap-3"><Button size="small" disabled={index===1} onClick={()=>setIndex(index-1)}>上一页</Button>{index}
                <Button size="small" disabled={!matches.result?.more} onClick={()=>setIndex(index+1)}>下一页</Button></div>
        </div> : <div className="flex gap-2 flex-wrap mb-4 items-center text-xs text-slate-500">高关联实例
            {scope.hubs.slice(0,4).map(n=><button className="bg-white text-blue-700 px-2 py-1 rounded border border-blue-100" key={n.id} onClick={()=>choose(n)}>{n.name}</button>)}</div>}
        {trail.length>0 && <div className="mb-3 rounded-lg p-3 bg-teal-50 text-teal-900 text-xs">
            <div className="mb-2 font-semibold">已查看的链路 · 点击节点返回</div>
            {trail.map((s,i)=><div key={i} className="py-1 break-words">
                <button className="underline" onClick={()=>choose(s.from,trail.slice(0,i))}>{s.from.name}</button>
                {s.back?' ← '+s.predicate+' — ':' — '+s.predicate+' → '}{s.to.name}</div>)}
        </div>}
        <div className="mb-3 flex items-center flex-wrap gap-2">
            <strong className="text-lg break-all">{current.name}</strong><span className="mr-auto">{current.kind} · #{current.id}</span>
            <Button onClick={()=>jump(2)}>查看多跳路径</Button>
            <Button onClick={()=>jump(6)}>查看该实例推导</Button>
        </div>
        <div className="flex gap-2 flex-wrap mb-2">{[['out','从此节点出发',outgoing.result?.total],['in','指向此节点',incoming.result?.total]].map(([k,title,n])=>
            <Button key={k} type={direction===k?'primary':'default'} disabled={n===0 && !filter} onClick={()=>{setPage(1);setFilter('');setDirection(String(k));}}>{title} {n??'…'}</Button>)}
            <Input allowClear maxLength={120} placeholder="筛选相邻节点或关系" className="flex-1 min-w-44" value={filter} onChange={e=>{setFilter(e.target.value);setPage(1);}}/></div>
        {notice || (!result?<Spin/>:result.total===0?<p>当前范围没有连接。</p>:<>
            <div className="divide-y divide-slate-100 rounded-lg bg-white">
            {result.items.map(n=><button key={n.edge} onClick={()=>choose(n,[...trail,{from:current,to:n,predicate:n.predicate,back:direction==='in'}])}
                className="grid w-full grid-cols-[2fr_3fr_auto] gap-2 text-left px-3 py-2.5 items-center hover:bg-blue-50">
                <span className="text-xs text-slate-600">{direction==='in'?'← ':''}{n.predicate}{direction==='out'?' →':''}{n.status==='pending_review'?' · 待确认':''}</span>
                <span className="text-blue-800 break-all">{n.name} <small className="text-slate-500">{n.kind} · #{n.id}</small></span>
                <span className="text-xs text-blue-600">继续追踪 ›</span></button>)}</div>
            <Pagination className="mt-3" size="small" showSizeChanger={false} total={result.total} current={page} onChange={setPage}/>
        </>)}
    </div>
}

export function RulePaths({scope,node,paths=false,focused=false}:{scope:Scope;node:Asset;paths?:boolean;focused?:boolean}){
    const [local,setLocal]=useState(paths || focused);
    const [mode,setMode]=useState(paths?'path':'rule');
    const [page,setPage]=useState(1);
    const [rule,setRule]=useState('');
    const [term,setTerm]=useState('');
    const [expanded,setExpanded]=useState<number>();
    const [ready,setReady]=useState(false);
    const block=useRef<HTMLDivElement>(null);
    useEffect(()=>{
        const observer=new IntersectionObserver(([e])=>{if(e.isIntersecting){setReady(true);observer.disconnect();}},{rootMargin:'200px'});
        if(block.current)observer.observe(block.current);
        return ()=>observer.disconnect();
    },[]);
    const {result,notice}=usePage<Proof>(scope,ready?mode:'',local?node.id:0,page,term,rule);
    const summary=result?.summary;
    const counts=summary?.counts;
    function reset(){setPage(1);setExpanded(undefined);}
    return <div ref={block} className="mb-4 rounded-xl border border-indigo-100 p-4 bg-indigo-50/50">
        <div className="font-semibold text-indigo-950 mb-3">{paths?'沿原始方向的多跳路径':'当前图谱的规则结论'}</div>
        {counts && !paths && <div className="grid grid-cols-2 mb-3 gap-2">
            {([['rule','推导出的关系'],['type','推导出的类型']]).map(([k,title])=><Button key={k} type={mode===k?'primary':'default'} onClick={()=>{reset();setMode(k);setRule('');setTerm('');}}>{title} {counts[k]?.toLocaleString()}</Button>)}
        </div>}
        <div className="flex flex-wrap gap-2 mb-3">
            <Select className="min-w-48 max-w-full" value={local?'node':'all'} options={[{value:'node',label:'端点 · '+node.name},{value:'all',label:'整个项目'}]}
                onChange={v=>{reset();setLocal(v==='node');}}/>
            <Input maxLength={120} allowClear className="flex-1 min-w-44" value={term} placeholder="按起点、终点、关系或依据筛选" onChange={e=>{reset();setTerm(e.target.value);}}/>
        </div>
        {mode==='rule' && !!summary?.rule_groups?.length && <Select className="w-full mb-3" showSearch optionFilterProp="label" value={rule} onChange={v=>{reset();setRule(v);}}
            options={[{value:'',label:'全部规则 · 可按推导依据筛选'},...summary.rule_groups.filter(g=>g.rule_id).map(g=>({value:g.rule_id,label:g.reason+(local?' · 该实例 ':' · 全项目 ')+g.count+' 条'}))]}/>}
        {notice || (!result?<div className="py-5 text-sm text-slate-600"><Spin size="small"/>　正在核对图谱路径和规则，其他章节可继续阅读。</div>:<>
            {!!summary?.limits?.length && <Alert type="warning" message={summary.limits.join('；')}/>}
            <p className="text-xs text-slate-600 my-2">当前范围 {result.total.toLocaleString()} 条 · {paths?'间接路径不代表直接调用':'规则推导与原始连接分开统计'}</p>
            {result.items.map((r,i)=>{
                const open=expanded===undefined?i===0:expanded===r.id;
                return <div className="mb-2 bg-white border border-indigo-100 rounded-lg p-3" key={r.id}>
                    <button className="w-full flex items-center justify-between gap-3 text-left" onClick={()=>setExpanded(open?-1:r.id)}>
                        <span className="break-words font-semibold">{r.subject} <span className="text-indigo-600 font-normal">— {r.predicate} →</span> {r.object}</span>
                        <span className="text-xs shrink-0 text-blue-700">{open?'收起':'查看依据'}</span></button>
                    {open && <>
                        <p className="my-2 text-xs text-slate-600">{r.reason}</p>
                        {r.topology && <ConnectionMap data={r.topology}/>}
                        {r.premises?.map((p,j)=><div className="mt-1 text-xs text-slate-600" key={j}>{j+1}. {p.predicate}　{p.file}{p.chunk!=null?' · 切片 '+p.chunk:''} {p.quote}</div>)}
                    </>}
                </div>;
            })}
            {result.total===0 && <p className="text-sm">未命中当前筛选条件，可切换范围或清除关键词。</p>}
            <Pagination size="small" showSizeChanger={false} total={result.total} current={page} onChange={n=>{setPage(n);setExpanded(undefined);block.current?.scrollIntoView({block:'start'});}}/>
        </>)}
    </div>
}
