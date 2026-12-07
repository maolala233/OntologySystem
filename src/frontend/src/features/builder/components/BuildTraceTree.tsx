/**
 * R30 构建过程（只展示当前阶段）。
 *
 * 横向进度条走到哪个阶段，这里就只记录该阶段的小步与 AI 处理结果：
 * 完成一步记一步；有明细的结果可以点开浮窗看。切到别的阶段时整块内容跟着换，
 * 不再把所有阶段一次性铺开。
 */
import React, { useState } from 'react';
import { Popover, Spin } from 'antd';
import {
    CheckCircleFilled, CloseCircleFilled, LoadingOutlined, MinusCircleOutlined,
    RightOutlined,
} from '@ant-design/icons';
import type {
    AiActionItem, AiActionsPayload, PipelineStageState, PipelineSubStep, StepDetails,
} from '../../../api/pipeline';
import { pipelineApi } from '../../../api/pipeline';
import { resolveStageSteps } from './traceSteps';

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

    // 与详情卡顶部的「第 n 步 / 已完成 n 步」共用同一份解析结果，
    // 避免进度数字和小步列表各用一套数据源（2026-12-04 反馈）
    const steps = resolveStageSteps({
        stageKey: stage.key,
        status: stage.status,
        currentSteps,
        serverSteps,
        cachedSteps: stepsByStage[stage.key] || [],
    });

    // 备注（result）由任务内统计随进度键累计下发，小步完成即可展示（2026-12-07）；
    // 详情入口读的是已落库数据，阶段收尾前可能还是上一轮的内容，所以详情仍等
    // 阶段落定（完成/失败/中止）后再挂
    const stageSettled = stage.status !== 'running';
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
    return (
        <div className="mt-3 border-t border-[rgba(91,141,239,0.12)] pt-3">
            <div className="mb-2 flex flex-wrap items-center gap-1.5">
                <span className="tk-mark" aria-hidden />
                <span className="text-[14px] font-semibold text-[#2A3550]">构建过程</span>
                <span className="ml-auto text-[10.5px] text-[#A3ADC2]">
                    {running ? '每完成一步会记在这里' : '本阶段的过程记录'}
                </span>
            </div>

            <div className="relative pl-[18px]">
                {steps.map((sp, i) => {
                    const stepActions = actionsByStep[sp.key] || [];
                    // 旧构建存的步骤文案仍是「跨资料」：缝合实际发生在同一份资料的不同段落之间，
                    // 展示层统一纠偏，避免单文档项目看起来像串了别的资料。
                    const stepLabel = sp.key === 'stitch' ? '补全跨段落关系'
                        : sp.key === 'structure' ? '识别数据表'
                            : sp.label;
                    const stepResult = sp.key === 'stitch' && sp.result
                        ? sp.result.replace('跨资料关联', '跨段落关系')
                        : sp.result;
                    // 旧构建里这几类步骤的详情入口被统计阈值挡掉，但明细接口其实有内容
                    // （复核通过 / 复核结果 / 跨段落关系），这里补回入口。
                    // 只有已完成的小步才挂入口（2026-12-07 用户反馈）：未开始的小步
                    // 如果沿用旧帧/缓存里的 detail_available，会出现灰点还能点开、
                    // 甚至看到上一轮构建留下的明细
                    const isDone = sp.state === 'done';
                    const hasDetail = stageSettled && isDone
                        && (!!sp.detail_available || ['stitch', 'verify'].includes(sp.key));
                    // AI 处理记录是按项目拉的、构建结束后才刷新；构建进行中拿到的都是
                    // 上一轮的记录，挂到本轮小步上会串数据，运行期间一律不挂
                    const showActions = stageSettled && isDone && !running
                        && stepActions.length > 0;
                    // 行间连接线逐行画（2026-12-07）：原来是一条贯穿整个列表的线 + 每枚图标
                    // 一块 13×13 冷白遮罩，遮罩压在浅蓝渐变底上会露出一枚「灰白方块」。
                    // 现在线只画在「本行图标下方 → 下一行图标上方」，图标本身不再需要底色
                    const hasTail = i < steps.length - 1 || (!running && unmatchedActions.length > 0);
                    const row = (
                        <>
                            <span className={sp.state === 'running' ? 'font-medium text-[#2A57C6]' : 'text-[#52607A]'}>
                                {stepLabel}
                            </span>
                            {stepResult && (
                                <span className="text-[#8A94AB]">· {stepResult}</span>
                            )}
                            {hasDetail && (
                                <span className="text-[11px] text-[#2A57C6]">详情</span>
                            )}
                            {!hasDetail && showActions && (
                                <span className="text-[11px] text-[#2A57C6]">
                                    查看 {stepActions.length} 条
                                </span>
                            )}
                            {/* 百分比只在真的有进展时展示（2026-12-07）：读资料/保存结果这类
                                原子步骤没有中间量，后端只能给出 0%，长时间挂着「0%」像是卡死；
                                0% 不显示，转圈本身已经表示在跑 */}
                            {sp.state === 'running' && typeof sp.percent === 'number'
                                && Math.round(sp.percent) > 0 && (
                                <span className="tk-mono text-[10px] text-[#8A94AB]">{Math.round(sp.percent)}%</span>
                            )}
                        </>
                    );
                    return (
                        <div key={`${sp.key}-${i}`} className="relative">
                            {hasTail && (
                                <span aria-hidden
                                      className={`absolute -left-[12px] top-[17px] w-px bg-[rgba(91,141,239,0.18)] ${i === steps.length - 1 ? 'bottom-[-2px]' : 'bottom-[-4px]'}`} />
                            )}
                            <span className="absolute -left-[18px] top-[4px] flex h-[13px] w-[13px] items-center justify-center">
                                <StepDot status={sp.state} />
                            </span>
                            {hasDetail ? (
                                <Popover
                                    trigger="click"
                                    placement="bottomLeft"
                                    getPopupContainer={() => document.body}
                                    styles={{ body: { padding: 0 } }}
                                    onOpenChange={(open) => { if (open) void loadDetails(stage.key, sp.key); }}
                                    content={(() => {
                                        const d = details[`${stage.key}:${sp.key}`];
                                        if (!d || d.loading) {
                                            return <div className="flex justify-center py-6 w-[420px]"><Spin size="small" /></div>;
                                        }
                                        const data = d.data;
                                        return (
                                            <div className="w-[520px] max-h-[420px] overflow-y-auto px-3.5 py-3">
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
                            ) : showActions ? (
                                <Popover
                                    trigger="click"
                                    placement="bottomLeft"
                                    getPopupContainer={() => document.body}
                                    styles={{ body: { padding: 0 } }}
                                    content={(
                                        <div className="w-[420px] max-h-[360px] overflow-y-auto px-3.5 py-3">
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
                {!running && unmatchedActions.map((a: AiActionItem, j) => (
                    <Popover key={`${a.kind}-${a.id}`} trigger="click" placement="bottomLeft"
                             getPopupContainer={() => document.body}
                             styles={{ body: { padding: 0 } }}
                             content={(
                                 <div className="w-[420px] px-3.5 py-3">
                                     <div className="text-[13px] font-semibold text-[#2A3550]">{a.title}</div>
                                     {a.detail && <div className="mt-1 text-[12px] leading-[1.7] text-[#52607A]">{a.detail}</div>}
                                     {a.impact && <div className="mt-1 text-[11.5px] text-[#8A94AB]">{a.impact}</div>}
                                 </div>
                             )}>
                        <button type="button"
                                className="relative flex w-full items-start gap-1.5 rounded-[6px] py-[2px] text-left text-[11.5px] hover:bg-[rgba(91,141,239,0.08)]">
                            {j < unmatchedActions.length - 1 && (
                                <span aria-hidden
                                      className="absolute -left-[12px] top-[15px] bottom-[-2px] w-px bg-[rgba(91,141,239,0.18)]" />
                            )}
                            <span className="absolute -left-[18px] top-[2px] flex h-[13px] w-[13px] items-center justify-center text-[#5B8DEF]">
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
                                : stage.status === 'pending' ? '等待前置阶段完成'
                                    : stage.status === 'done' ? '本阶段已完成（没有产生需要记录的小步）'
                                        : '正在准备…'}
                    </div>
                )}
            </div>
        </div>
    );
}
