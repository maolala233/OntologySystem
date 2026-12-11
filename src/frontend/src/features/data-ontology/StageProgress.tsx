import React, { useEffect, useMemo, useState } from 'react';
import { Tag, Typography } from 'antd';
import {
    CheckCircleOutlined,
    CloseCircleOutlined,
    MinusCircleOutlined,
    SyncOutlined,
} from '@ant-design/icons';
import DecoConstellation from '../../components/DecoConstellation';
import type { CompileStage } from '../../api/dataOntology';
import StageDetailBlock from './stageDetails';
import {
    buildPhases,
    combinePhaseState,
    SUB_STAGE_LABELS,
    type PhaseEntry,
    type PhaseState,
} from './phases';

/**
 * 构建进度（2026-12-11 重做，与文档本体的管线面板同一套呈现方式）：
 *
 *   百分比 + 进度条 → 阶段时间线（9 个大阶段）→ 单一详情区
 *
 * - 后端 15 个执行单元按「一件事」聚成 9 个大阶段（见 phases.ts），时间线不再一行挤 15 个chip；
 * - 详情区两种形态：构建汇总（各大阶段耗时格子）/ 单个大阶段（其子步骤 + 条数 + 产出明细）；
 * - 默认跟随进行中的大阶段；点其它已完成阶段只是临时看，回到汇总点一下即可。
 *
 * 向导（新建项目后立刻构建）与项目详情页共用这一个组件。
 */

export const STAGE_LABELS = SUB_STAGE_LABELS;

export { buildPhases, combinePhaseState };
export type { PhaseEntry, PhaseState };

/** 后端阶段名 → 展示名（旧接口，向导里逐条列子步骤时用） */
export const stageLabel = (name: string): string => SUB_STAGE_LABELS[name] || name;

const STATE_TEXT: Record<PhaseState, string> = {
    done: '完成',
    running: '进行中',
    pending: '待开始',
    skipped: '已跳过',
    failed: '失败',
};

const DOT_TONE: Record<PhaseState, { bg: string; color: string }> = {
    done: { bg: 'rgba(27,135,173,0.12)', color: '#1B87AD' },
    running: { bg: '#5B8DEF', color: '#FFFFFF' },
    skipped: { bg: 'rgba(163,173,194,0.18)', color: '#8A94AB' },
    failed: { bg: 'rgba(180,35,24,0.12)', color: '#B42318' },
    pending: { bg: 'rgba(203,213,229,0.22)', color: '#A3ADC2' },
};

/** 汇总格 / 详情区里的圆点色（浅底上取深一档，与时间线同源） */
const GRID_TONE: Record<PhaseState, { c: string; t: string }> = {
    done: { c: '#1B87AD', t: 'rgba(27,135,173,0.14)' },
    running: { c: '#2A57C6', t: 'rgba(91,141,239,0.18)' },
    skipped: { c: '#8A94AB', t: 'rgba(138,148,171,0.16)' },
    failed: { c: '#B42318', t: 'rgba(180,35,24,0.14)' },
    pending: { c: '#A3ADC2', t: 'rgba(163,173,194,0.16)' },
};

const TAG_STYLE: Record<PhaseState, React.CSSProperties> = {
    done: { background: 'rgba(27,135,173,0.12)', color: '#1B87AD', borderColor: 'rgba(27,135,173,0.28)' },
    running: { background: 'rgba(91,141,239,0.14)', color: '#2A57C6', borderColor: 'rgba(91,141,239,0.32)' },
    skipped: { background: 'rgba(138,148,171,0.12)', color: '#6E7B99', borderColor: 'rgba(138,148,171,0.28)' },
    failed: { background: 'rgba(180,35,24,0.12)', color: '#B42318', borderColor: 'rgba(180,35,24,0.28)' },
    pending: { background: 'rgba(203,213,229,0.16)', color: '#8A94AB', borderColor: 'rgba(203,213,229,0.6)' },
};

const stateIcon = (state: PhaseState): React.ReactNode => {
    if (state === 'running') return <SyncOutlined spin />;
    if (state === 'done') return <CheckCircleOutlined />;
    if (state === 'failed') return <CloseCircleOutlined />;
    if (state === 'skipped') return <MinusCircleOutlined />;
    return <span style={{ fontSize: 10 }}>○</span>;
};

/** 阶段耗时：与文档本体同口径——不足 1 秒记「<1s」，其余 mm:ss */
export const fmtPhaseTime = (ms?: number | null): string => {
    if (ms == null) return '—';
    if (ms < 1000) return '<1s';
    const total = Math.round(ms / 1000);
    const minutes = Math.floor(total / 60);
    const seconds = total % 60;
    return `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
};

export const stageStateTag = (state: string) => {
    const tone = TAG_STYLE[(state as PhaseState)] || TAG_STYLE.pending;
    const text = STATE_TEXT[(state as PhaseState)] || '等待';
    return (
        <Tag style={{ ...tone, marginInlineEnd: 0 }} className="!text-[11.5px]">
            {text}
        </Tag>
    );
};

interface Props {
    stages?: CompileStage[] | null;
    /** 构建已结束（进度条转成功态） */
    finished?: boolean;
    /** 详情区最大高度 */
    listMaxHeight?: number;
    /** 失败时的错误文案 */
    error?: string | null;
    /** 构建开始时刻（毫秒时间戳）。传了由组件自己计时，运行中每秒走动 */
    startedAtMs?: number;
    /** 构建结束时刻（毫秒时间戳）；未结束时不传 */
    finishedAtMs?: number;
    /** 是否显示「点击阶段看明细」的说明 */
    showHint?: boolean;
}

const StageProgress: React.FC<Props> = ({
    stages,
    finished,
    listMaxHeight = 320,
    error,
    startedAtMs,
    finishedAtMs,
    showHint = true,
}) => {
    const phases = useMemo(() => buildPhases(stages), [stages]);
    /** 正在临时查看的大阶段；null = 构建汇总（或跟随进行中的阶段） */
    const [peek, setPeek] = useState<string | null>(null);
    /** 运行中的秒级心跳：总用时自己走，不等父组件轮询 */
    const [clock, setClock] = useState(() => Date.now());
    const runningPhase = phases.find((phase) => phase.state === 'running') || null;
    const doneCount = phases.filter((phase) => phase.state === 'done' || phase.state === 'skipped').length;
    const percent = Math.round((doneCount / Math.max(1, phases.length)) * 100);

    useEffect(() => {
        if (finished !== false) return undefined;
        const timer = window.setInterval(() => setClock(Date.now()), 1000);
        return () => window.clearInterval(timer);
    }, [finished]);

    // 阶段推进就收回临时查看，回到实时（否则用户盯着旧阶段看，进度条却在走）
    useEffect(() => {
        if (peek && phases.find((p) => p.key === peek)?.state === 'pending') setPeek(null);
    }, [peek, phases]);

    const active: PhaseEntry | null = peek ? phases.find((phase) => phase.key === peek) || null : runningPhase;

    // 总用时：有开始时刻就按开始时刻算（运行中每秒走动）；否则退化成各阶段耗时求和
    const totalMs = startedAtMs != null
        ? Math.max(0, (finishedAtMs ?? (finished === false ? clock : finishedAtMs ?? clock)) - startedAtMs)
        : (phases.every((phase) => phase.ms != null) && phases.length > 0
            ? phases.reduce((sum, phase) => sum + Number(phase.ms), 0)
            : undefined);

    const overall = useMemo<PhaseState>(() => {
        if (phases.some((phase) => phase.state === 'failed')) return 'failed';
        if (phases.length > 0 && doneCount === phases.length) return 'done';
        if (runningPhase || doneCount > 0) return 'running';
        return 'pending';
    }, [phases, doneCount, runningPhase]);

    const barColor = overall === 'failed' ? '#B42318'
        : overall === 'done' ? '#1B87AD'
            : '#5B8DEF';

    return (
        <div className="sdb-progress">
            <style>{`
                /* 阶段时间线（与文档本体 PipelinePanel 同一套：圆点 + 连接线，可点开） */
                .sdb-tl { --sdb-gap: 2px; display: flex; align-items: flex-start; gap: var(--sdb-gap); padding: 4px 2px 4px; overflow-x: auto; overflow-y: hidden; }
                .sdb-tl-item {
                    position: relative; flex: 1 1 0; min-width: 84px;
                    display: flex; padding: 0; border: 0; background: transparent; cursor: pointer; font: inherit;
                }
                .sdb-tl-inner {
                    display: flex; flex-direction: column; align-items: center; gap: 5px;
                    width: 100%; padding: 7px 2px 3px; border-radius: 8px;
                }
                .sdb-tl-item:hover .sdb-tl-inner { background: #F3F7FF; }
                .sdb-tl-item:hover .sdb-tl-label { color: #2F62D8; }
                .sdb-tl-item:disabled { cursor: default; }
                .sdb-tl-item:disabled:hover .sdb-tl-inner { background: transparent; }
                .sdb-tl-item:disabled:hover .sdb-tl-label { color: #8A94AB; }
                .sdb-tl-item.pending .sdb-tl-label { color: #8A94AB; }
                .sdb-tl-item.selected .sdb-tl-inner { background: #F7FAFF; box-shadow: inset 0 0 0 1px rgba(91,141,239,0.35); }
                .sdb-tl-item::after {
                    content: ''; position: absolute; top: 20px;
                    left: calc(50% + 13px); right: calc(-50% + 13px - var(--sdb-gap));
                    height: 2px; background: var(--sdb-line, #D9E2F1); z-index: 2;
                }
                .sdb-tl-item:last-child::after { display: none; }
                .sdb-tl-dot {
                    position: relative; z-index: 3; width: 26px; height: 26px; border-radius: 50%;
                    display: flex; align-items: center; justify-content: center; font-size: 13px;
                }
                .sdb-tl-item.running .sdb-tl-dot { animation: sdb-pulse 1.8s infinite; }
                .sdb-tl-label { font-size: 12px; color: #52607A; white-space: nowrap; }
                .sdb-tl-item.running .sdb-tl-label { color: #2A57C6; font-weight: 600; }
                .sdb-tl-item.selected .sdb-tl-label { color: #2F62D8; font-weight: 600; }
                .sdb-tl-state { font-size: 11px; color: #A3ADC2; white-space: nowrap; }
                .sdb-tl-item.done .sdb-tl-state { color: #1B87AD; }
                .sdb-tl-item.failed .sdb-tl-state { color: #B42318; }
                .sdb-tl-item.running .sdb-tl-state { color: #2A57C6; }
                @keyframes sdb-pulse {
                    0%, 100% { box-shadow: 0 0 0 4px rgba(91,141,239,0.16); }
                    50% { box-shadow: 0 0 0 6px rgba(91,141,239,0.06); }
                }
                /* 段落标题前的品牌彩条（与构建汇总 / 当前阶段的小标题同一枚） */
                .sdb-mark {
                    display: inline-block; flex: none; width: 3px; height: 13px; border-radius: 2px;
                    background: linear-gradient(180deg, #5B8DEF, #8B5CF6);
                }
            `}</style>

            {/* 百分比 + 进度条：与文档本体的管线面板同版式（百分比给固定宽度，条子起点不跳） */}
            <div className="flex items-center gap-4">
                <div
                    className="tk-mono w-[64px] shrink-0 text-[26px] font-semibold leading-none"
                    style={{ color: barColor }}
                >
                    {percent}<span className="ml-[1px] text-[15px] font-medium">%</span>
                </div>
                <div
                    className="h-[7px] min-w-0 flex-1 overflow-hidden rounded-full bg-[#EDF1F8]"
                    style={{ boxShadow: 'inset 0 1px 2px rgba(15,23,42,0.06)' }}
                >
                    <div
                        className="h-full rounded-full transition-[width] duration-500"
                        style={{ width: `${percent}%`, background: barColor }}
                    />
                </div>
            </div>
            <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-[#8A94AB]">
                <span>本次构建用时 {totalMs == null ? '—' : fmtPhaseTime(totalMs)}</span>
                <span className="text-[#C2CADB]">·</span>
                <span>已完成 {doneCount}/{phases.length} 个大阶段</span>
                {error ? (
                    <Typography.Text type="danger" ellipsis={{ tooltip: error }} style={{ maxWidth: 520 }}>
                        {error}
                    </Typography.Text>
                ) : null}
            </div>

            {/* 阶段时间线：9 个大阶段，点开看明细 */}
            {phases.length > 0 && (
                <div className="sdb-tl mt-3.5">
                    {phases.map((phase, index) => {
                        const tone = DOT_TONE[phase.state] || DOT_TONE.pending;
                        const next = phases[index + 1];
                        const line = next
                            ? `linear-gradient(90deg, ${lineInk(phase.state)} 0%, ${lineInk(phase.state)} 50%, `
                                + `${lineInk(next.state)} 50%, ${lineInk(next.state)} 100%)`
                            : undefined;
                        return (
                            <button
                                type="button"
                                key={phase.key}
                                style={{ '--sdb-line': line } as React.CSSProperties}
                                disabled={phase.state === 'pending'}
                                onClick={() => setPeek(peek === phase.key ? null : phase.key)}
                                className={`sdb-tl-item ${phase.state} ${active?.key === phase.key ? 'selected' : ''}`}
                            >
                                <span className="sdb-tl-inner">
                                    <span className="sdb-tl-dot" style={{ background: tone.bg, color: tone.color }}>
                                        {stateIcon(phase.state)}
                                    </span>
                                    <span className="sdb-tl-label">{phase.label}</span>
                                    <span className="sdb-tl-state">{STATE_TEXT[phase.state]}</span>
                                </span>
                            </button>
                        );
                    })}
                </div>
            )}

            {/* 详情区：构建汇总（默认）/ 单个大阶段 */}
            {phases.length > 0 && (
                <div
                    className="relative mt-1 overflow-hidden rounded-[10px] border border-[rgba(91,141,239,0.18)] px-3.5 py-3"
                    style={{
                        background:
                            'radial-gradient(520px 200px at 100% 0%, rgba(91,141,239,0.16), transparent 72%),'
                            + 'radial-gradient(420px 220px at 0% 100%, rgba(139,92,246,0.09), transparent 74%),'
                            + 'linear-gradient(156deg, #FBFDFF 0%, #F2F7FF 58%, #EDF3FE 100%)',
                    }}
                >
                    <DecoConstellation
                        id="sdb-progress"
                        className="pointer-events-none absolute -bottom-4 -right-6 h-[150px] w-[400px] opacity-70"
                        style={{ transform: 'scaleY(-1)' }}
                    />
                    <div className="relative" style={{ maxHeight: listMaxHeight, overflowY: 'auto' }}>
                        {active ? (
                            <>
                                <div className="flex flex-wrap items-center gap-2">
                                    <span className="sdb-mark" aria-hidden />
                                    <span className="text-[14px] font-semibold text-[#0F172A]">{active.label}</span>
                                    <Tag style={{ ...TAG_STYLE[active.state], marginInlineEnd: 0 }} className="!text-[11.5px]">
                                        {STATE_TEXT[active.state]}
                                    </Tag>
                                    <span className="ml-auto flex items-center gap-2 whitespace-nowrap text-[11.5px] text-[#A3ADC2]">
                                        {peek && (
                                            <button
                                                type="button"
                                                className="text-[11.5px] text-[#2A57C6]"
                                                onClick={() => setPeek(null)}
                                            >
                                                回到构建汇总
                                            </button>
                                        )}
                                        <span className="tk-mono">{fmtPhaseTime(active.ms)}</span>
                                    </span>
                                </div>
                                <div className="mt-1 text-[11.5px] text-[#A3ADC2]">{active.hint}</div>
                                <div className="mt-2 flex flex-col gap-2">
                                    {active.steps.map((step) => (
                                        <StageDetailBlock key={step.name} stage={step} />
                                    ))}
                                </div>
                            </>
                        ) : (
                            <>
                                <div className="flex flex-wrap items-center gap-2">
                                    <span className="sdb-mark" aria-hidden />
                                    <span className="text-[14px] font-semibold text-[#0F172A]">构建汇总</span>
                                    <Tag style={{ ...TAG_STYLE[overall], marginInlineEnd: 0 }} className="!text-[11.5px]">
                                        {STATE_TEXT[overall]}
                                    </Tag>
                                    <span className="tk-mono ml-auto text-[9.5px] uppercase tracking-[0.18em] text-[#A9B5CC]">
                                        build summary
                                    </span>
                                </div>
                                <div className="mt-2.5 overflow-hidden rounded-[10px] border border-[rgba(91,141,239,0.12)] bg-[rgba(91,141,239,0.10)]">
                                    <div className="grid grid-cols-2 gap-px md:grid-cols-3">
                                        {phases.map((phase) => {
                                            const tone = GRID_TONE[phase.state] || GRID_TONE.pending;
                                            const version = phase.steps.find((step) => step.version != null)?.version;
                                            return (
                                                <button
                                                    type="button"
                                                    key={phase.key}
                                                    disabled={phase.state === 'pending'}
                                                    onClick={() => setPeek(phase.key)}
                                                    className={`flex items-center gap-2 bg-[rgba(255,255,255,0.55)] px-3 py-[9px] text-left transition-colors ${
                                                        phase.state === 'pending'
                                                            ? 'cursor-default'
                                                            : 'cursor-pointer hover:bg-[rgba(91,141,239,0.10)]'}`}
                                                >
                                                    <span
                                                        className="h-[6px] w-[6px] flex-none rounded-full"
                                                        style={{ background: tone.c, boxShadow: `0 0 0 3px ${tone.t}` }}
                                                    />
                                                    <span className="min-w-0 truncate text-[11.5px] text-[#8A94AB]">
                                                        {phase.label}
                                                    </span>
                                                    <span
                                                        className="tk-mono ml-auto whitespace-nowrap text-[12.5px] font-semibold"
                                                        style={{ color: phase.state === 'running' ? '#2A57C6' : tone.c }}
                                                    >
                                                        {phase.state === 'skipped'
                                                            ? '已跳过'
                                                            : phase.ms != null
                                                                ? fmtPhaseTime(phase.ms)
                                                                : phase.state === 'pending'
                                                                    ? '—'
                                                                    : phase.count > 0
                                                                        ? `${phase.count} 项`
                                                                        : version != null
                                                                            ? `v${version}`
                                                                            : '0 项'}
                                                    </span>
                                                </button>
                                            );
                                        })}
                                    </div>
                                </div>
                                {showHint && (
                                    <div className="mt-2.5 text-[11.5px] text-[#A3ADC2]">
                                        点击已开始的阶段，可查看该阶段的明细
                                    </div>
                                )}
                            </>
                        )}
                    </div>
                </div>
            )}
        </div>
    );
};

/** 连接线取色：已走过的段用青色，未开始用灰 */
const lineInk = (state: PhaseState): string => {
    if (state === 'done') return '#9FD3DE';
    if (state === 'running') return '#8FB6F2';
    if (state === 'failed') return '#E4A9A3';
    return '#D9E2F1';
};

export default StageProgress;
