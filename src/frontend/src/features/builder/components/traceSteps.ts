/**
 * 构建小步兜底（R30，2026-12-03）。
 *
 * 有些阶段（如分歧调和）子任务不写 steps 进度键，阶段完成后前端拿不到小步，
 * 旧逻辑会显示"正在准备…"——已完成的阶段显示这个明显是错的。这里按阶段给一份
 * 业务小步清单；只有阶段已完成时才全部标 done（进行中仍以真实 steps 为准）。
 */
import type { PipelineSubStep } from '../../../api/pipeline';

export const DEFAULT_STEP_LABELS: Record<string, string[]> = {
    parse: ['检查已解析文档', '补写向量', '逐份解析'],
    schema: ['读资料', '识别对象与关系', '整理框架', '识别数据表', '补全跨段落关系', '保存结果'],
    instances: ['读资料', '识别具体数据', '整理数据归属', '保存原始抽取结果'],
    resolution: ['核对实体身份', '融合身份与关系', '收集剩余对象', '判断同义称呼', '合并重复对象'],
    conflicts: ['检查资料间矛盾', 'AI 判断处理'],
    selfcheck: ['检查框架结构', '自动修正', '复核修正结果'],
    axioms: ['检查公理规则', '数据规则校验', '业务规则生成'],
    adjudicate: ['复核结果', '检查能否回答业务问题'],
};

/** 兜底小步的正式 key：详情接口按 (stage, step) 查数据，key 必须与后端一致；
 *  旧实现用 fallback-i，导致快照回放时即使点开也查不到任何明细。 */
const DEFAULT_STEP_KEYS: Record<string, string[]> = {
    parse: ['inspect', 'resync', 'parse'],
    schema: ['read', 'extract', 'assemble', 'structure', 'stitch', 'write'],
    instances: ['read', 'extract', 'enrich', 'write'],
    resolution: ['identity', 'fusion', 'load', 'detect', 'merge'],
    conflicts: ['scan', 'materialize'],
    selfcheck: ['inspect', 'repair', 'verify'],
    axioms: ['scan', 'data_rules', 'business_rules'],
    adjudicate: ['adjudicate', 'cq_eval'],
};

/** 与后端 _DETAIL_STEPS 同步的“可能有明细”步骤；快照回放时再收窄一层：
 *  自检的检查/修正、结果核检的复核在“没有问题”时明细为空，不挂入口，
 *  避免用户点开只看到“没有可展示的明细”。 */
const DETAIL_STEP_KEYS: Record<string, string[]> = {
    parse: ['inspect'],
    schema: ['extract', 'structure', 'stitch'],
    instances: ['extract', 'enrich'],
    resolution: ['identity', 'fusion', 'load', 'detect', 'merge'],
    conflicts: ['scan', 'materialize'],
    selfcheck: ['verify'],
    axioms: ['scan', 'data_rules', 'business_rules'],
    adjudicate: ['cq_eval'],
};

/** 构建过程里不展示的中间小步（后端照常执行）。 */
const HIDDEN_STEPS: Record<string, Set<string>> = {
    schema: new Set(['structure']),
};

/**
 * 阶段详情区的统一摘要（2026-12-07）：所有阶段只保留关键产出，
 * 不堆过程描述。后端历史消息长短不一（旧构建还带“XX完成：”和括号补充），
 * 这里在展示层按阶段抽取关键数字，既统一风格也兼容旧构建。
 */
export function conciseStageDetail(stageKey: string, detail?: string | null): string {
    let t = String(detail || '').trim();
    if (!t) return '';
    t = t.replace(
        /^(资料归集|骨架抽取|语义提炼|角色识别|同义收敛|分歧调和|语义编排|逻辑增补|结果核检|结构自检|公理扫描)(完成)?[：:]\s*/,
        '');
    switch (stageKey) {
        case 'parse': {
            const m = t.match(/(\d+)\s*\/\s*\d+\s*个文档解析/);
            if (m) return `解析了 ${m[1]} 份资料`;
            const r = t.match(/复用\s*(\d+)/);
            if (r) return `复用了 ${r[1]} 份已解析资料`;
            if (/没有待解析/.test(t)) return '没有需要解析的资料';
            return t.split(/[，,；;]/)[0];
        }
        case 'schema': {
            const evo = t.match(/新增\s*(\d+)\s*个对象\s*\/\s*(\d+)\s*种关系/);
            if (evo) return `新增了 ${evo[1]} 个类、${evo[2]} 种关系`;
            const m = t.match(/(\d+)\s*类\s*\/\s*(\d+)\s*关系/);
            if (m) return `构建了 ${m[1]} 个类、${m[2]} 种关系`;
            return t;
        }
        case 'instances': {
            const m = t.match(/(\d+)\s*条具体数据\s*\/\s*(\d+)\s*条关联/);
            if (m) return `识别出 ${m[1]} 条具体数据、${m[2]} 条关联`;
            return t.split(/[，,；;]/)[0];
        }
        case 'resolution': {
            const m = t.match(/(\d+)\s*组相似叫法/);
            if (m) return `检查了 ${m[1]} 组相似叫法`;
            return t.split(/[，,；;]/)[0];
        }
        case 'conflicts': {
            if (/没有发现矛盾/.test(t)) return '没有发现说法不一致';
            const d = t.match(/(\d+)\s*处说法不一致/);
            const p = t.match(/处理\s*(\d+)\s*处/);
            if (d) return `发现 ${d[1]} 处说法不一致` + (p ? `，AI 已判断处理 ${p[1]} 处` : '');
            return t.split(/[，,；;]/)[0];
        }
        case 'selfcheck': {
            if (/没有发现问题|无需修正/.test(t)) return '结构检查通过，未发现问题';
            const e = t.match(/(\d+)\s*个结构问题/);
            const f = t.match(/修正\s*(\d+)\s*处/);
            if (e) return `发现 ${e[1]} 个结构问题` + (f ? `，已修正 ${f[1]} 处` : '');
            return t.split(/[，,；;]/)[0];
        }
        case 'axioms': {
            const a = t.match(/(?:新增或调整|新增公理建议|公理)\s*(\d+)\s*条/);
            const c = t.match(/列级\s*(\d+)/);
            const b = t.match(/业务规则\s*(\d+)/);
            if (a) return [`发现 ${a[1]} 条公理候选`, c && `${c[1]} 条列级规则`, b && `${b[1]} 条业务规则`].filter(Boolean).join(' · ');
            return t.split(/[，,；;]/)[0];
        }
        case 'adjudicate': {
            const m = t.match(/能力问题(?:答对答全|可回答)\s*(\d+)\s*\/\s*(\d+)/);
            if (m) {
                return m[1] === m[2]
                    ? `${m[2]} 个能力问题全部可回答`
                    : `${m[2]} 个能力问题中 ${m[1]} 个可回答`;
            }
            const n = t.match(/重检影响较大的结果\s*(\d+)\s*项/);
            if (n) return `复核了 ${n[1]} 项影响较大的结果`;
            return t.split(/[，,；;]/)[0];
        }
        default:
            return t;
    }
}

export function fallbackDoneSteps(stageKey: string, status: string): PipelineSubStep[] {
    if (status !== 'done') return [];
    const labels = DEFAULT_STEP_LABELS[stageKey] || [];
    const keys = DEFAULT_STEP_KEYS[stageKey] || [];
    const detailKeys = new Set(DETAIL_STEP_KEYS[stageKey] || []);
    return labels.map((label, i) => {
        const key = keys[i] || `step-${i}`;
        return {
            key,
            label,
            state: 'done' as const,
            percent: 100,
            // 快照/Redis 过期后拿不到当时的 stats，无法判断“有没有产物”；
            // 先允许点开（详情接口读当前库，空数据时弹窗内会给出说明）。
            detail_available: detailKeys.has(key),
        };
    });
}

/**
 * 统一阶段小步的来源（2026-12-04）：
 * 详情卡顶部的「第 n 步 / 已完成 n 步」和下方构建过程必须用同一份列表，
 * 否则会出现环形右侧已经完成 4 步、下面还停在第二步。
 * 优先级：运行中实时帧 > 服务端回放 > 本地缓存；已完成阶段把 running 归为 done。
 *
 * 2026-12-07：不能机械地「服务端回放优先」——首屏拉到的 stage_subs 可能是阶段
 * 刚跑一半的快照（没有 result/detail 标记），而 SSE 实时帧已经把它更新到最终态；
 * 旧逻辑会让整段摘要和详情一直停在旧帧上。这里按完整度挑更完整的版本。
 */
function stepCompleteness(steps: PipelineSubStep[]): number {
    return steps.reduce((n, sp) => n
        + (sp.state === 'done' ? 2 : 0)
        + (sp.result ? 1 : 0)
        + (sp.detail_available ? 1 : 0), 0);
}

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
    // 还没开跑的阶段一律不展示小步（2026-12-07 反馈）：不论来源是实时帧、服务端回放
    // 还是本机缓存，都可能是上一轮构建/阶段切换的残留，会画出「等待前置阶段完成 + 全对钩」
    if (status === 'pending' || status === 'skipped') return [];
    let steps: PipelineSubStep[];
    if (status === 'running' && currentSteps?.length) {
        steps = currentSteps;
    } else {
        const candidates = [serverSteps, cachedSteps, currentSteps]
            .filter((x): x is PipelineSubStep[] => !!x?.length);
        steps = candidates.sort(
            (a, b) => stepCompleteness(b) - stepCompleteness(a))[0] || [];
    }
    steps = steps.filter(x => x.state !== 'skipped' || x.key === 'cq_eval')
        .map(x => x.key === 'cq_eval' && x.state === 'skipped' && !x.result
            ? { ...x, result: '本轮未执行能力问题评测' } : x);
    if (status === 'done') {
        // 阶段已完成 ⇒ 所有小步都已完成（2026-12-07 用户反馈）：后端只在阶段进行中
        // 推送「当前阶段」的小步帧，阶段切换后本机缓存里可能停在这一阶段的中间帧
        //（第一步 done、后两步还是 pending）；以前只把 running 提升为 done，
        // pending 就留在「未开始」的灰点上，看起来像这一步没跑完。
        steps = steps.map(sp => sp.state === 'skipped' || sp.state === 'failed' ? sp : { ...sp, state: 'done' as const, percent: 100 });
        // SSE 可能在最后一帧到达前切换阶段。已落库的框架可直接查明细。
        if (stageKey === 'schema') {
            steps = steps.map(sp => sp.key === 'extract' && sp.state === 'done'
                ? { ...sp, detail_available: true } : sp);
        }
    } else if (status === 'cancelled') {
        // 停止时 worker 被 SIGTERM 杀掉，不会再把 running 小步写成终态；
        // 前端补一层归一，否则“识别具体数据”会一直转圈（2026-12-07 反馈）。
        steps = steps.map((sp) => sp.state === 'running'
            ? { ...sp, state: 'cancelled' as const }
            : sp);
    }
    if (!steps.length) steps = fallbackDoneSteps(stageKey, status);
    // 「识别数据表」对业务用户只是中间产物，展示出来反而要解释“整理的是什么表、
    // 为什么列名和映射一样”（2026-12-07 反馈）；后端照常执行，仅构建过程不展示。
    const hidden = HIDDEN_STEPS[stageKey];
    if (hidden) steps = steps.filter((x) => !hidden.has(x.key));
    return steps;
}
