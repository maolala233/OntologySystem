import type { GraphData } from '../../api/dataOntology';

/**
 * 图谱页与节点详情共用的标签口径（2026-12-11）。
 *
 * 后端 graph 接口给的节点 ``kind`` 与边 ``label`` 是数据层的原值（``declared``、
 * ``extension_key``……），直接上屏就是黑话；这里统一翻成人话，画布与抽屉共用一份，
 * 免得同一个东西在左边写「外键声明」、右边写「declared」。
 */

export type Kind = 'table' | 'term' | 'attribute' | 'metric' | 'family';

export const KIND_META: Record<Kind, { label: string; color: string; owlType: string }> = {
    term: { label: '业务术语', color: '#7A4CD6', owlType: 'owl:Class' },
    table: { label: '数据表', color: '#5B8DEF', owlType: 'owl:NamedIndividual' },
    attribute: { label: '属性', color: '#34C3A4', owlType: 'owl:ObjectProperty' },
    metric: { label: '业务指标', color: '#8A94AB', owlType: 'metric:BusinessMetric' },
    family: { label: '术语家族', color: '#C9AEF8', owlType: 'family:TermFamily' },
};

export const KIND_ORDER: Kind[] = ['term', 'table', 'attribute', 'metric', 'family'];

/** 关系是怎么推出来的（后端 method 原值 → 人话） */
export const METHOD_LABEL: Record<string, string> = {
    declared: '外键声明',
    extension_key: '扩展表关联',
    llm_pick: '模型判定',
    value_confirmed: '取值比对确认',
    vector_confirmed: '语义相似确认',
};

const METHOD_KEYS = new Set(Object.keys(METHOD_LABEL));

export const kindOf = (nodeId: string): Kind => {
    const prefix = nodeId.split(':')[0];
    if (prefix === 'table') return 'table';
    if (prefix === 'term') return 'term';
    if (prefix === 'attr') return 'attribute';
    if (prefix === 'metric') return 'metric';
    return 'family';
};

/** 表节点标签去掉 `main.` 这类 schema 前缀（全名留给详情） */
export const shortLabel = (kind: Kind, label: string): string => {
    if (kind !== 'table') return label;
    const parts = label.split('.');
    return parts.length > 1 ? parts[parts.length - 1] : label;
};

/** 边标签：方法名翻中文，其余（表示 / 属性 / 指标 / 家族）原样 */
export const readableEdgeLabel = (edge: GraphData['edges'][number] | string): string => {
    const raw = typeof edge === 'string' ? edge : edge.label || '';
    const text = raw.trim();
    if (!text) return '';
    if (METHOD_KEYS.has(text)) return METHOD_LABEL[text];
    return text;
};
