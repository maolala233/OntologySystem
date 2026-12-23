/** 「节点间距」档位的人话标签（0=紧凑 … 100=宽松）：画布内的卡片与外部工具条共用这一套口径 */
export const spacingLabel = (value: number): string => {
    if (value < 25) return '紧凑';
    if (value < 50) return '较紧';
    if (value === 50) return '标准';
    if (value < 75) return '较松';
    return '宽松';
};

// 边公理摘要（2 期可视化）：悬停标签追加后缀；带公理的边整条换紫色描边
export const edgeAxiomSuffix = (data: any): string => {
    const ax = data?.axioms || {};
    const parts: string[] = [];
    if (ax.functional) parts.push('函数');
    if (ax.transitive) parts.push('传递');
    if (ax.symmetric) parts.push('对称');
    if (ax.inverse_of) parts.push(`逆:${ax.inverse_of}`);
    if (data?.min_cardinality != null || data?.max_cardinality != null) {
        parts.push(`[${data?.min_cardinality ?? 0}..${data?.max_cardinality ?? '*'}]`);
    }
    return parts.length ? ' · ' + parts.join(' ') : '';
};

export const edgeHasAxiom = (data: any): boolean => {
    const ax = data?.axioms || {};
    return !!(ax.functional || ax.transitive || ax.symmetric || ax.inverse_of ||
        data?.min_cardinality != null || data?.max_cardinality != null);
};
