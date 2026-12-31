import { useEffect, useState } from 'react';
import { Alert, Button, Select, Spin } from 'antd';
import api from '../../api/client';
import type { QaSource, QaTopology, TopologyNode } from '../../api/qa';
import ConnectionMap from './ConnectionMap';
import type { Asset } from './ReportExplorer';

type Pair = {a:number;b:number;via:string[];example:string;direct:boolean};
type Network = {systems:TopologyNode[];pairs:Pair[];partial:boolean;topology?:QaTopology;vertical?:QaTopology};
type Props = {project:number;version:string; current?: Asset; visit:(node:Asset)=>void};

export function RouteViewer({data}:{data:QaTopology}) {
    const [idx,select]=useState(0);
    const route=data.routes[idx] || data.routes[0];
    if(!route)return null;
    const names=new Map(data.nodes.map(n=>[n.id,n]));
    const via=route.via!=null?names.get(route.via):undefined;
    const endpoints=[names.get(data.anchor),names.get(route.target)];
    return <div className="my-3 rounded-xl bg-white p-3 border border-blue-100">
        <div className="mb-2 flex items-center flex-wrap gap-2 text-sm text-slate-800">
            <b>{endpoints[0]?.name}</b><span className="text-slate-400">与</span><b>{endpoints[1]?.name}</b>
        </div>
        {data.routes.length>1 && <Select showSearch optionFilterProp="label" className="w-full mb-2"
            value={idx} onChange={select} options={data.routes.map((r,k)=>({value:k,label:(names.get(r.target)?.name||'')+' · '+r.basis+' · '+r.edges.length+' 跳'}))}/>}
        <p className="mb-2 text-sm text-teal-800">
            {via ? (route.kind==='upstream'?'两端有共同上游':'两侧链路汇合于')+' · '+via.kind+' '+via.name :route.basis}
        </p>
        <ConnectionMap key={idx} data={{...data,routes:[route],targets_total:1,truncated:false,candidate_only:0}}/>
        <div className="mt-3 space-y-2 text-xs">
            {route.edges.map((n,i)=>{
                if(n==null)return null;
                const e=data.edges[n];if(!e)return null;
                return <div key={i} className="flex flex-wrap gap-x-2 gap-y-1 items-center break-all">
                    <span className="text-slate-500">{i+1}</span>
                    <span>{names.get(e.src)?.name}</span>
                    <span className="text-blue-700">— {e.predicate} →</span>
                    <span>{names.get(e.dst)?.name}</span>
                    <span className="ml-auto text-slate-500">{e.file}{e.chunk!=null?' · 切片 '+e.chunk:''}</span>
                </div>;
            })}
        </div>
    </div>;
}

function NetworkMap({data,pick,pair}:{data:Network;pick:(id:number)=>void;pair:(a:number,b:number)=>void}){
    const [focus,setFocus]=useState(0);
    const [filter,setFilter]=useState('');
    const [page,setPage]=useState(0);
    const rows=data.systems.slice(page*28,page*28+28);
    const positions=new Map(rows.map((n,i)=>{
        const angle=2*Math.PI*(i+.5)/rows.length;
        return [n.id,{x:480+252*Math.sin(angle), y:308-260*Math.cos(angle),side:Math.sin(angle)>0}];
    }));
    const lines=data.pairs.filter(p=>!filter||p.via.includes(filter));
    const active=lines.filter(p=>p.a===focus||p.b===focus);
    const peers=new Set(active.flatMap(p=>[p.a,p.b]));
    const names=new Map(data.systems.map(n=>[n.id,n.name]));
    return <>
        <div className="flex items-center gap-3 flex-wrap text-xs text-slate-500">
            <Select aria-label="按连接依据筛选" className="min-w-44" value={filter} onChange={setFilter} options={[
                {value:'',label:'全部连接依据'},...Array.from(new Set(data.pairs.flatMap(p=>p.via))).map(k=>({value:k,label:k}))]}/>
            <span className="text-teal-700">━ 直接边</span><span className="text-indigo-700">┄ 间接路径或共同节点</span>
            {data.systems.length>28 && <Select value={page} onChange={setPage} options={Array.from({length:Math.ceil(data.systems.length/28)},(_,n)=>({value:n,label:'端点组 '+(n+1)}))}/>}
        </div>
        <div className="overflow-auto">
            <svg className="w-full min-w-[760px]" viewBox="0 0 960 616" aria-label="系统间关联总览">
                <ellipse cx="480" cy="308" rx="252" ry="260" fill="#f8fbff" stroke="#e1eafb"/>
                {lines.map(p=>{
                    const a=positions.get(p.a),b=positions.get(p.b);
                    if(!a||!b)return null;
                    const hot=focus===p.a||focus===p.b;
                    return <line key={p.a+':'+p.b} x1={a.x} y1={a.y} x2={b.x} y2={b.y}
                        stroke={p.direct?'#008575':'#526cd0'} strokeWidth={hot?2.5:1.25}
                        opacity={hot?.9:focus?.045:.24} strokeDasharray={p.direct?'':'5 4'}
                        className="cursor-pointer" onClick={()=>pair(p.a,p.b)}>
                        <title>{names.get(p.a)} ↔ {names.get(p.b)} · {p.example}</title>
                    </line>;
                })}
                {rows.map(n=>{
                    const {x,y,side}=positions.get(n.id)!;
                    return <g key={n.id} transform={'translate('+x+','+y+')'} tabIndex={0} role="button"
                        onMouseEnter={()=>setFocus(n.id)} onFocus={()=>setFocus(n.id)} onMouseLeave={()=>setFocus(0)}
                        onBlur={()=>setFocus(0)} onClick={()=>pick(n.id)} onKeyDown={e=>{if(e.key==='Enter')pick(n.id);}}
                        className="cursor-pointer" opacity={focus&&focus!==n.id&&!peers.has(n.id)?.4:1}>
                        <title>{n.name} · {n.kind} {n.code}</title>
                        <circle r={focus===n.id?10:7} fill={peers.has(n.id)?'#008575':'#315dcc'} stroke="white" strokeWidth={2}/>
                        <text x={side?13:-13} y={4} fontSize={13} fill="#173566" textAnchor={side?'start':'end'}>
                            {n.name.length>15?n.name.slice(0,14)+'…':n.name}
                        </text>
                    </g>;
                })}
            </svg>
        </div>
        <div className="max-h-52 overflow-auto divide-y divide-slate-100 rounded-lg bg-white">
            {lines.map(p=><button key={p.a+':'+p.b} className="block text-left px-3 py-2 text-xs w-full hover:bg-blue-50" onClick={()=>pair(p.a,p.b)}>
                <b className="text-blue-900">{names.get(p.a)} 与 {names.get(p.b)}</b>　{p.via.join('、')}　<span className="text-teal-800">{p.example} ›</span></button>)}
            {!lines.length&&<p className="p-3">当前范围没有命中连接，可指定两个实例查找路径。</p>}
        </div>
    </>;
}

export default function SystemTopology({project,version,current,visit}:Props){
    const [anchor,setAnchor]=useState(0);
    const [target,setTarget]=useState(0);
    const [directory,setDirectory]=useState<TopologyNode[]>([]);
    const [network,setNetwork]=useState<Network>();
    const [vertical,setVertical]=useState(false);
    const [failed,setFailed]=useState('');
    const [attempt,retry]=useState(0);
    const [term,setTerm]=useState('');
    const [hits,setHits]=useState<Asset[]>([]);
    useEffect(()=>{
        const c=new AbortController();
        setNetwork(undefined);setFailed('');
        api.get<Network>('/api/projects/'+project+'/reports/topology',{params:{anchor,target,version},signal:c.signal,timeout:90000})
            .then(({data})=>{if(!c.signal.aborted){setNetwork(data);if(!anchor)setDirectory(data.systems);}})
            .catch(e=>{if(!c.signal.aborted)setFailed(e.response?.status===409?'项目已更新，请重新打开报告。':'暂时无法读取系统拓扑。');});
        return ()=>c.abort();
    },[anchor,target,version,project,attempt]);
    useEffect(()=>{
        if(!term.trim()){setHits([]);return;}
        const c=new AbortController();
        const timer=setTimeout(()=>{api.get('/api/projects/'+project+'/reports/explore',{params:{version,mode:'search',term:term.slice(0,120)},signal:c.signal})
            .then(({data})=>{if(!c.signal.aborted)setHits(data.items);}).catch(()=>{if(!c.signal.aborted)setHits([]);});},350);
        return ()=>{clearTimeout(timer);c.abort();};
    },[term,project,version]);
    function pick(a:number,b=0){
        setTerm('');setAnchor(a);setTarget(b);setVertical(false);
    }
    const options=new Map<number,Asset>([...directory,...network?.systems||[],...hits].map(n=>[n.id,n]));
    const choices=Array.from(options.values()).map(n=>({value:n.id,label:n.name+' · '+n.kind+' #'+n.id+('code' in n?' '+n.code:'')}));
    const active=network?.systems.find(n=>n.id===anchor);
    const graph=vertical?network?.vertical:network?.topology;
    return <div className="mt-4 mb-6 rounded-2xl border border-blue-100 p-4 bg-gradient-to-b from-[#f5f9ff] to-white">
        <div className="flex flex-wrap gap-2 items-center mb-3">
            <h3 className="text-lg font-semibold mr-auto">系统间拓扑</h3>
            {current&&<Button size="small" onClick={()=>pick(current.id)}>查看当前实例</Button>}
            {!!anchor&&<Button size="small" onClick={()=>pick(0)}>返回全图</Button>}
        </div>
        <div className="grid sm:grid-cols-2 gap-2">
            <Select showSearch filterOption={(q,o)=>hits.some(n=>n.id===o?.value)||!!o?.label.toLowerCase().includes(q.toLowerCase())} aria-label="选择起点系统或节点" onSearch={setTerm} value={anchor}
                options={[{value:0,label:'全项目 · 顶层系统'},...choices]} onChange={a=>pick(a)}/>
            <Select disabled={!anchor} showSearch filterOption={(q,o)=>hits.some(n=>n.id===o?.value)||!!o?.label.toLowerCase().includes(q.toLowerCase())} aria-label="选择对端系统或节点" onSearch={setTerm} value={target}
                options={[{value:0,label:'全部关联系统'},...choices.filter(o=>o.value!==anchor)]} onChange={b=>pick(anchor,b)}/>
        </div>
        <p className="my-3 text-xs text-slate-600">{!anchor?'悬停高亮，点击系统查看横向与纵向链路，点击连线或下方系统对核对依据。': '箭头沿原文关系方向。共同资源只说明存在关联，不能证明业务调用。'}</p>
        {failed?<Alert message={failed} action={<Button onClick={()=>retry(attempt+1)}>重试</Button>}/>:!network?<Spin tip="加载系统拓扑"><div className="h-32"/></Spin>:<>
            {(network.partial||graph?.partial||graph?.truncated)&&<Alert type="warning" message="当前展示部分代表链路，可指定两端进一步核对。"/>}
            {!anchor?<NetworkMap data={network} pick={pick} pair={pick}/>:<>
                <div className="flex flex-wrap gap-2 items-center">
                    <Button type={vertical?'default':'primary'} onClick={()=>setVertical(false)}>横向关联</Button>
                    <Button type={vertical?'primary':'default'} onClick={()=>setVertical(true)}>纵向拓扑</Button>
                    {active&&<Button onClick={()=>visit(active)}>追踪全部相邻节点</Button>}
                </div>
                {!vertical&&!target&&<div className="flex flex-wrap gap-2 py-3">{network.pairs.map(p=>
                    <Button size="small" key={p.b} onClick={()=>pick(anchor,p.b)}>{options.get(p.b)?.name} · {p.via.join('、')}</Button>)}</div>}
                {graph?<RouteViewer key={[anchor,target,vertical].join('-')} data={graph}/>:<p className="my-4 text-sm">当前方向和范围未找到可核对的链路。</p>}
                {vertical&&<p className="text-xs text-slate-500">每个类型展示最多四个代表目标，可追踪全部相邻节点逐层查看。</p>}
            </>}
        </>}
    </div>;
}

// Replay the exact paths saved with this answer, even after a subsequent rebuild.
export function AnswerNetwork({sources,cite}:{sources:QaSource[];cite:(n:number)=>void}) {
    const [ends,choose]=useState<number[]>([]);
    const [key,show]=useState('');
    const paths=sources.flatMap((s,i)=>{
        if(s.predicate!=='拓扑链路'||!s.topology)return [];
        const data=s.topology;
        const names=new Map(data.nodes.map(n=>[n.id,n.name]));
        return data.routes.map((r,j)=>({
            value:i+'-'+j, ref:i+1, data, route:r,
            label:names.get(data.anchor)+' 与 '+names.get(r.target)+' · '+r.basis,
        }));
    });
    const network=(paths[0]?.data as (QaTopology & {system_overview?:Network})|undefined)?.system_overview;
    const options=paths.filter(p=>ends.every(id=>id===p.data.anchor||id===p.route.target));
    const item=options.find(p=>p.value===key)||options[0];
    function select(...ids:number[]){choose(ids);show('');}
    return <section className="mt-4 border-t pt-3">
        <strong>{network?'系统间拓扑':'关联链路与依据'}</strong>
        {network&&<>
            <p className="text-xs text-slate-600 my-2">点击系统筛选代表路径，点击连线查看两侧依据。共享节点不能证明直接调用。</p>
            <NetworkMap data={network} pick={a=>select(a)} pair={(a,b)=>select(a,b)}/>
            {network.partial&&<Alert type="info" message="本次仅展示部分系统间链路，可指定两个节点进一步查询。"/>}
            {!!ends.length&&<Button type="link" onClick={()=>select()}>清除端点筛选</Button>}
        </>}
        {options.length>1&&<Select showSearch optionFilterProp="label" aria-label="查看代表链路" className="w-full my-2"
            value={item.value} onChange={show} options={options.map(({value,label})=>({value,label}))}/>}
        {item?<><RouteViewer key={item.value} data={{...item.data,routes:[item.route]}}/>
            <button onClick={()=>cite(item.ref)} className="text-xs text-indigo-700">查看引用依据 [{item.ref}]</button></>
            :<p>本次回答没有收录该端点的路径。</p>}
    </section>;
}
