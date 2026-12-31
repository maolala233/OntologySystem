// src/pages/QaPage.tsx - 本体问答独立页面（R8：docs/design/05 §6 / 07 §4）
// 左侧：新建对话 + 历史对话列表（按会话分组）；右侧：项目/模型选择 + 流式对话 + 引用溯源。
// 复用 features/qa 下的 MarkdownAnswer（[n] 角标点击定位）与 SourceCard。
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { message, notifyError } from '../shared/feedback';
import { Button, Input, Popconfirm, Segmented, Select, Tag } from 'antd';
import type { TextAreaRef } from 'antd/es/input/TextArea';
import { QA_LAST_PROJECT_ID_KEY } from '../shared/keys';
import BrandMark from '../components/BrandMark';
import Navbar from '../components/Layout/Navbar';
import { projectStatusMeta } from '../shared/projectStatus';
import {
    ArrowDownOutlined,
    ArrowRightOutlined,
    BulbOutlined,
    DeleteOutlined,
    DownOutlined,
    ExclamationCircleOutlined,
    FileSearchOutlined,
    LoadingOutlined,
    MessageOutlined,
    PlusOutlined,
    SendOutlined,
    StopOutlined,
    UpOutlined,
} from '@ant-design/icons';
import {
    askQuestionStream,
    deleteQaConversation,
    getQaConversation,
    listQaConversations,
    listQaModels,
    recordQaTurn,
    type QaConversationItem,
    type QaDonePayload,
    type QaHistoryItem,
    type QaModelItem,
    type QaSource,
    type QaTraceStep,
} from '../api/qa';
import { projectsApi } from '../api/projects';
import dataOntologyApi, {
    type QaAnswer,
    type QaStep,
    type StructuredStatus,
} from '../api/dataOntology';
import type { ProjectData } from '../types/ontology';
import RecordInventory from '../features/qa/RecordInventory';
import MarkdownAnswer from '../features/qa/MarkdownAnswer';
import SourceCard from '../features/qa/SourceCard';
import InferenceReport from '../features/qa/InferenceReport';
import { ConnectionMaps } from '../features/qa/ConnectionMap';
import StructuredAnswerCard from '../features/qa/StructuredAnswerCard';
import StructuredWait from '../features/qa/StructuredWait';
import RetrievalTraceCard from '../features/qa/RetrievalTraceCard';
import { uuid } from '../utils/uuid';
import Tip from '../shared/Tip';

interface QaTurn {
    /** 轮次 id：异步回调按它定位自己那一轮（停止后不会被写到新的一轮上） */
    id: number;
    question: string;
    answer: string;
    sources: QaSource[];
    trace?: QaTraceStep[];
    done?: QaDonePayload;
    error?: string;
    streaming: boolean;
    /** 用户手动停止生成（保留已产出的部分内容） */
    stopped?: boolean;
    /** 溯源引用整块是否展开：只有「全部折叠 / 全部展开」两态（默认折叠） */
    sourcesOpen?: boolean;
    mapOpen?: boolean;
    /** 结构化数据本体的问答结果（有值时不走文档 RAG 的渲染） */
    structured?: QaAnswer;
    /** 结构化问答进行中的实时进度（步骤 + 已耗时） */
    structuredProgress?: { steps: QaStep[]; elapsedMs: number };
    /** 这一轮提问发起的时刻（停止时算耗时用） */
    startedAt?: number;
    /** 历史回放时保存快照与当前快照不同：明确标注历史版本 */
    historicalSnapshot?: { saved?: string | null; current?: string | null } | null;
}

function AggregateDetails({ sources, onCite }: { sources: QaSource[]; onCite: (n: number) => void }) {
    const rows = sources.map((source, i) => ({ data: source.verified_claims, ref: i + 1 }))
        .filter(({ data }) => data?.operation === 'aggregate' && data.members);
    if (!rows.length) return null;
    return <details className="mt-3 rounded-xl border border-slate-200 bg-slate-50 text-sm">
        <summary className="cursor-pointer px-3 py-2 font-medium text-slate-700">关联统计明细 · {rows.length} 组</summary>
        <div className="max-h-80 overflow-auto border-t border-slate-200">
            <table className="w-full text-left text-xs">
                <thead className="sticky top-0 bg-slate-100 text-slate-600">
                    <tr><th className="p-2">分组对象</th><th className="whitespace-nowrap p-2">去重数</th><th className="p-2">关联成员与路径长度</th></tr>
                </thead>
                <tbody>{rows.map(({ data, ref }) => <tr key={ref} className="border-t border-slate-200 align-top">
                    <td className="break-all p-2"><button className="text-left text-blue-700 hover:underline" onClick={() => onCite(ref)}>{data?.heading} [{ref}]</button></td>
                    <td className="p-2 font-semibold tabular-nums">{data?.count}</td>
                    <td className="break-all p-2 leading-5">
                        {data?.members?.map(x => x.name + '（' + x.hops + '跳）').join('、') || '—'}
                        {(data?.count ?? 0) > (data?.members?.length ?? 0) && '…（部分展示）'}
                    </td>
                </tr>)}</tbody>
            </table>
        </div>
    </details>;
}

function AgentClock({ startedAt, trace }: { startedAt: number; trace?: QaTraceStep[] }) {
    const [now, setNow] = useState(Date.now);
    useEffect(() => {
        const tick = window.setInterval(() => setNow(Date.now()), 1000);
        return () => window.clearInterval(tick);
    }, []);
    const elapsed = Math.max(0, Math.floor((now - startedAt) / 1000));
    const round = trace?.slice().reverse().find(t => /^第 \d+ 轮/.test(t.what))?.what.match(/^第 \d+ 轮/)?.[0];
    return <span aria-live="off" className="inline-flex flex-wrap items-center gap-2 tabular-nums">
        {round && <span className="rounded bg-blue-50 px-1.5 py-0.5 text-blue-700">{round}</span>}
        <span>已用 {elapsed} 秒</span>
    </span>;
}

/** 答案卡「涉及实体」：从图谱引用里确定性地收业务实体（不让模型编），
 *  只取关系事实两端的短标签，去重后最多 8 个；点击定位到对应证据卡。 */
function collectEntityChips(sources: QaSource[]): string[] {
    const out: string[] = [];
    const seen = new Set<string>();
    for (const s of sources) {
        // 只从事实/推演类引用收实体：规则里的类名、文档切片没有实体清单，
        // 混进来会让 chips 变成"约束涉及的概念"而不是答案实际提到的实体
        if (s.evidence_kind === 'rule' || s.evidence_kind === 'document' || s.evidence_kind === 'tool') continue;
        for (const raw of s.entities || []) {
            const label = String(raw || '').trim();
            if (!label || label.length > 24 || seen.has(label)) continue;
            seen.add(label);
            out.push(label);
            if (out.length >= 8) return out;
        }
    }
    return out;
}

/** 溯源区构成条（参考 qOntology「已引用 N 条本体来源」）：本体/规则/文档分开数 */
function sourceBreakdown(sources: QaSource[]): { label: string; count: number }[] {
    const buckets: Record<string, number> = { fact: 0, rule: 0, inference: 0, document: 0, tool: 0 };
    let candidates = 0;
    let paths = 0;
    for (const s of sources) {
        if (s.predicate === '共享资源候选') {
            candidates = Math.max(candidates, s.object_count ?? 0);
            paths += s.path_details?.length ?? (s.quote.match(/^组\d+/gm) ?? []).length;
            continue;
        }
        const kind = s.evidence_kind
            || (s.ref_type === 'axiom' ? 'rule'
                : s.ref_type === 'inference' ? 'inference'
                    : s.ref_type === 'tool_query' ? 'tool'
                        : s.ref_type === 'graph_edge' || s.ref_type === 'graph_node' ? 'fact'
                            : 'document');
        if (kind in buckets) buckets[kind] += 1;
    }
    return [
        { label: '匹配组', count: candidates },
        { label: '代表路径', count: paths },
        { label: '本体', count: buckets.fact },
        { label: '规则', count: buckets.rule },
        { label: '推理', count: buckets.inference },
        { label: '文档', count: buckets.document },
        { label: '工具', count: buckets.tool },
    ].filter((x) => x.count > 0);
}

/** 会话列表时间：今天/昨天显示时刻，更早只显示日期，避免每行都挤一长串时间戳 */
function formatConvTime(s?: string | null): string {
    if (!s) return '';
    const d = new Date(s);
    if (Number.isNaN(d.getTime())) return s.slice(0, 16).replace('T', ' ');
    const pad = (v: number) => String(v).padStart(2, '0');
    const hhmm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    const now = new Date();
    if (d.toDateString() === now.toDateString()) return `今天 ${hhmm}`;
    const yest = new Date(now);
    yest.setDate(now.getDate() - 1);
    if (d.toDateString() === yest.toDateString()) return `昨天 ${hhmm}`;
    const md = `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    return d.getFullYear() === now.getFullYear() ? md : `${d.getFullYear()}-${md}`;
}

/** 空对话时的示例问题：点击直接填入输入框，降低首次使用的空白感 */
const SAMPLE_QUESTIONS = [
    '这个项目里有哪些核心实体和关系？',
    '梳理主要概念之间的层级结构',
    '这些实体之间是如何关联的？',
];





import { OpsHome, OpsEvidence } from '../features/qa/OpsEvidence';
import ProjectOverview from '../features/qa/ProjectOverview';

export default function QaPage({ ops = false }: { ops?: boolean }) {
    const navigate = useNavigate();
    const [projects, setProjects] = useState<Pick<ProjectData, 'id' | 'name'>[]>([]);
    // 项目列表未回来前不展示「还没有可用项目」，否则空状态先错后对、整体跳一下
    const [projectsLoading, setProjectsLoading] = useState(true);
    const [projectId, setProjectId] = useState<number | null>(null);
    const [models, setModels] = useState<QaModelItem[]>([]);
    const [modelId, setModelId] = useState<number | null>(null);

    const CONV_ID_KEY = ops ? QA_LAST_PROJECT_ID_KEY + ".ops" : QA_LAST_PROJECT_ID_KEY;
    const convCache = useRef<Record<number, QaConversationItem[]>>({}).current;
    const [conversations, setConversations] = useState<QaConversationItem[]>([]);
    // 会话列表是否已就绪：未就绪时列表区留白（不画骨架/空状态），就绪后才下「暂无」的结论
    const [convsReady, setConvsReady] = useState(false);
    // 当前会话列表属于哪个项目（2026-11-20）：切项目后的首帧还没跑 effect，
    // 旧列表会短暂配着新项目名显示，看起来就是列表/数量闪一下；靠归属项目判断是否可展示
    const [convProjectId, setConvProjectId] = useState<number | null>(null);
    // 切换项目时先沿用切换前的数量（2026-11-20）：新列表回来前不出现「（…）」中间态，
    // 数字直接从旧值换成真实值，标题行只变数字、不位移
    const [convCount, setConvCount] = useState<number | null>(null);
    // 切项目时作废旧请求的响应，防止慢请求回来覆盖新项目的列表
    const convSeqRef = useRef(0);
    const [activeConvId, setActiveConvId] = useState<string | null>(null);
    // 打开历史会话的加载态：延迟 180ms 才显示，避免本地快请求时闪一下提示
    const [convOpening, setConvOpening] = useState(false);
    const convOpenTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    // 连点两条会话时，只让最后一次请求收掉加载态（先返回的旧请求不碰它）
    const convOpenSeqRef = useRef(0);

    const [turns, setTurns] = useState<QaTurn[]>([]);
    const [question, setQuestion] = useState('');
    const [busy, setBusy] = useState(false);
    // 结构化数据本体：项目有已编译的数据本体时，可切到「数据本体问答」链路
    const [structuredStatus, setStructuredStatus] = useState<StructuredStatus | null>(null);
    const [structMode, setStructMode] = useState(false);
    const structModeTouchedRef = useRef(false);
    // 引用角标按「第几轮 + 第几条」定位：溯源卡 id 跨轮次不能重复
    const [highlightSource, setHighlightSource] = useState<{ turn: number; n: number } | null>(null);
    const [nodeFocus, setNodeFocus] = useState<{ turn: number; name: string } | null>(null);
    const highlightTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const abortRef = useRef<AbortController | null>(null);
    // 本次「一问」的序号（2026-12-11）：停止生成后旧的流/轮询还在跑，回调会打到
    // 新一轮的最后一轮上（表现就是"停了以后再提问，界面反复横跳、答案串台"）。
    // 每次 send / 停止 / 新建对话都 +1；异步回调先比对序号，不是自己这一轮就丢弃。
    const runSeqRef = useRef(0);
    // 轮次序号：更新时按 id 定位，不再一律改「最后一轮」
    const turnSeqRef = useRef(0);
    // 正在跑的结构化问答任务（停止时要通知后端取消）
    const activeAskJobRef = useRef<{ jobId: string; projectId: number } | null>(null);
    // 流式 token 渲染节流：SSE 可能一次推来一大段，逐事件 setState 会让 ReactMarkdown
    // 整篇重解析 + 布局重排，文字呈现「一蹦一蹦」；这里先攒进缓冲区，每 50ms 合并刷新一次
    const pendingTokensRef = useRef('');
    const flushTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    // 对话滚动区边缘渐隐：滚到中间时上下内容不直接切在页头/输入卡的边界上
    const listRef = useRef<HTMLDivElement>(null);
    const inputRef = useRef<TextAreaRef>(null);
    // 只有视图仍贴在底部时才跟随流式输出下滚；用户往上翻历史时不抢滚动
    const stickBottomRef = useRef(true);
    // 打开历史会话/首次进入时允许一次性贴底；普通 turns 更新（展开引用）不贴底
    const forceBottomRef = useRef(false);
    // 只有流式 token 增长时自动贴底；展开引用/加载 sources 不触发
    const autoScrollRef = useRef(false);
    const [edgeFade, setEdgeFade] = useState({ top: false, bottom: false });
    const updateEdgeFade = useCallback(() => {
        const el = listRef.current;
        if (!el) return;
        stickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
        const top = el.scrollTop > 2;
        const bottom = el.scrollTop + el.clientHeight < el.scrollHeight - 2;
        setEdgeFade((prev) => (prev.top === top && prev.bottom === bottom ? prev : { top, bottom }));
    }, []);

    /** 回到最新：用户滚上去看历史后，输入框上方浮出的圆形按钮（参考 aiBank 的 return-current-btn）。
        点一下恢复"贴底跟随"，并把视图平滑滚到底 */
    const jumpToLatest = useCallback(() => {
        const el = listRef.current;
        if (!el) return;
        stickBottomRef.current = true;
        el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
    }, []);

    /** 把缓冲区里攒下的 token 合并进最后一条回答（节流后的实际渲染点） */
    const flushTokens = useCallback(() => {
        const delta = pendingTokensRef.current;
        if (!delta) return;
        pendingTokensRef.current = '';
        setTurns(prev => {
            if (prev.length === 0) return prev;
            const next = [...prev];
            const cur = next[next.length - 1];
            next[next.length - 1] = { ...cur, answer: cur.answer + delta };
            autoScrollRef.current = true;
            return next;
        });
    }, []);

    const scheduleFlush = useCallback(() => {
        if (flushTimerRef.current !== null) return;
        flushTimerRef.current = setTimeout(() => {
            flushTimerRef.current = null;
            flushTokens();
        }, 50);
    }, [flushTokens]);

    /** 丢弃缓冲并停掉待触发的刷新（切会话/切项目/卸载时用） */
    const clearTokenFlush = useCallback(() => {
        if (flushTimerRef.current !== null) {
            clearTimeout(flushTimerRef.current);
            flushTimerRef.current = null;
        }
        pendingTokensRef.current = '';
    }, []);

    // 项目选择：URL 无项目段，回落 localStorage / 第一个项目
    useEffect(() => {
        (async () => {
            try {
                // 问答读取项目内的图谱/对话数据，后端按项目成员权限校验（require_project_role viewer），
                // 公共资产只读、非成员访问会 403「无该项目访问权限」——因此这里只列自己的项目，
                // 不再把已发布公共体混进选项（选了也进不去）。2026-11-11
                const list = await projectsApi.getAccessibleOptions();
                setProjects(list);
                // ?projectId= 直达（项目详情页「去问答」带参）> localStorage 记忆 > 第一个
                const fromUrl = Number(new URLSearchParams(location.search).get('projectId'));
                const saved = Number(localStorage.getItem(CONV_ID_KEY));
                const initial = list.find(p => p.id === fromUrl)?.id
                    ?? list.find(p => p.id === saved)?.id ?? list[0]?.id ?? null;
                setProjectId(initial);
            } catch (e) {
                notifyError(e, '加载项目列表失败');
            } finally {
                setProjectsLoading(false);
            }
        })();
    }, []);

    const loadConversations = useCallback(async (pid: number) => {
        const seq = ++convSeqRef.current;
        try {
            const list = await listQaConversations(pid, 50, ops);
            if (seq === convSeqRef.current) {
                convCache[pid] = list; // 供下次进入页面立即渲染
                setConversations(list);
            }
        } catch { /* 列表失败不阻断对话区 */ }
        finally {
            if (seq === convSeqRef.current) setConvsReady(true);
        }
    }, []);

    const loadModels = useCallback(async (pid: number) => {
        try {
            const items = await listQaModels(pid);
            setModels(items);
            // 默认选中 is_default 的配置；没有可用模型则置空（发送时提示）
            setModelId(items.find(m => m.is_default)?.id ?? null);
        } catch {
            setModels([]);
        }
    }, []);

    useEffect(() => {
        if (projectId == null) return;
        localStorage.setItem(CONV_ID_KEY, String(projectId));
        clearTokenFlush();
        setTurns([]);
        setActiveConvId(null);
        const cached = convCache[projectId];
        setConvProjectId(projectId);
        setConversations(cached ?? []);
        setConvsReady(!!cached);
        loadConversations(projectId);
        loadModels(projectId);
    }, [projectId, loadConversations, loadModels, clearTokenFlush]);

    // 项目是否已具备「结构化数据本体」：决定要不要显示问答链路切换。
    // 文档本体（非结构化）链路不受影响——没有数据本体时这里什么都不显示。
    useEffect(() => {
        if (projectId == null) {
            setStructuredStatus(null);
            setStructMode(false);
            structModeTouchedRef.current = false;
            return;
        }
        let cancelled = false;
        (async () => {
            try {
                const status = await dataOntologyApi.getStatus(projectId);
                if (cancelled) return;
                setStructuredStatus(status);
                // 默认走数据本体问答（用户没手动切过时）
                if (!structModeTouchedRef.current) {
                    setStructMode(!!status.ready);
                }
            } catch {
                if (!cancelled) {
                    setStructuredStatus(null);
                    if (!structModeTouchedRef.current) setStructMode(false);
                }
            }
        })();
        return () => {
            cancelled = true;
        };
    }, [projectId]);

    // 流式输出逐 token 更新：在容器内贴底滚，比每个 token 重启动一次 smooth scrollIntoView 稳得多。
    // 必须是 useLayoutEffect（2026-11-19）：原先用 useEffect，它在浏览器绘制之后才执行——
    // 每 50ms 一次 token 冲刷，新文字先按旧的滚动位置画在屏幕底部（正好压在「正在生成」那一行上），
    // 下一帧才被滚下去，看起来就是文字时不时"糊"住状态行。改成绘制前滚动，这一帧就不存在了。
    useLayoutEffect(() => {
        const el = listRef.current;
        // 只在“回答仍在流式增长”或“刚打开历史会话”时贴底：
        // 展开/收起引用、加载 sources 也会更新 turns，若无条件滚到底，
        // 用户点「展开引用」会被直接甩到引用区最底部。
        const auto = autoScrollRef.current;
        autoScrollRef.current = false;
        const force = forceBottomRef.current;
        forceBottomRef.current = false;
        if (!el || !stickBottomRef.current || !(auto || force)) return;
        el.scrollTop = el.scrollHeight;
    }, [turns]);

    // 切换会话、流式回答等不产生 scroll 事件的场景，也要重算边缘渐隐状态
    useEffect(() => {
        updateEdgeFade();
    }, [turns, updateEdgeFade]);

    // 卸载时中断进行中的流式请求和高亮计时器，避免对已卸载组件继续 setState
    useEffect(() => () => {
        abortRef.current?.abort();
        if (highlightTimerRef.current) clearTimeout(highlightTimerRef.current);
        if (convOpenTimerRef.current) clearTimeout(convOpenTimerRef.current);
        if (flushTimerRef.current !== null) clearTimeout(flushTimerRef.current);
    }, []);

    const toggleSourcesSection = useCallback((turnIdx: number) => {
        setTurns(prev => prev.map((t, k) =>
            (k === turnIdx ? { ...t, sourcesOpen: !t.sourcesOpen } : t)));
    }, []);

    const handleCite = useCallback((turnIdx: number, n: number) => {
        setHighlightSource({ turn: turnIdx, n });
        // 引用区默认收起；点正文角标时先展开引用区，再滚动到对应卡片
        setTurns(prev => prev.map((t, k) =>
            (k === turnIdx ? { ...t, sourcesOpen: true } : t)));
        // 引用区展开即全文；卡片高度要等这一帧渲染完才定下来，延后一拍再滚
        const targetId = `qa-source-${turnIdx}-${n - 1}`;
        window.setTimeout(() => {
            document.getElementById(targetId)?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }, 180);
        if (highlightTimerRef.current) clearTimeout(highlightTimerRef.current);
        highlightTimerRef.current = setTimeout(() => setHighlightSource(null), 2500);
    }, []);

    /** 实体 chip → 展开引用并定位到第一条包含该实体的证据（复用 [n] 的定位/高亮） */
    const handleEntityChip = useCallback((turnIdx: number, label: string) => {
        const turn = turns[turnIdx];
        if (!turn) return;
        const idx = turn.sources.findIndex((s) =>
            (s.entities || []).some((e) => e === label)
            || s.subject === label || s.object === label || s.class_label === label);
        if (idx < 0) return;
        handleCite(turnIdx, idx + 1);
    }, [turns, handleCite]);

    const newConversation = useCallback(() => {
        // 新建对话也要作废正在跑的流/轮询，否则上一轮的迟到回调会写进新对话
        runSeqRef.current += 1;
        abortRef.current?.abort();
        abortRef.current = null;
        clearTokenFlush();
        stickBottomRef.current = true;
        setTurns([]);
        setActiveConvId(null);
        setQuestion('');
        setBusy(false);
    }, [clearTokenFlush]);

    const openConversation = useCallback(async (convId: string) => {
        if (projectId == null) return;
        runSeqRef.current += 1;
        abortRef.current?.abort();
        abortRef.current = null;
        clearTokenFlush();
        setBusy(false);
        stickBottomRef.current = true;
        // 加载态延迟出现（2026-11-19）：本地点开只是几十毫秒，立刻弹转圈会闪；
        // 超过 180ms 还没回来才提示，慢的时候用户不至于"点了没反应"
        const openSeq = ++convOpenSeqRef.current;
        if (convOpenTimerRef.current) clearTimeout(convOpenTimerRef.current);
        convOpenTimerRef.current = setTimeout(() => setConvOpening(true), 180);
        try {
            const detail = await getQaConversation(projectId, convId, ops);
            setActiveConvId(detail.id);
            forceBottomRef.current = true;
            /**
             * 结构化轮次的整包结果存的是 `structured`（R46）。R46 之前落库的老会话没有这份数据，
             * 只剩一条 tool_query 引用（quote 就是 SQL）——顺手拼一个"只有 SQL"的壳，
             * 至少 SQL 看得见，过程与结果表那两轮的确实没存下来。
             */
            const legacyStructured = (m: QaHistoryItem) => {
                const tool = (m.sources || []).find(s => s.ref_type === 'tool_query');
                const quote = (tool?.quote || '').trim();
                if (!quote || !/^(select|with)\b/i.test(quote)) return undefined;
                return {
                    question: m.question,
                    answer: m.answer,
                    language: '',
                    sql: quote,
                    columns: [],
                    rows: [],
                    row_count: 0,
                    elapsed_ms: m.latency_ms ?? 0,
                    dialect: '',
                    source: { id: 0, name: tool?.doc_file || '数据本体' },
                    project_id: projectId,
                    terms: [],
                    steps: [],
                } as QaAnswer;
            };
            setTurns(detail.messages.map(m => ({
                id: ++turnSeqRef.current,
                question: m.question,
                answer: m.answer,
                sources: m.sources ?? [],
                done: {
                    answer: m.answer,
                    confidence: m.confidence ?? 0,
                    reasoning_path: [],
                    retrieval_trace: m.retrieval_trace ?? [],
                    model: m.model,
                    latency_ms: m.latency_ms ?? 0,
                    history_id: m.id,
                    quality: m.quality,
                    result: m.result ?? null,
                },
                streaming: false,
                // R45：被用户停止的轮次在回放时也标出来，不然只有半句话看不出发生过什么
                stopped: m.status === 'stopped',
                // R46：结构化问答回看时把整包结果带上，答案卡（过程 → SQL → 结果表）原样还原
                structured: m.structured ?? legacyStructured(m),
                historicalSnapshot: m.is_historical ? {
                    saved: m.snapshot_id ?? m.result?.snapshot_id ?? null,
                    current: m.current_snapshot_id ?? null,
                } : null,
            })));
        } catch (e) {
            notifyError(e, '加载对话失败');
        } finally {
            if (openSeq === convOpenSeqRef.current) {
                if (convOpenTimerRef.current) {
                    clearTimeout(convOpenTimerRef.current);
                    convOpenTimerRef.current = null;
                }
                setConvOpening(false);
            }
        }
    }, [projectId, clearTokenFlush]);

    const removeConversation = useCallback(async (convId: string) => {
        if (projectId == null) return;
        try {
            await deleteQaConversation(projectId, convId, ops);
            // 删除不可恢复，给一条成功回执；和文档/项目/CQ 的删除提示保持同一套措辞
            message.success('对话已删除');
            if (activeConvId === convId) newConversation();
            loadConversations(projectId);
        } catch (e) {
            notifyError(e, '删除对话失败');
        }
    }, [projectId, activeConvId, newConversation, loadConversations]);

    const send = useCallback(async () => {
        const q = question.trim();
        if (!q) {
            message.warning('请输入问题');
            return;
        }
        if (projectId == null) {
            message.warning('请先选择项目');
            return;
        }
        // 新对话：客户端生成 uuid，首问后即成会话（后端按此分组落库）
        let convId = activeConvId;
        if (!convId) {
            convId = ops ? 'ops-' + uuid().replace(/-/g,'') : uuid();
            setActiveConvId(convId);
        }
        // 本次问询的代号：下面所有异步回调（SSE 帧、轮询、落库回执）都先比对这个值，
        // 只要用户在中间点了「停止」或又发了一问，旧回调就自动作废（2026-12-11）
        const myRun = ++runSeqRef.current;
        const myTurn = ++turnSeqRef.current;
        const alive = () => runSeqRef.current === myRun;
        setQuestion('');
        setBusy(true);
        stickBottomRef.current = true;
        clearTokenFlush();
        autoScrollRef.current = true;

        // 结构化数据本体链路：术语解析 → 连接路径 → SQL → 执行 → 成文（不走向量检索）
        if (structMode && structuredStatus?.ready) {
            setTurns(prev => [...prev, {
                id: myTurn, question: q, answer: '', sources: [], streaming: true, startedAt: Date.now(),
            }]);
            const startedAt = Date.now();
            try {
                const job = await dataOntologyApi.askSubmit(projectId, {
                    question: q,
                    ...(structuredStatus.default_source_id
                        ? { source_id: structuredStatus.default_source_id }
                        : {}),
                });
                // 记下 job_id：用户点「停止」时要能通知后端别再跑（否则旧任务继续占模型额度，
                // 下一问就会"卡住"——2026-12-11）
                activeAskJobRef.current = { jobId: job.job_id, projectId };
                // 后端在后台线程里跑完整条链路；这里轮询它的步骤与结果，
                // 每 700ms 把已完成步骤贴到界面上（避免 30 秒只有一个转圈）
                let snapshot = await dataOntologyApi.askJob(projectId, job.job_id);
                while (snapshot.status === 'running') {
                    if (!alive()) return;
                    setTurns(prev => {
                        const idx = prev.findIndex(t => t.id === myTurn);
                        if (idx < 0) return prev;
                        const next = [...prev];
                        next[idx] = {
                            ...next[idx],
                            structuredProgress: {
                                steps: snapshot.steps || [],
                                elapsedMs: snapshot.elapsed_ms || (Date.now() - startedAt),
                            },
                        };
                        return next;
                    });
                    if (Date.now() - startedAt > 300_000) {
                        throw new Error('问答超时（5 分钟），请重试或简化问题');
                    }
                    await new Promise((resolve) => setTimeout(resolve, 700));
                    if (!alive()) return;
                    snapshot = await dataOntologyApi.askJob(projectId, job.job_id);
                }
                if (!alive()) return;
                activeAskJobRef.current = null;  // 已出结果，不需要再取消
                if (snapshot.status === 'cancelled') {
                    // 被停止/被后一问顶掉：不是失败，别把"用户已停止"渲染成红色报错
                    setTurns(prev => {
                        const idx = prev.findIndex(t => t.id === myTurn);
                        if (idx < 0) return prev;
                        const next = [...prev];
                        next[idx] = {
                            ...next[idx],
                            structuredProgress: undefined,
                            streaming: false,
                            stopped: true,
                        };
                        return next;
                    });
                    return;
                }
                if (snapshot.status === 'error' || !snapshot.result) {
                    throw new Error(snapshot.error || '数据本体问答失败');
                }
                const result = snapshot.result;
                setTurns(prev => {
                    const idx = prev.findIndex(t => t.id === myTurn);
                    if (idx < 0) return prev;
                    const next = [...prev];
                    next[idx] = {
                        ...next[idx],
                        answer: result.answer,
                        structured: result,
                        structuredProgress: undefined,
                        streaming: false,
                    };
                    return next;
                });
                // 落历史（2026-12-11）：结构化链路不经过 /qa 的 SSE，答案只进 data_query_history，
                // 左侧「历史问答」读的是 QaHistory → 问完就"消失"。这里显式补一条轮次再刷新列表。
                void recordQaTurn(projectId, {
                    ops_view: ops,
                    question: q,
                    answer: result.answer,
                    conversation_id: convId || undefined,
                    sources: [
                        {
                            doc_file: result.source?.name || '数据本体',
                            quote: (result.sql || result.answer || '').slice(0, 400),
                            char_start: null,
                            char_end: null,
                            ref_type: 'tool_query' as const,
                            score: 1,
                            source_document_id: null,
                            evidence_kind: 'tool' as const,
                            entities: (result.terms || [])
                                .map((t) => t.term || t.table)
                                .filter(Boolean)
                                .slice(0, 6) as string[],
                        },
                    ],
                    model: '数据本体',
                    latency_ms: Math.round(result.elapsed_ms || (Date.now() - startedAt)),
                    kind: 'data-ontology',
                    // 整包结果一起存（过程 / SQL / 结果表）：点开历史会话时答案卡要和刚答完时一样，
                    // 否则只剩"结论 + 溯源引用"（2026-12-11 反馈）。
                    structured: result,
                })
                    // 无论这条轮次写没写进去，都刷新一次列表：写失败也不该让用户以为"又没记录"
                    .catch(() => undefined)
                    .finally(() => { void loadConversations(projectId); });
            } catch (error: any) {
                if (!alive()) return;
                const detail =
                    error?.response?.data?.detail ||
                    error?.response?.data?.error?.message ||
                    error?.message ||
                    '数据本体问答失败';
                setTurns(prev => {
                    const idx = prev.findIndex(t => t.id === myTurn);
                    if (idx < 0) return prev;
                    const next = [...prev];
                    next[idx] = {
                        ...next[idx],
                        answer: '',
                        streaming: false,
                        structuredProgress: undefined,
                        error: String(detail),
                    };
                    return next;
                });
            } finally {
                // 只有自己还是当前这一轮才收尾；被停止 / 被后一问顶掉时 busy 归新一轮管
                if (alive()) setBusy(false);
            }
            return;
        }

        setTurns(prev => [...prev, {
            id: myTurn, question: q, answer: '', sources: [], trace: [], streaming: true, startedAt: Date.now(),
        }]);
        const controller = new AbortController();
        abortRef.current = controller;
        // 按 id 改自己那一轮：停止/再提问之后，旧的 SSE 帧不会再落到新一轮上
        const patch = (fn: (cur: QaTurn) => QaTurn) => {
            if (!alive()) return;
            setTurns(prev => {
                const idx = prev.findIndex(t => t.id === myTurn);
                if (idx < 0) return prev;
                const next = [...prev];
                next[idx] = fn(next[idx]);
                return next;
            });
        };
        try {
            await askQuestionStream(
                projectId,
                q,
                {
                    onToken: delta => {
                        if (!alive()) return;
                        // 先入缓冲区，由 scheduleFlush 每 50ms 合并渲染一次
                        pendingTokensRef.current += delta;
                        scheduleFlush();
                    },
                    onTrace: trace => {
                        patch(cur => ({ ...cur, trace: trace ?? [] }));
                    },
                    onSources: sources => {
                        patch(cur => ({ ...cur, sources: sources ?? [] }));
                    },
                    onDone: done => {
                        // 收尾：把缓冲区剩余内容并入本次回答，再以服务端的完整答案为准
                        const pending = pendingTokensRef.current;
                        pendingTokensRef.current = '';
                        if (flushTimerRef.current !== null) {
                            clearTimeout(flushTimerRef.current);
                            flushTimerRef.current = null;
                        }
                        patch(cur => ({
                            ...cur, done, trace: done.retrieval_trace?.length ? done.retrieval_trace : cur.trace, streaming: false,
                            answer: done.answer || (cur.answer + pending),
                        }));
                        loadConversations(projectId);
                    },
                    onError: msg => {
                        if (!alive()) return;
                        clearTokenFlush();
                        patch(cur => ({ ...cur, streaming: false, error: msg }));
                        setQuestion(q);  // 失败回填：用户改都不用改，直接再点发送
                    },
                },
                {
                    signal: controller.signal,
                    conversation_id: convId,
                    model_config_id: modelId,
                    ops_view: ops,
                },
            );
            // 正常结束但没有 done 帧：补刷缓冲区尾部
            if (alive()) {
                flushTokens();
                patch(cur => (cur.streaming ? { ...cur, streaming: false } : cur));
            }
        } catch (e: any) {
            if (e?.name !== 'AbortError' && alive()) {
                patch(cur => ({ ...cur, streaming: false, error: e?.message || '问答失败' }));
                setQuestion(q);  // 失败回填，便于直接重试
            }
        } finally {
            if (alive()) {
                clearTokenFlush();
                setBusy(false);
                abortRef.current = null;
            }
        }
    }, [question, projectId, activeConvId, modelId, loadConversations, scheduleFlush, flushTokens, clearTokenFlush, structMode, structuredStatus]);

    // 停止生成：中断 SSE 请求；已产出的部分回答保留，本轮标记「已停止」
    const stop = useCallback(() => {
        // 结构化链路没有可 abort 的请求（后端在后台跑、前端只轮询），停掉时要把已问出的话题
        // 补一条 stopped 轮次，否则这次会话在左侧历史里根本不存在（2026-12-11）
        const lastTurn = turns[turns.length - 1];
        if (structMode && structuredStatus?.ready && projectId != null && lastTurn?.streaming) {
            // 先通知后端停手：否则这条链路还会把剩下的 LLM 调完，下一问跟它抢额度（"卡住"）
            const running = activeAskJobRef.current;
            activeAskJobRef.current = null;
            if (running && running.projectId === projectId) {
                void dataOntologyApi.cancelAsk(running.projectId, running.jobId).catch(() => undefined);
            }
            let conv = activeConvId;
            if (!conv) {
                conv = ops ? 'ops-' + uuid().replace(/-/g,'') : uuid();
                setActiveConvId(conv);
            }
            void recordQaTurn(projectId, {
                    ops_view: ops,
                question: lastTurn.question,
                answer: (lastTurn.answer || '').trim() || '（已停止生成）',
                conversation_id: conv,
                sources: [],
                model: '数据本体',
                latency_ms: Math.max(0, Date.now() - (lastTurn.startedAt ?? Date.now())),
                kind: 'data-ontology',
                status: 'stopped',
            })
                .catch(() => undefined)
                .finally(() => { void loadConversations(projectId); });
        }
        // 先让这一轮的异步回调全部失效，再 abort —— 否则被中断的流迟到地回调
        // onDone/onError，会把「停止」重新写成"正在回答"，新一轮进来后就是反复横跳（2026-12-11）
        runSeqRef.current += 1;
        abortRef.current?.abort();
        abortRef.current = null;
        // 先把节流缓冲里的尾部补上，再结束本轮
        if (flushTimerRef.current !== null) {
            clearTimeout(flushTimerRef.current);
            flushTimerRef.current = null;
        }
        flushTokens();
        setBusy(false);
        setTurns(prev => {
            const next = [...prev];
            const cur = next[next.length - 1];
            if (cur?.streaming) next[next.length - 1] = { ...cur, streaming: false, stopped: true };
            return next;
        });
    }, [flushTokens, turns, structMode, structuredStatus, projectId, activeConvId, loadConversations]);

    const canSend = !busy && question.trim().length > 0 && projectId != null;
    // 只在「这一侧确实还有被卷起来的内容」时给对应边缘做渐隐
    const edgeMask = (() => {
        const f = 20;
        if (edgeFade.top && edgeFade.bottom) {
            return `linear-gradient(to bottom, transparent 0, #000 ${f}px, #000 calc(100% - ${f}px), transparent 100%)`;
        }
        if (edgeFade.top) return `linear-gradient(to bottom, transparent 0, #000 ${f}px)`;
        if (edgeFade.bottom) return `linear-gradient(to bottom, #000 calc(100% - ${f}px), transparent 100%)`;
        return undefined;
    })();
    const activeProject = projects.find(p => p.id === projectId);
    const activeProjectName = activeProject?.name;
    // 欢迎语里的项目名最多显示 20 字（2026-11-19）：再长会把这行居中文字撑成两三行；
    // 超出部分用省略号收掉，完整名字仍可在上方选择器里查看
    const welcomeProjectName = activeProjectName && activeProjectName.length > 20
        ? `${activeProjectName.slice(0, 20)}…`
        : activeProjectName;
    const [statusProject, setStatusProject] = useState<ProjectData | null>(null);
    useEffect(() => {
        if (projectId == null) return;
        let current = true;
        projectsApi.getProject(projectId, { lean: true })
            .then(p => { if (current) setStatusProject(p); })
            .catch(() => { if (current) setStatusProject(null); });
        return () => { current = false; };
    }, [projectId]);
    const activeStatusMeta = statusProject && statusProject.id === projectId ? projectStatusMeta(statusProject) : null;
    // 列表加载中留白（不画骨架、不判「暂无」）；确定没有任何可用项目、或列表已就绪时才下结论。
    // 还要求归属项目一致：切项目后的首帧不能拿旧项目的列表充数（2026-11-20）
    const convsReadyForUi = (convsReady && convProjectId === projectId)
        || (!projectsLoading && projectId == null);

    return (
        <div className="h-full flex flex-col app-canvas">
            <style>{`
                /* 问答输入区（参考 aiBank demo 的 composer）：
                   玻璃底 + 内高光 + 近距投影；聚焦转品牌蓝；
                   等待用户输入时，外圈有一条缓慢旋转的锥形高光 */
                .qa-composer {
                    /* 左上浅、右下深。原来的 #F7FAFF 起手比画布本身还亮，
                       输入框看着像浮起来的一块白玻璃，和页面底色拉不开；
                       整体往深压一档，做成"凹进去的输入井"，比画布深、比白色消息卡浅，
                       右下再叠一层品牌蓝增强纵深 */
                    background:
                        radial-gradient(240px 160px at 100% 112%, rgba(91,141,239,0.16), transparent 72%),
                        linear-gradient(135deg, #F0F5FE 0%, #E6EEFB 46%, #D8E4F6 100%);
                    box-shadow:
                        inset 0 -1px 0 rgba(203,215,235,0.55),
                        0 12px 32px -20px rgba(15,23,42,0.34);
                }
                /* 二级配置条（2026-11-13）：项目 / 对话模型收进一条浅色容器，
                   外框与内部控件的通用样式走全站 .tk-query-bar；
                   这里只保留「未选项目」的琥珀警示态 */
                /* 还没选项目：把"必须先选项目"从下方那行黄字提到控件本身，
                   否则选择器看起来一切正常，用户会直接开始输入然后发现发不出去 */
                .qa-config .qa-select-warn:not(.ant-select-focused) .ant-select-selector {
                    background-color: rgba(240, 178, 122, 0.12) !important;
                    border-color: rgba(240, 178, 122, 0.55) !important;
                }
                /* 空对话的示例问题卡：和表单字段同一支浅冷蓝，不再用半透明白 */
                .qa-sample-btn {
                    border-color: var(--field-border);
                    background: var(--field-bg);
                    color: #3D4B66;
                }
                .qa-sample-btn:not(:disabled):hover {
                    border-color: var(--field-border-focus);
                    background: var(--field-bg-hover);
                    color: #2A57C6;
                }
                .qa-sample-btn:disabled {
                    cursor: not-allowed;
                    border-color: var(--field-disabled-border);
                    background: var(--field-disabled-bg);
                    color: #B7C1D4;
                }
                @property --qa-orbit-angle {
                    syntax: '<angle>';
                    inherits: false;
                    initial-value: 0deg;
                }
                .qa-composer::after {
                    content: '';
                    position: absolute;
                    inset: -1px;
                    padding: 1.5px;
                    border-radius: inherit;
                    pointer-events: none;
                    background: conic-gradient(
                        from var(--qa-orbit-angle, 0deg),
                        rgba(91,141,239,0.03) 0deg,
                        rgba(91,141,239,0.03) 260deg,
                        rgba(91,141,239,0.22) 305deg,
                        #5B8DEF 335deg,
                        rgba(91,141,239,0.03) 360deg
                    );
                    -webkit-mask: linear-gradient(#fff 0 0) content-box, linear-gradient(#fff 0 0);
                    -webkit-mask-composite: xor;
                    mask: linear-gradient(#fff 0 0) content-box, linear-gradient(#fff 0 0);
                    mask-composite: exclude;
                    opacity: 0;
                    transition: opacity 0.25s ease;
                    animation: qa-orbit 4.2s linear infinite paused;
                }
                .qa-composer--awaiting::after {
                    opacity: 1;
                    animation-play-state: running;
                }
                @keyframes qa-orbit {
                    to { --qa-orbit-angle: 360deg; }
                }
                /* 发送：图标方块，品牌渐变 + 柔光投影；禁用态降透明度 */
                .qa-send-btn {
                    display: grid;
                    place-items: center;
                    width: 36px;
                    height: 36px;
                    flex-shrink: 0;
                    border: 0;
                    border-radius: 12px;
                    background: linear-gradient(135deg, #5B8DEF, #7C6CF0);
                    color: #fff;
                    box-shadow: 0 8px 20px -10px rgba(91,141,239,0.75);
                    cursor: pointer;
                    transition: box-shadow 0.15s ease, opacity 0.15s ease;
                }
                .qa-send-btn:hover:not(:disabled) {
                    box-shadow: 0 10px 24px -10px rgba(91,141,239,0.85);
                }
                .qa-send-btn:disabled {
                    opacity: 0.45;
                    cursor: not-allowed;
                    box-shadow: none;
                }
                .qa-send-btn:focus-visible {
                    outline: 2px solid rgba(91,141,239,0.5);
                    outline-offset: 2px;
                }
                /* 停止按钮（2026-11-25）：不再用品牌蓝——蓝色是"主操作"色，
                   和旁边的发送按钮同色系会让人以为是第二个发送键。
                   打断动作走全站统一的琥珀软按钮（构建面板的「停止」同款），
                   比红色克制：停止生成会保留已产出的内容，不是删除，红色过重 */
                /* 新建对话：淡蓝品牌按钮，替代实心蓝块，避免在透明侧栏里显得过重 */
                .qa-new-conv {
                    color: #2A57C6;
                    background: rgba(91, 141, 239, 0.10);
                    border: 1px solid rgba(91, 141, 239, 0.22);
                    transition: background-color 0.18s ease, border-color 0.18s ease;
                }
                .qa-new-conv:hover {
                    background: rgba(91, 141, 239, 0.16);
                    border-color: rgba(91, 141, 239, 0.36);
                }
                .qa-new-conv:active {
                    background: rgba(91, 141, 239, 0.20);
                }
                .qa-new-conv:focus-visible {
                    outline: 2px solid rgba(91, 141, 239, 0.45);
                    outline-offset: 2px;
                }
                /* 列表最后一条不再留底边距（2026-11-27）：卡片直接贴住列表容器底边，
                   列底的间距统一交给 aside 的 pb-4，避免最后一张卡片下面套两层留白 */
                .qa-conv-list > div:last-child { margin-bottom: 0; }
                /* 回答卡（2026-11-19）：原来是一张纯白 + 细描边的平面纸，压在冷蓝画布上
                   像从别处抠来的一块控件。改成和 .ant-card 同一族的冷白纸面
                   ——冷蓝渐变底 + 上内高光 + 下内阴影 + 近距投影，
                   与「我的项目」卡片同一档材质，卡片因此有厚度而不是一张贴纸 */
                .qa-answer {
                    /* 不用 --surface-paper：那支纸面右上角带一大片品牌柔光，
                       放在整页抽屉/卡片上好看，缩到一张回答卡上会变成角落里的一块蓝斑。
                       2026-11-19 再提一档：原来底部收到 #F3F8FF，和画布（#EAF1FB 附近）
                       只差几个色阶，整张卡"贴"在底图上；现在改成冷白→浅蓝的纸面，
                       底部比画布亮一档，卡才有离地的感觉 */
                    background: linear-gradient(180deg, #FFFFFF 0%, #FBFCFF 58%, #F5F9FF 100%);
                    border: 1px solid rgba(91, 141, 239, 0.20);
                    box-shadow:
                        inset 0 1px 0 rgba(255, 255, 255, 0.96),
                        inset 0 -1px 0 rgba(219, 228, 242, 0.5),
                        0 14px 34px -26px rgba(15, 23, 42, 0.36),
                        0 2px 6px rgba(15, 23, 42, 0.05);
                }
                /* 回到最新（2026-11-19，参考 aiBank 的 return-current-btn）：
                   36px 冷白圆片 + 品牌描边 + 柔投影，hover 加深描边并转纯白；
                   出现时 180ms 上浮淡入，不打断阅读 */
                .qa-return-btn {
                    display: grid;
                    place-items: center;
                    width: 36px;
                    height: 36px;
                    padding: 0;
                    border: 1px solid rgba(91, 141, 239, 0.28);
                    border-radius: 50%;
                    background: rgba(251, 253, 255, 0.94);
                    color: #2A57C6;
                    font-size: 16px;
                    cursor: pointer;
                    box-shadow: 0 6px 18px rgba(15, 23, 42, 0.16);
                    transition: background-color 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease;
                }
                .qa-return-btn:hover {
                    border-color: rgba(91, 141, 239, 0.55);
                    background: #FFFFFF;
                    box-shadow: 0 8px 22px rgba(15, 23, 42, 0.20);
                }
                .qa-return-btn:focus-visible {
                    outline: 2px solid rgba(91, 141, 239, 0.50);
                    outline-offset: 2px;
                }
                .qa-return-in {
                    animation: qa-return-in 180ms ease-out both;
                }
                @keyframes qa-return-in {
                    from { opacity: 0; transform: translateY(6px); }
                    to { opacity: 1; transform: translateY(0); }
                }
                @media (prefers-reduced-motion: reduce) {
                    .qa-composer::after { animation: none; opacity: 0.35; }
                    .qa-return-in { animation: none; }
                }
            `}</style>
            {/* 全站顶栏：面包屑 + 账号（与工作台/我的项目/资产中心共用，切页不再「失去顶栏」） */}
            <Navbar breadcrumbs={[{ title: '首页', path: '/' }, { title: '工具' }, { title: ops ? '科运问答' : '本体问答' }]} />

            {/* 内容区留白（2026-11-25）：右侧保持通栏不加，左 / 上 / 下补齐到二级页的
                16px（<640）/ 24px（>=640）。内部已有 12px 上 / 12px 左 / 16px 下，
                这里只补差额，侧栏与会话列表的内部排布一个像素都不动 */}
            <div className="flex flex-1 min-h-0 pt-1 pb-0 pl-1 sm:pt-3 sm:pb-2 sm:pl-3">
                {/* 左侧：会话历史。整列透明，让内容区底部的静态背景图透上来；
                    只保留一条右侧分隔线，列内条目用白色/品牌蓝药丸保持可读性 */}
                {/* 底部留白（2026-11-27）：列表是滚动容器，列表自身的 pb 只出现在滚到底时；
                    列底再加 16px，与顶部 12(页) + 12(按钮区) 的节奏对齐，滚到中途也不会贴底 */}
                <aside className="w-64 shrink-0 border-r border-[#E4EBF7]/70 bg-transparent flex flex-col pb-4">
                    <div className="p-3 pb-2">
                        <button
                            type="button"
                            onClick={newConversation}
                            className="qa-new-conv w-full h-9 rounded-xl flex items-center justify-center gap-2 text-[13px] font-medium"
                        >
                            <PlusOutlined />
                            新建对话
                        </button>
                    </div>
                    <div className="px-4 pb-2 select-none">
                        <div className="flex items-baseline gap-1">
                            {/* 数量留固定槽位（2026-11-20）：切项目时列表尚未就绪，
                                原来的写法会先摘掉「（N）」、项目名随即左移，数据回来再右移。
                                现在槽位固定宽度，加载期间继续显示切换前的数量，拿到新列表后直接替换 */}
                            <span className="shrink-0 text-[11px] font-medium tracking-wide text-[#8A94AB]">
                                历史对话<span className="inline-block w-[3.2em] tabular-nums">{convsReadyForUi
                                    ? `（${conversations.length}）`
                                    : (convCount !== null ? `（${convCount}）` : '')}</span>
                            </span>
                            {/* 会话按项目隔离，切项目后整列会换掉；标题里带上项目名，列表突然变化时不至于莫名其妙 */}
                            {/* 项目名在顶部选择器里本来就完整可见，这里不再挂悬停提示 */}
                            {activeProjectName && (
                                <span className="truncate text-[11px] text-[#A9B4C9]">
                                    · {activeProjectName}
                                </span>
                            )}
                        </div>
                    </div>
                    <div className="qa-conv-list flex-1 overflow-auto px-2">
                        {!convsReadyForUi ? null : conversations.length === 0 ? (
                            <div className="flex flex-col items-center justify-center text-center py-10 px-3">
                                <MessageOutlined className="text-2xl text-[#C3CCDD] mb-2" />
                                <div className="text-xs text-[#8A94AB]">暂无历史对话</div>
                                <div className="text-[11px] text-[#A9B4C9] mt-1">提问后会按会话归档在这里</div>
                            </div>
                        ) : (
                            conversations.map(c => (
                                <div
                                    key={c.id}
                                    role="button"
                                    tabIndex={0}
                                    onClick={() => openConversation(c.id)}
                                    onKeyDown={e => {
                                        // 行内的删除按钮也有 Enter/Space，别让它顺带上浮到整行触发打开会话
                                        if (e.target !== e.currentTarget) return;
                                        if (e.key === 'Enter' || e.key === ' ') {
                                            e.preventDefault();
                                            openConversation(c.id);
                                        }
                                    }}
                                    className={`group px-2.5 py-2 mb-1 rounded-lg cursor-pointer border transition-colors outline-none focus-visible:ring-2 focus-visible:ring-[rgba(91,141,239,0.35)] ${
                                        activeConvId === c.id
                                            ? 'border-[rgba(91,141,239,0.40)] bg-[rgba(91,141,239,0.16)]'
                                            : 'border-transparent hover:bg-[rgba(91,141,239,0.07)]'
                                    }`}
                                >
                                    {/* 当前会话：填充胶囊 + 描边，不挂左侧竖条——
                                        「竖条贴边」这个手法留给左侧主导航（表示所在板块），
                                        会话是列表内的一条记录，用填充区分的语义更准确，
                                        两处也不会在同一屏相邻出现两个几乎一样的选中态 */}
                                    <div className="flex items-center justify-between gap-1">
                                        <span className={`text-sm truncate flex-1 ${activeConvId === c.id ? 'text-[#2A57C6] font-medium' : 'text-[#1F2A44]'}`}>
                                            {c.title}
                                        </span>
                                        <Popconfirm
                                            title="删除这条对话？"
                                            description="删除后不可恢复"
                                            okText="删除"
                                            okButtonProps={{ danger: true }}
                                            cancelText="取消"
                                            onConfirm={e => { e?.stopPropagation(); removeConversation(c.id); }}
                                            onCancel={e => e?.stopPropagation()}
                                        >
                                            {/* 删除是低频操作：非当前会话只在 hover/键盘聚焦时出现，列表更清爽；
                                                图标本身就是删除（垃圾桶）+ aria-label，不再挂悬停提示 */}
                                            <Button
                                                size="small" type="text"
                                                aria-label="删除对话"
                                                className={`!px-1 transition-opacity ${
                                                    activeConvId === c.id
                                                        ? 'opacity-100'
                                                        : 'opacity-0 pointer-events-none group-hover:opacity-100 group-hover:pointer-events-auto focus-visible:opacity-100'
                                                }`}
                                                icon={<DeleteOutlined className="text-[#A3ADC2] hover:text-red-500" />}
                                                onClick={e => e.stopPropagation()}
                                            />
                                        </Popconfirm>
                                    </div>
                                    <div className="text-[11px] text-[#A3ADC2] mt-0.5 flex justify-between">
                                        <span>{c.message_count} 轮</span>
                                        <span>{formatConvTime(c.last_time)}</span>
                                    </div>
                                </div>
                            ))
                        )}
                    </div>
                </aside>

                {/* 右侧：对话区 */}
                <div className="relative flex-1 flex flex-col min-w-0">
                    {/* 二级工具条：项目 + 模型。放在画布上（不自建白色页头），避免与全站顶栏叠成两条白条。
                        两者是同一组上下文配置（这次问答用哪个项目、哪个模型），
                        收进一条浅色胶囊并用一条淡竖线分隔，不再用 flex-1 推到屏幕两端 */}
                    {/* 配置条与下方消息区、输入框共用同一条 768px 轴：
                        原来贴内容区左缘，1920 屏上会和居中的对话列错开 400 多像素。
                        胶囊在列内保持左对齐——居中会让它浮在空白中间，
                        它读作「工具条」，不读作「标题」 */}
                    <div className="shrink-0 px-6 pt-3 pb-1">
                        <div className="max-w-3xl mx-auto">
                            {/* 2026-12-11：加了「问答链路」切换后，1280 级窗口下这一行放不下，
                                Segmented 的文字被挤成「文档知识」、和「对话模型」黏在一起。
                                允许整条换行（宽屏仍是一行），各组按内容宽度撑开不截字 */}
                            <div className="tk-query-bar qa-config inline-flex max-w-full flex-wrap items-center gap-1 gap-y-1.5 p-1">
                                <div className="flex min-w-0 items-center gap-1.5 pl-2.5">
                                    <span className="shrink-0 text-[13px] font-semibold text-[#3D4B66]">项目</span>
                                    <Select
                                        value={projectId ?? undefined}
                                        onChange={v => {
                                            // 先记下切换前的数量，列表加载期间标题里的数字保持不变
                                            setConvCount(conversations.length);
                                            setProjectId(v);
                                        }}
                                        loading={projectsLoading}
                                        notFoundContent={projectsLoading ? '正在加载项目…' : '没有匹配的项目'}
                                        placeholder={projectsLoading ? '正在加载项目…' : '选择项目'}
                                        showSearch
                                        optionFilterProp="label"
                                        /* 项目列表还在加载时不要挂警告色（2026-11-17）：
                                           进页面瞬间 projectId 还是 null，选择器会先闪一下
                                           琥珀底（.qa-select-warn），列表回来后自动选中第一个
                                           又变回白色。只有"加载完了确实没选中"才提示 */
                                        className={!projectsLoading && projectId == null ? 'qa-select-warn' : undefined}
                                        /* 偏好宽度 240（2026-11-19）：原来是 auto + 270 上限，长项目名会把整条
                                           「项目 / 对话模型」工具条撑长；定宽后名字只在选择器里省略号截断，
                                           工具条长度稳定，右侧「对话模型」不会被挤走。
                                           2026-11-25：低分辨率/高缩放时不再换行，选择器按 space 一起收缩
                                           （minWidth: 0 解除 flex 的 min-content 限制），文字照旧省略号截断 */
                                        style={{ width: 240, minWidth: 0 }}
                                        options={projects.map(p => ({ value: p.id, label: p.name }))}
                                    />
                                    {/* 状态标签固定槽位（2026-11-19）：
                                        ① 文案只有「草稿」(2 字) 和其余 3 字两档，不定宽会让后面的
                                           竖线和「对话模型」随项目状态横移；
                                        ② 槽位常驻——项目列表回来前还没有状态，如果这时不占位，
                                           数据到达的瞬间整条工具条会突然变长（进入页面时的那下跳动）。
                                           54px 兜住 3 字（约 52px），短文案居中 */}
                                    <span className="inline-flex w-[54px] shrink-0 items-center justify-center">
                                        {activeStatusMeta && (
                                            <Tag color={activeStatusMeta.color} className="!mr-0 min-w-[54px] text-center">
                                                {activeStatusMeta.text}
                                            </Tag>
                                        )}
                                    </span>
                                </div>
                                {/* 问答链路切换：只有该项目已构建结构化数据本体时出现，
                                    没构建时这块完全不渲染，文档问答保持原样 */}
                                {structuredStatus?.ready && (
                                    <>
                                        <span className="mx-1 h-4 w-px shrink-0 bg-[#E4EBF7]" aria-hidden />
                                        <div className="flex shrink-0 items-center gap-1.5 whitespace-nowrap px-1">
                                            <span className="shrink-0 text-[13px] font-semibold text-[#3D4B66]">问答链路</span>
                                            <Segmented
                                                size="small"
                                                value={structMode ? 'structured' : 'document'}
                                                onChange={v => {
                                                    structModeTouchedRef.current = true;
                                                    setStructMode(v === 'structured');
                                                }}
                                                options={[
                                                    { label: '数据本体', value: 'structured' },
                                                    { label: '文档知识库', value: 'document' },
                                                ]}
                                            />
                                        </div>
                                    </>
                                )}
                                <span className="mx-1 h-4 w-px shrink-0 bg-[#E4EBF7]" aria-hidden />
                                <div className="flex min-w-0 items-center gap-1.5 px-1">
                                    {ops && <ProjectOverview key={projectId} id={projectId ?? null} />}
                                    {!ops && !structMode && <span className="shrink-0 rounded-full bg-[#eaf1ff] px-2 py-1 text-xs font-medium text-[#315dcc]">本体智能体</span>}
                                    <span className="shrink-0 text-[13px] font-semibold text-[#3D4B66]">对话模型</span>
                                    <Select
                                        value={modelId ?? undefined}
                                        onChange={v => setModelId(v)}
                                        placeholder="跟随默认模型"
                                        allowClear
                                        onClear={() => setModelId(null)}
                                        style={{ width: 240, minWidth: 0 }}
                                        options={models.map(m => ({
                                            value: m.id,
                                            label: `${m.name}${m.is_default ? ' · 默认' : ''}`,
                                        }))}
                                        notFoundContent={<span className="text-xs text-[#66738F]">暂无可用模型，请在管理后台「模型配置」添加</span>}
                                    />
                                </div>
                            </div>
                        </div>
                    </div>

                    {/* 消息区 */}
                    <div
                        ref={listRef}
                        onScroll={updateEdgeFade}
                        style={{ WebkitMaskImage: edgeMask, maskImage: edgeMask }}
                        className="flex-1 overflow-auto px-6 pb-2 [overflow-anchor:none] [scrollbar-gutter:stable_both-edges]"
                    >
                        {ops && turns.length === 0 && <OpsHome name={activeProjectName} choose={q=>{
                            setQuestion(q);
                            requestAnimationFrame(()=>inputRef.current?.focus());
                        }}/>}
                        {!ops && turns.length === 0 && (
                            <div className="flex h-full flex-col items-center justify-center px-6 text-center">
                                <div className="w-14 h-14 rounded-2xl flex items-center justify-center mb-3"
                                  style={{ background: 'linear-gradient(135deg, #5B8DEF, #8B5CF6)' }}>
                                    <BrandMark size={32} strokeWidth={3.5} />
                                </div>
                                <p className="tk-mono text-[10px] tracking-[0.24em] text-[#9AA6BF]">ONTOLOGY Q&amp;A</p>
                                <h3 className="mt-2 text-[17px] font-semibold text-[#0F172A]">基于本体知识图谱的检索问答</h3>
                                {/* 上下文行：告诉用户这次问答落在哪个图谱上，引用还能溯源到原文。
                                    项目名超过 20 字在 welcomeProjectName 里已经截断，句长可控 */}
                                <p className="mt-1.5 text-[12.5px] leading-5 text-[#66738F]">
                                    {activeProjectName
                                        ? <>将从 <span className="font-medium text-[#2F62D8]">《{welcomeProjectName}》</span> 的本体图谱中检索答案，引用可溯源到原文</>
                                        : '选择一个项目后即可开始提问'}
                                </p>

                                {/* 没项目时：一条能直接操作的提示，替代原来那行不起眼的黄字 */}
                                {!projectsLoading && projectId == null && (
                                    <div className="mt-4 flex items-center gap-2 rounded-xl border border-[rgba(240,178,122,0.45)] bg-[rgba(240,178,122,0.10)] px-3 py-2 text-[12px] text-[#8A5A12]">
                                        <ExclamationCircleOutlined className="shrink-0 text-[13px] text-[#C98A2E]" />
                                        <span>还没有可用项目，请先在「我的项目」创建并完成建模</span>
                                        <Button
                                            type="link" size="small"
                                            className="!h-auto !px-1 !text-[12px] !text-[#2A57C6]"
                                            onClick={() => navigate('/my-projects')}
                                        >
                                            去我的项目
                                        </Button>
                                    </div>
                                )}

                                {/* 示例问题：空状态下唯一能一键开始的动作，做成竖排卡片，
                                    比原来三个长短不一的灰胶囊更容易点中；
                                    底色跟表单字段统一成浅冷蓝，不再用半透明白 */}
                                <div className="mt-5 w-full max-w-lg text-left">
                                    <div className="mb-2 flex items-center gap-1.5 text-[12px] text-[#8A94AB]">
                                        <BulbOutlined className="text-[#5B8DEF]" />
                                        <span>试试这样问</span>
                                    </div>
                                    <div className="space-y-1.5">
                                        {SAMPLE_QUESTIONS.map(q => {
                                            const disabled = projectId == null;
                                            return (
                                                <button
                                                    key={q}
                                                    type="button"
                                                    disabled={disabled}
                                                    onClick={() => {
                                                        setQuestion(q);
                                                        requestAnimationFrame(() => inputRef.current?.focus());
                                                    }}
                                                    className="qa-sample-btn group flex w-full items-center justify-between gap-3 rounded-xl border px-3 py-2 text-left text-[12.5px] transition-colors"
                                                >
                                                    <span className="truncate">{q}</span>
                                                    <ArrowRightOutlined
                                                        className={`shrink-0 text-[10px] ${
                                                            disabled
                                                                ? 'opacity-40'
                                                                : 'text-[#9DB4D8] transition-all duration-200 group-hover:translate-x-0.5 group-hover:text-[#5B8DEF]'
                                                        }`}
                                                    />
                                                </button>
                                            );
                                        })}
                                    </div>
                                </div>
                            </div>
                        )}
                        <div className="max-w-3xl mx-auto">
                            {turns.map((turn, i) => {
                                const meta = turn.done;
                                // Keep all tool results addressable by their original reference numbers.
                                // An exploratory neighborhood is not necessarily part of the final answer.
                                const cited = new Set(Array.from((turn.answer || '').matchAll(/\[(\d+)\]/g), m => Number(m[1])));
                                const citedSources = turn.sources.filter((_, index) => cited.has(index + 1));
                                const scopeDocument = citedSources.some(s => s.ref_type === 'entity_evidence');
                                const displayed = scopeDocument ? citedSources : turn.sources;
                                const entityChips = collectEntityChips(displayed);
                                const breakdown = sourceBreakdown(turn.sources);
                                const currentStep = turn.trace?.[turn.trace.length - 1];
                                const report = turn.sources[0]?.verified_claims?.report;
                                const mapOpen = turn.mapOpen ?? (i === turns.length - 1 && !ops);
                                const mapCount = turn.sources.reduce((n, s) => n + (s.topology?.routes?.length ?? 0), 0);
                                const preview = displayed.find(s => s.ref_type === 'graph_edge' && s.object_count && s.subject);
                                return (
                                <div key={i} className="pt-4">
                                    {/* 提问气泡：品牌淡蓝底 + 深墨字。原来是品牌渐变 + 发光投影——
                                        整页一直在往下压，只有这里还在喊；多轮之后右侧是一屏蓝块，
                                        反而把真正要读的「回答」压成了背景。
                                        2026-11-19 再收一档：平涂切成同族渐变 + 上内高光，
                                        和回答卡同一套「有厚度」的材质语法；右上角收一个小圆角当气泡折角，
                                        一眼能分出「我问的」和「它答的」 */}
                                    <div className="flex justify-end mb-4">
                                        <div
                                            className="max-w-[85%] rounded-2xl rounded-tr-[6px] px-3.5 py-2 text-[14px] leading-[1.7] whitespace-pre-wrap text-[#1F2A44]"
                                            style={{
                                                background: 'linear-gradient(180deg, rgba(91,141,239,0.15) 0%, rgba(91,141,239,0.10) 100%)',
                                                border: '1px solid rgba(91,141,239,0.22)',
                                                boxShadow: 'inset 0 1px 0 rgba(255,255,255,0.55)',
                                            }}
                                        >
                                            {turn.question}
                                        </div>
                                    </div>
                                    <div>
                                        {turn.error ? (
                                            <div
                                                className="rounded-xl border border-[#F2C6CE] px-3.5 py-2.5 text-sm text-[#B42318]"
                                                style={{ background: '#FDF2F4' }}
                                            >
                                                问答失败：{turn.error}
                                            </div>
                                        ) : (
                                            <div className="qa-answer overflow-hidden rounded-2xl">
                                                <div className={`flex flex-col px-4 pt-3 ${turn.streaming ? '' : 'pb-3'}`}>
                                                    {/* 检索过程先行：提问后立即逐步展示"怎么查"（流式期间最后一步进行中），
                                                        答案在过程之下出现，溯源收尾——"一步步处理 → 得到结果 → 溯源" */}
                                                    {(turn.trace?.length || meta?.retrieval_trace?.length) ? (
                                                        <RetrievalTraceCard
                                                            trace={(turn.trace?.length ? turn.trace : meta?.retrieval_trace) as QaTraceStep[]}
                                                            onCite={n => handleCite(i, n)}
                                                            streaming={turn.streaming && !turn.answer}
                                                        />
                                                    ) : null}
                                                    <div className={turn.answer
                                                        ? `${(turn.trace?.length || meta?.retrieval_trace?.length) ? 'mt-3 ' : ''}pb-3 leading-7 text-slate-900`
                                                        : ''}>
                                                        {turn.historicalSnapshot && (
                                                            <div className="mb-2 rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900">
                                                                {turn.historicalSnapshot.saved?.startsWith('snap-')
                                                                    ? '此回答生成后图谱已更新。'
                                                                    : '旧版回答未保存可比对的图谱版本。'}
                                                                如需当前结论，请重新提问。
                                                            </div>
                                                        )}
                                                        {meta?.quality === 'fallback' && meta.result?.status !== 'unavailable' && <div className="mb-2 rounded-md bg-amber-50 px-3 py-2 text-xs text-amber-900">
                                                            证据摘要 · 请结合原始引用查看。
                                                        </div>}
                                                        {meta?.result && meta.result.status !== 'ok' && (
                                                            <div className={`mb-2 rounded-md px-3 py-2 text-xs ${meta.result.status === 'partial' ? 'bg-amber-50 text-amber-900' : 'bg-slate-50 text-slate-700'}`}>
                                                                {meta.result.status === 'partial'
                                                                    ? report ? report.limits.join('，') || '报告范围见下方明细。' : turn.sources.some(s => s.verified_claims?.incomplete_scan) ? '仅统计了部分路径，当前计数为下界，无法确定全局排名。' : turn.sources.some(s => s.verified_claims?.operation === 'aggregate') ? '部分分组或成员未完整展示。' : turn.sources.some(s => s.verified_claims?.operation === 'type_derivation') ? '仅展示部分类型推导示例，示例数不代表实例总数。' : (meta.result.total ?? 0) > (meta.result.targets?.length ?? 0) ? `已展示 ${meta.result.targets?.length ?? 0} 项，共 ${meta.result.total} 项。` : '本次检索仅覆盖部分证据，请结合引用查看已核实的范围。'
                                                                    : meta.result.status === 'ambiguous'
                                                                        ? '对象存在多个候选，当前回答仅基于可确认范围；请补充作用域或选择具体对象后重试。'
                                                                        : meta.result.status === 'object_not_found'
                                                                            ? '未在当前授权图谱中定位到所问对象，未猜测或引用其他项目内容。'
                                                                            : meta.result.status === 'no_match_in_scope'
                                                                                ? '已在当前范围内完成检索，未找到符合条件的匹配。'
                                                                                : meta.result.status === 'unavailable'
                                                                                    ? `${(turn.trace?.[0] ?? meta.retrieval_trace?.[0])?.diagnostics?.reason || '本轮未生成完整答案'}。${turn.sources.length ? '以下为已取得的证据。' : ''}`
                                                                                    : meta.result.status === 'forbidden'
                                                                                        ? '无该范围访问权限。'
                                                                                        : `结果状态：${meta.result.status}`}
                                                            </div>
                                                        )}
                                                        {!!meta?.result?.inferences?.length && (
                                                            <div className="mb-2 rounded-md border border-indigo-200 bg-indigo-50/70 px-3 py-2 text-xs text-indigo-900">
                                                                <div className="mb-1 font-medium">规则推导（非原始事实）</div>
                                                                {meta.result.inferences.map((inf, ii) => (
                                                                    <div key={ii} className="leading-5">
                                                                        {inf.rule || (inf.rule_id != null ? `规则 #${inf.rule_id}` : '本体推导')}
                                                                        {inf.conclusion?.predicate ? ` → ${inf.conclusion.predicate}` : ''}
                                                                        {inf.conclusion?.src || inf.conclusion?.dst
                                                                            ? `：${inf.conclusion.src || ''} → ${inf.conclusion.dst || ''}` : ''}
                                                                        {inf.premise_ids?.length ? `（前提 ${inf.premise_ids.length} 条）` : ''}
                                                                    </div>
                                                                ))}
                                                            </div>
                                                        )}
                                                        {turn.structured ? (
                                                            <StructuredAnswerCard data={turn.structured} contract={turn.done?.result} />
                                                        ) : turn.structuredProgress ? (
                                                            /* 结构化链路还在跑：把已完成的步骤和耗时摆出来，
                                                               否则一次 30 秒只有一个转圈，看着像卡死 */
                                                            <StructuredWait
                                                                steps={turn.structuredProgress.steps}
                                                                elapsedMs={turn.structuredProgress.elapsedMs}
                                                            />
                                                        ) : (
                                                            <>
                                                                {ops && turn.answer && <div className="mb-2 mt-2 flex items-center gap-2 text-sm font-semibold text-[#135269]">
                                                                    <span className="h-4 w-1 rounded bg-teal-500" />分析结论
                                                                    <span className="text-xs font-normal text-slate-500">{turn.sources.length} 条依据</span></div>}
                                                                {turn.answer && (
                                                                    <MarkdownAnswer
                                                                        content={ops && mapCount > 0 ? turn.answer.replace(/```mermaid[\s\S]*?```/gi, '').trim() || '关联链路见下方拓扑图。' : turn.answer}
                                                                        sourceCount={turn.sources.length}
                                                                        onCite={n => handleCite(i, n)}
                                                                    />
                                                                )}
                                                                {!turn.streaming && turn.sources[0]?.verified_claims?.inventory &&
                                                                    <RecordInventory data={turn.sources[0].verified_claims.inventory} />}
                                                                {ops && !turn.streaming && mapCount > 0 && <OpsEvidence answer={turn.answer || ""} sources={turn.sources} cite={n=>handleCite(i,n)} />}
                                                                {!turn.streaming && <AggregateDetails sources={turn.sources} onCite={n => handleCite(i, n)} />}
                                                                {!turn.streaming && !turn.answer && (
                                                                    <div className="text-sm text-[#8A94AB]">（模型未返回内容）</div>
                                                                )}
                                                            </>
                                                        )}
                                                    </div>
                                                    {/* 涉及实体（参考 qOntology 答案卡）：来自图谱引用的确定性实体清单，
                                                        点击展开引用并定位到第一条相关证据；不新增跳转入口 */}
                                                    {!turn.streaming && entityChips.length > 0 && (
                                                        <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
                                                            <span className="mr-0.5 text-[11.5px] text-[#8A94AB]">涉及实体</span>
                                                            {entityChips.map((label) => (
                                                                <button
                                                                    key={label}
                                                                    type="button"
                                                                    onClick={() => handleEntityChip(i, label)}
                                                                    className="rounded-full border border-[rgba(91,141,239,0.22)] bg-[rgba(255,255,255,0.72)] px-2 py-[2px] text-[11.5px] leading-[1.6] text-[#3B4A63] transition-colors hover:border-[rgba(91,141,239,0.5)] hover:bg-[rgba(91,141,239,0.08)] hover:text-[#2F62D8]"
                                                                >
                                                                    {label}
                                                                </button>
                                                            ))}
                                                        </div>
                                                    )}
                                                </div>
                                                {/* 生成状态单独一行、放在正文容器之外（2026-11-19 用户反馈）：
                                                    正文再怎么一坨坨往外冒，也只会把它往下顶，不会和它叠在一起。
                                                    间距按旧版口径给——有正文时 pt-2.5（等同原来的 mt-2.5），
                                                    行下一律 pb-3，和正文容器的 py-3 收在同一个位置，
                                                    不会像绝对定位那版在卡片底部多垫一截空白 */}
                                                {turn.streaming && (
                                                    <div
                                                        role="status"
                                                        aria-live="polite"
                                                        className={`flex flex-wrap items-center gap-2 px-4 pb-3 text-xs text-[#64748B] ${turn.answer ? 'pt-2.5' : ''}`}
                                                    >
                                                        <LoadingOutlined className="text-[#5B8DEF]" />
                                                        <span>{turn.answer ? '正在生成…' : (currentStep?.state === 'running' ? currentStep.stage + '…' : turn.trace?.length ? '正在综合检索结果…' : '正在检索本体图谱…')}</span>
                                                        {turn.startedAt && <AgentClock startedAt={turn.startedAt} trace={turn.trace} />}
                                                    </div>
                                                )}
                                                {/* 元信息收进卡片底部：模型 / 延迟是这条回答自身的属性，
                                                    不该浮在卡外和下面的溯源区抢位置。
                                                    置信度胶囊已去掉：一个百分数看完就过，
                                                    却和耗时并列在同一行，白占一格的注意力 */}
                                                {(meta || turn.stopped) && (
                                                    <div className="flex flex-wrap items-center justify-end gap-x-2.5 gap-y-1 border-t border-[rgba(91,141,239,0.10)] px-4 py-2 text-[11px] text-[#A3ADC2]">
                                                        {turn.stopped && <span className="mr-auto">已停止生成</span>}
                                                        {meta?.model && <span className="tk-mono">{meta.model}</span>}
                                                        {meta && <span className="tk-mono">{meta.latency_ms}ms</span>}
                                                    </div>
                                                )}
                                            </div>
                                        )}
                                        {projectId && report && !turn.streaming && <InferenceReport key={turn.id}
                                            projectId={projectId} initial={report} historical={!!turn.historicalSnapshot}
                                            onQuery={value => { setQuestion(value); inputRef.current?.focus(); }} />}
                                        {mapCount > 0 && !turn.streaming && (
                                            <details id={'qa-map-' + turn.id} className="mt-3 rounded-xl border border-blue-100 bg-[#f5f8ff] p-3"
                                                open={mapOpen}
                                                onToggle={event => {
                                                    const open = event.currentTarget.open;
                                                    if (open !== mapOpen) setTurns(prev => prev.map(t => t.id === turn.id ? { ...t, mapOpen: open } : t));
                                                }}>
                                                <summary className="cursor-pointer text-xs font-medium text-[#2A57C6]">
                                                    关联拓扑 · {mapCount} 条路线
                                                </summary>
                                                {mapOpen && <ConnectionMaps sources={turn.sources}
                                                    focusRef={highlightSource?.turn === i ? highlightSource.n : undefined}
                                                    focusNode={nodeFocus?.turn === i ? nodeFocus.name : undefined}
                                                    onLocateSource={ref => handleCite(i, ref)}
                                                    onQuery={value => {
                                                        setQuestion(value);
                                                        requestAnimationFrame(() => inputRef.current?.focus());
                                                    }} />}
                                            </details>
                                        )}
                                        {turn.sources.length > 0 && (
                                            /* 溯源证据区：把「引用」和「答案正文」分成两层。
                                               2026-11-19 两次收敛：①底面和「检索过程」统一；②压深一档到 #EDF3FE
                                               （表单控件 --field-bg 同一族），并补一条顶部内高光——
                                               原来 #F4F8FE 和回答卡底部几乎同色，这层读起来像卡片拖出来的尾巴，
                                               现在它是卡片里一块压下去的凹槽，引用行浮在里面 */
                                            <div className="mt-4 rounded-xl border border-[rgba(91,141,239,0.16)] bg-[#EDF3FE] p-2.5 shadow-[inset_0_1px_0_rgba(255,255,255,0.7)]">
                                                {/* 整行都是点击区（2026-11-25）：与上面「检索过程」卡的收起/展开统一，
                                                    原来这一排只有右侧小按钮可点，两个折叠区的触发范围不一致；
                                                    行内没有其它可交互元素，整行触发也更好点中 */}
                                                <button
                                                    type="button"
                                                    aria-expanded={turn.sourcesOpen}
                                                    onClick={() => toggleSourcesSection(i)}
                                                    className="group flex w-full items-center gap-2 rounded-[7px] text-left text-[11.5px] text-[#66738F] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[rgba(91,141,239,0.35)]"
                                                >
                                                    <span className="tk-mark" aria-hidden />
                                                    <span className="font-medium text-[#3B4A63]">溯源引用</span>
                                                    <span className="tk-mono text-[10.5px] text-[#8A94AB]">
                                                        {scopeDocument ? `${citedSources.length} 条引用 · ${turn.sources.length} 条检索证据` : `${turn.sources.length} 条引用`}
                                                    </span>
                                                    {breakdown.length > 0 && (
                                                        /* 构成条（参考 qOntology「已引用 N 条本体来源」）：
                                                           让用户先看到证据的组成，再决定要不要展开 */
                                                        <span className="hidden text-[10.5px] text-[#8A94AB] sm:inline">
                                                            · {breakdown.map((b) => `${b.label} ${b.count}`).join(' / ')}
                                                        </span>
                                                    )}
                                                    {/* 引用区只有两态：整块折叠 / 整块展开（展开即全部卡片全文）；
                                                        点正文 [n] 会展开引用区并滚到对应证据 */}
                                                    <span className="ml-auto -mr-1 flex items-center gap-1 rounded-[7px] px-1.5 py-0.5 text-[11px] text-[#2A57C6] transition-colors group-hover:bg-[rgba(91,141,239,0.12)] group-hover:text-[#1F47A8]">
                                                        {turn.sourcesOpen ? <UpOutlined /> : <DownOutlined />}
                                                        <span>{turn.sourcesOpen ? '收起引用' : '展开引用'}</span>
                                                    </span>
                                                </button>
                                                {!turn.sourcesOpen && preview && (
                                                    <div className="mt-2 flex w-full items-center gap-2 rounded-lg bg-white/75 px-3 py-2 text-xs text-[#234679]">
                                                        <span className="shrink-0 text-[10.5px] text-[#8A94AB]">摘要</span>
                                                        <span className="min-w-0 truncate">{preview.subject} · {preview.predicate === '共享资源候选' ? '资源匹配' : preview.predicate} · {preview.object_count} {preview.predicate === '共享资源候选' ? '组' : preview.object || (preview.quote.includes('个主体：') ? '个主体' : '个对象')}</span>
                                                    </div>
                                                )}
                                                {turn.sourcesOpen && (
                                                <div className="mt-3 space-y-3 rounded-xl bg-slate-50 p-2">
                                                    {turn.sources.map((s, k) => (
                                                        <div key={k} id={`qa-source-${i}-${k}`}>
                                                            <SourceCard
                                                                index={k}
                                                                source={s}
                                                                projectId={projectId ?? undefined}
                                                                highlighted={highlightSource?.turn === i && highlightSource.n === k + 1}
                                                                onLocateNode={(name) => {
                                                                    setNodeFocus({ turn: i, name });
                                                                    setTurns(prev => prev.map(t => t.id === turn.id ? { ...t, mapOpen: true } : t));
                                                                    document.getElementById('qa-map-' + turn.id)?.scrollIntoView({ behavior: 'smooth', block: 'center' });
                                                                }}
                                                            />
                                                        </div>
                                                    ))}
                                                </div>
                                                )}
                                            </div>
                                        )}
                                    </div>
                                </div>
                                );
                            })}
                        </div>
                    </div>

                    {/* 打开历史会话的加载态（2026-11-19）：只在慢请求时出现，
                        不遮整页、也不换掉旧对话——数据回来后由下面的列表整体替换 */}
                    {convOpening && (
                        <div className="pointer-events-none absolute inset-0 z-[5] flex items-center justify-center">
                            <div className="flex items-center gap-2 rounded-full border border-[rgba(91,141,239,0.22)] bg-[rgba(251,253,255,0.94)] px-3 py-1.5 text-[12px] text-[#52607A] shadow-[0_10px_26px_-18px_rgba(15,23,42,0.5)] backdrop-blur">
                                <LoadingOutlined className="text-[#5B8DEF]" />
                                正在载入对话…
                            </div>
                        </div>
                    )}

                    {/* 输入区：一体化 composer（玻璃底 + 细描边 + 柔光；聚焦转品牌蓝；
                        等待输入时外圈有缓慢旋转的高光，参考 aiBank demo） */}
                    <div className="shrink-0 px-6 pt-3 pb-4">
                        <div className="relative max-w-3xl mx-auto">
                            {/* 回到最新：只有「有内容」且「视图没贴底」时才出现，
                                浮在输入框正上方居中，和 composer 共用同一条 768px 轴 */}
                            {turns.length > 0 && edgeFade.bottom && (
                                <div className="pointer-events-none absolute bottom-[calc(100%+10px)] left-1/2 z-[2] -translate-x-1/2">
                                    <Tip text="回到最新">
                                        <button
                                            type="button"
                                            onClick={jumpToLatest}
                                            aria-label="回到最新消息"
                                            className="qa-return-btn qa-return-in pointer-events-auto"
                                        >
                                            <ArrowDownOutlined />
                                        </button>
                                    </Tip>
                                </div>
                            )}
                            <div className={`qa-composer relative rounded-2xl border border-[#D7E3F3] px-3.5 pt-3 pb-2.5 transition-[border-color,box-shadow] duration-200 focus-within:border-[#5B8DEF] focus-within:shadow-[0_16px_38px_-18px_rgba(91,141,239,0.42)] ${!busy && projectId != null ? 'qa-composer--awaiting' : ''}`}>
                                <Input.TextArea
                                    ref={inputRef}
                                    autoFocus
                                    value={question}
                                    onChange={e => setQuestion(e.target.value)}
                                    placeholder={projectId == null ? '请先选择一个项目…' : ops ? '输入系统、设备或 IP，查询承载关系或依赖路径…' : '向本体知识图谱提问…'}
                                    variant="borderless"
                                    autoSize={{ minRows: 2, maxRows: 6 }}
                                    disabled={busy}
                                    className="!p-0 !text-[15px] !leading-7 resize-none"
                                    onPressEnter={e => {
                                        // 中文输入法确认候选词的 Enter 也会走 keydown，不能当发送
                                        if (e.nativeEvent.isComposing) return;
                                        if (!e.shiftKey) {
                                            e.preventDefault();
                                            if (canSend) send();
                                        }
                                    }}
                                />
                                <div className="mt-2 flex items-center justify-between gap-3">
                                    <span className="flex items-center gap-1.5 text-[11px] text-[#A3ADC2] select-none">
                                        <FileSearchOutlined className="text-[#8A94AB]" />
                                        Enter 发送 · Shift + Enter 换行
                                    </span>
                                    {busy ? (
                                        <Button icon={<StopOutlined />} onClick={stop} className="tk-warn-soft-btn">
                                            停止
                                        </Button>
                                    ) : (
                                        // 纸飞机图标 + 下方 Enter 发送说明已经够用，不再叠悬停提示
                                        <button
                                            type="button"
                                            aria-label="发送"
                                            onClick={send}
                                            disabled={!canSend}
                                            className="qa-send-btn"
                                        >
                                            <SendOutlined />
                                        </button>
                                    )}
                                </div>
                            </div>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    );
}
