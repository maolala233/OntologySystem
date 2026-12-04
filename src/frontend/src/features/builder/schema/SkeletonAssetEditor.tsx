/**
 * R29 骨架资产编辑器（骨架管理页 / 新建项目预览共用）。
 *
 * 与专家模式的项目内编辑器不同：属性是一等公民——名称 + 数据类型 + 枚举值 + 必填
 * 分开编辑（不再用「名称:类型」文本）；关系用 domain/range 下拉，选项实时来自类表。
 * 组件只负责编辑，保存由调用方决定（新建/更新骨架资产）。
 */
import React, { useMemo, useState } from 'react';
import { Button, Input, Modal, Popconfirm, Select, Switch, Table, Tabs, Tooltip } from 'antd';
import { DeleteOutlined, PlusOutlined } from '@ant-design/icons';

import { Note, TkTag } from '../../../shared/consoleUi';

export interface EditorProperty {
    name: string;
    data_type: string;
    enum_values?: string[];
    required?: boolean;
    description?: string;
}

export interface EditorClass {
    key: number;
    label: string;
    parents: string[];
    definition: string;
    aliases: string[];
    properties: EditorProperty[];
}

export interface EditorRelation {
    key: number;
    label: string;
    domain: string;
    range: string;
}

export interface EditorSchema {
    classes: EditorClass[];
    relations: EditorRelation[];
    datatypeProperties: any[];
}

const DATA_TYPES = [
    { value: 'string', label: '文本 string' },
    { value: 'integer', label: '整数 integer' },
    { value: 'float', label: '小数 float' },
    { value: 'boolean', label: '布尔 boolean' },
    { value: 'date', label: '日期 date' },
    { value: 'enum', label: '枚举 enum' },
];

let _seq = 1;
const nextKey = () => _seq++;

export function emptySchema(): EditorSchema {
    return {
        classes: [{ key: nextKey(), label: '', parents: [], definition: '', aliases: [], properties: [] }],
        relations: [],
        datatypeProperties: [],
    };
}

export function schemaToEditor(schema: any): EditorSchema {
    const classes = (schema?.classes || []).map((c: any) => ({
        key: nextKey(),
        label: String(c.label || ''),
        parents: (c.parent_classes || (c.parent ? [c.parent] : [])) as string[],
        definition: String(c.definition || ''),
        aliases: (c.aliases || []) as string[],
        properties: (c.properties || []).map((p: any) => ({
            name: String(p.name || ''),
            data_type: String(p.data_type || 'string'),
            enum_values: (p.enum_values || []) as string[],
            required: !!p.required,
            description: p.description,
        })),
    }));
    const relations = (schema?.object_properties || []).map((o: any) => ({
        key: nextKey(),
        label: String(o.label || ''),
        domain: String(o.domain || ''),
        range: String(o.range || ''),
    }));
    return { classes, relations, datatypeProperties: schema?.datatype_properties || [] };
}

export function editorToSchema(editor: EditorSchema): any {
    const classes = editor.classes
        .map((c) => ({ ...c, label: c.label.trim() }))
        .filter((c) => c.label);
    const labels = new Set(classes.map((c) => c.label));
    const relations = editor.relations
        .map((r) => ({ ...r, label: r.label.trim() }))
        .filter((r) => r.label);
    return {
        classes: classes.map((c) => ({
            label: c.label,
            definition: c.definition.trim(),
            parent_classes: c.parents.filter((p) => labels.has(p)),
            aliases: c.aliases,
            properties: c.properties
                .map((p) => ({
                    name: p.name.trim(),
                    data_type: p.data_type || 'string',
                    ...(p.data_type === 'enum' && p.enum_values?.length
                        ? { enum_values: p.enum_values } : {}),
                    ...(p.required ? { required: true } : {}),
                    ...(p.description ? { description: p.description } : {}),
                }))
                .filter((p) => p.name),
        })),
        object_properties: relations
            .filter((r) => labels.has(r.domain) && labels.has(r.range))
            .map((r) => ({ label: r.label, domain: r.domain, range: r.range })),
        datatype_properties: editor.datatypeProperties || [],
    };
}

/** 校验（保存前）：类名非空/唯一，父类与关系端点必须存在于类表 */
export function validateEditor(editor: EditorSchema): string | null {
    const classes = editor.classes.filter((c) => c.label.trim());
    if (!classes.length) return '至少保留一个类';
    const labels = new Set(classes.map((c) => c.label.trim()));
    if (labels.size !== classes.length) return '类名有重复，请先合并同名行';
    for (const c of classes) {
        const missing = c.parents.filter((p) => p && !labels.has(p));
        if (missing.length) return `类「${c.label}」的父类「${missing.join('、')}」不在类清单中`;
    }
    for (const r of editor.relations.filter((x) => x.label.trim())) {
        if (!labels.has(r.domain) || !labels.has(r.range)) {
            return `关系「${r.label}」的起点/终点类不在类清单中`;
        }
    }
    return null;
}

interface Props {
    value: EditorSchema;
    onChange: (next: EditorSchema) => void;
    /** 只读预览（新建项目弹窗） */
    readonly?: boolean;
}

const SkeletonAssetEditor: React.FC<Props> = ({ value, onChange, readonly }) => {
    const [propsModal, setPropsModal] = useState<{ classKey: number; rows: EditorProperty[] } | null>(null);

    const classOptions = useMemo(() => value.classes
        .map((c) => c.label.trim())
        .filter(Boolean)
        .map((label) => ({ value: label, label })), [value.classes]);

    const updateClass = (key: number, patch: Partial<EditorClass>) => onChange({
        ...value,
        classes: value.classes.map((c) => (c.key === key ? { ...c, ...patch } : c)),
    });
    const updateRelation = (key: number, patch: Partial<EditorRelation>) => onChange({
        ...value,
        relations: value.relations.map((r) => (r.key === key ? { ...r, ...patch } : r)),
    });

    const openProps = (row: EditorClass) => {
        setPropsModal({ classKey: row.key, rows: row.properties.map((p) => ({ ...p })) });
    };
    const saveProps = () => {
        if (!propsModal) return;
        const cleaned = propsModal.rows
            .map((p) => ({ ...p, name: p.name.trim() }))
            .filter((p) => p.name);
        updateClass(propsModal.classKey, { properties: cleaned });
        setPropsModal(null);
    };

    const classColumns = [
        {
            title: '类名', dataIndex: 'label', width: 150,
            render: (_: any, row: EditorClass) => (
                <Input size="small" value={row.label} placeholder="如 合同" disabled={readonly}
                       onChange={(e) => updateClass(row.key, { label: e.target.value })} />
            ),
        },
        {
            title: '父类', dataIndex: 'parents', width: 190,
            render: (_: any, row: EditorClass) => (
                <Select size="small" mode="multiple" allowClear style={{ width: '100%' }}
                        placeholder="可留空" disabled={readonly}
                        value={row.parents}
                        options={classOptions.filter((o) => o.value !== row.label)}
                        onChange={(v) => updateClass(row.key, { parents: v })} />
            ),
        },
        {
            title: '定义', dataIndex: 'definition',
            render: (_: any, row: EditorClass) => (
                <Input size="small" value={row.definition} placeholder="这个类是什么" disabled={readonly}
                       onChange={(e) => updateClass(row.key, { definition: e.target.value })} />
            ),
        },
        {
            title: '属性（名称 / 类型 / 枚举 / 必填）', dataIndex: 'properties', width: 240,
            render: (_: any, row: EditorClass) => {
                const types = Array.from(new Set(row.properties.map((p) => p.data_type)));
                return (
                    <div className="flex items-center gap-1.5">
                        <Button size="small" className="tk-soft-btn" onClick={() => openProps(row)} disabled={readonly}>
                            {row.properties.length} 个属性
                        </Button>
                        {types.length > 0 && (
                            <Tooltip title={row.properties.map((p) => `${p.name}:${p.data_type}`).join('、')}>
                                <span className="truncate text-[11px]" style={{ color: '#8A94AB' }}>
                                    {types.join(' / ')}
                                </span>
                            </Tooltip>
                        )}
                    </div>
                );
            },
        },
        {
            title: '', width: 44,
            render: (_: any, row: EditorClass) => {
                // 行删除只改编辑态，保存才落库：普通行直接删，仅当类被关系/子类引用时
                // 才弹确认（否则保存校验会报「引用不在类清单中」，用户不知道原因）
                const label = row.label.trim();
                const relRefs = label
                    ? value.relations.filter((r) => r.domain === label || r.range === label).length
                    : 0;
                const childRefs = label
                    ? value.classes.filter((c) => c.key !== row.key && c.parents.includes(label)).length
                    : 0;
                const propCount = row.properties.length;
                const remove = () => onChange({
                    ...value, classes: value.classes.filter((c) => c.key !== row.key),
                });
                const removeButton = (onClick?: () => void) => (
                    <Button type="text" size="small" danger icon={<DeleteOutlined />}
                            disabled={readonly} onClick={onClick} />
                );
                if (readonly) return removeButton();
                if (relRefs > 0 || childRefs > 0) {
                    const parts = [
                        relRefs > 0 ? `${relRefs} 条关系引用了它` : '',
                        childRefs > 0 ? `${childRefs} 个子类以它为父类` : '',
                    ].filter(Boolean).join('，');
                    return (
                        <Popconfirm
                            title="移除这个类？"
                            description={`${parts}。移除后需要先调整这些引用才能保存。`}
                            okText="移除" cancelText="取消" okButtonProps={{ danger: true }}
                            onConfirm={remove}
                        >
                            {removeButton()}
                        </Popconfirm>
                    );
                }
                return (
                    <Tooltip title={propCount > 0
                        ? `移除这个类（含 ${propCount} 个属性；保存后生效）`
                        : '移除这个类（保存后生效）'}>
                        {removeButton(remove)}
                    </Tooltip>
                );
            },
        },
    ];

    const relationColumns = [
        {
            title: '关系名', dataIndex: 'label', width: 170,
            render: (_: any, row: EditorRelation) => (
                <Input size="small" value={row.label} placeholder="如 签订" disabled={readonly}
                       onChange={(e) => updateRelation(row.key, { label: e.target.value })} />
            ),
        },
        {
            title: '起点类 (domain)', dataIndex: 'domain',
            render: (_: any, row: EditorRelation) => (
                <Select size="small" showSearch style={{ width: '100%' }} placeholder="选择类"
                        disabled={readonly} value={row.domain || undefined} options={classOptions}
                        onChange={(v) => updateRelation(row.key, { domain: v })} />
            ),
        },
        {
            title: '终点类 (range)', dataIndex: 'range',
            render: (_: any, row: EditorRelation) => (
                <Select size="small" showSearch style={{ width: '100%' }} placeholder="选择类"
                        disabled={readonly} value={row.range || undefined} options={classOptions}
                        onChange={(v) => updateRelation(row.key, { range: v })} />
            ),
        },
        {
            title: '', width: 44,
            render: (_: any, row: EditorRelation) => {
                const removeButton = (
                    <Button type="text" size="small" danger icon={<DeleteOutlined />} disabled={readonly}
                            onClick={() => onChange({
                                ...value, relations: value.relations.filter((r) => r.key !== row.key),
                            })} />
                );
                return readonly
                    ? removeButton
                    : <Tooltip title="移除这条关系（保存后生效）">{removeButton}</Tooltip>;
            },
        },
    ];

    const propColumns = [
        {
            title: '属性名', dataIndex: 'name',
            render: (_: any, row: EditorProperty, idx: number) => (
                <Input size="small" value={row.name} placeholder="如 合同金额"
                       onChange={(e) => {
                           const rows = [...(propsModal?.rows || [])];
                           rows[idx] = { ...row, name: e.target.value };
                           setPropsModal((m) => (m ? { ...m, rows } : m));
                       }} />
            ),
        },
        {
            title: '数据类型', dataIndex: 'data_type', width: 150,
            render: (_: any, row: EditorProperty, idx: number) => (
                <Select size="small" style={{ width: '100%' }} value={row.data_type} options={DATA_TYPES}
                        onChange={(v) => {
                            const rows = [...(propsModal?.rows || [])];
                            rows[idx] = { ...row, data_type: v };
                            setPropsModal((m) => (m ? { ...m, rows } : m));
                        }} />
            ),
        },
        {
            title: '枚举值（enum 用顿号分隔）', dataIndex: 'enum_values', width: 210,
            render: (_: any, row: EditorProperty, idx: number) => (
                <Input size="small" disabled={row.data_type !== 'enum'}
                       value={(row.enum_values || []).join('、')}
                       placeholder={row.data_type === 'enum' ? '如 生效、终止' : '非枚举类型'}
                       onChange={(e) => {
                           const rows = [...(propsModal?.rows || [])];
                           rows[idx] = {
                               ...row,
                               enum_values: e.target.value.split(/[、,，;；\n]+/).map((s) => s.trim()).filter(Boolean),
                           };
                           setPropsModal((m) => (m ? { ...m, rows } : m));
                       }} />
            ),
        },
        {
            title: '必填', dataIndex: 'required', width: 70,
            render: (_: any, row: EditorProperty, idx: number) => (
                <Switch size="small" checked={!!row.required}
                        onChange={(v) => {
                            const rows = [...(propsModal?.rows || [])];
                            rows[idx] = { ...row, required: v };
                            setPropsModal((m) => (m ? { ...m, rows } : m));
                        }} />
            ),
        },
        {
            title: '', width: 44,
            render: (_: any, _row: EditorProperty, idx: number) => (
                <Tooltip title="移除这个属性（点「确定」后生效）">
                    <Button type="text" size="small" danger icon={<DeleteOutlined />}
                            onClick={() => setPropsModal((m) => (m
                                ? { ...m, rows: m.rows.filter((_, i) => i !== idx) } : m))} />
                </Tooltip>
            ),
        },
    ];

    return (
        <>
            <Tabs
                items={[
                    {
                        key: 'classes',
                        label: `类（${value.classes.filter((c) => c.label.trim()).length}）`,
                        children: (
                            <div className="tk-controls">
                                <div className="surface-card tk-table !rounded-xl">
                                    <Table size="middle" rowKey="key" pagination={false}
                                           dataSource={value.classes} columns={classColumns as any}
                                           scroll={{ x: 820 }} />
                                </div>
                                {!readonly && (
                                    <Button className="tk-soft-btn tk-soft-btn-dashed mt-2" icon={<PlusOutlined />}
                                            onClick={() => onChange({
                                                ...value,
                                                classes: [...value.classes, {
                                                    key: nextKey(), label: '', parents: [],
                                                    definition: '', aliases: [], properties: [],
                                                }],
                                            })}>
                                        添加类
                                    </Button>
                                )}
                            </div>
                        ),
                    },
                    {
                        key: 'relations',
                        label: `关系（${value.relations.filter((r) => r.label.trim()).length}）`,
                        children: (
                            <div className="tk-controls">
                                <div className="surface-card tk-table !rounded-xl">
                                    <Table size="middle" rowKey="key" pagination={false}
                                           dataSource={value.relations} columns={relationColumns as any}
                                           scroll={{ x: 660 }} />
                                </div>
                                {!readonly && (
                                    <Button className="tk-soft-btn tk-soft-btn-dashed mt-2" icon={<PlusOutlined />}
                                            onClick={() => onChange({
                                                ...value,
                                                relations: [...value.relations, {
                                                    key: nextKey(), label: '', domain: '', range: '',
                                                }],
                                            })}>
                                        添加关系
                                    </Button>
                                )}
                            </div>
                        ),
                    },
                ]}
            />

            <Modal
                title="编辑属性"
                open={!!propsModal}
                onCancel={() => setPropsModal(null)}
                onOk={saveProps}
                okText="确定"
                width={720}
                className="tk-form-compact"
            >
                <Note tone="quiet" className="mb-3">
                    属性名与数据类型分开设置；枚举类型补充可选值，勾选必填后构建时会校验缺失。
                </Note>
                <div className="tk-controls">
                    <div className="surface-card tk-table !rounded-xl">
                        <Table size="middle" rowKey={(_: any, i?: number) => String(i)} pagination={false}
                               dataSource={propsModal?.rows || []} columns={propColumns as any} />
                    </div>
                    <Button className="tk-soft-btn tk-soft-btn-dashed mt-2" icon={<PlusOutlined />}
                            onClick={() => setPropsModal((m) => (m
                                ? { ...m, rows: [...m.rows, { name: '', data_type: 'string' }] } : m))}>
                        添加属性
                    </Button>
                    {propsModal && propsModal.rows.length > 0 && (
                        <div className="mt-3 flex flex-wrap gap-1.5">
                            {propsModal.rows.map((p, i) => (
                                <TkTag key={`${p.name}-${i}`} tone={p.required ? 'brand' : 'quiet'} mono>
                                    {p.name || '（未命名）'} · {p.data_type}{p.required ? ' · 必填' : ''}
                                </TkTag>
                            ))}
                        </div>
                    )}
                </div>
            </Modal>
        </>
    );
};

export default SkeletonAssetEditor;
