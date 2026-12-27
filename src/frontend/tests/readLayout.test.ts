// Bundle with esbuild --bundle --platform=node before running with node --test.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { indexGraph, readLayout } from '../src/components/OntologyGraph/readLayout';
import { makeScene, layoutInput } from '../src/components/OntologyGraph/layoutScene';
import type { OntologyNode, OntologyEdge } from '../src/types/ontology';

function sample(count: number) {
    const nodes: OntologyNode[] = [], edges: OntologyEdge[] = [];
    function add(id: string, instance = false) {
        nodes.push({ id, data: {label:id, type:instance?'owl:NamedIndividual':'Class'} } as OntologyNode);
    }
    function link(source: string, target: string, relation = '关联') {
        edges.push({source,target,data:{relation}} as OntologyEdge);
    }
    for(let n=0;n<18;n++) {
        add('c'+n);
        link('c'+n, 'c'+((n+1)%18));
    }
    for(let i=0;i<count;i++) {
        add('i'+i,true);
        if(i%2) link('c'+(i%18),'i'+i,'rdf:type');
        else link('i'+i,'c'+(i%18),'instance_of');
        if(i>0 && i<13) link('i0','i'+i);
    }
    return indexGraph(nodes,edges);
}

for (const layered of [false,true]) test('worker and main thread preserve class clusters: layered='+layered,()=>{
    const scene=sample(14593);
    const worker=makeScene(structuredClone(layoutInput(scene)));
    const plan=readLayout(worker,layered,50,1.6);
    assert.deepEqual(readLayout(scene,layered,50,1.6),plan);
    assert.equal(plan.bands.length>0,layered);
    assert.ok(scene.instances[0].weight>scene.instances[1].weight);
    assert.equal(scene.instances[30].degree,0);
    for(const [i,v] of worker.instances.entries()){
        assert.equal(v.owner?.id,'c'+(i%18));
        assert.ok(Math.hypot(v.x-v.owner!.x,v.y-v.owner!.y)<v.owner!.radius);
        assert.equal(v.x,scene.instances[i].x);
        assert.equal(v.y,scene.instances[i].y);
        assert.ok(v.x>=0 && v.y>=0 && v.x<=plan.width && v.y<=plan.height);
    }
});
