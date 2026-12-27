import type { Scene, Vertex, Link } from './readLayout';

export type LayoutInput = {
    classes: { id: string }[];
    instances: { id: string; ownerId: string | null; weight: number }[];
    classLinks: { source: string; target: string }[];
    parents: [string, string][];
};

export function layoutInput(scene: Scene): LayoutInput {
    return {
        classes: scene.classes.map(v => ({ id: v.id })),
        instances: scene.instances.map(v => ({ id: v.id, ownerId: v.owner?.id ?? null, weight: v.weight })),
        classLinks: scene.classLinks.map(l => ({ source: l.source.id, target: l.target.id })),
        parents: scene.parents.map(([a, b]) => [a.id, b.id]),
    };
}

// Layout-only vertices omit DOM state, original documents and instance edges.
export function makeScene(input: LayoutInput) {
    const make = (id: string, instance: boolean, weight = 0) =>
        ({ id, instance, weight, members: [], x: 0, y: 0, radius: 0 } as unknown as Vertex);
    const classes = input.classes.map(c => make(c.id, false));
    const byId = new Map(classes.map(c => [c.id, c]));
    const instances = input.instances.map(i => {
        const child = make(i.id, true, i.weight);
        child.owner = i.ownerId == null ? undefined : byId.get(i.ownerId);
        child.owner?.members.push(child);
        return child;
    });
    const classLinks: Link[] = [];
    for (const link of input.classLinks) {
        const source = byId.get(link.source), target = byId.get(link.target);
        if (source && target) classLinks.push({ source, target } as Link);
    }
    const parents: Scene['parents'] = [];
    for (const [a,b] of input.parents) {
        const parent = byId.get(a), child = byId.get(b);
        if (parent && child) parents.push([parent, child]);
    }
    return { classes, instances, classLinks, parents };
}
