import { useLayoutEffect, useMemo, useRef, useState } from 'react';
import { select } from 'd3-selection';
import { zoom, zoomIdentity, type ZoomTransform } from 'd3-zoom';
import 'd3-transition';
import type { OntologyEdge, OntologyNode } from '../../types/ontology';
import { isClass } from '../../features/graph-explorer/useExplorerGraph';
import { edgeAxiomSuffix } from './graphLabels';
import { indexGraph, readLayout, type Scene, type Vertex } from './readLayout';
import { layoutInput } from './layoutScene';
import { hitTest, paint, type Hit, type Plan } from './paintExplorer';

interface Props {
    nodes: OntologyNode[];
    edges: OntologyEdge[];
    spacing: number;
    onNodeClick: (node: OntologyNode | null) => void;
    onEdgeClick: (edge: OntologyEdge) => void;
    onNodeRightClick: (node: OntologyNode) => void;
    focusRequest?: { nodeId: string; seq: number } | null;
    highlightNodeId?: string | null;
    neighborhoodPinId?: string | null;
    totalInstances?: number;
}

function hint(hit: Hit) {
    if ('edge' in hit) {
        const { data, label } = hit.edge;
        return [String(data?.label || data?.relation || label || '关系') + edgeAxiomSuffix(data),
            hit.source.node.data.label + ' → ' + hit.target.node.data.label].join('\n');
    }
    const d = hit.node.data;
    const lines = [d.label || hit.id];
    if (hit.members.length) lines.push(hit.members.length.toLocaleString() + ' 个实例');
    lines.push('关联数量 · ' + hit.degree.toLocaleString());
    if (d.source_document) lines.push('来源 · ' + d.source_document);
    const properties = d.properties ?? {};
    for (const key of Object.keys(properties).filter(k => !k.startsWith('_')).slice(0, 4)) {
        lines.push(key + ' · ' + String(properties[key]).slice(0, 60));
    }
    if (isClass(hit.node)) lines.push('右键展开或收起实例');
    return lines.join('\n');
}

const reducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;

// Keep all gesture/animation state off React's render path. A single animation frame updates
// the entire scene, including the currently displayed positions used by hit testing.
function createView(canvas: HTMLCanvasElement, tooltip: HTMLDivElement, props: () => Props) {
    const ctx = canvas.getContext('2d')!;
    const surface = select(canvas);
    let scene: Scene, plan: Plan;
    let width = 0, height = 0, ratio = 1;
    let camera = zoomIdentity, home = zoomIdentity;
    let hover: Hit | undefined;
    let lines: ReturnType<typeof paint> = [];
    let leaving: Vertex[] = [];
    let frame = 0, start = 0, duration = 0;
    let lastFocus = -1;
    let suppressClick = false;
    let focused: Vertex | undefined;
    let moving: { v: Vertex; x: number; y: number; moved: boolean } | undefined;
    let lastLayered: boolean | undefined;
    let disposed = false;
    let layoutSeq = 0;
    let layoutPending = false;
    let layoutWorker: Worker | null = null;
    try {
        layoutWorker = new Worker(new URL('./layoutWorker.ts', import.meta.url), { type: 'module' });
    } catch {
        layoutWorker = null;
    }

    function hideTip() {
        tooltip.hidden = true;
        hover = undefined;
        canvas.style.cursor = 'grab';
    }
    function draw(time: number) {
        frame = 0;
        if (!scene || disposed || !plan || layoutPending) return;
        const t = duration ? Math.min(1, Math.max(0, (time - start) / duration)) : 1;
        const eased = t * t * (3 - 2 * t);
        const pin = props().neighborhoodPinId || props().highlightNodeId;
        ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
        lines = paint(ctx, scene, plan, camera, width, height, eased, leaving,
            hover || (pin ? scene.byId.get(pin) : focused), !!lastLayered);
        if (t < 1) request();
        else { duration = 0; leaving = []; }
    }
    function request() {
        if (!frame && !disposed) frame = requestAnimationFrame(draw);
    }
    const at = (x: number, y: number) => scene && hitTest(scene, lines, x, y);
    const behavior = zoom<HTMLCanvasElement, unknown>()
        .scaleExtent([.001, 4])
        .filter(event => {
            if (event.type === 'wheel' || event.type.startsWith('touch')) return true;
            return !event.button && !moving;
        })
        .on('zoom', event => {
            if (event.sourceEvent) { duration = 0; focused = undefined; }
            hideTip();
            camera = event.transform;
            request();
        });
    surface.call(behavior).on('dblclick.zoom', null);
    function animateCamera(to: ZoomTransform) {
        duration = 0;
        surface.interrupt();
        if (reducedMotion()) surface.call(behavior.transform, to);
        else surface.transition().duration(400).call(behavior.transform, to);
    }

    function applyLayout(next: Scene, nextPlan: Plan, seq: number, durationOverride?: number) {
        if (seq !== layoutSeq || disposed) return;
        layoutPending = false;
        scene = next;
        plan = nextPlan;
        const gutter = plan.bands.length ? 80 : 0;
        const k = Math.max(.001, Math.min(1.12, (width - gutter - 30) / Math.max(1, plan.width),
            (height - 94) / Math.max(1, plan.height)));
        home = zoomIdentity.translate((width + gutter - plan.width * k) / 2,
            (height - plan.height * k) / 2 + 6).scale(k);
        behavior.scaleExtent([Math.min(.05, k * .6), 4]);
        surface.call(behavior.transform, home);
        start = performance.now();
        duration = reducedMotion() ? 0 : (durationOverride ?? 480);
        request();
    }
    function position(next: Scene, layered: boolean, spacing: number) {
        if (!width || !height) return;
        const previous = scene;
        const old = previous?.byId;
        const adjustingSize = next === previous && lastLayered === layered;
        lastLayered = layered;
        surface.interrupt();
        hideTip();
        leaving = previous && previous !== next ? previous.instances.filter(v => !next.byId.has(v.id)) : [];
        for (const v of leaving) { v.start.x = v.screen.x; v.start.y = v.screen.y; }
        for (const v of next.vertices) {
            const from = old?.get(v.id) ?? (v.owner && old?.get(v.owner.id));
            v.start.x = from?.screen.x ?? width / 2;
            v.start.y = from?.screen.y ?? height / 2;
        }
        focused = undefined;
        scene = next;
        const seq = ++layoutSeq;
        const baseDuration = !previous || !previous.vertices.length ? 0 : adjustingSize ? 120 : 480;
        if (!layoutWorker) {
            const nextPlan = readLayout(next, layered, spacing, width / height);
            applyLayout(next, nextPlan, seq, baseDuration);
            return;
        }
        layoutPending = true;
        layoutWorker.onmessage = (event: MessageEvent) => {
            const data = event.data || {};
            if (data.id !== seq || disposed) return;
            if (data.error || !data.positions) {
                layoutPending = false;
                const nextPlan = readLayout(next, layered, spacing, width / height);
                applyLayout(next, nextPlan, seq, baseDuration);
                return;
            }
            for (const v of next.vertices) {
                const p = data.positions[v.id];
                if (p) { v.x = p.x; v.y = p.y; v.radius = p.r || 0; }
            }
            applyLayout(next, data.plan as Plan, seq, baseDuration);
        };
        layoutWorker.onerror = () => {
            layoutWorker?.terminate();
            layoutWorker = null;
            if (seq !== layoutSeq || disposed) return;
            layoutPending = false;
            const nextPlan = readLayout(next, layered, spacing, width / height);
            applyLayout(next, nextPlan, seq, baseDuration);
        };
        layoutWorker.postMessage({ id: seq, input: layoutInput(next), layered, spacing, aspect: width / height });
    }
    function resize() {
        const w = canvas.clientWidth, h = canvas.clientHeight;
        const dpr = Math.min(2, window.devicePixelRatio || 1);
        if (!w || !h || (w === width && h === height && dpr === ratio)) return;
        width = w; height = h; ratio = dpr;
        canvas.width = Math.round(w * dpr);
        canvas.height = Math.round(h * dpr);
        if (pending) position(pending.scene, pending.layered, pending.spacing);
    }
    let pending: {scene: Scene; layered: boolean; spacing: number} | undefined;
    const observer = new ResizeObserver(resize);
    observer.observe(canvas);
    resize();

    function showTooltip(e: MouseEvent) {
        const tip = tooltip.getBoundingClientRect();
        tooltip.style.left = Math.max(6, Math.min(width - tip.width - 8, e.offsetX + 16)) + 'px';
        tooltip.style.top = Math.max(6, Math.min(height - tip.height - 8, e.offsetY + 15)) + 'px';
    }
    surface.on('pointerdown.explorer', (e: PointerEvent) => {
        suppressClick = false;
        if (e.button !== 0 || e.pointerType !== 'mouse' || duration) return;
        const hit = at(e.offsetX, e.offsetY);
        if (!hit || !('node' in hit)) return;
        moving = { v: hit, x: e.offsetX, y: e.offsetY, moved: false };
        canvas.setPointerCapture(e.pointerId);
        surface.interrupt();
    }).on('pointermove.explorer', (e: PointerEvent) => {
        if (moving) {
            const dx = e.offsetX - moving.x, dy = e.offsetY - moving.y;
            if (!moving.moved && Math.abs(dx) + Math.abs(dy) < 4) return;
            moving.moved = true;
            moving.x = e.offsetX; moving.y = e.offsetY;
            const shift = (v: Vertex) => { v.x += dx / camera.k; v.y += dy / camera.k; };
            shift(moving.v);
            moving.v.members.forEach(shift);
            hideTip();
            canvas.style.cursor = 'grabbing';
            request();
            return;
        }
        if (duration || e.buttons || e.pointerType === 'touch') return;
        const hit = at(e.offsetX, e.offsetY);
        if (hit !== hover) {
            hideTip();
            hover = hit;
            if (hit) {
                canvas.style.cursor = 'pointer';
                tooltip.textContent = hint(hit);
                tooltip.hidden = false;
            }
            request();
        }
        if (hit) showTooltip(e);
    }).on('pointerleave.explorer', () => { hideTip(); request(); })
        .on('pointercancel.explorer', () => { moving = undefined; })
        .on('pointerup.explorer', () => {
            suppressClick = !!moving?.moved;
            moving = undefined;
            canvas.style.cursor = 'grab';
        }).on('click.explorer', (e: MouseEvent) => {
            if (suppressClick) return;
            focused = undefined;
            request();
            const hit = at(e.offsetX, e.offsetY);
            if (hit && 'edge' in hit) props().onEdgeClick(hit.edge);
            else props().onNodeClick(hit?.node ?? null);
        }).on('contextmenu.explorer', (e: MouseEvent) => {
            e.preventDefault();
            const hit = at(e.offsetX, e.offsetY);
            if (hit && 'node' in hit && isClass(hit.node)) props().onNodeRightClick(hit.node);
        }).on('dblclick.explorer', (e: MouseEvent) => {
            if (!at(e.offsetX, e.offsetY)) {
                focused = undefined;
                animateCamera(home);
            }
        });
    return {
        layout(next: Scene, layered: boolean, spacing: number) {
            pending = { scene: next, layered, spacing };
            position(next, layered, spacing);
        },
        refresh() {
            const focus = props().focusRequest;
            const v = focus && scene?.byId.get(focus.nodeId);
            if (focus && v && lastFocus !== focus.seq) {
                lastFocus = focus.seq;
                focused = v;
                const k = v.radius ? Math.max(.001, Math.min(1.5, Math.min(width - 50, height - 96) / (2 * v.radius))) : 1.5;
                animateCamera(zoomIdentity.translate(width / 2 - k * v.x, height / 2 - k * v.y).scale(k));
            }
            request();
        },
        destroy() {
            disposed = true;
            layoutSeq += 1;
            cancelAnimationFrame(frame);
            layoutWorker?.terminate();
            layoutWorker = null;
            surface.interrupt().on('.zoom', null).on('.explorer', null);
            observer.disconnect();
        },
    };
}

export default function ExplorerCanvas(props: Props) {
    const [layered, setLayered] = useState(false);
    const canvas = useRef<HTMLCanvasElement>(null);
    const tip = useRef<HTMLDivElement>(null);
    const view = useRef<ReturnType<typeof createView>>();
    const latest = useRef(props);
    latest.current = props;
    const scene = useMemo(() => indexGraph(props.nodes, props.edges), [props.nodes, props.edges]);
    useLayoutEffect(() => {
        const state = createView(canvas.current!, tip.current!, () => latest.current);
        view.current = state;
        return () => state.destroy();
    }, []);
    useLayoutEffect(() => {
        view.current?.layout(scene, layered, props.spacing);
    }, [scene, layered, props.spacing]);
    useLayoutEffect(() => {
        view.current?.refresh();
    }, [scene, props.focusRequest, props.highlightNodeId, props.neighborhoodPinId]);
    return (
        <div className="relative h-full w-full overflow-hidden bg-[#070a10]" style={{ containerType: 'inline-size', backgroundImage: 'radial-gradient(circle at 50% 42%, rgba(30, 41, 59, 0.42) 0%, rgba(7, 10, 16, 0) 63%), radial-gradient(rgba(148, 163, 184, 0.10) 1px, transparent 1px)', backgroundSize: 'auto, 22px 22px' }}>
            <canvas ref={canvas} aria-label="本体图谱" className="block h-full w-full cursor-grab touch-none" />
            <div className="absolute top-3 left-3 flex items-center gap-1 rounded-lg border border-[#334260] bg-[#151e31] p-1 text-xs text-[#abc0de] shadow-lg">
                {['关系图', '分层图'].map((name, i) => (
                    <button key={name} type="button" aria-pressed={layered === !!i}
                        className={`rounded-md px-3 py-1.5 transition-colors ${layered === !!i ? 'bg-[#365db3] text-white' : 'hover:bg-[#273752]'}`}
                        onClick={() => setLayered(!!i)}>{name}</button>
                ))}
            </div>
            <div className="pointer-events-none absolute right-4 top-4 flex items-center gap-2 text-xs text-[#a2b6d3] [@container(max-width:390px)]:hidden">
                <span className="flex items-end gap-1" aria-hidden="true">{[5, 8, 12].map(n =>
                    <i key={n} className="rounded-full bg-[#ab98ff]" style={{width:n, height:n}} />)}</span>
                节点越大，关联越多
            </div>
            <div className="pointer-events-none absolute inset-x-3 bottom-3 flex flex-wrap justify-between gap-2 text-[11.5px] text-[#a7bad7] [&>span]:rounded-md [&>span]:bg-[#0f1420e6] [&>span]:px-2 [&>span]:py-1">
                <span>右键类节点展开 · 滚轮缩放 · 双击空白回到全图</span>
                <span>{scene.classes.length} 个类 · {props.totalInstances != null && props.totalInstances > scene.instances.length ? `已加载 ${scene.instances.length.toLocaleString()}/${props.totalInstances.toLocaleString()} 个实例（展开类后加载）` : `${scene.instances.length.toLocaleString()} 个实例`}{scene.instances.length > 120 && ' · 放大或悬停查看连线'}</span>
            </div>
            <div hidden ref={tip} className="pointer-events-none absolute z-10 max-w-[290px] whitespace-pre-line break-all rounded-lg border border-[#3b4d70] bg-[#131e32] px-3 py-2 text-xs leading-5 text-[#cad8ef] shadow-xl first-line:font-semibold first-line:text-white" />
        </div>
    );
}
