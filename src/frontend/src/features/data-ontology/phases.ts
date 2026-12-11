import type { CompileStage } from '../../api/dataOntology';

/**
 * 编译阶段 → 业务大阶段（2026-12-11）。
 *
 * 后端 `COMPILE_STAGES` 是 15 个**执行单元**（索引、快照这类步骤也要单独记录，便于排障），
 * 但界面上摊成 15 行会把一次三分钟的构建读成一堆流水账。这里按「一件事」聚成 9 个大阶段，
 * 与文档本体的 8 阶段时间线同一套呈现（时间线 + 单一详情区 + 构建汇总）。
 *
 * 大阶段内部仍是后端那 15 步：点开大阶段能看到它的子步骤（API 的阶段名照旧对得上）。
 */
export interface PhaseDef {
    key: string;
    /** 时间线上显示的名字（短，4 字内，窄屏也排得下） */
    label: string;
    /** 详情区的一句话说明 */
    hint: string;
    /** 该大阶段包含的后端阶段名（顺序即执行顺序） */
    stages: string[];
}

export const PHASES: PhaseDef[] = [
    { key: 'catalog', label: '读取结构', hint: '读取表/列结构、行数与画像', stages: ['catalog'] },
    { key: 'links', label: '识别连接', hint: '识别连接表与需要扩展的关联表', stages: ['junction', 'extensions'] },
    { key: 'terms', label: '生成术语', hint: '逐表提炼业务术语与属性', stages: ['terms'] },
    { key: 'vectors', label: '语义索引', hint: '把术语/属性/指标写入向量索引', stages: ['vectors', 'metric_vectors'] },
    { key: 'families', label: '术语家族', hint: '按命名前缀归并同一家族的术语', stages: ['families'] },
    { key: 'relations', label: '推导关系', hint: '推导表间关系、选定默认连接、挂载未匹配外键', stages: ['relationships', 'default_joins', 'unmatched_fk'] },
    { key: 'metrics', label: '生成指标', hint: '生成表指标、桥接指标与历史 SQL 指标', stages: ['metrics', 'bridge_metrics', 'history_metrics'] },
    { key: 'descriptions', label: '属性说明', hint: '为字段补充业务口径说明', stages: ['attribute_descriptions'] },
    { key: 'snapshot', label: '本体存储', hint: '把这次结果写成本体存储（含版本快照）', stages: ['snapshot'] },
];

const PHASE_LABEL_BY_STAGE: Record<string, string> = {};
PHASES.forEach((phase) => phase.stages.forEach((stage) => { PHASE_LABEL_BY_STAGE[stage] = phase.label; }));

export const SUB_STAGE_LABELS: Record<string, string> = {
    catalog: '读取表结构',
    junction: '识别连接表',
    terms: '生成业务术语',
    vectors: '写入语义索引',
    families: '识别术语家族',
    extensions: '识别扩展表',
    relationships: '推导表间关系',
    default_joins: '选定默认连接',
    unmatched_fk: '挂载未匹配外键',
    metrics: '生成业务指标',
    bridge_metrics: '生成桥接指标',
    history_metrics: '沉淀历史指标',
    attribute_descriptions: '生成属性说明',
    metric_vectors: '写入指标索引',
    snapshot: '写入本体存储',
};

/** 后端可能新增大阶段之外的新步骤：挂在最后一个大阶段里，不丢信息 */
const UNGROUPED = 'extra';

export type PhaseState = 'done' | 'running' | 'pending' | 'skipped' | 'failed';

export interface PhaseEntry {
    key: string;
    label: string;
    hint: string;
    state: PhaseState;
    /** 大阶段内后端步骤（原样保留，用于详情区） */
    steps: CompileStage[];
    /** 各步骤耗时之和（ms）；旧运行没有 ms 时为 undefined */
    ms?: number;
    /** 各步骤结果条数之和 */
    count: number;
}

const DONE_STATES = new Set(['done', 'skipped']);

/** 一组步骤 → 大阶段状态：有失败即失败；全结束且全跳过＝跳过；有在跑/部分完成＝进行中 */
export function combinePhaseState(steps: CompileStage[]): PhaseState {
    if (steps.length === 0) return 'pending';
    if (steps.some((s) => s.state === 'failed')) return 'failed';
    const finished = steps.filter((s) => DONE_STATES.has(s.state));
    if (finished.length === steps.length) {
        return finished.every((s) => s.state === 'skipped') ? 'skipped' : 'done';
    }
    if (finished.length > 0 || steps.some((s) => s.state === 'running')) return 'running';
    return 'pending';
}

/** 后端 stages → 9 个大阶段（含后端新增的未知步骤，聚在最后一个阶段兜底） */
export function buildPhases(stages?: CompileStage[] | null): PhaseEntry[] {
    const byName = new Map<string, CompileStage>();
    (stages || []).forEach((stage) => {
        if (stage?.name) byName.set(stage.name, stage);
    });
    const used = new Set<string>();
    const entries: PhaseEntry[] = PHASES.map((phase) => {
        const steps = phase.stages
            .map((name) => byName.get(name))
            .filter((step): step is CompileStage => Boolean(step));
        steps.forEach((step) => used.add(step.name));
        const timed = steps.filter((step) => typeof step.ms === 'number');
        return {
            key: phase.key,
            label: phase.label,
            hint: phase.hint,
            state: combinePhaseState(steps),
            steps,
            ms: timed.length === steps.length && steps.length > 0
                ? timed.reduce((sum, step) => sum + Number(step.ms), 0)
                : undefined,
            count: steps.reduce((sum, step) => sum + (Number(step.count) || 0), 0),
        };
    });
    const leftovers = [...byName.values()].filter((stage) => !used.has(stage.name));
    if (leftovers.length > 0) {
        const timed = leftovers.filter((step) => typeof step.ms === 'number');
        entries.push({
            key: UNGROUPED,
            label: '其它步骤',
            hint: '后端新增、界面还没归类过的编译步骤',
            state: combinePhaseState(leftovers),
            steps: leftovers,
            ms: timed.length === leftovers.length
                ? timed.reduce((sum, step) => sum + Number(step.ms), 0)
                : undefined,
            count: leftovers.reduce((sum, step) => sum + (Number(step.count) || 0), 0),
        });
    }
    return entries;
}

/** 后端阶段名 → 所属大阶段名（详情区标题用） */
export const phaseLabelOfStage = (stage: string): string => PHASE_LABEL_BY_STAGE[stage] || '其它步骤';
