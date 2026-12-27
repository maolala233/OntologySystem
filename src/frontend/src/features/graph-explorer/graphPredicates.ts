import type { OntologyEdge, OntologyNode } from '../../types/ontology';

export const isClass = (node?: OntologyNode) =>
    node?.data?.type === 'Class' || node?.data?.type === 'owl:Class';
export const isInstance = (node?: OntologyNode) => node?.data?.type === 'owl:NamedIndividual';
export const isMembership = (edge: OntologyEdge) =>
    [edge.data?.relation, edge.data?.label, edge.label].some(t =>
        t === 'instance_of' || t === 'rdf:type' || t === 'instanceOf');
