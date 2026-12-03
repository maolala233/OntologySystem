/**
 * R30 构建过程（只展示当前阶段）。
 *
 * 横向进度条走到哪个阶段，这里就只记录该阶段的小步与 AI 处理结果：
 * 完成一步记一步；有明细的结果可以点开浮窗看。切到别的阶段时整块内容跟着换，
 * 不再把所有阶段一次性铺开。
 */
import React, { useState } from 'react';
import { Popover, Tag, Spin } from 'antd';
import {
    CheckCircleFilled, CloseCircleFilled, LoadingOutlined, MinusCircleOutlined,
    RightOutlined,
} from '@ant-design/icons';
import type {
    AiActionItem, AiActionsPayload, PipelineStageState, PipelineSubStep, StepDetails,
} from '../../../api/pipeline';
import { pipelineApi } from '../../../api/pipeline';
import { fallbackDoneSteps } from './traceSteps';

const ACTION_STAGE: Record<string, string> = {
    merge: 'resolution',
    schema: 'schema',
    rule: 'axioms',
    conflict: 'conflicts',
};

const ACTION_STEP_FALLBACK: Record<string, string> = {
    merge: 'merge',
    schema: 'write',
    rule: 'scan',
    conflict: 'materialize',
};

const STATUS_TEXT: Record<string, string> = {
    done: '完成', running: '进行中', pending: '待开始', skipped: '已跳过',
    failed: '失败', cancelled: '已中止',
};

const BADGE_STYLE: Record<string, string> = {
    新增: 'bg-[rgba(27,135,173,0.10)] text-[#1B87AD]',
    调整: 'bg-[rgba(184,121,15,0.10)] text-[#B8790F]',
    删除: 'bg-[rgba(180,35,24,0.08)] text-[#B42318]',
    保留: 'bg-[rgba(102,115,143,0.10)] text-[#66738F]',
};

function DetailTable({ table }: { table: NonNullable<StepDetails['items'][number]['table']> }) {
    return (
        <div className="mt-1 overflow-x-auto rounded-[6px] border border-[rgba(91,141,239,0.14)]">
            <table className="w-full border-collapse text-[11px]">
                <thead>
                    <tr className="bg-[rgba(91,141,239,0.06)]">
                        {table.columns.map((c) => (
                            <th key={c} className="whitespace-nowrap px-2 py-1 text-left font-medium text-[#52607A]">{c}</th>
                        ))}
                    </tr>
                </thead>
                <tbody>
                    {table.rows.map((row, ri) => (
                        <tr key={ri} className="border-t border-[rgba(91,141,239,0.10)]">
                            {row.map((cell, ci) => (
                                <td key={ci} className="px-2 py-1 align-top text-[#2A3550]">{cell}</td>
                            ))}
                        </tr>
                    ))}
                </tbody>
            </table>
        </div>
    );
}

function StepDot({ status }: { status: string }) {
    if (status === 'done') return <CheckCircleFilled className="text-[12px]" style={{ color: '#1B87AD' }} />;
    if (status === 'running') return <LoadingOutlined className="text-[12px]" style={{ color: '#2F62D8' }} />;
    if (status === 'failed') return <CloseCircleFilled className="text-[12px]" style={{ color: '#B42318' }} />;
    if (status === 'skipped' || status === 'cancelled') {
        return <MinusCircleOutlined className="text-[12px]" style={{ color: '#B8790F' }} />;
    }
    return <span className="inline-block h-[7px] w-[7px] rounded-full border border-[#C2C7CF]" />;
}

export default function BuildTraceTree({ projectId, stages, stepsByStage, stageKey, currentSteps,
    serverSteps, aiActions, running }: {
    projectId: number;
    stages: PipelineStageState[];
    stepsByStage: Record<string, PipelineSubStep[]>;
    /** 服务端回放的最新小步（含 result），终态阶段优先于本地缓存 */
    serverSteps?: PipelineSubStep[];
    /** 当前查看/运行的阶段；为空时整块不展示（构建汇总态没有"当前阶段"） */
    stageKey?: string | null;
    currentSteps?: PipelineSubStep[];
    aiActions: AiActionsPayload | null;
    running?: boolean;
}) {
    const [details, setDetails] = useState<Record<string, { loading: boolean; data?: StepDetails }>>({});
    const loadDetails = async (stageKey2: string, stepKey: string) => {
        const key = `${stageKey2}:${stepKey}`;
        if (details[key] && !details[key].loading) return;
        setDetails((m) => ({ ...m, [key]: { ...(m[key] || {}), loading: true } }));
        try {
            const data = await pipelineApi.buildDetails(projectId, stageKey2, stepKey);
            setDetails((m) => ({ ...m, [key]: { loading: false, data } }));
        } catch {
            setDetails((m) => ({ ...m, [key]: { loading: false, data: { title: '明细', total: 0, items: [] } } }));
        }
    };
    const stage = stages.find((s) => s.key === stageKey);
    if (!stage) return null;

    const live = stage.status === 'running';
    let steps = (serverSteps?.length
        ? serverSteps
        : (live && currentSteps?.length
            ? currentSteps
            : (stepsByStage[stage.key] || []))).filter((x) => x.state !== 'skipped');
    // 阶段已完成但子任务没写 steps（如分歧调和）：用默认业务小步兜底，
    // 不能显示"正在准备…"（2026-12-03 用户反馈）
    if (!steps.length) steps = fallbackDoneSteps(stage.key, stage.status);
    if (stage.status === 'done') {
        steps = steps.map((sp) => sp.state === 'running'
            ? { ...sp, state: 'done' as const, percent: 100 } : sp);
    }

    const actions = (aiActions?.items || []).filter(
        (a) => ACTION_STAGE[a.kind] === stage.key);
    // 处理结果按「小步」归组：点小步浮窗看这一步到底做了什么（如 11 条结构规则）
    const actionsByStep: Record<string, AiActionItem[]> = {};
    const unmatchedActions: AiActionItem[] = [];
    for (const a of actions) {
        const stepKey = a.step_key || ACTION_STEP_FALLBACK[a.kind] || '';
        if (stepKey) (actionsByStep[stepKey] ||= []).push(a);
        else unmatchedActions.push(a);
    }
    const statusText = stage.status === 'skipped' ? '已跳过'
        : stage.status === 'failed' ? '失败'
            : live ? '进行中'
                : (STATUS_TEXT[stage.status] || '');

    return (
        <div className="mt-3 rounded-[12px] border border-[rgba(91,141,239,0.14)] bg-[rgba(251,253,255,0.6)] p-3">
            <div className="mb-2 flex flex-wrap items-center gap-1.5">
                <span className="tk-mark" aria-hidden />
                <span className="text-[12.5px] font-semibold text-[#2A3550]">
                    {stage.label} · 构建过程
                </span>
                {statusText && (
                    <Tag style={{
                        marginInlineEnd: 0, fontSize: 10.5, lineHeight: '16px',
                        background: 'rgba(91,141,239,0.08)', borderColor: 'rgba(91,141,239,0.18)',
                        color: stage.status === 'failed' ? '#B42318' : live ? '#2F62D8' : '#66738F',
                    }}>{statusText}</Tag>
                )}
                {typeof stage.duration_seconds === 'number' && stage.duration_seconds > 0 && (
                    <span className="tk-mono text-[10.5px] text-[#A3ADC2]">
                        {stage.duration_seconds < 1 ? '<1s' : `${Math.round(stage.duration_seconds)}s`}
                    </span>
                )}
                <span className="ml-auto text-[10.5px] text-[#A3ADC2]">
                    {running ? '每完成一步会记在这里' : '本阶段的过程记录'}
                </span>
            </div>

            {stage.detail && (
                <div className={`mb-2 rounded-[8px] px-2.5 py-1.5 text-[12px] leading-[1.7] ${
                    stage.status === 'failed' ? 'bg-[rgba(180,35,24,0.06)] text-[#B42318]'
                        : 'bg-[rgba(91,141,239,0.06)] text-[#52607A]'}`}>
                    {stage.detail}
                </div>
            )}

            <div className="relative pl-[18px]">
                <span className="absolute left-[6px] top-[6px] bottom-[6px] w-px bg-[rgba(91,141,239,0.18)]" />
                {steps.map((sp, i) => {
                    const stepActions = actionsByStep[sp.key] || [];
                    const row = (
                        <>
                            <span className={sp.state === 'running' ? 'font-medium text-[#2A57C6]' : 'text-[#52607A]'}>
                                {sp.label}
                            </span>
                            {sp.result && (
                                <span className="text-[#8A94AB]">· {sp.result}</span>
                            )}
                            {sp.detail_available && (
                                <span className="text-[11px] text-[#2A57C6]">详情</span>
                            )}
                            {!sp.detail_available && stepActions.length > 0 && (
                                <span className="text-[11px] text-[#2A57C6]">
                                    查看 {stepActions.length} 条
                                </span>
                            )}
                            {sp.state === 'running' && typeof sp.percent === 'number' && (
                                <span className="tk-mono text-[10px] text-[#8A94AB]">{Math.round(sp.percent)}%</span>
                            )}
                        </>
                    );
                    return (
                        <div key={`${sp.key}-${i}`} className="relative">
                            <span className="absolute -left-[18px] top-[4px] flex h-[13px] w-[13px] items-center justify-center bg-[#FBFDFF]">
                                <StepDot status={sp.state} />
                            </span>
                            {sp.detail_available ? (
                                <Popover
                                    trigger="click"
                                    placement="bottomLeft"
                                    getPopupContainer={() => document.body}
                                    onOpenChange={(open) => { if (open) void loadDetails(stage.key, sp.key); }}
                                    content={(() => {
                                        const d = details[`${stage.key}:${sp.key}`];
                                        if (!d || d.loading) {
                                            return <div className="flex justify-center py-6 w-[420px]"><Spin size="small" /></div>;
                                        }
                                        const data = d.data;
                                        return (
                                            <div className="w-[520px] max-h-[420px] overflow-y-auto">
                                                <div className="mb-1.5 text-[12.5px] font-semibold text-[#2A3550]">
                                                    {data?.title || '明细'}
                                                    {data?.total ? ` · 共 ${data.total} 条` : ''}
                                                </div>
                                                {(data?.items || []).map((it, idx) => (
                                                    <div key={idx} className="border-t border-[rgba(91,141,239,0.10)] py-2 first:border-0 first:pt-0">
                                                        <div className="flex flex-wrap items-center gap-1.5">
                                                            {it.badge && (
                                                                <span className={`rounded-[4px] px-1.5 py-[1px] text-[10px] ${BADGE_STYLE[it.badge] || 'bg-[rgba(91,141,239,0.10)] text-[#2A57C6]'}`}>
                                                                    {it.badge}
                                                                </span>
                                                            )}
                                                            <span className="text-[12px] font-medium text-[#2A3550]">{it.title}</span>
                                                        </div>
                                                        {it.detail && (
                                                            <div className="mt-0.5 text-[11.5px] leading-[1.65] text-[#52607A]">{it.detail}</div>
                                                        )}
                                                        {it.section && (
                                                            <div className="mt-1 text-[10.5px] text-[#A3ADC2]">{it.section}</div>
                                                        )}
                                                        {it.table && <DetailTable table={it.table} />}
                                                    </div>
                                                ))}
                                                {!data?.items?.length && (
                                                    <div className="py-2 text-[11.5px] text-[#A3ADC2]">该步骤没有留下可逐条展示的明细（旧构建可能未留存，重新构建后可查看）</div>
                                                )}
                                                {data?.truncated && (
                                                    <div className="pt-1 text-[11px] text-[#A3ADC2]">
                                                        仅展示前 {data.items.length} 条
                                                    </div>
                                                )}
                                            </div>
                                        );
                                    })()}
                                >
                                    <button type="button"
                                            className="flex w-full items-center gap-1.5 rounded-[6px] py-[2px] text-left text-[11.5px] hover:bg-[rgba(91,141,239,0.08)]">
                                        {row}
                                    </button>
                                </Popover>
                            ) : stepActions.length > 0 ? (
                                <Popover
                                    trigger="click"
                                    placement="bottomLeft"
                                    getPopupContainer={() => document.body}
                                    content={(
                                        <div className="w-[420px] max-h-[360px] overflow-y-auto">
                                            <div className="mb-1.5 text-[12.5px] font-semibold text-[#2A3550]">
                                                {sp.label} · 共 {stepActions.length} 条
                                            </div>
                                            {stepActions.map((a) => (
                                                <div key={a.id} className="border-t border-[rgba(91,141,239,0.10)] py-1.5 first:border-0 first:pt-0">
                                                    <div className="text-[12px] font-medium text-[#2A3550]">{a.title}</div>
                                                    {a.detail && (
                                                        <div className="mt-0.5 text-[11.5px] leading-[1.65] text-[#52607A]">{a.detail}</div>
                                                    )}
                                                    {a.impact && (
                                                        <div className="mt-0.5 text-[11px] text-[#A3ADC2]">{a.impact}</div>
                                                    )}
                                                </div>
                                            ))}
                                        </div>
                                    )}
                                >
                                    <button type="button"
                                            className="flex w-full items-center gap-1.5 rounded-[6px] py-[2px] text-left text-[11.5px] hover:bg-[rgba(91,141,239,0.08)]">
                                        {row}
                                </button>
                            </Popover>
                            ) : (
                                <div className="flex items-center gap-1.5 py-[2px] text-[11.5px]">{row}</div>
                            )}
                        </div>
                    );
                })}
                {unmatchedActions.map((a: AiActionItem) => (
                    <Popover key={`${a.kind}-${a.id}`} trigger="click" placement="bottomLeft"
                             getPopupContainer={() => document.body}
                             content={(
                                 <div className="w-[420px]">
                                     <div className="text-[13px] font-semibold text-[#2A3550]">{a.title}</div>
                                     {a.detail && <div className="mt-1 text-[12px] leading-[1.7] text-[#52607A]">{a.detail}</div>}
                                     {a.impact && <div className="mt-1 text-[11.5px] text-[#8A94AB]">{a.impact}</div>}
                                 </div>
                             )}>
                        <button type="button"
                                className="relative flex w-full items-start gap-1.5 rounded-[6px] py-[2px] text-left text-[11.5px] hover:bg-[rgba(91,141,239,0.08)]">
                            <span className="absolute -left-[18px] top-[2px] flex h-[13px] w-[13px] items-center justify-center bg-[#FBFDFF] text-[#5B8DEF]">
                                <RightOutlined className="text-[9px]" />
                            </span>
                            <span className="min-w-0">
                                <span className="text-[#2A3550]">{a.title}</span>
                                {a.detail && <span className="text-[#8A94AB]"> · {a.detail}</span>}
                            </span>
                        </button>
                    </Popover>
                ))}
                {!steps.length && !actions.length && (
                    <div className="py-1 text-[11.5px] text-[#A3ADC2]">
                        {stage.status === 'skipped' ? '本阶段已跳过'
                            : stage.status === 'failed' ? '本阶段未完成'
                                : stage.status === 'done' ? '本阶段已完成（没有产生需要记录的小步）'
                                    : '正在准备…'}
                    </div>
                )}
            </div>
        </div>
    );
}
