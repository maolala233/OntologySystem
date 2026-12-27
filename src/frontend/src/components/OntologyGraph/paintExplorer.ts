import type { ZoomTransform } from 'd3-zoom';
import type { Vertex, Link, Scene, Point, readLayout } from './readLayout';
import { edgeHasAxiom } from './graphLabels';

export type Plan = ReturnType<typeof readLayout>;
type Stroke = { link: Link; x: number; y: number; dx: number; dy: number };
export type Hit = Vertex | Link;

const TAU = Math.PI * 2;
const FONT = 'system-ui, "PingFang SC", "Microsoft YaHei", sans-serif';

// Original two-colour system: purple classes, blue instances.
const PURPLE_LIGHT = '#9682f7';
const PURPLE_DARK = '#4a3295';
const PURPLE_BORDER = '#b797f1';
const INSTANCE_BLUE = '#71affe';
const INSTANCE_FILL = '#284e87';
const INSTANCE_LIT = '#3879cb';
const INSTANCE_STROKE = '#649bf0';
const EDGE_CLASS = '#9186db';
const EDGE_INSTANCE = '#597ab2';
const EDGE_MEMBER = '#5376a7';
const EDGE_AXIOM = '#b894ff';
const EDGE_LIT = '#7edfff';

function hexRgb(hex: string): [number, number, number] {
    const s = hex.replace('#', '');
    const raw = s.length === 3 ? s.split('').map(c => c + c).join('') : s;
    return [parseInt(raw.slice(0, 2), 16), parseInt(raw.slice(2, 4), 16), parseInt(raw.slice(4, 6), 16)];
}
function mixHex(a: string, b: string, t: number): string {
    const A = hexRgb(a), B = hexRgb(b);
    const c = A.map((v, i) => Math.round(v + (B[i] - v) * Math.max(0, Math.min(1, t))));
    return '#' + c.map(v => v.toString(16).padStart(2, '0')).join('');
}
function withAlpha(hex: string, a: number): string {
    const [r, g, b] = hexRgb(hex);
    return `rgba(${r}, ${g}, ${b}, ${Math.max(0, Math.min(1, a)).toFixed(3)})`;
}
function lighten(hex: string, t: number): string {
    return mixHex(hex, '#ffffff', t);
}

export function hitTest(scene: Scene, lines: Stroke[], x: number, y: number): Hit | undefined {
    let best = 25, hit: Hit | undefined;
    for (const v of scene.classes) {
        if (Math.abs(x - v.screen.x) <= v.hitW && Math.abs(y - v.labelY) <= v.hitH) return v;
        if (Math.abs(x - v.screen.x) < 5 && Math.abs(y - v.screen.y) < 5) return v;
    }
    for (const v of scene.instances) {
        if (!v.hitW) continue;
        const d = (v.screen.x - x) ** 2 + (v.screen.y - y) ** 2;
        if (d < best || (!hit && d < v.hitW ** 2)) { best = d; hit = v; }
    }
    if (hit) return hit;
    for (const s of lines) {
        const t = ((x - s.x) * s.dx + (y - s.y) * s.dy) / (s.dx ** 2 + s.dy ** 2);
        if (t < 0 || t > 1) continue;
        const d = (x - s.x - t * s.dx) ** 2 + (y - s.y - t * s.dy) ** 2;
        if (d < best) { best = d; hit = s.link; }
    }
    return hit;
}

function label(v: Vertex, max: number) {
    const name = String(v.node.data?.label || v.id);
    return name.length > max ? name.slice(0, max) + '…' : name;
}

export function paint(ctx: CanvasRenderingContext2D, scene: Scene, plan: Plan,
                      camera: ZoomTransform, w: number, h: number, progress: number,
                      leaving: Vertex[], active?: Hit, layered = false) {
    const { x, y, k } = camera;
    ctx.clearRect(0, 0, w, h);
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'center';
    const visible = (p: Point, r: number) => p.x >= -r && p.x <= w + r && p.y >= -r && p.y <= h + r;
    const dense = k < .47 && scene.instances.length > 60;
    const largeGraph = scene.instances.length > 60;
    const focus = active && 'node' in active ? active : undefined;
    const neighbors = new Set<Vertex>();
    if (focus) for (const l of focus.incident) {
        neighbors.add(l.source);
        neighbors.add(l.target);
    }
    if (active && 'edge' in active) { neighbors.add(active.source); neighbors.add(active.target); }
    const lines: Stroke[] = [];
    for (const v of scene.vertices) {
        v.screen.x = v.start.x * (1 - progress) + (x + v.x * k) * progress;
        v.screen.y = v.start.y * (1 - progress) + (y + v.y * k) * progress;
    }

    // Association-driven sizing. Classes use sqrt(degree / max class degree) so both a
    // small graph (9 vs 6 vs 3) and a 15k graph (3000 vs 2000 vs 200) show clear steps;
    // instances use absolute degree so leaves stay tiny while hubs grow.
    const maxClassDegree = Math.max(1, ...scene.classes.map(v => Math.max(0, v.degree || 0)));
    const classScore = (v: Vertex) => {
        const degree = Math.max(0, v.degree || 0);
        return Math.sqrt(Math.min(1, degree / maxClassDegree));
    };
    type Card = { w: number; h: number; halfH: number; fontSize: number; score: number; text: string };
    const classCards = new Map<Vertex, Card>();
    if (layered) {
        for (const v of scene.classes) {
            const score = classScore(v);
            const fontSize = dense ? 10.5 + 6 * score : 12.5 + 6 * score;
            const halfH = dense ? 9 + 8 * score : 19 + 14 * score;
            const pad = dense ? 9 + 6 * score : 11 + 8 * score;
            ctx.font = '600 ' + fontSize.toFixed(1) + 'px ' + FONT;
            const text = label(v, 8);
            const width = Math.ceil(ctx.measureText(text).width) + pad * 2;
            classCards.set(v, { w: width, h: halfH * 2, halfH, fontSize, score, text });
        }
    }
    const instanceRaw = (v: Vertex) => {
        const d = Math.max(0, v.degree || 0);
        if (!largeGraph) return Math.min(18, 11 + Math.min(d, 8) * 1.7);
        return 4 + 12 * (d / (d + 4)); // degree 1 => 6.4px, hub => 16px
    };
    const relationClassRadius = (v: Vertex) => {
        const score = classScore(v);
        if (dense) return 13 + 15 * score;
        const raw = 28 + 36 * score;
        return Math.max(raw * 0.72, Math.min(72, raw * k));
    };
    const sizeOf = (v: Vertex) => {
        if (!v.instance) {
            if (layered) {
                const c = classCards.get(v);
                return c ? Math.min(c.w, c.h) / 2 : 20;
            }
            return relationClassRadius(v);
        }
        const raw = instanceRaw(v);
        if (largeGraph) return raw;
        const floor = k > .26 ? raw * 0.72 : 0.8;
        return Math.max(floor, Math.min(18, raw * k));
    };
    const boundary = (v: Vertex, ux: number, uy: number) => {
        if (v.instance || !layered) return sizeOf(v);
        const c = classCards.get(v);
        if (!c) return sizeOf(v);
        const tx = Math.abs(ux) > 1e-6 ? (c.w / 2) / Math.abs(ux) : Infinity;
        const ty = Math.abs(uy) > 1e-6 ? c.halfH / Math.abs(uy) : Infinity;
        return Math.min(tx, ty);
    };

    ctx.globalAlpha = progress;
    for (const [i, band] of plan.bands.entries()) {
        const top = y + band.top * k, height = (band.bottom - band.top) * k;
        ctx.fillStyle = i % 2 ? '#a58aff08' : '#589aff09';
        ctx.beginPath();
        ctx.roundRect(x - 78, top + 2, plan.width * k + 84, Math.max(1, height - 4), 12);
        ctx.fill();
        ctx.strokeStyle = '#7d9bcb22';
        ctx.lineWidth = 1;
        ctx.stroke();
        if (height > 20) {
            ctx.fillStyle = i % 2 ? '#b6a1ff' : '#70b6ff';
            ctx.fillRect(x - 73, top + height / 2 - 8, 3, 16);
            ctx.font = '500 12px ' + FONT;
            ctx.fillStyle = '#c2d2eb';
            ctx.fillText(band.title, x - 39, top + height / 2, 70);
        }
    }
    // Soft class territory rings show expanded groups (original blue glow).
    for (const v of scene.classes) {
        if (!v.radius || !visible(v.screen, v.radius * k)) continue;
        const lit = focus === v || focus?.owner === v;
        ctx.beginPath();
        ctx.arc(v.screen.x, v.screen.y, v.radius * k, 0, TAU);
        ctx.fillStyle = lit ? '#499dff20' : '#489bff0a';
        ctx.fill();
        ctx.strokeStyle = lit ? '#6dddf7aa' : '#76bafa30';
        ctx.lineWidth = 1;
        if (dense && !layered) ctx.setLineDash([4, 6]);
        ctx.stroke();
        if (dense && !layered) ctx.setLineDash([]);
    }
    ctx.globalAlpha = 1;

    function drawEdge(link: Link, lit: boolean) {
        const { source, target, offset, membership } = link;
        const a = source.screen, b = target.screen;
        const dx = b.x - a.x, dy = b.y - a.y;
        const len = Math.sqrt(dx * dx + dy * dy);
        if (len < 2) return;
        const ux = dx / len, uy = dy / len;
        const start = boundary(source, ux, uy);
        const r = boundary(target, ux, uy);
        if (len <= start + r + 1) return;
        const sx = a.x + ux * start, sy = a.y + uy * start;
        const tx = b.x - ux * r, ty = b.y - uy * r;
        const bend = !source.instance && !target.instance
            ? (offset * 3 || (plan.bands.length && Math.abs(dy) < 4 ? Math.min(84, len * .27) : 0)) : 0;
        const mx = (sx + tx) / 2 - uy * bend, my = (sy + ty) / 2 + ux * bend;
        const color = lit ? EDGE_LIT : edgeHasAxiom(link.edge.data) ? EDGE_AXIOM :
            membership ? EDGE_MEMBER : source.instance || target.instance ? EDGE_INSTANCE : EDGE_CLASS;
        ctx.strokeStyle = color;
        ctx.globalAlpha = lit ? .98 : active ? .12 : dense ? (membership ? .30 : .36) : membership ? .30 : .55;
        ctx.lineWidth = lit ? 1.8 : 1.15;
        ctx.beginPath();
        ctx.moveTo(sx, sy);
        if (bend) ctx.quadraticCurveTo(mx, my, tx, ty);
        else ctx.lineTo(tx, ty);
        if (membership) ctx.setLineDash([4, 4]);
        ctx.stroke();
        if (membership) ctx.setLineDash([]);
        if (visible(b, r + 8)) {
            ctx.fillStyle = color;
            ctx.beginPath();
            ctx.moveTo(tx, ty);
            const tangent = Math.hypot(tx - mx, ty - my) || 1;
            const ax = (tx - mx) / tangent, ay = (ty - my) / tangent;
            ctx.lineTo(tx - ax * 7 + ay * 3, ty - ay * 7 - ax * 3);
            ctx.lineTo(tx - ax * 7 - ay * 3, ty - ay * 7 + ax * 3);
            ctx.fill();
        }
        if (bend) {
            let px = sx, py = sy;
            for (let i = 1; i <= 8; i++) {
                const t = i / 8, u = 1 - t;
                const nx = u*u*sx + 2*t*u*mx + t*t*tx, ny = u*u*sy + 2*t*u*my + t*t*ty;
                lines.push({ link, x: px, y: py, dx: nx - px, dy: ny - py });
                px = nx; py = ny;
            }
        } else lines.push({ link, x: sx, y: sy, dx: tx - sx, dy: ty - sy });
    }
    for (const link of scene.classLinks) drawEdge(link, active === link || focus === link.source || focus === link.target);
    if (dense) {
        // Overview hides thousands of leaf edges, but every class still shows clear
        // spokes to its strongest members (outer-ring hubs) so instances are connected.
        const linked = new Set<Vertex>();
        for (const v of scene.classes) {
            const top = [...v.members].sort((a, b) => b.weight - a.weight).slice(0, 6);
            for (const m of top) linked.add(m);
        }
        for (const v of scene.instances) if ((v.degree || 0) >= 20) linked.add(v);
        for (const link of scene.instanceLinks) {
            if (!link.membership) continue;
            const inst = link.source.instance ? link.source : link.target;
            if (linked.has(inst)) drawEdge(link, false);
        }
        // A couple of hub-to-hub neighbour edges keep the hub cloud from looking isolated.
        const seen = new Set<Link>();
        for (const v of scene.instances) {
            if ((v.degree || 0) < 20) continue;
            const degreeOf = (u: Vertex) => u.degree || 0;
            const cand = v.incident
                .filter(l => !l.membership && l.source !== l.target)
                .sort((a, b) => degreeOf(b.source === v ? b.target : b.source) - degreeOf(a.source === v ? a.target : a.source))
                .slice(0, 2);
            for (const l of cand) {
                if (seen.has(l)) continue;
                seen.add(l);
                drawEdge(l, false);
            }
        }
    }
    const small = scene.instanceLinks.length <= 260 && k > .22;
    if (small || (k >= .4 && progress === 1)) {
        for (const link of scene.instanceLinks) {
            if (active === link || focus === link.source || focus === link.target) continue;
            if (!small && link.membership && k < .78) continue;
            if (visible(link.source.screen, 24) && visible(link.target.screen, 24)) drawEdge(link, false);
        }
    }
    if (active && 'edge' in active && (active.source.instance || active.target.instance)) drawEdge(active, true);
    if (focus && (focus.instance || focus.incident.length < 350)) {
        for (const link of focus.incident) if (link.source.instance || link.target.instance) drawEdge(link, true);
    }
    ctx.globalAlpha = 1;

    if (leaving.length) {
        ctx.globalAlpha = (1 - progress) ** 2;
        ctx.fillStyle = INSTANCE_BLUE;
        for (const v of leaving) {
            const anchor = v.owner && scene.byId.get(v.owner.id);
            const to = anchor?.screen ?? v.start;
            ctx.fillRect(v.start.x + (to.x - v.start.x) * progress - 1.5,
                v.start.y + (to.y - v.start.y) * progress - 1.5, 3, 3);
        }
        ctx.globalAlpha = 1;
    }

    if (dense) {
        // Overview: leaf instances are tiny blue dots; hubs visibly larger with a soft glow.
        const hubs: { v: Vertex; diameter: number }[] = [];
        const scale = Math.min(1.15, Math.max(.82, k * 5));
        ctx.fillStyle = INSTANCE_BLUE;
        ctx.globalAlpha = active ? .28 : Math.min(.95, progress * 1.25);
        for (const v of scene.instances) {
            v.hitW = v.hitH = Math.max(2.5, sizeOf(v) * .55);
            if (!visible(v.screen, 10)) continue;
            const d = Math.max(0, v.degree || 0);
            const base = (0.35 + 0.55 * Math.pow(Math.max(1, d), 0.55)) * scale;
            const boost = d > 16 ? Math.min(3.2, Math.log2(d / 16) * 0.8) : 0;
            const diameter = Math.max(.65, Math.min(10, base + boost));
            if (d >= 20) hubs.push({ v, diameter });
            ctx.fillRect(v.screen.x - diameter / 2, v.screen.y - diameter / 2, diameter, diameter);
            v.hitW = v.hitH = Math.max(2, diameter * .75);
        }
        ctx.globalAlpha = 1;
        for (const { v, diameter } of hubs) {
            const r = Math.max(3.2, diameter / 2);
            ctx.save();
            ctx.globalAlpha = active ? .3 : Math.min(1, progress);
            ctx.shadowColor = withAlpha(INSTANCE_BLUE, .55);
            ctx.shadowBlur = 8;
            ctx.beginPath();
            ctx.arc(v.screen.x, v.screen.y, r + 1, 0, TAU);
            ctx.fillStyle = lighten(INSTANCE_BLUE, .16);
            ctx.fill();
            ctx.shadowBlur = 0;
            ctx.strokeStyle = withAlpha('#ffffff', .5);
            ctx.lineWidth = 1;
            ctx.stroke();
            ctx.restore();
        }
    } else {
        // Detail view: blue instance circles, labels on hubs (and all instances in small graphs).
        for (const v of scene.instances) {
            const radius = sizeOf(v);
            v.hitW = v.hitH = radius;
            if (!visible(v.screen, radius + 2)) continue;
            const { x: cx, y: cy } = v.screen;
            const lit = focus === v || neighbors.has(v);
            ctx.globalAlpha = lit ? 1 : active ? .32 : progress;
            if (lit) {
                ctx.beginPath();
                ctx.arc(cx, cy, radius + 3, 0, TAU);
                ctx.strokeStyle = withAlpha(INSTANCE_BLUE, .4);
                ctx.lineWidth = 1.5;
                ctx.stroke();
            }
            ctx.beginPath();
            ctx.arc(cx, cy, lit ? Math.max(3, radius) : radius, 0, TAU);
            ctx.fillStyle = lit ? INSTANCE_LIT : INSTANCE_FILL;
            ctx.fill();
            ctx.strokeStyle = lit ? '#b3f2ff' : INSTANCE_STROKE;
            ctx.lineWidth = lit ? 1.8 : 1;
            ctx.stroke();
            const showLabel = !active && !lit
                ? (radius >= 14 || (radius >= 10 && !largeGraph))
                : radius >= 8;
            if (showLabel) {
                ctx.fillStyle = '#eef6ff';
                ctx.font = '600 ' + Math.min(13, Math.max(9, 8.5 + radius * 0.25)).toFixed(1) + 'px ' + FONT;
                ctx.fillText(label(v, radius >= 14 ? 8 : 6), cx, cy, radius * 1.82);
            }
        }
        ctx.globalAlpha = 1;
    }

    if (layered) {
        // Layered graph: class nodes are centered rounded square cards (purple).
        for (const v of scene.classes) {
            const { x: cx, y: cy } = v.screen;
            const card = classCards.get(v);
            if (!card) continue;
            v.hitW = 0; v.hitH = 0; v.labelY = cy;
            if (!visible(v.screen, Math.max(card.w, card.h))) continue;
            const lit = focus === v || neighbors.has(v);
            ctx.globalAlpha = active && !lit ? .45 : 1;
            const hitW = card.w / 2;
            const hitH = card.halfH;
            v.hitW = hitW; v.hitH = hitH;
            const rr = Math.min(hitH, 8 + 4 * card.score);
            ctx.font = '600 ' + card.fontSize.toFixed(1) + 'px ' + FONT;
            ctx.save();
            if (!active && card.score > .2) {
                ctx.shadowColor = withAlpha(PURPLE_BORDER, .30 * card.score);
                ctx.shadowBlur = (dense ? 7 : 15) * card.score;
            }
            ctx.beginPath();
            ctx.roundRect(cx - hitW, cy - hitH, hitW * 2, hitH * 2, rr);
            ctx.fillStyle = mixHex('#12101f', '#6d4fc4', .17 + .14 * card.score);
            ctx.fill();
            ctx.shadowBlur = 0;
            ctx.strokeStyle = lit ? '#a0f0ff' : PURPLE_BORDER;
            ctx.lineWidth = lit ? 2.4 : (dense ? 1.2 : 1.4) + 0.9 * card.score;
            ctx.stroke();
            ctx.restore();
            ctx.fillStyle = '#f8f7ff';
            ctx.fillText(card.text, cx, cy, hitW * 2 - 12);
            const disjoint = (v.node.data as { axioms?: { disjoint_with?: unknown[] } }).axioms?.disjoint_with?.length;
            if (disjoint) {
                ctx.fillStyle = '#bb9afe';
                ctx.font = '11px ' + FONT;
                ctx.fillText('互斥 ×' + disjoint, cx, cy + hitH + 12);
            }
        }
    } else {
        // Relation graph: class nodes stay circular (purple) and centered on their
        // territory so edges from instances/classes meet the node instead of a lifted badge.
        for (const v of scene.classes) {
            const { x: cx, y: cy } = v.screen;
            const radius = relationClassRadius(v);
            v.hitW = 0; v.hitH = 0; v.labelY = cy;
            if (!visible(v.screen, radius + 80)) continue;
            const lit = focus === v || neighbors.has(v);
            ctx.globalAlpha = active && !lit ? .45 : 1;
            const grad = ctx.createLinearGradient(cx, cy - radius, cx, cy + radius);
            grad.addColorStop(0, PURPLE_LIGHT);
            grad.addColorStop(1, PURPLE_DARK);
            ctx.beginPath();
            ctx.arc(cx, cy, radius, 0, TAU);
            ctx.fillStyle = grad;
            ctx.fill();
            ctx.strokeStyle = lit ? '#a0f0ff' : PURPLE_BORDER;
            ctx.lineWidth = lit ? 2.5 : (dense ? 1.3 : 1.2);
            ctx.stroke();
            if (dense) {
                const text = label(v, 8);
                ctx.font = '600 11px ' + FONT;
                const tw = ctx.measureText(text).width;
                v.labelY = cy;
                v.hitW = Math.max(radius, tw / 2 + 2);
                v.hitH = radius + 22;
                ctx.save();
                ctx.strokeStyle = 'rgba(5, 8, 14, 0.88)';
                ctx.lineWidth = 3;
                ctx.strokeText(text, cx, cy + radius + 12, v.hitW * 2);
                ctx.fillStyle = lit ? '#ffffff' : '#ebe6ff';
                ctx.fillText(text, cx, cy + radius + 12, v.hitW * 2);
                ctx.restore();
            } else {
                v.labelY = cy;
                v.hitW = radius; v.hitH = radius;
                ctx.font = '600 ' + Math.min(17, Math.max(10, 12 * k)) + 'px ' + FONT;
                ctx.fillStyle = '#ffffff';
                ctx.fillText(label(v, 6), cx, cy, radius * 1.86);
                const disjoint = (v.node.data as { axioms?: { disjoint_with?: unknown[] } }).axioms?.disjoint_with?.length;
                if (disjoint) {
                    ctx.fillStyle = '#bb9afe';
                    ctx.font = '11px ' + FONT;
                    ctx.fillText('互斥 ×' + disjoint, cx, cy + radius + 10);
                }
            }
        }
    }
    ctx.globalAlpha = 1;
    return lines;
}
