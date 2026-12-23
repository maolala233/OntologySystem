import type { ZoomTransform } from 'd3-zoom';
import type { Vertex, Link, Scene, Point, readLayout } from './readLayout';
import { edgeHasAxiom } from './graphLabels';

export type Plan = ReturnType<typeof readLayout>;
type Stroke = { link: Link; x: number; y: number; dx: number; dy: number };
export type Hit = Vertex | Link;
const TAU = Math.PI * 2;
const FONT = 'system-ui, sans-serif';

export function hitTest(scene: Scene, lines: Stroke[], x: number, y: number): Hit | undefined {
    let best = 25, hit: Hit | undefined;
    for (const v of scene.classes) {
        if (Math.abs(x - v.screen.x) <= v.hitW && Math.abs(y - v.labelY) <= v.hitH) return v;
        if (Math.abs(x - v.screen.x) < 5 && Math.abs(y - v.screen.y) < 5) return v;
    }
    for (const v of scene.instances) {
        const d = (v.screen.x - x) ** 2 + (v.screen.y - y) ** 2;
        if (d < v.hitW ** 2 || d < best) { best = d; hit = v; }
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
                      leaving: Vertex[], active?: Hit) {
    const { x, y, k } = camera;
    ctx.clearRect(0, 0, w, h);
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'center';
    const visible = (p: Point, r: number) => p.x >= -r && p.x <= w + r && p.y >= -r && p.y <= h + r;
    const dense = k < .47;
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

    ctx.globalAlpha = progress;
    for (const [i, band] of plan.bands.entries()) {
        const top = y + band.top * k, height = (band.bottom - band.top) * k;
        ctx.fillStyle = i % 2 ? '#a081ff0c' : '#4994ff0d';
        ctx.beginPath();
        ctx.roundRect(x - 78, top + 2, plan.width * k + 84, Math.max(1, height - 4), 12);
        ctx.fill();
        if (height > 20) {
            ctx.font = '500 12px ' + FONT;
            ctx.fillStyle = '#9aaccc';
            ctx.fillText(band.title, x - 39, top + height / 2, 70);
        }
    }
    for (const v of scene.classes) {
        if (!v.radius || !visible(v.screen, v.radius * k)) continue;
        ctx.beginPath();
        ctx.arc(v.screen.x, v.screen.y, v.radius * k, 0, TAU);
        ctx.fillStyle = '#4b85ef0c';
        ctx.fill();
        ctx.strokeStyle = '#73a2ed35';
        ctx.lineWidth = 1;
        ctx.stroke();
    }
    ctx.globalAlpha = 1;

    const classRadius = Math.max(12, Math.min(65, 32 * k));
    const instanceRadius = Math.max(.85, Math.min(45, 22 * k));
    function drawEdge(link: Link, lit: boolean) {
        const { source, target, offset, membership } = link;
        const a = source.screen, b = target.screen;
        const dx = b.x - a.x, dy = b.y - a.y;
        const len = Math.sqrt(dx * dx + dy * dy);
        const r = target.instance ? instanceRadius : classRadius;
        if (len < r + 2) return;
        const ux = dx / len, uy = dy / len;
        const sx = a.x - uy * offset, sy = a.y + ux * offset;
        const tx = sx + ux * (len - r), ty = sy + uy * (len - r);
        const color = lit ? '#7edfff' : edgeHasAxiom(link.edge.data) ? '#b894ff' :
            membership ? '#5376a7' : source.instance || target.instance ? '#597ab2' : '#9186db';
        ctx.strokeStyle = color;
        ctx.globalAlpha = lit ? .98 : active ? .16 : membership ? .33 : dense ? .48 : .68;
        ctx.lineWidth = lit ? 2 : 1.15;
        ctx.beginPath();
        ctx.moveTo(sx, sy);
        ctx.lineTo(tx, ty);
        if (membership) ctx.setLineDash([4, 4]);
        ctx.stroke();
        if (membership) ctx.setLineDash([]);
        if (visible(b, r + 8)) {
            ctx.fillStyle = color;
            ctx.beginPath();
            ctx.moveTo(tx, ty);
            ctx.lineTo(tx - ux * 7 + uy * 3, ty - uy * 7 - ux * 3);
            ctx.lineTo(tx - ux * 7 - uy * 3, ty - uy * 7 + ux * 3);
            ctx.fill();
        }
        lines.push({ link, x: sx, y: sy, dx, dy });
    }
    for (const link of scene.classLinks) drawEdge(link, active === link || focus === link.source || focus === link.target);
    // Avoid drawing thousands of overlapping lines. At detail zoom include edges incident
    // on the viewport, even if the other endpoint is outside. Hover always reveals neighbors.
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

    // One pixel-aligned primitive per point at overview scale. No per-instance DOM or text layout.
    const dots = instanceRadius < 3 || (progress < 1 && scene.instances.length > 600);
    const batch = !dots && instanceRadius < 9 && scene.instances.length > 600 && !active;
    const diameter = Math.max(1.5, Math.round(instanceRadius * 1.75));
    ctx.fillStyle = '#71affe';
    if (leaving.length) {
        ctx.globalAlpha = (1 - progress) ** 2;
        for (const v of leaving) {
            const anchor = v.owner && scene.byId.get(v.owner.id);
            const to = anchor?.screen ?? v.start;
            ctx.fillRect(v.start.x + (to.x - v.start.x) * progress, v.start.y + (to.y - v.start.y) * progress, 3, 3);
        }
    }
    ctx.globalAlpha = active ? .24 : Math.min(1, progress * 1.6);
    if (batch) ctx.beginPath();
    for (const v of scene.instances) {
        v.hitW = v.hitH = instanceRadius;
        if (!visible(v.screen, instanceRadius)) continue;
        const { x: cx, y: cy } = v.screen;
        const lit = focus === v || neighbors.has(v);
        if (dots && !lit) {
            ctx.fillRect(Math.round(cx - diameter / 2), Math.round(cy - diameter / 2), diameter, diameter);
            continue;
        }
        if (batch) {
            ctx.moveTo(cx + instanceRadius, cy);
            ctx.arc(cx, cy, instanceRadius, 0, TAU);
            continue;
        }
        ctx.globalAlpha = lit ? 1 : active ? .32 : progress;
        ctx.beginPath();
        ctx.arc(cx, cy, lit ? Math.max(3, instanceRadius) : instanceRadius, 0, TAU);
        ctx.fillStyle = lit ? '#3879cb' : '#284e87';
        ctx.fill();
        ctx.strokeStyle = lit ? '#b3f2ff' : '#649bf0';
        ctx.lineWidth = lit ? 2 : 1;
        ctx.stroke();
        if (instanceRadius >= 14) {
            ctx.fillStyle = '#eef6ff';
            ctx.font = '500 ' + Math.min(14, Math.max(10, 11 * k)) + 'px ' + FONT;
            ctx.fillText(label(v, 6), cx, cy, instanceRadius * 1.86);
        }
        ctx.fillStyle = '#71affe';
        ctx.globalAlpha = active ? .24 : progress;
    }
    if (batch) {
        ctx.fillStyle = '#4376bb';
        ctx.fill();
    }
    ctx.globalAlpha = 1;
    const placed: { x: number; y: number; r: number }[] = [];
    for (const v of scene.classes) {
        const { x: cx, y: cy } = v.screen;
        v.hitW = v.hitH = 0;
        v.labelY = cy;
        if (!visible(v.screen, 85)) continue;
        const lit = focus === v || neighbors.has(v);
        ctx.globalAlpha = active && !lit ? .5 : 1;
        if (dense) {
            ctx.font = '500 12px ' + FONT;
            const text = label(v, 8);
            const r = Math.ceil(ctx.measureText(text).width / 2) + 10;
            // Keep class labels legible in small viewports; never drop their markers.
            const canPlace = (y: number) => y > 12 && y < h - 12 &&
                !placed.some(p => Math.abs(p.x - cx) < p.r + r + 3 && Math.abs(p.y - y) < 26);
            const smallCluster = v.radius && v.radius * k < 19;
            const offsets = smallCluster ? [-32, 32, -58, 58, 0] : [0, -27, 27, -54, 54];
            const shift = scene.classes.length > 500 ? undefined :
                offsets.find(offset => canPlace(cy + offset));
            if (shift === undefined || shift) {
                ctx.fillStyle = '#b792ff';
                ctx.beginPath(); ctx.arc(cx, cy, 4, 0, TAU); ctx.fill();
                if (shift === undefined && !lit) {
                    v.hitW = v.hitH = 5;
                    continue;
                }
                v.labelY += shift ?? 0;
                ctx.strokeStyle = '#aa88ea'; ctx.lineWidth = 1;
                ctx.beginPath(); ctx.moveTo(cx, cy); ctx.lineTo(cx, v.labelY); ctx.stroke();
            }
            placed.push({ x: cx, y: v.labelY, r });
            v.hitW = r; v.hitH = 11;
            ctx.beginPath(); ctx.roundRect(cx - r, v.labelY - 11, 2 * r, 22, 8);
            ctx.fillStyle = '#261f48'; ctx.fill();
            ctx.strokeStyle = lit ? '#92e8ff' : '#876fd0'; ctx.lineWidth = 1; ctx.stroke();
            ctx.fillStyle = '#ece6ff'; ctx.fillText(text, cx, v.labelY);
        } else {
            v.hitW = v.hitH = classRadius;
            const fill = ctx.createLinearGradient(cx, cy - classRadius, cx, cy + classRadius);
            fill.addColorStop(0, '#a281ee'); fill.addColorStop(1, '#5737a2');
            ctx.beginPath(); ctx.arc(cx, cy, classRadius, 0, TAU);
            ctx.fillStyle = fill; ctx.fill();
            ctx.strokeStyle = lit ? '#a0f0ff' : '#b797f1'; ctx.lineWidth = lit ? 2.5 : 1; ctx.stroke();
            ctx.font = '600 ' + Math.min(17, Math.max(10, 12 * k)) + 'px ' + FONT;
            ctx.fillStyle = '#fff'; ctx.fillText(label(v, 6), cx, cy, classRadius * 1.86);
            const disjoint = (v.node.data as { axioms?: { disjoint_with?: unknown[] } }).axioms?.disjoint_with?.length;
            if (disjoint) {
                ctx.fillStyle = '#bb9afe'; ctx.font = '11px ' + FONT;
                ctx.fillText('互斥 ×' + disjoint, cx, cy + classRadius + 10);
            }
        }
    }
    ctx.globalAlpha = 1;
    return lines;
}
