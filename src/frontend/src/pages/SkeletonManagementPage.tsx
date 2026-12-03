/**
 * R29 骨架管理（非专家模式）：/skeletons
 *
 * 「我的项目」页入口进入；骨架是可复用 TBox 资产，项目新建/切换时应用。
 * 三个创建方式：在线表格（属性分名称/类型/枚举/必填）、粘贴大模型生成的 JSON、
 * 上传 JSON/Excel/CSV/TTL。列表显示规模与被多少项目使用。
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import {
    Button, Card, Drawer, Empty, Form, Input, Modal, Popconfirm, Space, Spin, Table, Tabs, Tag, Tooltip, Upload,
} from 'antd';
import {
    ArrowLeftOutlined, CloudUploadOutlined, CopyOutlined, DeleteOutlined, EditOutlined,
    PlusOutlined, ReloadOutlined, WarningOutlined,
} from '@ant-design/icons';

import Navbar from '../components/Layout/Navbar';
import PageScroll from '../components/Layout/PageScroll';
import TechHero from '../components/TechHero';
import { message, notifyError } from '../shared/feedback';
import { SkeletonTemplate, skeletonsApi } from '../api/skeletons';
import SkeletonAssetEditor, {
    EditorSchema, editorToSchema, emptySchema, schemaToEditor, validateEditor,
} from '../features/builder/schema/SkeletonAssetEditor';

const SOURCE_LABEL: Record<string, string> = {
    manual: '在线编辑',
    import_json: 'JSON 导入',
    import_file: 'Excel/CSV 导入',
    import_ttl: 'TTL/OWL 导入',
    from_project: '从项目另存',
};

const fmtDate = (v?: string | null) => (v ? v.slice(0, 16).replace('T', ' ') : '—');

const SkeletonManagementPage: React.FC = () => {
    const navigate = useNavigate();
    const [searchParams] = useSearchParams();
    const editOpenedRef = useRef(false);
    const [items, setItems] = useState<SkeletonTemplate[]>([]);
    const [loading, setLoading] = useState(true);
    const [drawerOpen, setDrawerOpen] = useState(false);
    const [editing, setEditing] = useState<SkeletonTemplate | null>(null);
    const [editor, setEditor] = useState<EditorSchema>(emptySchema());
    const [tab, setTab] = useState<'table' | 'paste' | 'file'>('table');
    const [name, setName] = useState('');
    const [description, setDescription] = useState('');
    const [jsonText, setJsonText] = useState('');
    const [saving, setSaving] = useState(false);
    const [deleting, setDeleting] = useState<SkeletonTemplate | null>(null);

    const breadcrumbs = useMemo(() => ([
        { title: '我的项目', onClick: () => navigate('/my-projects') },
        { title: '骨架管理' },
    ]), [navigate]);

    const load = async () => {
        setLoading(true);
        try {
            const r = await skeletonsApi.list();
            setItems(r.items || []);
        } catch (e: any) {
            notifyError(e, '骨架列表加载失败');
        } finally {
            setLoading(false);
        }
    };

    useEffect(() => { void load(); }, []);

    const openCreate = () => {
        setEditing(null);
        setEditor(emptySchema());
        setName('');
        setDescription('');
        setJsonText('');
        setTab('table');
        setDrawerOpen(true);
    };

    const openEdit = async (row: SkeletonTemplate) => {
        try {
            const detail = await skeletonsApi.get(row.id);
            setEditing(detail);
            setEditor(schemaToEditor(detail.schema));
            setName(detail.name);
            setDescription(detail.description || '');
            setJsonText(JSON.stringify(detail.schema || {}, null, 2));
            setTab('table');
            setDrawerOpen(true);
        } catch (e: any) {
            notifyError(e, '骨架加载失败');
        }
    };

    // 项目页「编辑骨架」深链：/skeletons?edit=<id> 打开对应骨架
    useEffect(() => {
        const id = Number(searchParams.get('edit'));
        if (!id || editOpenedRef.current || !items.length) return;
        const row = items.find((x) => x.id === id);
        if (row) {
            editOpenedRef.current = true;
            void openEdit(row);
        }
    }, [items, searchParams]);

    const save = async () => {
        const finalName = name.trim();
        if (!finalName) {
            message.warning('请填写骨架名称');
            return;
        }
        let schema: any;
        if (tab === 'paste') {
            try {
                schema = JSON.parse(jsonText);
            } catch (e: any) {
                message.warning(`JSON 解析失败：${e.message}`);
                return;
            }
        } else {
            const err = validateEditor(editor);
            if (err) {
                message.warning(err);
                return;
            }
            schema = editorToSchema(editor);
        }
        setSaving(true);
        try {
            if (editing) {
                await skeletonsApi.update(editing.id, { name: finalName, description, schema });
                message.success('骨架已更新；已应用该骨架的项目需「重新应用」才会生效');
            } else {
                await skeletonsApi.create({ name: finalName, description, schema });
                message.success('骨架已创建');
            }
            setDrawerOpen(false);
            await load();
        } catch (e: any) {
            notifyError(e, '保存失败');
        } finally {
            setSaving(false);
        }
    };

    const uploadFile = async (file: File) => {
        setSaving(true);
        try {
            const tpl = await skeletonsApi.importFile(file, {
                name: name.trim() || undefined,
                description: description || undefined,
            });
            message.success(`骨架已导入：${tpl.class_count} 类 / ${tpl.relation_count} 关系`);
            setDrawerOpen(false);
            await load();
        } catch (e: any) {
            notifyError(e, '导入失败');
        } finally {
            setSaving(false);
        }
    };

    const downloadJsonTemplate = async () => {
        try {
            const data = await skeletonsApi.templateJson();
            const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
            const a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = 'skeleton_template.json';
            a.click();
            URL.revokeObjectURL(a.href);
        } catch (e: any) {
            notifyError(e, '下载 JSON 模板失败');
        }
    };

    const downloadXlsxTemplate = async () => {
        try {
            const blob = await skeletonsApi.templateXlsx();
            const a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = 'skeleton_template.xlsx';
            a.click();
            URL.revokeObjectURL(a.href);
        } catch (e: any) {
            notifyError(e, '下载 Excel 模板失败');
        }
    };

    const duplicate = async (row: SkeletonTemplate) => {
        try {
            await skeletonsApi.duplicate(row.id);
            message.success('已创建副本');
            await load();
        } catch (e: any) {
            notifyError(e, '复制失败');
        }
    };

    const doDelete = async (row: SkeletonTemplate, force = false) => {
        try {
            const r = await skeletonsApi.remove(row.id, force);
            message.success(r.detached_projects
                ? `骨架已删除，${r.detached_projects} 个项目保留快照继续可用`
                : '骨架已删除');
            setDeleting(null);
            await load();
        } catch (e: any) {
            if (e?.response?.status === 409) {
                setDeleting(row);
                return;
            }
            notifyError(e, '删除失败');
        }
    };

    const columns = [
        {
            title: '骨架', dataIndex: 'name',
            render: (_: any, row: SkeletonTemplate) => (
                <div className="min-w-0">
                    <div className="flex items-center gap-2">
                        <span className="truncate font-medium text-[#1F2A44]">{row.name}</span>
                        <Tag style={{ marginInlineEnd: 0 }}>{SOURCE_LABEL[row.source || ''] || row.source || '手工'}</Tag>
                        {row.usage_count > 0 && (
                            <Tag color="blue" style={{ marginInlineEnd: 0 }}>被 {row.usage_count} 个项目使用</Tag>
                        )}
                    </div>
                    {row.description && (
                        <div className="mt-0.5 truncate text-[12px] text-[#8A94AB]">{row.description}</div>
                    )}
                </div>
            ),
        },
        {
            title: '规模', width: 190,
            render: (_: any, row: SkeletonTemplate) => (
                <span className="text-[12px] text-[#52607A]">
                    <b style={{ color: '#2F62D8' }}>{row.class_count}</b> 类 ·{' '}
                    <b style={{ color: '#0E8A6D' }}>{row.relation_count}</b> 关系 ·{' '}
                    <b style={{ color: '#B8790F' }}>{row.property_count}</b> 属性
                </span>
            ),
        },
        { title: '更新时间', dataIndex: 'updated_at', width: 150, render: (v: string) => fmtDate(v) },
        {
            title: '操作', width: 190,
            render: (_: any, row: SkeletonTemplate) => (
                <Space size={2}>
                    <Button size="small" type="link" icon={<EditOutlined />} onClick={() => void openEdit(row)}>
                        编辑
                    </Button>
                    <Button size="small" type="link" icon={<CopyOutlined />} onClick={() => void duplicate(row)}>
                        复制
                    </Button>
                    <Popconfirm
                        title="删除这个骨架？"
                        description={row.usage_count > 0
                            ? `有 ${row.usage_count} 个项目在用；删除后它们会保留快照继续可用，但不能再重新应用该骨架。`
                            : '删除后不可恢复。'}
                        okText="删除" cancelText="取消" okButtonProps={{ danger: true }}
                        onConfirm={() => void doDelete(row)}
                    >
                        <Button size="small" type="link" danger icon={<DeleteOutlined />}>删除</Button>
                    </Popconfirm>
                </Space>
            ),
        },
    ];

    return (
        <div className="flex h-full flex-col">
            <Navbar breadcrumbs={breadcrumbs} />
            <PageScroll>
                <TechHero
                    compact tone="light"
                    title="骨架管理"
                    titleSuffix="SKELETON LIBRARY"
                    subtitle="维护可复用的本体骨架：类、关系、属性（名称 + 数据类型 + 枚举 + 必填）。新建或切换项目骨架时直接选用，构建会跳过骨架提炼、实例严格按骨架生成。"
                    showConstellation={items.length > 0}
                    actions={(
                        <Space>
                            <Button icon={<ReloadOutlined />} onClick={() => void load()} loading={loading}>刷新</Button>
                            <Button type="primary" icon={<PlusOutlined />} onClick={openCreate}>新建骨架</Button>
                        </Space>
                    )}
                />
                <Card size="small" style={{ marginTop: 16 }}>
                    {loading && items.length === 0 ? (
                        <div className="flex justify-center py-16"><Spin /></div>
                    ) : items.length === 0 ? (
                        <Empty description="还没有骨架">
                            <Button type="primary" icon={<PlusOutlined />} onClick={openCreate}>新建第一个骨架</Button>
                        </Empty>
                    ) : (
                        <Table size="small" rowKey="id" dataSource={items} columns={columns as any}
                               pagination={false} />
                    )}
                </Card>
            </PageScroll>

            <Drawer
                title={editing ? `编辑骨架 · ${editing.name}` : '新建骨架'}
                width={900}
                open={drawerOpen}
                onClose={() => setDrawerOpen(false)}
                extra={(
                    <Space>
                        <Button onClick={() => setDrawerOpen(false)}>取消</Button>
                        <Button type="primary" loading={saving} onClick={() => {
                            if (tab === 'file') {
                                message.info('请在「上传文件」页签选择文件，或切回表格/JSON 后保存');
                                return;
                            }
                            void save();
                        }}>
                            保存骨架
                        </Button>
                    </Space>
                )}
            >
                <div className="mb-3 grid grid-cols-1 gap-3 md:grid-cols-3">
                    <div>
                        <div className="mb-1 text-[12px] text-[#52607A]">骨架名称</div>
                        <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="如 销售合同骨架" />
                    </div>
                    <div className="md:col-span-2">
                        <div className="mb-1 text-[12px] text-[#52607A]">说明（可选）</div>
                        <Input value={description} onChange={(e) => setDescription(e.target.value)}
                               placeholder="这个骨架适用的业务范围" />
                    </div>
                </div>
                <Tabs
                    activeKey={tab}
                    onChange={(k) => setTab(k as any)}
                    items={[
                        {
                            key: 'table',
                            label: '在线编辑',
                            children: (
                                <div>
                                    <div className="mb-2 text-xs" style={{ color: '#8A94AB' }}>
                                        类 → 关系 → 属性分开编辑；属性按「名称 + 数据类型 + 枚举值 + 必填」定义。
                                        保存后可在新建项目时选用。
                                    </div>
                                    <SkeletonAssetEditor value={editor} onChange={setEditor} />
                                </div>
                            ),
                        },
                        {
                            key: 'paste',
                            label: '粘贴 JSON',
                            children: (
                                <div>
                                    <div className="mb-2 flex items-center justify-between gap-3 text-xs" style={{ color: '#8A94AB' }}>
                                        <span>粘贴大模型生成的骨架 JSON（classes / object_properties / datatype_properties）。</span>
                                        <Button size="small" onClick={() => void navigator.clipboard.writeText(
                                            '你是本体建模助手。请只输出一个 JSON 对象：'
                                            + '{"classes":[{"label":"类名","definition":"定义","parent":"父类或空",'
                                            + '"properties":[{"name":"属性名","data_type":"string|integer|float|boolean|date|enum",'
                                            + '"enum_values":["..."],"required":false}]}],'
                                            + '"object_properties":[{"label":"关系名","domain":"起点类","range":"终点类"}]}。'
                                            + '使用简体中文命名；parent/domain/range 必须在 classes 中；只输出 JSON。',
                                        ).then(() => message.success('提示词已复制')).catch(() => message.warning('复制失败'))}>
                                            复制提示词
                                        </Button>
                                    </div>
                                    <Input.TextArea rows={16} value={jsonText}
                                                    onChange={(e) => setJsonText(e.target.value)}
                                                    placeholder={'{"classes":[{"label":"合同","definition":"法律合同","properties":[{"name":"金额","data_type":"float"}]}],"object_properties":[]}'}
                                                    style={{ fontFamily: 'monospace', fontSize: 12 }} />
                                </div>
                            ),
                        },
                        {
                            key: 'file',
                            label: '上传文件',
                            children: (
                                <div>
                                    <div className="mb-2 flex flex-wrap items-center gap-2 text-xs" style={{ color: '#8A94AB' }}>
                                        <span>支持 JSON（大模型契约）、Excel/CSV（元素类型/名称/父类/目标类/属性类型）、TTL/OWL。</span>
                                        <Button size="small" onClick={() => void downloadJsonTemplate()}>下载 JSON 模板</Button>
                                        <Button size="small" onClick={() => void downloadXlsxTemplate()}>下载 Excel 模板</Button>
                                    </div>
                                    <div className="mb-2 text-xs" style={{ color: '#8A94AB' }}>
                                        模板内含“客户/账户/持有”示例；按同样列名填写后上传即可。名称留空时用文件名。
                                    </div>
                                    <Upload.Dragger accept=".json,.csv,.tsv,.xlsx,.xlsm,.ttl,.owl,.rdf,.n3,.nt,.jsonld"
                                                    maxCount={1}
                                                    beforeUpload={(f) => { void uploadFile(f as File); return false; }}
                                                    fileList={[]}>
                                        <p className="ant-upload-drag-icon"><CloudUploadOutlined /></p>
                                        <p className="ant-upload-text">点击或拖入骨架文件</p>
                                        <p className="ant-upload-hint">不超过 8MB；导入后可在列表中继续编辑</p>
                                    </Upload.Dragger>
                                </div>
                            ),
                        },
                    ]}
                />
            </Drawer>

            <Modal
                title="该骨架正被项目使用"
                open={!!deleting}
                onCancel={() => setDeleting(null)}
                okText="仍然删除（项目保留快照）"
                okButtonProps={{ danger: true }}
                onOk={() => deleting && void doDelete(deleting, true)}
            >
                <div className="flex items-start gap-2 text-sm">
                    <WarningOutlined className="mt-0.5" style={{ color: '#B8790F' }} />
                    <div>
                        骨架「{deleting?.name}」被 {deleting?.usage_count} 个项目引用。删除后：
                        <ul className="mt-1 list-disc pl-5 text-[12.5px] text-[#52607A]">
                            <li>这些项目已应用的骨架快照仍然有效，可以继续构建；</li>
                            <li>但项目不能再"重新应用"这个骨架，也不能在骨架管理里继续编辑它。</li>
                        </ul>
                    </div>
                </div>
            </Modal>
        </div>
    );
};

export default SkeletonManagementPage;
