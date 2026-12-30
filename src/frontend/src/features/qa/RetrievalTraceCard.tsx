// src/features/qa/RetrievalTraceCard.tsx - 检索过程卡片：本次问答"怎么得到这个结果"的
// 编号步骤展示（①查图谱→②查规则/公理→③查关系→④查切片→⑤综合得到答案），
// 每次查询动态不同；可折叠（默认展开，头部点击收起只留摘要行）。
// 头部与「溯源引用」用同一套小标题语言（彩条 + 标题 + 等宽摘要），
// 命中数从 antd 彩色 Tag 换成冷调小胶囊（2026-11-19）。
import { useEffect, useState } from 'react';
import {
    ApartmentOutlined,
    ApiOutlined,
    BulbOutlined,
    CheckCircleFilled,
    DatabaseOutlined,
    DownOutlined,
    FileSearchOutlined,
    LoadingOutlined,
    SearchOutlined,
    SafetyCertificateOutlined,
    ToolOutlined,
    UpOutlined,
} from '@ant-design/icons';
import type { QaTraceStep } from '../../api/qa';
import { cleanQuote } from './quoteText';

const STAGE_ICON: Record<string, JSX.Element> = {
    '查图谱': <ApartmentOutlined />,
    '查工具': <ToolOutlined />,
    '查规则/公理': <SafetyCertificateOutlined />,
    '语义推理': <BulbOutlined />,
    '查向量库': <SearchOutlined />,
    '查关键词索引': <FileSearchOutlined />,
    '大模型综合': <ApiOutlined />,
};

export default function RetrievalTraceCard({ trace, streaming, onCite }: {
    onCite?: (ref: number) => void;
    trace: QaTraceStep[];
    /** 流式生成中：最后一步显示"综合中"转圈而非完成勾 */
    streaming?: boolean;
}) {
    const [collapsed, setCollapsed] = useState(!streaming);
    useEffect(() => { setCollapsed(!streaming); }, [streaming]);
    if (!trace?.length) return null;
    if (trace.some(st => st.state)) return <AgentTrace steps={trace} streaming={!!streaming} onCite={onCite} />;
    const totalRefs = trace.reduce((acc, st) => (st.stage !== '大模型综合' ? acc + (st.refs?.length || 0) : acc), 0);
    return (
        <div className="mt-1 rounded-xl border border-[rgba(91,141,239,0.16)] bg-[#EDF3FE] p-2.5 shadow-[inset_0_1px_0_rgba(255,255,255,0.7)]">
            {/* 整行仍是点击区，但右侧的展开/收起做成与「溯源引用」同款的小胶囊（2026-11-25）：
                文案统一成「展开过程 / 收起过程」（原来展开 4 字、收起 2 字），
                hover 时整行点亮胶囊（group-hover），和下方引用区的切换控件一致 */}
            <button
                type="button"
                className={`group flex w-full items-center gap-2 rounded-[7px] text-left text-[11.5px] text-[#66738F] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[rgba(91,141,239,0.35)] ${collapsed ? '' : 'mb-1.5'}`}
                onClick={() => setCollapsed(v => !v)}
            >
                <span className="tk-mark" aria-hidden />
                <span className="font-medium text-[#3B4A63]">检索过程</span>
                <span className="tk-mono text-[10.5px] text-[#8A94AB]">{trace.length - 1} 步检索 · {totalRefs} 条证据</span>
                <span className="ml-auto -mr-1 flex items-center gap-1 rounded-[7px] px-1.5 py-0.5 text-[11px] text-[#2A57C6] transition-colors group-hover:bg-[rgba(91,141,239,0.12)] group-hover:text-[#1F47A8]">
                    {collapsed ? <DownOutlined /> : <UpOutlined />}
                    <span>{collapsed ? '展开过程' : '收起过程'}</span>
                </span>
            </button>
            {!collapsed && (
                <div>
                    {trace.map((st, k) => {
                        const isLast = k === trace.length - 1;
                        const stageKey = Object.keys(STAGE_ICON).find(key => st.stage.startsWith(key));
                        const icon = STAGE_ICON[stageKey ?? ''] ?? <DatabaseOutlined />;
                        return (
                            <div key={k} className="relative flex gap-2 pb-3 last:pb-0">
                                <div className="flex flex-col items-center">
                                    <span className={`flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[10px] font-semibold ${isLast ? 'bg-[#2F62D8] text-white' : 'border border-[rgba(91,141,239,0.45)] bg-[#FBFDFF] text-[#2F62D8]'}`}>
                                        {isLast && streaming
                                            ? <LoadingOutlined className="animate-spin text-[12px]" />
                                            : isLast ? <CheckCircleFilled className="text-[12px]" /> : k + 1}
                                    </span>
                                    {!isLast && <span className="my-0.5 w-px flex-1 bg-[rgba(91,141,239,0.22)]" />}
                                </div>
                                <div className="min-w-0 flex-1">
                                    <div className="flex flex-wrap items-center gap-1.5">
                                        <span className={`text-[12.5px] font-medium ${isLast ? 'text-[#2F62D8]' : 'text-[#3B4A63]'}`}>
                                            {st.stage}
                                        </span>
                                        <span className="text-[11px] text-[#8A94AB]">{st.what}</span>
                                        <span className={isLast ? 'tk-chip' : 'tk-chip tk-chip--quiet'}>
                                            {isLast ? (streaming ? '综合中…' : `综合 ${st.count} 条引用`) : st.stage === '直接关系核对' ? `直接关系 ${st.count} 条` : `命中 ${st.count} 条`}
                                        </span>
                                    </div>
                                    {st.sample && (
                                        <div className="mt-0.5 line-clamp-2 text-[11px] leading-relaxed text-[#66738F]">
                                            {isLast && streaming ? '正在综合生成答案…'
                                                : isLast ? '综合以上检索结果，得到上方答案'
                                                : `「${cleanQuote(st.sample)}」`}
                                        </div>
                                    )}
                                </div>
                            </div>
                        );
                    })}
                </div>
            )}
        </div>
    );
}

function Elapsed() {
    const [seconds, setSeconds] = useState(0);
    useEffect(() => {
        const start = Date.now();
        const timer = setInterval(() => setSeconds(Math.floor((Date.now() - start) / 1000)), 1000);
        return () => clearInterval(timer);
    }, []);
    return <span className="tabular-nums">{seconds}s</span>;
}

function AgentTrace({ steps, streaming, onCite }: {
    steps: QaTraceStep[]; streaming: boolean; onCite?: (ref: number) => void;
}) {
    const [collapsed, setCollapsed] = useState(!streaming);
    useEffect(() => { setCollapsed(!streaming); }, [streaming]);
    const calls = steps.filter(t => t.tool && t.state === 'done').length;
    const refs = new Set(steps.flatMap(t => t.refs));
    const last = steps[steps.length - 1];
    const timedOut = !streaming && (last.state === 'error' || last.stage === '按已检索证据作答')
        && /超时|总预算耗尽/.test(last.what || '');
    const generated = !streaming && last.stage === '生成答案' && (last.state === 'done' || last.state === 'partial');
    const outcome = timedOut ? '超时' : generated || last.stage === '按已检索证据作答' ? '已完成' : '';
    const diagnostics = steps[0]?.diagnostics;
    return <section aria-label="智能体执行过程" className="mt-1 rounded-xl border border-[#d8e4fb] bg-[#f5f8ff] p-3">
        <button type="button" onClick={() => setCollapsed(!collapsed)} aria-expanded={!collapsed}
            className="flex w-full flex-wrap items-center gap-2 text-xs text-[#627597]">
            <span className="font-semibold text-[#22447c]"><ApartmentOutlined /> 本体智能体</span>
            <span>{calls} 次工具调用 · {refs.size} 条证据</span>
            <span className="ml-auto text-[#2856b5]">{streaming ? last.stage : outcome || (last.state === 'error' ? '未完成' : collapsed ? '查看过程' : '收起过程')}</span>
            {collapsed ? <DownOutlined /> : <UpOutlined />}
        </button>
        {!collapsed && <ol className="mt-3 space-y-2" aria-live="polite">
            {diagnostics && <li className="rounded-lg bg-white px-3 py-2 text-xs leading-5 text-slate-600">
                <RunSummary info={diagnostics} outcome={outcome} />
            </li>}
            {steps.map((step, index) => {
                const running = step.state === 'running' && streaming;
                const finalLabel = index === steps.length - 1 && outcome;
                const warn = finalLabel ? timedOut : step.state === 'retry' || step.state === 'error' || step.state === 'partial';
                const rows = step.rows || [];
                return <li key={index + step.stage} className="relative flex items-start gap-2.5">
                    {index < steps.length - 1 && <span className="absolute -bottom-2 left-[9px] top-[18px] w-px bg-[#cad9f7]" />}
                    <span className={`z-[1] grid h-5 w-5 shrink-0 place-items-center rounded-full bg-white text-xs ${warn ? 'text-amber-700' : 'text-[#3867c8]'}`}>
                        {running ? <LoadingOutlined /> : warn ? '!' : <CheckCircleFilled />}
                    </span>
                    <div className="min-w-0 flex-1 text-xs leading-5">
                        <div className="flex flex-wrap items-baseline gap-x-2">
                            <strong className="text-[#244371]">{finalLabel ? '生成答案' : step.stage}</strong>
                            <span className="max-w-full text-[#647898] [overflow-wrap:anywhere]">{finalLabel || step.what}</span>
                            {step.tool && !running && <span className="text-[#315dcc]">{step.tool === 'evidence' ? `${step.count} 段原文` : `命中 ${step.count}`}</span>}
                            {step.tool && step.origin === 'platform' && <span className="rounded bg-[#eef3fd] px-1.5 py-[1px] text-[10.5px] text-[#4b6b9c]">平台补充</span>}
                            {step.tool && step.origin === 'model' && <span className="rounded bg-[#eef3fd] px-1.5 py-[1px] text-[10.5px] text-[#4b6b9c]">模型调用</span>}
                            <span className="ml-auto text-[11px] text-[#647898]">
                                {running ? <Elapsed /> : step.elapsed_ms != null && step.elapsed_ms > 0
                                    ? step.elapsed_ms < 1000 ? step.elapsed_ms + 'ms' : (step.elapsed_ms / 1000).toFixed(1) + 's' : ''}
                            </span>
                        </div>
                        {rows.length === 1 && (
                            <div className="mt-1.5 rounded-lg border border-[#e0e8fa] bg-white px-2.5 py-1.5 leading-5 text-[#355784] [overflow-wrap:anywhere]">
                                {rows[0]}
                                {rows.length < step.count && <span className="ml-2 text-[11px] text-[#8A94AB]">仅展示部分结果</span>}
                            </div>
                        )}
                        {rows.length > 1 && (
                            <details className="group mt-1.5 rounded-lg border border-[#e0e8fa] bg-white px-2.5 py-1.5">
                                <summary className="flex cursor-pointer list-none items-center gap-2 text-[#355784] marker:content-none">
                                    <span className="inline-block text-[10px] text-[#7c93b5] transition-transform group-open:rotate-90">▶</span>
                                    <span className="text-[11.5px] font-medium text-[#4b6b9c]">共 {rows.length} 项结果</span>
                                    <span className="ml-auto whitespace-nowrap rounded bg-[#eef3fd] px-1.5 py-[1px] text-[10.5px] text-[#2a57c6]">
                                        点击展开
                                    </span>
                                </summary>
                                <ul className="mt-1.5 max-h-56 space-y-1 overflow-auto border-t border-slate-100 pt-1.5 text-[#496187]">
                                    {rows.map((row, i) => (
                                        <li key={i} className="rounded bg-[#f7f9fd] px-2 py-1 leading-5 [overflow-wrap:anywhere]">
                                            <span className="mr-1.5 text-[10.5px] text-[#8A94AB]">{i + 1}.</span>
                                            {row}
                                        </li>
                                    ))}
                                    {rows.length < step.count && <li className="px-2 py-1 text-[11px] text-[#8A94AB]">仅展示部分结果</li>}
                                </ul>
                            </details>
                        )}
                        {step.tool && step.refs?.length > 0 && <div className="mt-1 flex flex-wrap gap-1">
                            {step.refs.map(ref => <button key={ref} type="button" className="rounded bg-[#e5edff] px-1.5 text-[11px] text-[#2553ab]"
                                onClick={() => onCite?.(ref)}>证据 [{ref}]</button>)}
                        </div>}
                    </div>
                </li>;
            })}
        </ol>}
    </section>;
}

function RunSummary({info, outcome}: {outcome?: string; info: NonNullable<QaTraceStep['diagnostics']>}) {
    const status = {running: '执行中', stopped: '已中断', failed: '失败', complete: '完成', partial: '已完成', fallback: '仅显示证据'};
    return <>
        <div>{outcome || status[info.status]}{info.status !== 'running' && <> · {info.source_count} 条证据 · 工具累计 {info.tool_ms} ms · 总计 {info.elapsed_ms} ms</>}</div>
        {info.inference_enabled === false ? <div>本轮未启用规则推理</div> :
            info.rules_declared != null ? (
                (info.rules_executable ?? 0) > 0
                    ? <div>已启用规则 {info.rules_executable} 条参与推理</div>
                    : <div>当前没有可执行的已确认规则</div>
            ) : info.rules_loaded != null && info.rules_usable != null && <div>
                可用规则 {info.rules_usable} / {info.rules_loaded}
                {info.rules_loaded > info.rules_usable && <span> · {info.rules_loaded - info.rules_usable} 条未通过端点类型检查</span>}
            </div>}
        {info.reason && <div className="text-amber-800">{info.reason}</div>}
        <div className="select-text break-all font-mono">图谱版本 {info.graph_generation ?? '未记录'} · 请求号 {info.request_id}</div>
    </>;
}
