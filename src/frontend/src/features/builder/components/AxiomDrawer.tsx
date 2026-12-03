/**
 * R27：公理查看抽屉（构建后只读）。
 * 数据源：GET /projects/{id}/reasoning/axioms（画布 graph_data 已声明公理）。
 * 按类型分组展示：谓词/类对/取值/基数，口径与 逻辑增补 阶段一致。
 */
import React, { useEffect, useMemo, useState } from 'react';
import { Drawer, Empty, Space, Table, Tag, Tooltip, Typography } from 'antd';
import { reasoningApi, DeclaredAxiom } from '../../../api/reasoning';
import { AXIOM_KIND_LABEL } from '../../reviews/reviewShared';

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

const KIND_COLOR: Record<string, string> = {
    subclass_of: 'geekblue',
    equivalent_classes: 'purple',
    disjoint_with: 'volcano',
    domain_fix: 'cyan',
    range_fix: 'cyan',
    functional: 'green',
    inverse_functional: 'green',
    inverse_of: 'blue',
    transitive: 'gold',
    symmetric: 'magenta',
    subproperty_of: 'orange',
    cardinality: 'red',
};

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
        <Drawer title={`公理查看（已声明 ${items.length} 条）`} width={780} open={open}
                onClose={onClose} destroyOnClose>
            <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
                这里展示构建完成后**已通过机检与自动裁决、正式生效**的公理（上下位/等价/互斥/函数性/互逆/传递/对称/基数/域值修正）。
                候选阶段被闸门拒绝或复验撤回的不在此列，可在「审核」里查看留痕。
            </Typography.Paragraph>
            {items.length === 0 && !loading ? (
                <Empty description="暂无已声明公理（本次构建未产出，或全部被机检拒绝）" />
            ) : (
                <Space direction="vertical" size={6} style={{ width: '100%' }}>
                    {grouped.map(([kind, rows]) => (
                        <div key={kind}>
                            <Space size={6} style={{ marginBottom: 4 }}>
                                <Tag color={KIND_COLOR[kind] || 'default'}>
                                    {AXIOM_KIND_LABEL[kind] || kind}
                                </Tag>
                                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                                    {countByKind(kind)} 条
                                </Typography.Text>
                            </Space>
                            <Table<DeclaredAxiom>
                                size="small"
                                rowKey="key"
                                loading={loading}
                                dataSource={rows}
                                pagination={false}
                                columns={[
                                    {
                                        title: '公理', dataIndex: 'kind', width: 130,
                                        render: (k: string) => AXIOM_KIND_LABEL[k] || k,
                                    },
                                    {
                                        title: '对象', key: 'target',
                                        render: (_: any, a) => (
                                            <Tooltip title={a.key}>
                                                <Typography.Text>{describe(a)}</Typography.Text>
                                            </Tooltip>
                                        ),
                                    },
                                    {
                                        title: '类型', dataIndex: 'kind', width: 150,
                                        render: (k: string) => (
                                            <Typography.Text code style={{ fontSize: 11 }}>{k}</Typography.Text>
                                        ),
                                    },
                                ]}
                            />
                        </div>
                    ))}
                </Space>
            )}
        </Drawer>
    );
};

export default AxiomDrawer;
