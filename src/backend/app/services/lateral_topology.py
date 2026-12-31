"""Join directed instance trees on exact node IDs. Never equate a shared asset with a call."""
from collections import defaultdict, deque
from time import monotonic
import re

from app.adapters.connectivity import Topology, _node


def roots(graph, kind=""):
    if kind:
        return sorted(i for i,n in graph.nodes.items() if n.kind == kind)
    levels = [i for i,n in graph.nodes.items() if str(n.props.get("level")) == "0"]
    if levels:
        return sorted(levels)
    return sorted(i for i in graph.nodes if not graph.up.get(i) and graph.down.get(i))


def explore(g, anchor=0, target=0, kind="", hops=128, seconds=5, vertical=False, overview_maps=False):
    """Keep one shortest witness per visited ID. Compare one selected tree to all or all pairs."""
    end = monotonic()+seconds
    systems = roots(g, kind)
    boundary = set(systems)
    if target and not anchor:
        raise ValueError("请选择起点")
    if any(i and i not in g.nodes for i in (anchor,target)) or (target and anchor == target):
        raise ValueError("请核对节点")
    selected = [anchor,target] if target else ([anchor]+[i for i in systems if i!=anchor] if anchor else systems)
    trees = {}
    owners = defaultdict(list)
    partial = False
    work = 0
    pairs = {}
    # A meeting may represent thousands of pairs. Bound CPU, retained witnesses and queued nodes.
    def chain(tree, i):
        ids, edges = [i], []
        while tree[i] is not None:
            edge = tree[i]
            edges.append(edge)
            i = edge.src if edge.dst==i else edge.dst
            ids.append(i)
        return ids[::-1],edges[::-1]

    def record(a,b,ids,edges,via,category):
        nonlocal partial
        if len(edges)>hops:
            partial=True
            return
        if len(set(ids))!=len(ids):
            return
        if anchor and b==anchor:
            a,b,ids,edges=b,a,ids[::-1],edges[::-1]
        if not anchor and a>b:
            a,b,ids,edges=b,a,ids[::-1],edges[::-1]
        key=(a,b)
        if key not in pairs and len(pairs)>=5000:
            return
        samples=pairs.setdefault(key,{})
        group=(category, g.nodes[via].kind if via else edges[0].predicate, edges[0].src==a)
        if group not in samples and len(samples)>=12:
            return
        old=samples.get(group)
        if not old or (len(edges),ids)<(len(old[1]),old[0]):
            samples[group]=(ids,edges,via,category)

    def walk(root,back=False):
        nonlocal partial,work
        tree={root:None}
        queue=deque([(root,0)])
        while queue:
            u,d=queue.popleft()
            for e in (g.up if back else g.down).get(u,()):
                work+=1
                if work>1600000 or (work%1024==0 and monotonic()>end):
                    partial=True
                    return tree
                v=e.src if back else e.dst
                if v in tree: continue
                if d>=hops:
                    partial=True
                    continue
                tree[v]=e
                if v in boundary or v in (anchor,target):
                    if not back and not vertical and (not anchor or root==anchor or v==anchor) and (
                            not target or {root,v}=={anchor,target}):
                        ids,edges=chain(tree,v)
                        record(root,v,ids,edges,None,"direct" if d==0 else "chain")
                    continue
                queue.append((v,d+1))
        return tree

    for root in selected[:2048]:
        if monotonic()>end or work>=1600000 or len(pairs)>=5000:
            partial=True
            break
        tree=walk(root)
        if not anchor or root==anchor:
            trees[root]=tree
        if vertical: break
        for v in tree:
            if work>=1600000 or monotonic()>end:
                partial=True
                break
            if v in boundary or v in (anchor,target): continue
            for other in owners.get(v,()):
                work+=1
                if work>1600000 or len(pairs)>=5000 or (work%1024==0 and monotonic()>end):
                    partial=True
                    break
                # Once the two branches meet, their common suffix isn't another independent link.
                if trees[other][v].src == tree[v].src: continue
                left,le=chain(trees[other],v)
                right,reversed_edges=chain(tree,v)
                record(other,root,left+right[-2::-1],le+reversed_edges[::-1],v,"shared")
            if work>=1600000 or len(pairs)>=5000: break
            if not anchor or root==anchor: owners[v].append(root)
    if target and not vertical and work<1600000 and monotonic()<end:
        # Two child nodes can also have a common upstream parent.
        first,second=walk(anchor,True),walk(target,True)
        for v in first:
            if v in (anchor,target) or v not in second or first[v].dst==second[v].dst: continue
            left,le=chain(first,v)
            right,rs=chain(second,v)
            record(anchor,target,left+right[-2::-1],le+rs[::-1],v,"upstream")
    if len(selected)>2048 or len(pairs)>=5000: partial=True

    def topology(a,rows,mode):
        t=Topology(g,a,mode)
        for ids,edges,via,category in rows:
            basis={"shared":"共同下游","upstream":"共同上游","direct":"直接连接","chain":"沿原始方向间接连接"}[category]
            if via: basis+=" · "+g.nodes[via].kind+" "+g.nodes[via].label
            t.add(tuple(ids),tuple(edges),category,via,basis)
        t.partial=partial
        return t.payload()

    lines=[]
    for (a,b),samples in pairs.items():
        ordered=sorted(samples.values(),key=lambda x:(x[2] is not None,len(x[1]),x[0]))
        lines.append(dict(a=a,b=b,via=list(dict.fromkeys(g.nodes[v].kind if v else es[0].predicate
                    for _,es,v,_ in ordered)),direct=any(len(es)==1 for _,es,_,_ in ordered),
                    example=g.nodes[ordered[0][2]].label if ordered[0][2] else ordered[0][1][0].predicate))
    groups={}
    if anchor:
        tree=trees.get(anchor,{})
        for i in tree:
            if i==anchor: continue
            group=groups.setdefault(g.nodes[i].kind,[])
            if len(group)<4: group.append(i)
    vertical_rows=[]
    for members in groups.values():
        for n in members:
            ids,edges=chain(trees[anchor],n)
            vertical_rows.append((ids,edges,None,"direct" if len(edges)==1 else "chain"))
    data=topology(anchor,[r for rows in pairs.values() for r in rows.values()],"pair" if target else "peers") if anchor and pairs else None
    maps=[]
    if overview_maps and not anchor:
        for a in dict.fromkeys(p["a"] for p in lines):
            if len(maps) >= 32: break
            samples=[min(s.values(),key=lambda x:(x[2] is not None,len(x[1]),x[0])) for k,s in pairs.items() if k[0]==a]
            maps.append(topology(a, samples,"peers"))
    return dict(maps=maps,systems=[_node(g,i) for i in dict.fromkeys(selected[:2048])], pairs=lines,
                partial=partial,topology=data,vertical=topology(anchor,vertical_rows,"neighborhood") if vertical_rows else None)


def observation(state):
    from app.services.graph_agent import _note, Observation
    q=state.query.question
    if (not getattr(state.query,"ops_view",False) or state.ambiguous or len(state.anchors)>2
        or re.search("直接调用|业务调用|是否调用|是否直接|故障|风险|最多|排名|多少|规则|推理|属性|仅直接",q)):
        return None
    pair_query = len(state.anchors)==2 and re.search("关系|关联|连接|链路|路径|联系|共用|共享",q)
    if not pair_query and not re.search(r"横向|跨系统|系统间|系统之间|系统到系统|拓扑|哪些(?:业务)?系统.*(?:关系|关联|相关|连接)|系统.*(?:关联|相关).*哪些系统",q):
        return None
    g=state.graph
    ids=[next(iter(x)) for x in state.anchors if len(x)==1]
    if len(ids)!=len(state.anchors): return None
    if not ids and not re.search("全局|整个|全项目|全部|所有|各个系统|系统间|系统之间|整体",q): return None
    if not ids and not roots(g): return None
    vertical=bool(len(ids)==1 and re.search("纵向|下挂|下沉",q))
    result=explore(g,*ids,hops=state.requested_hops or 128,vertical=vertical,overview_maps=True)
    sources,rows=[],[]
    def add(data):
        if not data:return
        labels={n['id']:n['name'] for n in data['nodes']}
        notes=[]
        for route in data['routes'][:24]:
            ns=route['nodes']
            text=labels[ns[0]]
            for pos,idx in enumerate(route['edges']):
                e=data['edges'][idx]
                text+=(" → " if e['src']==ns[pos] else " ← ")+labels[ns[pos+1]]
            notes.append(route['basis']+"："+text)
        shown=[]
        for note in notes:
            if shown and sum(map(len,shown))+len(note)>3400:break
            shown.append(note)
        ref=_note("原始方向的代表路径。共同节点不证明直接调用。"+"；".join(shown),"拓扑链路",g.nodes[data['anchor']],g)
        ref.topology=data
        sources.append(ref)
        rows.extend(notes[:6])
    if ids:
        add(result['topology'])
        if len(ids)==1 and (vertical or re.search('纵向|整体|完整拓扑|的拓扑',q) or not sources):
            add(result['vertical'])
    else:
        # Provide real witnesses rather than synthetic root-to-root edges.
        for data in result['maps']:
            add(data)
    if not sources:return None
    if not ids:
        covered={(m["anchor"],r["target"]) for m in result["maps"] for r in m["routes"]}
        sources[0].topology["system_overview"] = {
            "systems":result["systems"], "pairs":[dict(p,via=p["via"][:1]) for p in result["pairs"] if (p["a"],p["b"]) in covered],
            "partial":result["partial"] or len(covered)<len(result["pairs"])}

    return "common","核对横向关联与原始路径",Observation(sources,len(result["pairs"]) or len(rows),rows)
