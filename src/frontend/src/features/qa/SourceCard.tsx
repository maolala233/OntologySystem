// src/features/qa/SourceCard.tsx - 问答溯源引用卡（问答页 /qa 使用）
// evidence 原句 + char 定位 + 文档预签名链接；highlighted 用于正文 [n] 角标点击定位。
// 引用正文统一走 markdown 渲染（2026-11-19）：解析器把 docx/pptx 的表格拍成了
// 「a | b | c」的行，chunk 里没有分隔行，直接渲染只会得到一堆纯文本段落。
// toCitationMarkdown 先把这些行块还原成 GFM 表格、把单个换行转成硬换行，
// 再交给 MarkdownAnswer——表格就是表格，条款就是一行一条。
// 图节点清单引用另走一套：摘要行 + 实例列表，比原样堆实例名好读。
// 视觉层同样统一到站内冷调：类型标记只留品牌蓝（检索证据）/ 品牌紫（推演结论）两支，
// 序号与相似度用等宽冷灰。
// 底色（2026-11-19 二次收敛）：原先每条都是一张白卡，5~6 条叠在冷蓝面板上，
// 白块把面板本身压没了，页面上还平白多出五六个"卡片边界"。现在卡片透明，
// 靠面板自己的冷蓝底 + 行间发丝线分区，hover 才浮出一层品牌淡底，
// 定位高亮用左侧品牌竖条 —— 同一张面板里的条目，不再各自是一块纸。
// 2026-11-23：整块引用只保留「全部展开 / 全部折叠」两态，卡片不再单独折叠。
// 展开即全文，长内容在卡内 360px 滚动区里滚；不再有「展开全文 / 查看完整清单」。
import { Button, message } from 'antd';
import { FileTextOutlined } from '@ant-design/icons';
import type { QaSource } from '../../api/qa';
import RelationEvidence, { relationList } from './RelationEvidence';
import PathEvidence from './PathEvidence';
import { ontologyCitationView, toCitationMarkdown } from './quoteText';
import MarkdownAnswer from './MarkdownAnswer';
import Tip from '../../shared/Tip';
import { documentsApi } from '../../api/documents';

export const REF_TYPE_LABEL: Record<string, string> = {
    vector_chunk: '向量切片',
    graph_edge: '图关系',
    graph_node: '图节点',
    entity_evidence: '本体节点对应的原文',
    tool_query: '工具查询',
    keyword_chunk: '关键词切片',
    inference: '语义推理',
    axiom: '本体公理',
};

/** 业务分层（2026-12-02，参考 qOntology 答案卡的「本体 / 规则」标签）：
 *  技术 ref_type 翻译成人话，卡片头只露这一层；原始通道名挂 tooltip。 */
export const EVIDENCE_KIND_LABEL: Record<string, string> = {
    fact: '本体事实',
    rule: '业务规则',
    inference: '语义推理',
    document: '文档证据',
    tool: '图谱查询',
};

const KIND_BY_REF: Record<string, string> = {
    graph_edge: 'fact',
    graph_node: 'fact',
    axiom: 'rule',
    inference: 'inference',
    tool_query: 'tool',
    vector_chunk: 'document',
    keyword_chunk: 'document',
};

/** 推演类引用（不是检索命中，而是规则/公理推出来的）用品牌紫，其余用品牌蓝 */
const REF_TYPE_TONE: Record<string, 'brand' | 'violet'> = {
    vector_chunk: 'brand',
    keyword_chunk: 'brand',
    graph_edge: 'brand',
    graph_node: 'brand',
    tool_query: 'brand',
    inference: 'violet',
    axiom: 'violet',
};

/** 内部层次谓词翻成人话；instance_of 自指（"X 属于类 X"）没有信息量，直接不显示标题 */
const HIERARCHY_PREDICATE: Record<string, string> = {
    instance_of: '属于类',
    subclass_of: '父类为',
};

/** 关系事实的结构化标题（实体 —关系→ 实体/共 N 个对象）；无三元组返回空 */
export function tripleTitle(source: QaSource): { subject: string; predicate: string; tail: string; plain?: boolean } | null {
    const subject = (source.subject || '').trim();
    const predicate = (source.predicate || '').trim();
    if (!subject || !predicate) return null;
    const tail = source.object_count
        ? `共 ${source.object_count} 个${source.object ? source.object : '对象'}`
        : (source.object || '').trim();
    if (!tail) return null;
    const hierarchy = HIERARCHY_PREDICATE[predicate];
    if (hierarchy) {
        if (subject === tail) return null;  // instance_of 自指：标题没有增量信息
        // 聚合的“类下有哪些数据”：别写成「AB能力 属于类 共 6 个主体」
        if (source.object_count && predicate === 'instance_of') {
            return { subject, predicate: '下登记了', tail: `${source.object_count} 条数据`, plain: true };
        }
        return { subject, predicate: hierarchy, tail, plain: true };
    }
    if (source.object_count) {
        // 聚合关系事实：把「—[谓词]→ 共 N 个」翻成业务语序
        return { subject, predicate: predicate || '关联到',
                 tail: `${source.object_count} 个${source.object || '对象'}` };
    }
    return { subject, predicate, tail };
}

// Only interpret the layout of a quoted section. Text, links and images in
// an uploaded file remain inert, including bracketed numbers in a table.
function SectionQuote({quote}: {quote: string}) {
    const blocks: string[][] = [];
    for (const line of quote.split('\n')) {
        const table = /^\|.*\|$/.test(line);
        const previous = blocks[blocks.length - 1];
        if (table && previous && /^\|.*\|$/.test(previous[0])) previous.push(line);
        else blocks.push([line]);
    }
    return <blockquote className="mt-1 max-h-72 overflow-auto border-l-2 border-[#c6dafa] pl-2 [overflow-wrap:anywhere]">
        {blocks.map((lines, i) => {
            const line = lines[0];
            if (/^#{1,6}\s+/.test(line)) return <strong key={i} className="block">{line.replace(/^#{1,6}\s+/, '')}</strong>;
            if (!/^\|.*\|$/.test(line)) return <p key={i} className="whitespace-pre-wrap">{line}</p>;
            return <table key={i} className="my-1 w-full border-collapse text-left text-xs leading-5">
                <tbody>{lines.map((row, j) => <tr key={j} className="odd:bg-[#f4f8ff]">
                    {row.slice(1, -1).split('|').map((value, k) =>
                        <td key={k} className="min-w-16 border border-[#d8e4fb] px-2 py-1 align-top">{value.trim()}</td>)}
                </tr>)}</tbody>
            </table>;
        })}
    </blockquote>;
}

export default function SourceCard({ index, source, highlighted, projectId, onLocateNode }: {
    index: number;
    source: QaSource;
    highlighted?: boolean;
    projectId?: number;
    onLocateNode?: (name: string) => void;
}) {
    const openDetail = async () => {
        if (source.available === false) return;
        const did = source.source_document_id;
        if (projectId != null && typeof did === 'number') {
            try {
                await documentsApi.download(projectId, did, source.doc_name || source.doc_file);
            } catch {
                message.error('原文下载失败：文档已删除或当前无下载权限');
            }
        } else if (source.doc_url) {
            window.open(source.doc_url, '_blank');
        }
    };

    // 本体类引用（图谱清单/确定性查询）走「标题 + markdown 列表」，
    // 不再把 query_facts 参数、长串实例分布直接糊给用户
    const isOntologyStructured = source.ref_type === 'graph_node' || source.ref_type === 'tool_query';
    const ontologyView = isOntologyStructured ? ontologyCitationView(source.quote, source.ref_type) : null;
    const shared = source.predicate === '共享资源候选';
    const pathView = shared || !!source.path_details?.length;
    const list = pathView ? undefined : relationList(source);
    const excerpt = source.ref_type === 'entity_evidence';
    const md = list || pathView || ontologyView || excerpt ? '' : toCitationMarkdown(source.quote);

    // 每条证据独立成卡：白底 + 细描边 + 轻间距，1/2/3 条在视觉上能分开；
    // 高亮仍用左侧品牌竖条 + 淡蓝底，不改变卡片尺寸。
    const cardCls = highlighted
        ? 'border-[#5B8DEF] bg-[rgba(91,141,239,0.08)] shadow-[inset_2px_0_0_0_#5B8DEF]'
        : 'border-[rgba(91,141,239,0.16)] bg-white/85 shadow-[0_1px_2px_rgba(37,73,128,0.03)] hover:border-[rgba(91,141,239,0.28)] hover:bg-white';
    const toneCls = REF_TYPE_TONE[source.ref_type] === 'violet' ? 'tk-chip tk-chip--violet' : 'tk-chip';
    const kind = source.evidence_kind || KIND_BY_REF[source.ref_type] || '';
    const kindLabel = source.predicate === '直接关系核对' ? '图谱核对' : shared ? "资源匹配" : EVIDENCE_KIND_LABEL[kind] || REF_TYPE_LABEL[source.ref_type] || source.ref_type;
    const triple = list || pathView ? null : tripleTitle(source);

    return (
        <div className={`rounded-[10px] border px-3 py-2.5 text-[12px] transition-colors ${cardCls}`}>
            <div className="mb-1 flex flex-wrap items-center gap-1.5">
                <span className="tk-mono inline-flex items-center rounded-[5px] bg-[#eef4ff] px-1.5 py-[1px] text-[11px] font-semibold text-[#2f5fb3]">[{index + 1}]</span>
                <Tip text={`检索通道：${REF_TYPE_LABEL[source.ref_type] ?? source.ref_type}`}>
                    <span className={toneCls}>{kindLabel}</span>
                </Tip>
                {/* 文件名直接可见，不再挂同文悬停提示（2026-11-25）：
                    气泡内容和这行文字完全一样，只是干扰 */}
                <span className="flex min-w-0 items-center gap-1 text-[#3B4A63]">
                    <FileTextOutlined className="shrink-0 text-[#8A94AB]" />
                    <span className="truncate">{source.doc_file || '未知文件'}</span>
                </span>
                {source.ref_type === "vector_chunk" && source.score > 0 && (
                    <Tip text="检索相似度">
                        <span className="tk-mono ml-auto shrink-0 text-[11px] text-[#A3ADC2]">
                            {(source.score * 100).toFixed(0)}%
                        </span>
                    </Tip>
                )}
            </div>
            {triple && (
                /* 结构化标题行（参考 qOntology 证据卡「实体：X / 关系：Y」）：
                   原文引述仍在下文，这里只把三元组一眼讲清 */
                <div className="mb-1 flex flex-wrap items-center gap-x-1 gap-y-0.5 pl-1 text-[12px] leading-[1.7]">
                    <span className="font-medium text-[#3B4A63]">{triple.subject}</span>
                    <span className={triple.plain
                        ? 'text-[11.5px] text-[#5B8DEF]'
                        : 'tk-mono text-[11px] text-[#5B8DEF]'}>
                        {triple.plain ? triple.predicate : `—[${triple.predicate}]→`}
                    </span>
                    <span className="text-[#3B4A63]">{triple.tail}</span>
                </div>
            )}
            {!!source.verified_claims?.premises?.length && (
                <details className="my-2 rounded-lg bg-white/80 px-3 py-2 text-xs text-slate-700">
                    <summary className="cursor-pointer text-indigo-700">推导依据 · {source.verified_claims.premises.length} 条有向关系</summary>
                    {source.verified_claims.premises.map((e, i) => <div key={i} className="mt-2 border-t border-slate-100 pt-2 leading-6">
                        <div>{e.from_label} —{e.predicate}→ {e.to_label}</div>
                        <span className="text-slate-500">{e.file}{e.chunk != null && ' · 切片 ' + e.chunk}</span>
                    </div>)}
                </details>
            )}
            {excerpt ? (
                <section aria-label="节点原文" className="pl-1 leading-6 text-[#334563]">
                    <div className="flex flex-wrap items-center gap-x-2">
                        <strong>{source.verified_claims?.heading || source.subject}</strong>
                        {source.chunk_index != null && <span className="text-[#637696]">切片 {source.chunk_index}</span>}
                        {source.verified_claims?.partial && <span className="text-amber-700">仅核对部分出处</span>}
                    </div>
                    <SectionQuote quote={source.quote} />
                </section>
            ) : list ? <RelationEvidence source={source} list={list} /> : pathView ? <PathEvidence source={source} projectId={projectId} onLocateNode={onLocateNode} /> : ontologyView ? (
                /* 本体结构化引用：标题 + markdown 列表；长列表卡内滚动 */
                <div className="pl-1">
                    {ontologyView.title && (
                        <div className="font-medium leading-[1.7] text-[#3B4A63]">{ontologyView.title}</div>
                    )}
                    {ontologyView.rest && (
                        <div className="mt-0.5 max-h-[360px] overflow-auto pl-1">
                            <MarkdownAnswer content={toCitationMarkdown(ontologyView.rest)}
                                            sourceCount={0} onCite={() => {}} dense citations={false} />
                        </div>
                    )}
                </div>
            ) : (
                md && (
                    /* 引用原文：展开即全文，长内容卡内滚动（关掉 [n] 角标解析——
                       原文里的方括号是正文） */
                    <div className="pl-1">
                        <div className="mb-1 text-[10.5px] font-medium tracking-[0.08em] text-[#93a2b8]">原文片段</div>
                        <div className="max-h-[360px] overflow-auto">
                            <MarkdownAnswer content={md} sourceCount={0} onCite={() => {}} dense citations={false} />
                        </div>
                    </div>
                )
            )}
            {(source.doc_url || source.char_start != null || source.available === false) && (
                <div className="mt-1.5 flex flex-wrap items-center gap-x-3 border-t border-[#eef2f8] pl-1 pt-1.5">
                    {source.available === false ? (
                        <span className="text-[11px] text-[#A3ADC2]">
                            原文不可用（文档已删除或当前无下载权限）
                        </span>
                    ) : (projectId != null && typeof source.source_document_id === 'number') || source.doc_url ? (
                        <Button size="small" type="link" className="!h-auto !px-0 !text-[11px]" onClick={() => void openDetail()}>
                            打开原文
                        </Button>
                    ) : null}
                    {source.char_start != null && (
                        <span className="text-[11px] text-[#A3ADC2]">
                            原文定位：第 <span className="tk-mono">{source.char_start}–{source.char_end ?? source.char_start}</span> 字符
                        </span>
                    )}
                </div>
            )}
        </div>
    );
}
