import { useMemo } from 'react';
import type { OntologyEdge, OntologyNode } from '../../types/ontology';

export const isClass = (node?: OntologyNode) =>
    node?.data?.type === 'Class' || node?.data?.type === 'owl:Class';
export const isInstance = (node?: OntologyNode) => node?.data?.type === 'owl:NamedIndividual';
export const isMembership = (edge: OntologyEdge) =>
    [edge.data?.relation, edge.data?.label, edge.label].some(t =>
        t === 'instance_of' || t === 'rdf:type' || t === 'instanceOf');

// There may be multiple type assertions. Draw each instance once, but retain every edge.
export function useExplorerGraph(nodes: OntologyNode[], edges: OntologyEdge[], expanded: Set<string>) {
    const index = useMemo(() => {
        const nodeById = new Map(nodes.map(n => [String(n.id), n]));
        const classNodes = nodes.filter(isClass);
        const labels = new Map(classNodes.map(n => [n.data.label, String(n.id)]));
        const classToInstances = new Map<string, string[]>();
        const instanceToClass = new Map<string, string>();
        function add(id: string, owner: string) {
            const list = classToInstances.get(owner);
            if (list) list.push(id);
            else classToInstances.set(owner, [id]);
            if (!instanceToClass.has(id)) instanceToClass.set(id, owner);
        }
        for (const e of edges) {
            const owner = String(e.target), id = String(e.source);
            if (isMembership(e) && isClass(nodeById.get(owner)) && isInstance(nodeById.get(id))) add(id, owner);
        }
        const unassigned = new Set<string>();
        for (const n of nodes) {
            if (!isInstance(n) || instanceToClass.has(String(n.id))) continue;
            const owner = n.data.class_label && labels.get(n.data.class_label);
            if (owner) add(String(n.id), owner);
            else unassigned.add(String(n.id));
        }
        return { nodeById, classNodes, classToInstances, instanceToClass, unassigned };
    }, [nodes, edges]);
    const display = useMemo(() => {
        // Unassigned instances remain discoverable without inventing a type assertion.
        const visible = new Set(index.unassigned);
        for (const n of nodes) if (!isInstance(n)) visible.add(String(n.id));
        for (const id of expanded) {
            for (const iid of index.classToInstances.get(id) || []) visible.add(iid);
        }
        if (visible.size === nodes.length) return { displayNodes: nodes, displayEdges: edges };
        return {
            displayNodes: nodes.filter(n => visible.has(String(n.id))),
            displayEdges: edges.filter(e => visible.has(String(e.source)) && visible.has(String(e.target))),
        };
    }, [nodes, edges, index, expanded]);
    return { ...index, ...display };
}
