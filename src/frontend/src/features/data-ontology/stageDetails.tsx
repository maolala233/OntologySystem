import React, { useMemo, useState } from 'react';
import { Drawer, Empty, Input, Tag } from 'antd';
import { ArrowRightOutlined } from '@ant-design/icons';
import type { CompileStage } from '../../api/dataOntology';

/**
 * 构建阶段的「人能读」详情（2026-12-11 重做）。
 *
 * 之前是把后端 details 的键值原样贴出来（`tables: [...]`、`row_counts: {...}`、
 * `methods: declared=98`），一次构建读起来像调试日志。这里按阶段各写一套呈现：
 *
 *   一行小数字（31 张表 · 368 列 · 1,203,345 行）
 *   → 若干条可读条目（表名 / 术语 / 关系 / 指标 / 索引条目）
 *   → 超过 6 条时给「查看全部 N 条」浮窗（带搜索）
 *
 * 后端老数据（只有旧键名）走 fallbackChips()，不会白屏。
 */

export interface StageFact {
    label: string;
    value: string;
}

type Row = { key: string; title: string; hint?: string; tag?: string };

const num = (value: unknown): number => Number(value) || 0;
const fmt = (value: unknown): string => {
    const n = Number(value);
    if (!Number.isFinite(n)) return String(value ?? '—');
    return n.toLocaleString('zh-CN');
};

/** 阶段顶部那行小数字 */
export function stageFacts(name: string, details: Record<string, any> | null | undefined): StageFact[] {
    const d = details || {};
    switch (name) {
        case 'catalog':
            return [
                { label: '数据表', value: `${fmt(d.tables)} 张` },
                { label: '字段', value: `${fmt(d.columns)} 列` },
                ...(d.rows != null ? [{ label: '数据行', value: `${fmt(d.rows)} 行` }] : []),
            ];
        case 'junction':
            return [
                { label: '已检查', value: `${fmt(d.checked)} 张表` },
                { label: '识别到', value: `${fmt(d.found)} 张连接表` },
            ];
        case 'extensions':
            return [{ label: '识别到', value: `${fmt(d.found)} 张扩展表` }];
        case 'terms':
            return [
                { label: '本次新建', value: `${fmt(d.created)} 个术语` },
                { label: '复用已有', value: `${fmt(d.reused)} 个` },
                { label: '属性', value: `${fmt(d.attributes)} 个` },
            ];
        case 'vectors':
            return Object.entries(d.by_kind || {})
                .filter(([, v]) => num(v) > 0)
                .map(([k, v]) => ({ label: KIND_LABEL[k] || k, value: `${fmt(v)} 条` }));
        case 'metric_vectors':
            return Object.entries(d.by_kind || {})
                .filter(([, v]) => num(v) > 0)
                .map(([k, v]) => ({ label: KIND_LABEL[k] || k, value: `${fmt(v)} 条` }));
        case 'families':
            return [
                { label: '术语家族', value: `${fmt(d.found)} 个` },
                { label: '成员', value: `${fmt(d.members)} 个术语` },
            ];
        case 'relationships': {
            const methods = Object.entries(d.by_method || {});
            return [
                { label: '表间关系', value: `${fmt(d.count ?? methods.reduce((s, [, v]) => s + num(v), 0))} 条` },
                ...(d.verified != null ? [{ label: 'Join 验证通过', value: `${fmt(d.verified)} 条` }] : []),
            ];
        }
        case 'default_joins':
            return [{ label: '默认连接', value: `${fmt(d.count)} 条` }];
        case 'unmatched_fk':
            return [{ label: '挂回属性', value: `${fmt(d.found)} 个字段` }];
        case 'metrics': {
            const bySource = Object.entries(d.by_source || {});
            return [
                { label: '本次新建', value: `${fmt(d.created)} 个指标` },
                ...(d.total != null ? [{ label: '累计', value: `${fmt(d.total)} 个` }] : []),
                ...bySource.map(([k, v]) => ({ label: SOURCE_LABEL[k] || k, value: `${fmt(v)} 个` })),
            ];
        }
        case 'bridge_metrics':
        case 'history_metrics':
            return [{ label: '本次新建', value: `${fmt(d.found)} 个指标` }];
        case 'attribute_descriptions':
            return [
                { label: '本次补充', value: `${fmt(d.filled)} 条说明` },
                { label: '已有说明', value: `${fmt(d.existing)} 条` },
            ];
        case 'snapshot':
            return [
                { label: '本体版本', value: `v${fmt(d.version)}` },
                ...(d.terms != null ? [{ label: '术语', value: `${fmt(d.terms)} 个` }] : []),
                ...(d.metrics != null ? [{ label: '指标', value: `${fmt(d.metrics)} 个` }] : []),
            ];
        default:
            return [];
    }
}

const KIND_LABEL: Record<string, string> = {
    Term: '术语',
    ColumnAttribute: '字段',
    TableKey: '主外键',
    Metric: '指标',
};

const SOURCE_LABEL: Record<string, string> = {
    table: '按表生成',
    bridgeTable: '桥表生成',
    history: '历史 SQL 沉淀',
};

const METHOD_LABEL: Record<string, string> = {
    declared: '外键声明',
    extension_key: '扩展表关联',
    llm_pick: '模型判定',
    value_confirmed: '取值比对确认',
    vector_confirmed: '语义相似确认',
};

/** 阶段用时：不足 1 秒记「<1s」，其余 mm:ss（与构建汇总同一口径） */
const fmtMs = (ms?: number | null): string | null => {
    if (ms == null) return null;
    if (ms < 1000) return '<1s';
    const total = Math.round(ms / 1000);
    return `${String(Math.floor(total / 60)).padStart(2, '0')}:${String(total % 60).padStart(2, '0')}`;
};

/** 阶段条目（最多取 6 条上屏，其余进浮窗） */
export function stageRows(name: string, details: Record<string, any> | null | undefined): Row[] {
    const d = details || {};
    const rows: Row[] = [];
    switch (name) {
        case 'catalog':
            (d.samples || []).forEach((item: any, i: number) => {
                rows.push({
                    key: `t${i}`,
                    title: String(item?.table || ''),
                    hint: `${fmt(item?.columns)} 列${item?.rows != null ? ` · ${fmt(item?.rows)} 行` : ''}`,
                    tag: '数据表',
                });
            });
            break;
        case 'terms':
            (d.names || []).forEach((value: any, i: number) => {
                const label = typeof value === 'string' ? value : String(value?.name || value);
                rows.push({ key: `n${i}`, title: label, tag: '术语' });
            });
            break;
        case 'vectors':
        case 'metric_vectors':
            (d.samples || []).forEach((item: any, i: number) => {
                rows.push({
                    key: `v${i}`,
                    title: String(item?.label || ''),
                    tag: String(item?.kind || '索引'),
                });
            });
            break;
        case 'families':
            (d.prefixes || []).forEach((item: any, i: number) => {
                rows.push({
                    key: `f${i}`,
                    title: `${item?.prefix ?? ''}*`,
                    hint: `${fmt(item?.members)} 个成员`,
                    tag: '前缀',
                });
            });
            break;
        case 'relationships':
        case 'default_joins':
            (d.samples || []).forEach((item: any, i: number) => {
                if (typeof item === 'string') {
                    rows.push({ key: `r${i}`, title: item, tag: '关系' });
                    return;
                }
                rows.push({
                    key: `r${i}`,
                    title: `${item?.source || ''}`,
                    hint: `${item?.target || ''}`,
                    tag: METHOD_LABEL[String(item?.method || '')] || '关系',
                });
            });
            break;
        case 'metrics':
            (d.samples || []).forEach((item: any, i: number) => {
                rows.push({
                    key: `m${i}`,
                    title: String(item?.name || ''),
                    hint: String(item?.expression || ''),
                    tag: SOURCE_LABEL[String(item?.source || '')] || '指标',
                });
            });
            break;
        case 'extensions':
            (d.tables || []).forEach((value: any, i: number) => {
                rows.push({ key: `e${i}`, title: String(value), tag: '扩展表' });
            });
            break;
        default:
            break;
    }
    return rows;
}

/** 0 结果 / 空数据时的解释（不是坏了，而是这次确实没有） */
export function stageNote(
    name: string,
    details: Record<string, any> | null | undefined,
    count: number | undefined,
    state: string,
): string | null {
    const d = details || {};
    if (state === 'skipped') return '这一步本次构建不需要（相关开关未开启），已跳过';
    if (state === 'pending' || state === 'running') return null;
    if (name === 'junction' && num(d.found) === 0) {
        return `已检查 ${fmt(d.checked)} 张表，没有发现「所有列都是外键」的中间表——两张表直接相连时不需要连接表，这是正常结果`;
    }
    if (name === 'extensions' && num(d.found) === 0) {
        return '没有发现明细类扩展表（与主表共用主键、按值包含判定的那种）';
    }
    if (name === 'families' && num(d.found) === 0) {
        return '没有同名族的表：家族按「同 schema 下前缀相同 + 列高度重合」判定，这批表命名不带这种前缀';
    }
    if (name === 'unmatched_fk' && num(d.found) === 0) {
        return '所有外键列都找到了目标表，没有需要挂回本表属性的列';
    }
    if (name === 'terms' && num(d.created) === 0 && num(d.reused) > 0) {
        return `这 ${fmt(d.reused)} 张表上次已经生成过术语，本次直接复用（不重复调模型）`;
    }
    if (name === 'attribute_descriptions' && num(d.filled) === 0) {
        return d.reason
            || `字段说明已经齐了（共 ${fmt(d.existing)} 条），本次没有需要补的`;
    }
    if (name === 'metrics') {
        const total = Object.values(d.by_source || {}).reduce<number>((sum, v) => sum + Number(v || 0), 0);
        if (num(d.created) === 0 && total > 0) {
            return `指标已经在了（共 ${fmt(total)} 个），本次没有新增名称——同名指标不会重复入库`;
        }
        if (num(d.created) === 0) return '这批表里没有可安全聚合的数值列组合，本次没有新增指标';
        return null;
    }
    if ((name === 'bridge_metrics' || name === 'history_metrics') && num(d.found) === 0) {
        return name === 'history_metrics'
            ? '还没有可复用的历史问答 SQL——问几次问题之后，这里会沉淀成指标'
            : '没有纯键桥表需要额外出指标';
    }
    if (name === 'default_joins' && num(d.count) === 0 && (d.samples || []).length === 0) {
        return '表对之间只有一条候选关系，不需要选默认连接';
    }
    if (count === 0 && state === 'done') return '这一步跑完了，本次没有新增内容';
    return null;
}

/** 老数据（只有旧键名）时的兜底：把 details 变成一行行可读文本 */
export function fallbackChips(details?: Record<string, any> | null): string[] {
    if (!details) return [];
    const label: Record<string, string> = {
        tables: '表',
        names: '术语',
        samples: '样例',
        prefixes: '前缀',
        kinds: '索引类型',
        methods: '方式',
        by_method: '方式',
    };
    const out: string[] = [];
    Object.entries(details).forEach(([key, value]) => {
        if (value == null) return;
        if (Array.isArray(value)) {
            const shown = value.slice(0, 8).map((v) => (typeof v === 'object' ? JSON.stringify(v) : String(v)));
            const more = value.length > shown.length ? ` …+${value.length - shown.length}` : '';
            if (shown.length) out.push(`${label[key] || key}: ${shown.join('、')}${more}`);
            return;
        }
        if (typeof value === 'object') {
            const parts = Object.entries(value).slice(0, 6).map(([k, v]) => `${k}=${v}`);
            if (parts.length) out.push(`${key}: ${parts.join('，')}`);
            return;
        }
        out.push(`${key}: ${value}`);
    });
    return out;
}

interface Props {
    stage: CompileStage;
    /** 阶段是否只剩「状态」没有明细（老运行） */
    compact?: boolean;
}

/** 单个后端子步骤的详情块：数字行 + 条目 + 浮窗 */
export const StageDetailBlock: React.FC<Props> = ({ stage }) => {
    const details = (stage.details || {}) as Record<string, any>;
    const facts = useMemo(() => stageFacts(stage.name, details), [stage.name, details]);
    const rows = useMemo(() => stageRows(stage.name, details), [stage.name, details]);
    const note = stageNote(stage.name, details, stage.count, stage.state);
    const [open, setOpen] = useState(false);
    const [keyword, setKeyword] = useState('');

    const visible = rows.slice(0, 6);
    const filtered = useMemo(
        () => (keyword.trim()
            ? rows.filter((r) => `${r.title}${r.hint || ''}`.toLowerCase().includes(keyword.trim().toLowerCase()))
            : rows),
        [rows, keyword],
    );
    const legacy = rows.length === 0 && facts.length === 0 ? fallbackChips(details) : [];

    return (
        <div className="rounded-[10px] border border-[rgba(91,141,239,0.14)] bg-[rgba(255,255,255,0.72)] px-3 py-2">
            <div className="flex flex-wrap items-center gap-2">
                <span className="text-[12.5px] font-medium text-[#2B3A55]">{STAGE_LABEL[stage.name] || stage.name}</span>
                {/* 只在真有产出时显示条数：增量构建里「0 项」旁边挂着一串现成术语/指标
                    最容易让人以为坏了，0 的情况交给 facts + note 说清楚（2026-12-11 反馈） */}
                {stage.count != null && stage.count > 0 && (
                    <span className="tk-mono rounded-full bg-[rgba(27,135,173,0.12)] px-1.5 py-[1px] text-[11px] text-[#1B87AD]">
                        {fmt(stage.count)} 项
                    </span>
                )}
                {stage.version != null && (
                    <Tag color="purple" style={{ marginInlineEnd: 0 }} className="!text-[11px]">v{stage.version}</Tag>
                )}
                {facts.length > 0 && (
                    <span className="ml-auto flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-[#8A94AB]">
                        {facts.map((fact) => (
                            <span key={fact.label}>
                                {fact.label} <b className="tk-mono font-semibold text-[#3D4B66]">{fact.value}</b>
                            </span>
                        ))}
                        {fmtMs(stage.ms) && (
                            <span className="tk-mono text-[11px] text-[#A3ADC2]">{fmtMs(stage.ms)}</span>
                        )}
                    </span>
                )}
            </div>

            {note && (
                <div className="mt-1.5 rounded-md bg-[rgba(91,141,239,0.06)] px-2 py-1 text-[11.5px] leading-[1.5] text-[#6B7A99]">
                    {note}
                </div>
            )}

            {legacy.length > 0 && (
                <div className="mt-1.5 flex flex-col gap-1">
                    {legacy.map((line, i) => (
                        <div key={i} className="text-[11.5px] leading-[1.5] text-[#5B7BA8]">{line}</div>
                    ))}
                </div>
            )}

            {visible.length > 0 && (
                <div className="mt-1.5 flex flex-col gap-[3px]">
                    {visible.map((row) => (
                        <div key={row.key} className="flex items-baseline gap-2 text-[12px]">
                            {row.tag && (
                                <span className="flex-none rounded bg-[rgba(91,141,239,0.10)] px-1.5 py-[0px] text-[10.5px] text-[#5B7BA8]">
                                    {row.tag}
                                </span>
                            )}
                            <span className="min-w-0 truncate text-[#2B3A55]">{row.title}</span>
                            {row.hint && (
                                <>
                                    <ArrowRightOutlined className="flex-none text-[9px] text-[#C2CADB]" />
                                    <span className="min-w-0 truncate text-[#6B7A99]">{row.hint}</span>
                                </>
                            )}
                        </div>
                    ))}
                </div>
            )}

            {rows.length > visible.length && (
                <button
                    type="button"
                    className="mt-1.5 text-[11.5px] text-[#2A57C6]"
                    onClick={() => setOpen(true)}
                >
                    查看全部 {rows.length} 条
                </button>
            )}

            <Drawer
                open={open}
                onClose={() => setOpen(false)}
                width={560}
                title={`${STAGE_LABEL[stage.name] || stage.name} · ${rows.length} 条结果`}
            >
                <Input.Search
                    allowClear
                    placeholder="搜索"
                    value={keyword}
                    onChange={(e) => setKeyword(e.target.value)}
                    style={{ marginBottom: 12 }}
                />
                {filtered.length === 0 ? (
                    <Empty description="没有匹配的结果" />
                ) : (
                    <div className="flex flex-col gap-1.5">
                        {filtered.map((row) => (
                            <div key={row.key} className="rounded-[8px] border border-[rgba(91,141,239,0.14)] px-2.5 py-1.5">
                                <div className="flex items-center gap-2">
                                    {row.tag && (
                                        <span className="flex-none rounded bg-[rgba(91,141,239,0.10)] px-1.5 text-[10.5px] text-[#5B7BA8]">
                                            {row.tag}
                                        </span>
                                    )}
                                    <span className="min-w-0 break-all text-[12.5px] text-[#2B3A55]">{row.title}</span>
                                </div>
                                {row.hint && (
                                    <div className="mt-0.5 break-all text-[11.5px] text-[#6B7A99]">{row.hint}</div>
                                )}
                            </div>
                        ))}
                    </div>
                )}
            </Drawer>
        </div>
    );
};

export const STAGE_LABEL: Record<string, string> = {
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

export default StageDetailBlock;
