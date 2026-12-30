/**
 * R30 构建过程（只展示当前阶段）。
 *
 * 横向进度条走到哪个阶段，这里就只记录该阶段的小步与 AI 处理结果：
 * 完成一步记一步；有明细的结果可以点开浮窗看。切到别的阶段时整块内容跟着换，
 * 不再把所有阶段一次性铺开。
 */
import React, { useEffect, useState } from 'react';
import { Pagination, Popover, Spin } from 'antd';
import {
    CheckCircleFilled, CloseCircleFilled, LoadingOutlined, MinusCircleOutlined,
    RightOutlined,
} from '@ant-design/icons';
import type {
    AiActionItem, AiActionsPayload, BuildDecisions, PipelineStageState, PipelineSubStep, StepDetails,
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

// 步骤行尾的小链接按钮（详情 / 查看 N 条）：整行不再是按钮，只有它本身可点
const LINK_CLS = 'inline-flex items-center rounded-[4px] px-1 text-[11px] text-[#2A57C6] '
    + 'hover:bg-[rgba(91,141,239,0.10)] hover:text-[#1F4FB8] '
    + 'focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#5B8DEF]';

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

function StepJudgments({ projectId, taskId, stage, live, visible, fallback }: {
    projectId: number; taskId: string; stage: string; live: boolean; visible: boolean;
    fallback: React.ReactNode;
}) {
    const [page, setPage] = useState(1);
    const [expanded, setExpanded] = useState(false);
    const [data, setData] = useState<BuildDecisions>();
    const [error, setError] = useState(false);
    const [retry, setRetry] = useState(0);
    useEffect(() => {
        if (!visible) return;
        let disposed = false;
        let timer: number;
        async function refresh() {
            try {
                const result = await pipelineApi.decisions(projectId, taskId, stage, page);
                if (disposed) return;
                setData(result);
                setError(false);
            } catch {
                if (!disposed) setError(true);
            } finally {
                if (!disposed && live && page === 1) timer = window.setTimeout(refresh, 5000);
            }
        }
        void refresh();
        return () => { disposed = true; window.clearTimeout(timer); };
    }, [projectId, taskId, stage, live, visible, page, retry]);

    if (error) return <span>判断记录加载失败
        <button className={LINK_CLS} type="button" onClick={() => setRetry(n => n + 1)}>重试</button>
    </span>;
    if (!data) return <Spin size="small" />;
    if (!data.total) return <>{fallback}</>;
    const summary = [data.models && `大模型判断 ${data.models} 项`,
        data.total > data.models && `系统自动处理 ${data.total - data.models} 项`].filter(Boolean);
    const expandable = data.total > 1 || !!data.items[0]?.details?.length;
    return <>
        <span className="text-slate-600">{summary.join('，')}</span>
        {expandable && <button type="button" className={LINK_CLS} aria-expanded={expanded}
            onClick={() => {
                setExpanded(!expanded);
                if (expanded && page !== 1) { setPage(1); setData(undefined); }
            }}>{expanded ? '收起' : '详情'}</button>}
        <div className="min-w-0 basis-full [overflow-wrap:anywhere]">
            {data.items.slice(0, expanded ? 5 : 1).map(row => (
                <div key={row.id} className="border-l-2 border-blue-100 py-1 pl-3 text-xs leading-5 text-slate-600">
                    <span className={row.actor === 'model' ? 'text-blue-700' : 'text-teal-700'}>
                        {row.actor === 'model' ? '大模型判断' : '系统自动处理'}
                    </span>
                    <span className="mx-2 font-medium text-slate-900">{row.outcome}</span>
                    <span>{row.subject}</span>
                    <div className={expanded || !expandable ? '' : 'line-clamp-2'}>{row.reason}</div>
                    {expanded && row.details?.map(([label, value]) => (
                        <div key={label}><strong>{label}：</strong>{value}</div>
                    ))}
                    {(expanded || !expandable) && <div className="text-slate-500">
                        {row.model && <span className="mr-3">模型：{row.model}</span>}
                        {row.at && <time dateTime={row.at}>{new Date(row.at).toLocaleString('zh-CN')}</time>}
                    </div>}
                </div>
            ))}
            {expanded && data.total > 5 && <Pagination simple size="small" className="mt-2"
                pageSize={5} current={page} total={data.total} showSizeChanger={false}
                onChange={next => { setPage(next); setData(undefined); }} />}
        </div>
    </>;
}

export default function BuildTraceTree({ projectId, taskId, visible, stages, stepsByStage, stageKey, currentSteps,
    serverSteps, aiActions, running }: {
    projectId: number;
    taskId?: string | null;
    visible: boolean;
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
        if (details[key]?.loading) return;
        setDetails((m) => ({ ...m, [key]: { ...(m[key] || {}), loading: true } }));
        try {
            const data = await pipelineApi.buildDetails(projectId, stageKey2, stepKey);
            setDetails((m) => ({ ...m, [key]: { loading: false, data } }));
        } catch {
            setDetails((m) => ({ ...m, [key]: { loading: false, data: { title: '详情加载失败，请重新打开', total: 0, items: [] } } }));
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
        <div className="mt-3 min-w-0 border-t border-blue-100 pt-3">
            <div className="mb-2 flex flex-wrap items-center gap-1.5">
                <span className="tk-mark" aria-hidden />
                <span className="text-[14px] font-semibold text-[#2A3550]">构建过程与产物</span>
                <span className="ml-auto text-[10.5px] text-[#A3ADC2]">
                    {running ? '每完成一步会记在这里' : '本阶段的过程记录'}
                </span>
            </div>

            <div className="relative pl-[18px]">
                {steps.map((sp, i) => {
                    const stepActions = actionsByStep[sp.key] || [];
                    // 旧构建存的步骤文案仍是「跨资料」：缝合实际发生在同一份资料的不同段落之间，
                    // 展示层统一纠偏，避免单文档项目看起来像串了别的资料。
                    const judgment = (stage.key === 'conflicts' && sp.key === 'materialize')
                        || (stage.key === 'adjudicate' && sp.key === 'adjudicate');
                    const stepLabel = judgment ? (stage.key === 'conflicts' ? '处理不一致的说法' : '复核构建结果')
                        : sp.key === 'stitch' ? '补全跨段落关系'
                        : sp.key === 'structure' ? '识别数据表'
                            : sp.label;
                    const stitch = sp.key === 'stitch';
                    const noStitch = stitch && /不需要补全|未新增|补全了\s*0\s*条/.test(sp.result || '');
                    const stepResult = noStitch ? '未新增跨段落关系' : stitch && sp.result
                        ? sp.result.replace('跨资料关联', '跨段落关系')
                        : sp.result?.replace('保留待定', '暂不合并').replace('能答对答全', '可回答');
                    // 旧构建里这几类步骤的详情入口被统计阈值挡掉，但明细接口其实有内容
                    // （复核通过 / 复核结果 / 跨段落关系），这里补回入口。
                    // 只有已完成的小步才挂入口（2026-12-07 用户反馈）：未开始的小步
                    // 如果沿用旧帧/缓存里的 detail_available，会出现灰点还能点开、
                    // 甚至看到上一轮构建留下的明细
                    const isDone = sp.state === 'done';
                    const hasDetail = stageSettled && isDone
                        && (stitch ? !noStitch && /[1-9]\d*\s*条/.test(sp.result || '')
                            : !!sp.detail_available || sp.key === 'verify' || stage.key === 'resolution');
                    // AI 处理记录是按项目拉的、构建结束后才刷新；构建进行中拿到的都是
                    // 上一轮的记录，挂到本轮小步上会串数据，运行期间一律不挂
                    const showActions = !stitch && stageSettled && isDone && !running
                        && stepActions.length > 0;
                    // 行间连接线逐行画（2026-12-07）：原来是一条贯穿整个列表的线 + 每枚图标
                    // 一块 13×13 冷白遮罩，遮罩压在浅蓝渐变底上会露出一枚「灰白方块」。
                    // 现在线只画在「本行图标下方 → 下一行图标上方」，图标本身不再需要底色
                    const hasTail = i < steps.length - 1 || (!running && unmatchedActions.length > 0);
                    // 整行不再是按钮（2026-12-07 用户反馈）：扫页面时容易误触、弹出浮窗挡住
                    // 进度，文字也选不中；行文本保持静态，只有「详情 / 查看 N 条」本身可点
                    const result = (
                        <>
                            {stepResult && (
                                <span className="text-slate-600">{stepResult}</span>
                            )}
                            {hasDetail && (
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
                                            <div className="w-[580px] max-w-[85vw] max-h-[min(480px,65vh)] overflow-y-auto px-4 py-3 [overflow-wrap:anywhere]">
                                                <div className="mb-1.5 text-[12.5px] font-semibold text-[#2A3550]">
                                                    {data?.title || '明细'}
                                                    {data?.total ? ` · 共 ${data.total} 条` : ''}
                                                </div>
                                                {data?.notice && <p className="mb-2 text-xs text-slate-600">{data.notice}</p>}
                                                {(data?.items || []).map((it, idx) => (
                                                    <div key={idx} className="border-t border-[rgba(91,141,239,0.10)] py-2 first:border-0 first:pt-0">
                                                        <div className="flex flex-wrap items-center gap-1.5">
                                                            {it.badge && (
                                                                <span className={`rounded-[4px] px-1.5 py-[1px] text-[10px] ${BADGE_STYLE[it.badge] || 'bg-[rgba(91,141,239,0.10)] text-[#2A57C6]'}`}>
                                                                    {it.badge}
                                                                </span>
                                                            )}
                                                            <span className="text-[13px] font-semibold text-[#2A3550]">{it.title}</span>
                                                        </div>
                                                        {it.detail && (
                                                            <div className="mt-1 whitespace-pre-line text-[13px] leading-5 text-[#52607A]">{it.detail}</div>
                                                        )}
                                                        {it.section && (
                                                            <div className="mt-1 text-xs text-slate-500">{it.section}</div>
                                                        )}
                                                        {it.table && (stage.key === 'resolution' && it.table.columns[0] === '判断依据'
                                                            ? <details className="mt-1 text-xs">
                                                                <summary className="cursor-pointer text-blue-700">判断依据与来源</summary>
                                                                <DetailTable table={it.table} />
                                                            </details>
                                                            : <DetailTable table={it.table} />)}
                                                    </div>
                                                ))}
                                                {!data?.items?.length && !data?.notice && (
                                                    <div className="py-2 text-[11.5px] text-[#A3ADC2]">{stage.key === 'resolution' ? '本次构建没有可展示的身份判断记录' : '本步骤暂无明细'}</div>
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
                                    <button type="button" className={LINK_CLS}>
                                        {stage.key === 'schema' && sp.key === 'extract' ? '查看类与关系' : '详情'}
                                    </button>
                                </Popover>
                            )}
                            {!hasDetail && showActions && (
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
                                    <button type="button" className={LINK_CLS}>
                                        详情
                                    </button>
                                </Popover>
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
                            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 pb-3 text-[13px] leading-5 [overflow-wrap:anywhere]">
                                <span className={sp.state === 'running' ? 'font-medium text-[#2A57C6]' : 'text-[#52607A]'}>
                                    {stepLabel}
                                </span>
                                {judgment && taskId && sp.state !== 'pending'
                                    ? <StepJudgments key={stage.key} projectId={projectId} taskId={taskId}
                                        stage={stage.key} visible={visible} live={!stageSettled} fallback={result} />
                                    : result}
                            </div>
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
