import { forceCollide, forceLink, forceManyBody, forceSimulation, forceX, forceY } from 'd3-force';
import { isClass, isInstance, isMembership } from '../../features/graph-explorer/graphPredicates';
import type { OntologyEdge, OntologyNode } from '../../types/ontology';

export type Point = { x: number; y: number };
export type Vertex = Point & {
    id: string; node: OntologyNode; instance: boolean; owner?: Vertex;
    members: Vertex[]; incident: Link[]; radius: number; degree: number; weight: number;
    screen: Point; start: Point; hitW: number; hitH: number; labelY: number;
};
export type Link = { edge: OntologyEdge; source: Vertex; target: Vertex; membership: boolean; offset: number };
type Band = { title: string; top: number; bottom: number };

function vertex(node: OntologyNode): Vertex {
    return {
        node, id: String(node.id), instance: isInstance(node), members: [], incident: [], degree: 0, weight: 0,
        x: 0, y: 0, radius: 0, screen: { x: 0, y: 0 }, start: { x: 0, y: 0 }, hitW: 0, hitH: 0, labelY: 0,
    };
}

// Keep semantic edges intact. Only the layout treats subclass → superclass as parent → child.
export function indexGraph(nodes: OntologyNode[], edges: OntologyEdge[]) {
    const vertices = nodes.map(vertex);
    const byId = new Map(vertices.map(v => [v.id, v]));
    const classes = vertices.filter(v => !v.instance);
    const instances = vertices.filter(v => v.instance);
    const labels = new Map(classes.map(v => [v.node.data?.label, v]));
    const classLinks: Link[] = [], instanceLinks: Link[] = [];
    const parents: [Vertex, Vertex][] = [];
    const pairs = new Map<string, Link[]>();
    for (const edge of edges) {
        const source = byId.get(String(edge.source)), target = byId.get(String(edge.target));
        if (!source || !target) continue;
        const membership = isMembership(edge);
        const link = { source, target, edge, membership, offset: 0 };
        source.incident.push(link);
        target.incident.push(link);
        if (source.instance || target.instance) {
            instanceLinks.push(link);
            if (membership && source.instance && isClass(target.node)) source.owner ??= target;
            if (membership && target.instance && isClass(source.node)) target.owner ??= source;
        } else {
            classLinks.push(link);
            if ([edge.data?.relation, edge.label, edge.data?.label].some(t =>
                typeof t === 'string' && /^(?:rdfs:|.*#)?sub_?class_?of$|^子类$/i.test(t))) {
                parents.push([target, source]);
            }
        }
        // Association count drives node size. Count every visible incident link,
        // including instance_of membership, so a class with many attached instances
        // (e.g. 采购合同) is visibly larger than one with fewer connections.
        source.degree++;
        if (source !== target) target.degree++;
        if (!membership) {
            const key = source.id < target.id ? source.id + '\0' + target.id : target.id + '\0' + source.id;
            const list = pairs.get(key);
            if (list) list.push(link);
            else pairs.set(key, [link]);
        }
    }
    for (const list of pairs.values()) if (list.length > 1) list.forEach((link, i) => {
        link.offset = (i - (list.length - 1) / 2) * 7 * (link.source.id < link.target.id ? 1 : -1);
    });
    for (const v of instances) {
        if (!v.owner && v.node.data?.class_label) v.owner = labels.get(v.node.data.class_label);
        v.owner?.members.push(v);
    }
    // Separate scales keep highly connected instances from dwarfing class nodes.
    for (const group of [classes, instances]) {
        const max = group.reduce((n, v) => Math.max(n, v.degree), 0);
        const scale = Math.log1p(Math.max(2, max));
        for (const v of group) v.weight = Math.log1p(v.degree) / scale;
    }
    return { vertices, byId, classes, instances, classLinks, instanceLinks, parents };
}
export type Scene = ReturnType<typeof indexGraph>;

type LayoutScene = Pick<Scene, 'classes' | 'instances' | 'classLinks' | 'parents'>;

function assignLayers(scene: LayoutScene) {
    const { classes, parents, classLinks } = scene;
    const adj = new Map(classes.map(v => [v, new Set<Vertex>()]));
    const incoming = new Map<Vertex, number>();
    const involved = new Set<Vertex>();
    const connect = (a: Vertex, b: Vertex) => {
        if (a === b || adj.get(a)!.has(b)) return;
        adj.get(a)!.add(b);
        incoming.set(b, (incoming.get(b) ?? 0) + 1);
        involved.add(a);
        involved.add(b);
    };
    if (parents.length) parents.forEach(([a, b]) => connect(a, b));
    else classLinks.forEach(l => connect(l.source, l.target));

    const rank = new Map<Vertex, number>();
    const queue = classes.filter(v => involved.has(v) && !incoming.has(v));
    queue.forEach(v => rank.set(v, 0));
    // Inheritance follows the deepest parent. Ordinary associations use shortest directed distances.
    for (let i = 0; i < queue.length; i++) {
        const v = queue[i];
        for (const child of adj.get(v)!) {
            if (parents.length) {
                rank.set(child, Math.max(rank.get(child) ?? 0, rank.get(v)! + 1));
                incoming.set(child, incoming.get(child)! - 1);
                if (!incoming.get(child)) queue.push(child);
            } else if (!rank.has(child)) {
                rank.set(child, rank.get(v)! + 1);
                queue.push(child);
            }
        }
    }
    // Do not invent a root for cycles or an inheritance level for unrelated classes.
    if (parents.length) for (const [v, count] of incoming) if (count > 0) rank.delete(v);
    // Sparse taxonomies and cycles cannot give most vertices a meaningful
    // inheritance rank. Show distance in the undirected class graph instead.
    // Only the layout changes; arrows still follow the source facts.
    const distance = rank.size < classes.length * .6;
    if (distance) {
        rank.clear();
        const neighbors = new Map(classes.map(v => [v, new Set<Vertex>()]));
        for (const {source, target} of classLinks) {
            if (source === target) continue;
            neighbors.get(source)!.add(target);
            neighbors.get(target)!.add(source);
        }
        const hubs = classes.slice().sort((a,b) => neighbors.get(b)!.size - neighbors.get(a)!.size);
        for (const hub of hubs) {
            if (rank.has(hub) || !neighbors.get(hub)!.size) continue;
            const frontier = [hub];
            rank.set(hub, 0);
            for (let i=0; i<frontier.length; i++) {
                const v = frontier[i];
                for (const next of neighbors.get(v)!) if (!rank.has(next)) {
                    rank.set(next, rank.get(v)! + 1);
                    frontier.push(next);
                }
            }
        }
    }
    const title = (level: number) => {
        if (level === Infinity) return distance ? '独立类' : parents.length ? '未标明层级' : '其他类';
        if (distance) return level ? '相距 ' + level + ' 步' : '布局中心';
        if (!parents.length) return level ? '关联 ' + level + ' 步' : '关系起点';
        return level === 0 ? '顶层父类' : level === 1 ? '直接子类' : '下级子类 · 第 ' + level + ' 级';
    };
    return { rank, title };
}

function classNetwork(scene: LayoutScene, step: number) {
    // Never simulate the instances. The small class graph gets a deterministic, bounded layout.
    const points = scene.classes.map(v => ({ v, x: NaN, y: NaN }));
    const links = scene.classLinks.map(l => ({ source: l.source.id, target: l.target.id }));
    const sim = forceSimulation(points)
        .force('link', forceLink<typeof points[number], typeof links[number]>(links).id(p => p.v.id).distance(step * 2.35))
        .force('charge', forceManyBody().strength(-step * 12))
        .force('collide', forceCollide(step * .86).iterations(2))
        .force('x', forceX().strength(.055)).force('y', forceY().strength(.055))
        .stop();
    sim.tick(85);
    const left = Math.min(...points.map(p => p.x)) - 58;
    const top = Math.min(...points.map(p => p.y)) - 58;
    for (const p of points) { p.v.x = p.x - left; p.v.y = p.y - top; }
    return { width: Math.max(...points.map(p => p.v.x)) + 58,
        height: Math.max(...points.map(p => p.v.y)) + 58, bands: [] as Band[] };
}

export function readLayout(scene: LayoutScene, layered: boolean, spacing: number, aspect: number) {
    const { classes, instances } = scene;
    const step = 59 + spacing * .4;
    if (!layered && !instances.length && classes.length && classes.length <= 70 && scene.classLinks.length < 500) {
        return classNetwork(scene, step);
    }
    const layers = layered ? assignLayers(scene) : null;
    const scale = Math.sqrt(instances.length) * step;
    // Reserve room for small classes beside clusters with thousands of instances.
    const minSize = Math.max(step + 58, scale * .17);
    const boxes = [...classes, ...instances.filter(v => !v.owner)].map(v => {
        let radius = 0;
        // A golden-angle disk avoids bands and keeps the class label clear.
        // More connected instances appear near the center without simulating them.
        // Leaves stay near the center, hubs sit on the outer ring: with the class node
        // centered in the territory, hub dots and their spokes remain visible.
        const members = v.members.slice().sort((a,b) => a.weight - b.weight);
        const inner = Math.max(81, step * 1.18, scale * .029);
        for (let i = 0; i < members.length; i++) {
            const angle = i * 2.399963229728653 + .35;
            radius = members.length < 9 ? Math.max(inner, step * members.length / 5.8)
                : Math.sqrt(inner * inner + i * step * step * .355);
            const theta = members.length < 9 ? 2 * Math.PI * i / members.length - Math.PI / 2 : angle;
            members[i].x = radius * Math.cos(theta);
            members[i].y = radius * Math.sin(theta);
        }
        v.radius = radius ? radius + step * .55 : 0;
        const size = Math.max(v.instance ? step : minSize, 2 * v.radius + Math.max(28, scale * .012));
        return { v, size, level: layers?.rank.get(v) ?? Infinity };
    });
    if (!layered && boxes.length) {
        // Only move group centers. Each instance keeps its offset from its class.
        const centers = boxes.map(({ v, size }) => ({ v, r: size / 2, x: NaN, y: NaN }));
        const ratio = Math.max(.65, Math.min(2, aspect));
        if (centers.length <= 200) {
            const byNode = new Map(centers.map(c => [c.v, c]));
            const links = scene.classLinks.slice(0, 1200).map(l => ({
                source: byNode.get(l.source)!, target: byNode.get(l.target)!,
            }));
            const sim = forceSimulation(centers).stop()
                .force('links', forceLink(links).distance(l => l.source.r + l.target.r + step * .45).strength(.25))
                .force('x', forceX().strength(.065 / ratio))
                .force('y', forceY().strength(.065 * ratio))
                .force('avoid', forceCollide<typeof centers[number]>(c => c.r).iterations(3));
            sim.tick(80);
            sim.alpha(0).tick(12);
        } else {
            // Bound work for documents containing many independent groups.
            centers.sort((a, b) => b.r - a.r);
            centers[0].x = centers[0].y = 0;
            let outer = centers[0].r, i = 1;
            while (i < centers.length) {
                const r = centers[i].r;
                const distance = outer + r;
                const count = Math.min(centers.length - i, Math.floor(Math.PI / Math.asin(r / distance)));
                for (let j = 0; j < count; j++) {
                    const angle = j * 2 * Math.PI / count + outer * .013;
                    centers[i].x = distance * Math.cos(angle);
                    centers[i++].y = distance * Math.sin(angle);
                }
                outer = distance + r;
            }
        }
        let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
        for (const {x,y,r} of centers) {
            left = Math.min(left, x-r); right = Math.max(right, x+r);
            top = Math.min(top, y-r); bottom = Math.max(bottom, y+r);
        }
        for (const {v,x,y} of centers) {
            v.x = x-left; v.y = y-top;
            for (const child of v.members) { child.x += v.x; child.y += v.y; }
        }
        return {width: right-left, height: bottom-top, bands: [] as Band[]};
    }
    const area = boxes.reduce((sum, b) => sum + b.size ** 2, 0);
    const limit = Math.sqrt(area * Math.max(.6, Math.min(2.4, aspect))) * 1.32;
    const rows: { items: typeof boxes; w: number; h: number; level: number }[] = [];
    let width = 1;
    for (const box of boxes.sort((a, b) => a.level - b.level || b.size - a.size)) {
        let row = rows[rows.length - 1];
        if (!row || row.level !== box.level || row.w + box.size > limit) {
            row = { items: [], w: 0, h: 0, level: box.level };
            rows.push(row);
        }
        row.items.push(box);
        row.w += box.size;
        row.h = Math.max(row.h, box.size);
        width = Math.max(width, row.w);
    }
    let height = 0, lastLevel: number | undefined;
    const bands: Band[] = [];
    const upstream = new Map<Vertex, Vertex[]>();
    if (layers) for (const {source, target} of scene.classLinks) {
        const a = layers.rank.get(source) ?? Infinity, b = layers.rank.get(target) ?? Infinity;
        if (a === b) continue;
        const child = a > b ? source : target;
        const list = upstream.get(child) ?? [];
        list.push(a > b ? target : source);
        upstream.set(child, list);
    }
    for (const row of rows) {
        if (lastLevel !== row.level) {
            if (bands.length) height += Math.max(20, scale * .023);
            bands.push({ title: layers?.title(row.level) ?? '', top: height, bottom: height });
            lastLevel = row.level;
        }
        // Keep children near the preceding row's parents, rather than ordering
        // solely by cluster area. Work is bounded by the class graph.
        const center = new Map<Vertex, number>();
        for (const {v} of row.items) {
            const previous = upstream.get(v);
            if (previous) center.set(v, previous.reduce((sum,p) => sum + p.x, 0) / previous.length);
        }
        row.items.sort((a,b) => (center.get(a.v) ?? width/2) - (center.get(b.v) ?? width/2));
        const gap = Math.min((width - row.w) / row.items.length, Math.max(step, width * .085));
        let x = (width - row.w - gap * (row.items.length - 1)) / 2;
        for (const { v, size } of row.items) {
            v.x = x + size / 2;
            v.y = height + row.h / 2;
            for (const child of v.members) { child.x += v.x; child.y += v.y; }
            x += size + gap;
        }
        height += row.h;
        bands[bands.length - 1].bottom = height;
    }
    return { width, height: Math.max(1, height), bands: layered && bands.length > 1 ? bands : [] };
}
