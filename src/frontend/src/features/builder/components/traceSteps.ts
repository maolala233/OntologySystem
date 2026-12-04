/**
 * 构建小步兜底（R30，2026-12-03）。
 *
 * 有些阶段（如分歧调和）子任务不写 steps 进度键，阶段完成后前端拿不到小步，
 * 旧逻辑会显示"正在准备…"——已完成的阶段显示这个明显是错的。这里按阶段给一份
 * 业务小步清单；只有阶段已完成时才全部标 done（进行中仍以真实 steps 为准）。
 */
import type { PipelineSubStep } from '../../../api/pipeline';

export const DEFAULT_STEP_LABELS: Record<string, string[]> = {
    parse: ['检查已解析文档', '补写向量', '解析文档'],
    schema: ['读资料', '识别对象与关系', '整理框架', '整理数据表', '补全跨资料信息', '保存结果'],
    instances: ['读资料', '识别具体数据', '整理数据归属', '保存数据'],
    resolution: ['收集对象与属性', '判断是否同一对象', '合并重复对象'],
    conflicts: ['检查资料间矛盾', '记录矛盾'],
    selfcheck: ['检查框架结构', '自动修正', '复核修正结果'],
    axioms: ['检查结构规则', '从资料提炼规则'],
    adjudicate: ['复核结果', '检查能否回答业务问题'],
};

export function fallbackDoneSteps(stageKey: string, status: string): PipelineSubStep[] {
    if (status !== 'done') return [];
    return (DEFAULT_STEP_LABELS[stageKey] || []).map((label, i) => ({
        key: `fallback-${i}`,
        label,
        state: 'done' as const,
        percent: 100,
    }));
}

/**
 * 统一阶段小步的来源（2026-12-04）：
 * 详情卡顶部的「第 n 步 / 已完成 n 步」和下方构建过程必须用同一份列表，
 * 否则会出现环形右侧已经完成 4 步、下面还停在第二步。
 * 优先级：运行中实时帧 > 服务端回放 > 本地缓存；已完成阶段把 running 归为 done。
 */
export function resolveStageSteps({
    stageKey,
    status,
    currentSteps,
    serverSteps,
    cachedSteps,
}: {
    stageKey: string;
    status: string;
    currentSteps?: PipelineSubStep[];
    serverSteps?: PipelineSubStep[];
    cachedSteps?: PipelineSubStep[];
}): PipelineSubStep[] {
    let steps: PipelineSubStep[];
    if (status === 'running' && currentSteps?.length) {
        steps = currentSteps;
    } else if (serverSteps?.length) {
        steps = serverSteps;
    } else if (currentSteps?.length) {
        steps = currentSteps;
    } else {
        steps = cachedSteps || [];
    }
    steps = steps.filter((x) => x.state !== 'skipped');
    if (status === 'done') {
        steps = steps.map((sp) => sp.state === 'running'
            ? { ...sp, state: 'done' as const, percent: 100 }
            : sp);
    }
    if (!steps.length) return fallbackDoneSteps(stageKey, status);
    return steps;
}
