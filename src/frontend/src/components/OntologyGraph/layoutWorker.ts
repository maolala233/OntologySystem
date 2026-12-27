/// <reference lib="webworker" />
import { readLayout } from './readLayout';

import { makeScene } from './layoutScene';

const scope: any = self as any;
scope.onmessage = (event: MessageEvent) => {
    const { id, input, layered, spacing, aspect } = event.data || {};
    try {
        const scene = makeScene(input);
        const plan = readLayout(scene, !!layered, Number(spacing) || 50, Number(aspect) || 1.6);
        const positions: Record<string, { x: number; y: number; r: number }> = Object.create(null);
        for (const v of [...scene.classes, ...scene.instances]) {
            positions[v.id] = { x: v.x, y: v.y, r: v.radius || 0 };
        }
        scope.postMessage({ id, positions, plan });
    } catch (error) {
        scope.postMessage({ id, error: String(error) });
    }
};
