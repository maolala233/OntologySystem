import "./treeViewport.css";
import { useLayoutEffect, useState } from 'react';

// Ant Tree 的虚拟滚动需要像素高度。按搜索栏下方容器的内容区测量，排除内边距。
export function useTreeViewport() {
    const [container, ref] = useState<HTMLDivElement | null>(null);
    const [height, setHeight] = useState(1);
    useLayoutEffect(() => {
        if (!container) return;
        const observer = new ResizeObserver(([entry]) => {
            const available = Math.floor(entry.contentRect.height);
            if (available > 0) setHeight(available);
        });
        observer.observe(container);
        return () => observer.disconnect();
    }, [container]);
    return { ref, height };
}
