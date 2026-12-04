/**
 * R27：公理查看抽屉（构建后只读，2026-12-04 视觉重制）。
 * 数据源：GET /projects/{id}/reasoning/axioms（画布 graph_data 已声明公理）。
 * 按类型分组展示：冷调说明条 + 彩条小标题 + 冷蓝表体，口径与 逻辑增补 阶段一致。
 */
import React, { useEffect, useMemo, useState } from 'react';
import { Drawer, Table, Tooltip } from 'antd';
import { SafetyCertificateOutlined } from '@ant-design/icons';

import { reasoningApi, DeclaredAxiom } from '../../../api/reasoning';
import { AXIOM_KIND_LABEL } from '../../reviews/reviewShared';
import {
    Note, PageLoading, SectionHead, TkTag,
} from '../../../shared/consoleUi';

interface Props {
    projectId: number;
    open: boolean;
    onClose: () => void;
}

const KIND_ORDER = [
    'subclass_of', 'equivalent_classes', 'disjoint_with', 'domain_fix', 'range_fix',
    'functional', 'inverse_functional', 'inverse_of', 'transitive', 'symmetric',
    'subproperty_of', 'cardinality',
];

function describe(a: DeclaredAxiom): string {
    const cls = a.classes || [];
    switch (a.kind) {
        case 'subclass_of':
            return `${cls[0] || a.class || '?'} ⊑ ${a.value || cls[1] || '?'}`;
        case 'equivalent_classes':
            return `${cls[0] || '?'} ≡ ${a.value || cls[1] || '?'}`;
        case 'disjoint_with':
            return `${cls[0] || '?'} ⟂ ${a.value || cls[1] || '?'}`;
        case 'inverse_of': {
            const preds = a.predicates || [];
            return `${a.predicate || preds[0] || '?'} ⇄ ${a.value || preds[1] || '?'}`;
        }
        case 'subproperty_of':
            return `${a.predicate || '?'} ⊑ ${a.value || '?'}`;
        case 'domain_fix':
        case 'range_fix':
            return `${a.predicate || '?'}${cls.length ? `：${cls.join(' / ')}` : ''}`;
        case 'cardinality': {
            const bits = [];
            if (a.min != null) bits.push(`min=${a.min}`);
            if (a.max != null) bits.push(`max=${a.max}`);
            return `${a.predicate || '?'}（${bits.join('，') || '基数约束'}）`;
        }
        default:
            return a.predicate || (cls.length ? cls.join(' / ') : a.value || '—');
    }
}

const AxiomDrawer: React.FC<Props> = ({ projectId, open, onClose }) => {
    const [items, setItems] = useState<DeclaredAxiom[]>([]);
    const [loading, setLoading] = useState(false);

    useEffect(() => {
        if (!open) return;
        let alive = true;
        setLoading(true);
        reasoningApi.listAxioms(projectId)
            .then((res) => alive && setItems(res.items || []))
            .catch(() => alive && setItems([]))
            .finally(() => alive && setLoading(false));
        return () => { alive = false; };
    }, [open, projectId]);

    const grouped = useMemo(() => {
        const byKind = new Map<string, DeclaredAxiom[]>();
        items.forEach((a) => {
            const arr = byKind.get(a.kind) || [];
            arr.push(a);
            byKind.set(a.kind, arr);
        });
        return [...byKind.entries()].sort(
            (x, y) => KIND_ORDER.indexOf(x[0]) - KIND_ORDER.indexOf(y[0]));
    }, [items]);

    const countByKind = (kind: string) => items.filter((a) => a.kind === kind).length;

    return (
        <Drawer
            title={(
                <span className="flex min-w-0 items-center gap-2">
                    <span
                        className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-[13px]"
                        style={{ background: 'rgba(242,185,80,0.18)', color: '#B8790F' }}
                    >
                        <SafetyCertificateOutlined />
                    </span>
                    <span className="truncate">公理查看</span>
                    <TkTag tone="amber" mono>{items.length} 条</TkTag>
                </span>
            )}
            width={780}
            open={open}
            onClose={onClose}
            destroyOnClose
            styles={{ header: { padding: '10px 24px' }, body: { padding: '14px 24px 16px' } }}
        >
            <div className="space-y-4">
                <Note tone="quiet">
                    这里展示构建完成后已通过机检与自动裁决、正式生效的公理（上下位 / 等价 / 互斥 / 函数性 / 互逆 / 传递 / 对称 / 基数 / 域值修正）。
                    候选阶段被闸门拒绝或复验撤回的不在此列，可在「审核」里查看留痕。
                </Note>

                {loading && items.length === 0 ? (
                    <PageLoading hint="正在加载公理…" />
                ) : items.length === 0 ? (
                    <div className="surface-card relative overflow-hidden">
                        <div className="flex flex-col items-center justify-center px-4 py-14 text-center">
                            <span
                                className="flex h-14 w-14 items-center justify-center rounded-2xl text-[22px] text-[#B8790F]"
                                style={{ background: 'linear-gradient(135deg, rgba(242,185,80,0.20), rgba(139,92,246,0.08))' }}
                            >
                                <SafetyCertificateOutlined />
                            </span>
                            <div className="mt-3 text-[14px] font-semibold text-[#0F172A]">暂无已声明公理</div>
                            <div className="mt-1 text-[12.5px] text-[#66738F]">
                                本次构建未产出公理，或全部被机检拒绝
                            </div>
                        </div>
                    </div>
                ) : (
                    <div className="space-y-4">
                        {grouped.map(([kind, rows]) => (
                            <section key={kind}>
                                <SectionHead
                                    className="mb-2"
                                    title={AXIOM_KIND_LABEL[kind] || kind}
                                    hint={`${countByKind(kind)} 条`}
                                />
                                <div className="surface-card tk-table !rounded-xl">
                                    <Table<DeclaredAxiom>
                                        size="small"
                                        rowKey="key"
                                        loading={loading}
                                        dataSource={rows}
                                        pagination={false}
                                        columns={[
                                            {
                                                title: '公理表达式', key: 'target',
                                                render: (_: any, a) => (
                                                    <Tooltip title={a.key}>
                                                        <span className="text-[13px] text-[#1F2A44]">{describe(a)}</span>
                                                    </Tooltip>
                                                ),
                                            },
                                            {
                                                title: '类型', dataIndex: 'kind', width: 160,
                                                render: (k: string) => (
                                                    <span className="tk-mono text-[11.5px] text-[#8A94AB]">{k}</span>
                                                ),
                                            },
                                        ]}
                                    />
                                </div>
                            </section>
                        ))}
                    </div>
                )}
            </div>
        </Drawer>
    );
};

export default AxiomDrawer;
