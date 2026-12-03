/**
 * R27：映射模板 + 列级数据规则 管理抽屉（qOntology 对齐）。
 * 映射模板：表头签名 → 结构映射 的复用资产（active 时下次构建命中即零 LLM）。
 * 数据规则：列画像确定性推断的 REQUIRED/ENUM/RANGE/FORMAT 候选（可启停）。
 */
import React, { useEffect, useState } from 'react';
import { Button, Drawer, Empty, Popconfirm, Space, Table, Tabs, Tag, Tooltip, Typography } from 'antd';
import { DeleteOutlined, ReloadOutlined } from '@ant-design/icons';
import { message, notifyError } from '../../../shared/feedback';
import {
    DataRuleRow, MappingTemplateRow, dataRulesApi, mappingTemplatesApi,
} from '../../../api/alignment';

interface Props {
    projectId: number;
    open: boolean;
    onClose: () => void;
}

const STATUS_META: Record<string, { color: string; text: string }> = {
    active: { color: 'green', text: '启用' },
    candidate: { color: 'gold', text: '候选' },
    disabled: { color: 'default', text: '停用' },
};

const RULE_TYPE_META: Record<string, { color: string; text: string }> = {
    REQUIRED: { color: 'geekblue', text: '必填' },
    ENUM: { color: 'purple', text: '枚举' },
    RANGE: { color: 'cyan', text: '范围' },
    FORMAT: { color: 'magenta', text: '格式' },
};

const MappingRulesDrawer: React.FC<Props> = ({ projectId, open, onClose }) => {
    const [templates, setTemplates] = useState<MappingTemplateRow[]>([]);
    const [rules, setRules] = useState<DataRuleRow[]>([]);
    const [loading, setLoading] = useState(false);
    const [tab, setTab] = useState('templates');

    const load = async () => {
        setLoading(true);
        try {
            const [t, r] = await Promise.all([
                mappingTemplatesApi.list(projectId),
                dataRulesApi.list(projectId),
            ]);
            setTemplates(t.items || []);
            setRules(r.items || []);
        } catch (e: any) {
            notifyError(e, '加载映射模板/数据规则失败');
        } finally {
            setLoading(false);
        }
    };

    useEffect(() => { if (open) load(); }, [open, projectId]);

    const toggleTemplate = async (row: MappingTemplateRow) => {
        const next = row.status === 'active' ? 'disabled' : 'active';
        try {
            await mappingTemplatesApi.setStatus(projectId, row.id, next);
            message.success(next === 'active' ? '已启用（下次构建命中零 LLM）' : '已停用');
            load();
        } catch (e: any) {
            notifyError(e, '更新模板状态失败');
        }
    };

    const removeTemplate = async (row: MappingTemplateRow) => {
        try {
            await mappingTemplatesApi.remove(projectId, row.id);
            message.success('已删除模板');
            load();
        } catch (e: any) {
            notifyError(e, '删除模板失败');
        }
    };

    const toggleRule = async (row: DataRuleRow) => {
        const next = row.status === 'active' ? 'disabled' : 'active';
        try {
            await dataRulesApi.setStatus(projectId, row.id, next);
            message.success(next === 'active' ? '规则已启用' : '规则已停用');
            load();
        } catch (e: any) {
            notifyError(e, '更新规则状态失败');
        }
    };

    return (
        <Drawer title="映射模板与列级规则" width={860} open={open} onClose={onClose} destroyOnClose>
            <Tabs
                activeKey={tab}
                onChange={setTab}
                tabBarExtraContent={<Button size="small" icon={<ReloadOutlined />} onClick={load}>刷新</Button>}
                items={[
                    {
                        key: 'templates',
                        label: `映射模板（${templates.length}）`,
                        children: (
                            <>
                                <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
                                    表头签名 → 行主体类 + 列映射的复用资产。启用后，下次构建遇到同签名表格直接复用、不再调用大模型定映射；
                                    指纹（列数 + 样例值）不一致时自动失效。
                                </Typography.Paragraph>
                                <Table<MappingTemplateRow>
                                    size="small" rowKey="id" loading={loading}
                                    dataSource={templates}
                                    pagination={{ pageSize: 10, showSizeChanger: false }}
                                    locale={{ emptyText: <Empty description="暂无模板：构建一次含表格的文档后自动沉淀" /> }}
                                    columns={[
                                        {
                                            title: '表头签名', dataIndex: 'signature',
                                            render: (v: string) => (
                                                <Typography.Text ellipsis style={{ maxWidth: 260 }}>{v}</Typography.Text>
                                            ),
                                        },
                                        { title: '主体类', dataIndex: 'subject_class', width: 130 },
                                        {
                                            title: '列数', dataIndex: 'columns', width: 64,
                                            render: (v: any[]) => (v || []).length,
                                        },
                                        {
                                            title: '命中', dataIndex: 'hit_count', width: 64,
                                            render: (v: number) => <b>{v || 0}</b>,
                                        },
                                        {
                                            title: '状态', dataIndex: 'status', width: 76,
                                            render: (v: string) => (
                                                <Tag color={STATUS_META[v]?.color || 'default'}>{STATUS_META[v]?.text || v}</Tag>
                                            ),
                                        },
                                        {
                                            title: '操作', key: 'act', width: 150,
                                            render: (_: any, row) => (
                                                <Space size={2}>
                                                    <Button type="text" size="small" onClick={() => toggleTemplate(row)}>
                                                        {row.status === 'active' ? '停用' : '启用'}
                                                    </Button>
                                                    <Popconfirm title="删除这套模板？" okText="删除" cancelText="取消"
                                                                okButtonProps={{ danger: true }}
                                                                onConfirm={() => removeTemplate(row)}>
                                                        <Button type="text" size="small" danger icon={<DeleteOutlined />} />
                                                    </Popconfirm>
                                                </Space>
                                            ),
                                        },
                                    ]}
                                />
                            </>
                        ),
                    },
                    {
                        key: 'rules',
                        label: `数据规则（${rules.length}）`,
                        children: (
                            <>
                                <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
                                    由表格列画像确定性推断（空值率/取值基数/数值域/日期形状），零大模型成本；
                                    「违例」是当前实例数据中不符合该规则的行数。
                                </Typography.Paragraph>
                                <Table<DataRuleRow>
                                    size="small" rowKey="id" loading={loading}
                                    dataSource={rules}
                                    pagination={{ pageSize: 10, showSizeChanger: false }}
                                    locale={{ emptyText: <Empty description="暂无规则：构建含表格的文档后自动推断" /> }}
                                    columns={[
                                        {
                                            title: '类型', dataIndex: 'rule_type', width: 72,
                                            render: (v: string) => (
                                                <Tag color={RULE_TYPE_META[v]?.color || 'default'}>{RULE_TYPE_META[v]?.text || v}</Tag>
                                            ),
                                        },
                                        { title: '类', dataIndex: 'target_class', width: 110, render: (v: string) => v || '-' },
                                        { title: '列', dataIndex: 'target_column', width: 120 },
                                        {
                                            title: '约束', key: 'constraint', width: 170,
                                            render: (_: any, r) => (
                                                <Typography.Text style={{ fontSize: 12 }}>
                                                    {r.operator ? `${r.operator} ` : ''}{r.value || '—'}
                                                </Typography.Text>
                                            ),
                                        },
                                        {
                                            title: '级别', dataIndex: 'level', width: 76,
                                            render: (v: string) => (
                                                <Tag color={v === 'ERROR' ? 'red' : v === 'WARNING' ? 'orange' : 'blue'}>{v}</Tag>
                                            ),
                                        },
                                        {
                                            title: '违例', dataIndex: 'violation_count', width: 60,
                                            render: (v: number) => <b style={{ color: v > 0 ? '#B42318' : '#8A94AB' }}>{v || 0}</b>,
                                        },
                                        {
                                            title: '状态', dataIndex: 'status', width: 76,
                                            render: (v: string) => (
                                                <Tag color={STATUS_META[v]?.color || 'default'}>{STATUS_META[v]?.text || v}</Tag>
                                            ),
                                        },
                                        {
                                            title: '操作', key: 'act', width: 80,
                                            render: (_: any, row) => (
                                                <Button type="text" size="small" onClick={() => toggleRule(row)}>
                                                    {row.status === 'active' ? '停用' : '启用'}
                                                </Button>
                                            ),
                                        },
                                    ]}
                                />
                            </>
                        ),
                    },
                ]}
            />
        </Drawer>
    );
};

export default MappingRulesDrawer;
