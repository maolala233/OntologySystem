/**
 * R29 骨架管理（非专家模式）：/skeletons
 *
 * 「我的项目」页入口进入；骨架是可复用 TBox 资产，项目新建/切换时应用。
 * 三个创建方式：在线表格（属性分名称/类型/枚举/必填）、粘贴大模型生成的 JSON、
 * 上传 JSON/Excel/CSV/TTL。列表显示规模与被多少项目使用。
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import {
    Button, Drawer, Input, Modal, Popconfirm, Space, Table, Tabs, Upload,
} from 'antd';
import {
    ApartmentOutlined, CloudUploadOutlined, ClusterOutlined, CopyOutlined, DeleteOutlined,
    EditOutlined, NodeIndexOutlined, PlusOutlined, ProjectOutlined, QuestionCircleOutlined, ReloadOutlined, TagsOutlined,
} from '@ant-design/icons';

import Navbar from '../components/Layout/Navbar';
import PageScroll from '../components/Layout/PageScroll';
import TechHero from '../components/TechHero';
import DecoConstellation from '../components/DecoConstellation';
import {
    Note, PageLoading, SectionHead, StatBand, TkTag, TONE_INK, type ConsoleTone,
} from '../shared/consoleUi';
import EllipsisTip from '../shared/EllipsisTip';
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

/** 来源标签语气：与站内 TKTag 同一组冷调色，不使用 antd 预设色 */
const SOURCE_TONE: Record<string, ConsoleTone> = {
    manual: 'brand',
    import_json: 'violet',
    import_file: 'cyan',
    import_ttl: 'amber',
    from_project: 'quiet',
};

const fmtDate = (v?: string | null) => (v ? v.slice(0, 16).replace('T', ' ') : '—');

const SkeletonManagementPage: React.FC = () => {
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
    const [importPreview, setImportPreview] = useState<{
        class_count: number; relation_count: number; property_count: number;
        source?: string;
    } | null>(null);
    const [saving, setSaving] = useState(false);
    const [deleting, setDeleting] = useState<SkeletonTemplate | null>(null);

    const switchTab = (k: 'table' | 'paste' | 'file') => {
        // 切页签前先移走焦点：当前聚焦的按钮在即将隐藏的 tabpane 里时，
        // antd 给 pane 加 aria-hidden 会触发浏览器可访问性告警。
        if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
        setTab(k);
    };

    // 骨架管理是「我的项目」的二级页面：面包屑与项目详情页保持一致（首页 / 我的项目 / 当前页）
    const breadcrumbs = [
        { title: '首页', path: '/' },
        { title: '我的项目', path: '/my-projects' },
        { title: '骨架管理' },
    ];

    // 指标带：全部骨架的类 / 关系 / 属性合计与被引用次数（客户端聚合，随列表同步）
    const totals = useMemo(() => items.reduce((acc, it) => {
        acc.classes += it.class_count || 0;
        acc.relations += it.relation_count || 0;
        acc.properties += it.property_count || 0;
        acc.usage += it.usage_count || 0;
        return acc;
    }, { classes: 0, relations: 0, properties: 0, usage: 0 }), [items]);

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
        setImportPreview(null);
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
            setImportPreview(null);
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
            // 来源跟着导入方式走：上传 TTL 就记 TTL/OWL 导入，不要在列表里显示成「在线编辑」
            const source = importPreview?.source;
            if (editing) {
                await skeletonsApi.update(editing.id, {
                    name: finalName, description, schema,
                    ...(source ? { source } : {}),
                });
                message.success('骨架已更新；已应用该骨架的项目需「重新应用」才会生效');
            } else {
                await skeletonsApi.create({
                    name: finalName, description, schema,
                    ...(source ? { source } : {}),
                });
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
            // 只解析预览，不落库：编辑已有骨架时点「取消」必须保持旧版本，
            // 只有点「保存」才真正新建/覆盖（2026-12-07 反馈）。
            const preview = await skeletonsApi.importFile(file, {
                name: name.trim() || undefined,
                description: description || undefined,
                dryRun: true,
            });
            message.success(`文件已解析：${preview.class_count} 类 / ${preview.relation_count} 关系`
                + '，已载入编辑器，点「保存」后生效');
            setImportPreview({
                class_count: preview.class_count,
                relation_count: preview.relation_count,
                property_count: preview.property_count ?? 0,
                source: (preview as any).source,
            });
            // 保留当前编辑对象：编辑模式下保存=覆盖这份；新建模式保存=新建
            setEditor(schemaToEditor(preview.schema || {}));
            if (!name.trim()) {
                setName(preview.suggested_name || editing?.name || '');
            }
            setJsonText(JSON.stringify(preview.schema || {}, null, 2));
            void load();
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

    const handleSaveClick = () => {
        if (tab === 'file' && !importPreview) {
            message.info('请先在「上传文件」页签选择文件');
            return;
        }
        // 文件页签已有解析结果时，直接保存编辑器里的预览内容（新建/覆盖都在这一步生效）
        void save();
    };

    const columns = [
        {
            title: '骨架', dataIndex: 'name', width: 320,
            render: (_: any, row: SkeletonTemplate) => (
                <div className="flex min-w-0 items-center gap-2">
                    <span
                        className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-[13px]"
                        style={{ background: 'rgba(91,141,239,0.10)', color: '#2A57C6' }}
                    >
                        <ApartmentOutlined />
                    </span>
                    <EllipsisTip
                        text={row.name}
                        className="min-w-0 max-w-[180px] text-[13px] font-semibold text-[#1F2A44] cursor-default"
                    />
                    <TkTag tone={SOURCE_TONE[row.source || ''] || 'quiet'}>
                        {SOURCE_LABEL[row.source || ''] || row.source || '手工'}
                    </TkTag>
                    {row.usage_count > 0 && (
                        <TkTag tone="brand" mono>{row.usage_count} 项目</TkTag>
                    )}
                </div>
            ),
        },
        {
            /* 说明独立成列（与「知识域管理」描述列一致）：单行截断，
               首列不再承担两行内容，整张表的行高因此收紧 */
            title: '说明', dataIndex: 'description',
            ellipsis: { showTitle: false },
            onHeaderCell: () => ({ title: '' }),
            render: (v?: string) => (
                <EllipsisTip text={v} fallback="—" className="text-[12.5px] text-[#66738F] cursor-default" />
            ),
        },
        {
            /* 定宽的短内容列居中（与「我的项目」列表同一约定）：
               左对齐会在列右侧留下大块空白，只有「骨架 / 说明」这类文本列保持左对齐 */
            title: '规模', width: 260, align: 'center' as const,
            render: (_: any, row: SkeletonTemplate) => (
                <div className="flex items-center justify-center gap-2.5">
                    {[
                        { value: row.class_count, label: '类', color: TONE_INK.violet },
                        { value: row.relation_count, label: '关系', color: TONE_INK.cyan },
                        { value: row.property_count, label: '属性', color: TONE_INK.amber },
                    ].map((it, i) => (
                        <span
                            key={it.label}
                            className={`flex items-baseline gap-1 whitespace-nowrap ${i > 0 ? 'border-l border-[rgba(91,141,239,0.14)] pl-2.5' : ''}`}
                        >
                            <b className="tk-mono text-[13.5px] font-semibold" style={{ color: it.color }}>{it.value}</b>
                            <span className="text-[11px] text-[#8A94AB]">{it.label}</span>
                        </span>
                    ))}
                </div>
            ),
        },
        {
            title: '更新时间', dataIndex: 'updated_at', width: 150, align: 'center' as const,
            render: (v: string) => <span className="tk-mono text-[12px] text-[#8A94AB]">{fmtDate(v)}</span>,
        },
        {
            /* 三个链接按钮（编辑 / 创建副本 / 删除）合计约 226px，
               居中后左右各留约 17px 呼吸；列宽留足内边距，避免内容顶出单元格 */
            title: '操作', width: 260, align: 'center' as const,
            render: (_: any, row: SkeletonTemplate) => (
                <Space size={0}>
                    <Button size="small" type="link" icon={<EditOutlined />} onClick={() => void openEdit(row)}>
                        编辑
                    </Button>
                    <Popconfirm
                        title={`确认创建「${row.name}」的副本？`}
                        description={`将复制一份独立的骨架资产，类、关系、属性完整保留，默认命名为「${row.name} 副本」；原骨架和正在使用它的项目不受影响。`}
                        okText="创建副本" cancelText="取消"
                        icon={<QuestionCircleOutlined style={{ color: '#2A57C6' }} />}
                        placement="topRight"
                        styles={{ body: { maxWidth: 380 } }}
                        onConfirm={() => void duplicate(row)}
                    >
                        <Button size="small" type="link" icon={<CopyOutlined />}>
                            创建副本
                        </Button>
                    </Popconfirm>
                    <Popconfirm
                        title={`确认删除「${row.name}」？`}
                        description={row.usage_count > 0
                            ? `该骨架正被 ${row.usage_count} 个项目使用。删除后这些项目仍保留已应用的骨架快照、可以继续构建，但不能再次应用或编辑这个骨架。`
                            : '删除后不可恢复，骨架中的类、关系、属性定义会一并删除。'}
                        okText="删除" cancelText="取消" okButtonProps={{ danger: true }}
                        placement="topRight"
                        styles={{ body: { maxWidth: 380 } }}
                        onConfirm={() => void doDelete(row)}
                    >
                        <Button size="small" type="link" danger icon={<DeleteOutlined />}>删除</Button>
                    </Popconfirm>
                </Space>
            ),
        },
    ];

    return (
        <div className="flex h-full flex-col app-canvas">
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
                            <Button className="tk-soft-btn" icon={<ReloadOutlined />} onClick={() => void load()} loading={loading}>
                                刷新
                            </Button>
                            <Button type="primary" className="tk-primary-btn" icon={<PlusOutlined />} onClick={openCreate}>
                                新建骨架
                            </Button>
                        </Space>
                    )}
                />

                {/* 指标带：与「我的项目 / 知识域管理」同一件面板装饰语言——
                    发光圆点 + 彩色等宽数字 + 竖线分列 */}
                <StatBand
                    className="mb-3"
                    items={[
                        { label: '骨架总数', value: items.length, tone: 'brand', icon: <ApartmentOutlined />, hint: '可复用的 TBox 资产' },
                        { label: '类', value: totals.classes, tone: 'violet', icon: <ClusterOutlined />, hint: '全部骨架合计' },
                        { label: '关系', value: totals.relations, tone: 'cyan', icon: <NodeIndexOutlined />, hint: '全部骨架合计' },
                        { label: '属性', value: totals.properties, tone: 'amber', icon: <TagsOutlined />, hint: '全部骨架合计' },
                        { label: '引用项目', value: totals.usage, tone: 'quiet', icon: <ProjectOutlined />, hint: '应用过骨架的项目数' },
                    ]}
                />

                {loading && items.length === 0 ? (
                    <PageLoading hint="正在加载骨架…" />
                ) : items.length === 0 ? (
                    /* 空态不画表格：白色表头 + 占位单元格在浅蓝画布上太突兀，
                       改成一张带星座线稿的冷调面板（与构建面板的空态同一套语言） */
                    <div
                        className="surface-card relative overflow-hidden"
                        style={{
                            background:
                                'radial-gradient(520px 220px at 50% 0%, rgba(91,141,239,0.12), transparent 70%),'
                                + 'linear-gradient(150deg, #FBFDFF 0%, #F3F8FF 60%, #EEF5FE 100%)',
                        }}
                    >
                        <DecoConstellation
                            id="skel-empty"
                            className="pointer-events-none absolute -bottom-8 -right-6 h-[150px] w-[420px] opacity-60"
                            style={{ transform: 'scaleY(-1)' }}
                        />
                        <div className="relative flex flex-col items-center justify-center px-4 py-16 text-center">
                            <span
                                className="flex h-14 w-14 items-center justify-center rounded-2xl text-[22px] text-[#2F62D8]"
                                style={{ background: 'linear-gradient(135deg, rgba(91,141,239,0.16), rgba(139,92,246,0.10))' }}
                            >
                                <ApartmentOutlined />
                            </span>
                            <div className="mt-3 text-[14px] font-semibold text-[#0F172A]">还没有骨架</div>
                            <div className="mt-1 max-w-[640px] text-[12.5px] leading-5 text-[#66738F]">
                                骨架是可复用的 TBox 资产：类、关系、属性一次定义，新建项目时直接选用，构建会跳过骨架提炼。
                            </div>
                            <div className="mt-4 flex flex-wrap items-center justify-center gap-2">
                                <Button type="primary" className="tk-primary-btn" icon={<PlusOutlined />} onClick={openCreate}>
                                    新建第一个骨架
                                </Button>
                                <Button className="tk-soft-btn" onClick={() => { openCreate(); setTab('file'); }}>
                                    从文件导入
                                </Button>
                            </div>
                        </div>
                    </div>
                ) : (
                    /* 冷蓝表体：与「我的项目 / 知识域管理」列表同一套表头、行 hover 与首末列呼吸 */
                    <div className="surface-card tk-table">
                        <Table
                            size="middle"
                            rowKey="id"
                            dataSource={items}
                            columns={columns as any}
                            /* 窄屏（<960）横向滚动，宽屏仍铺满卡片 */
                            scroll={{ x: 960 }}
                            pagination={{
                                pageSize: 10,
                                showSizeChanger: false,
                                showTotal: (t) => `共 ${t} 个骨架`,
                            }}
                        />
                    </div>
                )}
            </PageScroll>

            <Drawer
                title={(
                    <span className="flex min-w-0 items-center gap-2">
                        <span
                            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-[13px]"
                            style={{ background: 'rgba(91,141,239,0.10)', color: '#2A57C6' }}
                        >
                            <ApartmentOutlined />
                        </span>
                        <span className="truncate">{editing ? `编辑骨架 · ${editing.name}` : '新建骨架'}</span>
                    </span>
                )}
                width={920}
                open={drawerOpen}
                onClose={() => setDrawerOpen(false)}
                styles={{ header: { padding: '10px 24px' }, body: { padding: '14px 24px 12px' } }}
                footer={(
                    <div className="flex w-full flex-wrap items-center justify-between gap-2">
                        <span className="text-[12.5px] text-[#8A94AB]">保存后可在新建项目时选用</span>
                        <Space>
                            <Button onClick={() => setDrawerOpen(false)}>取消</Button>
                            <Button type="primary" loading={saving} onClick={handleSaveClick}>保存骨架</Button>
                        </Space>
                    </div>
                )}
            >
                <div className="tk-controls space-y-3">
                    <Note tone="quiet">
                        <div className="text-[12.5px] text-[#52607A]">
                            骨架是可复用的 TBox 资产：<span className="tk-note-title">类、关系、属性</span>（名称 + 数据类型 + 枚举 + 必填）。
                            项目新建或切换骨架时直接选用，构建会跳过骨架提炼、实例严格按骨架生成。
                        </div>
                    </Note>

                    {/* 抽屉内分区卡：在冷白纸面里再压一层极淡的冷蓝（右上柔光 + 底部冷白渐变），
                        与抽屉主背景拉开层次，又不至于像「表单弹窗」那样整块压蓝 */}
                    <section
                        className="surface-card p-4"
                        style={{
                            background:
                                'radial-gradient(260px 140px at 100% 0%, rgba(91,141,239,0.10), transparent 72%),'
                                + 'linear-gradient(180deg, #FFFFFF 0%, #F7FAFF 100%)',
                        }}
                    >
                        <SectionHead title="基本信息" hint="名称必填，说明可选" />
                        <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-3">
                            <div>
                                <span className="tk-field-label">骨架名称</span>
                                <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="如 销售合同骨架" />
                            </div>
                            <div className="md:col-span-2">
                                <span className="tk-field-label">说明（可选）</span>
                                <Input value={description} onChange={(e) => setDescription(e.target.value)}
                                       placeholder="这个骨架适用的业务范围" />
                            </div>
                        </div>
                    </section>

                    <section>
                        <SectionHead
                            title="骨架结构"
                            hint="在线编辑 / 粘贴 JSON / 上传文件，三种方式任选其一"
                            className="mb-2"
                        />
                        <Tabs
                            activeKey={tab}
                            onChange={(k) => switchTab(k as any)}
                            items={[
                                {
                                    key: 'table',
                                    label: '在线编辑',
                                    children: (
                                        <div>
                                            <div className="mb-2 flex flex-wrap items-center gap-1.5 text-xs text-[#8A94AB]">
                                                <span className="tk-chip tk-chip--quiet">类 → 关系 → 属性</span>
                                                <span>分开编辑；属性按「名称 + 数据类型 + 枚举值 + 必填」定义，保存后可在新建项目时选用。</span>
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
                                            <div className="mb-2 text-xs text-[#8A94AB]">
                                                粘贴大模型生成的骨架 JSON（classes / object_properties / datatype_properties）；
                                                平台导出的 schema 包装也能直接识别。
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
                                            <Note className="mb-2">
                                                <div className="flex flex-wrap items-center gap-2">
                                                    <span>支持 JSON（classes 契约或平台导出的 schema 包装）、Excel/CSV、TTL/OWL；TTL 的 domain/range 用 URI、英文短名或中文类名都能识别。</span>
                                                    <Space size={6}>
                                                        <Button size="small" className="tk-soft-btn" onClick={() => void downloadJsonTemplate()}>
                                                            下载 JSON 模板
                                                        </Button>
                                                        <Button size="small" className="tk-soft-btn" onClick={() => void downloadXlsxTemplate()}>
                                                            下载 Excel 模板
                                                        </Button>
                                                    </Space>
                                                </div>
                                            </Note>
                                            <div className="mb-2 text-xs text-[#8A94AB]">
                                                模板内含“客户 / 账户 / 持有”示例；按同样列名填写后上传即可。名称留空时用文件名。
                                            </div>
                                            <Upload.Dragger accept=".json,.csv,.tsv,.xlsx,.xlsm,.ttl,.owl,.rdf,.n3,.nt,.jsonld"
                                                            maxCount={1}
                                                            beforeUpload={(f) => { void uploadFile(f as File); return false; }}
                                                            fileList={[]}>
                                                <p className="ant-upload-drag-icon"><CloudUploadOutlined /></p>
                                                <p className="ant-upload-text">点击或拖入骨架文件</p>
                                                <p className="ant-upload-hint">不超过 8MB；解析后先预览，点「保存」才生效</p>
                                            </Upload.Dragger>
                                            {importPreview && (
                                                <Note className="mt-3">
                                                    <div className="flex flex-wrap items-center gap-2 text-[12.5px]">
                                                        <span>
                                                            已解析：<b>{importPreview.class_count}</b> 类 /
                                                            {' '}<b>{importPreview.relation_count}</b> 关系 /
                                                            {' '}<b>{importPreview.property_count}</b> 个属性。
                                                            还没有写入，点底部「保存」才新建/覆盖。
                                                        </span>
                                                        <Button size="small" className="tk-soft-btn"
                                                                onClick={() => switchTab('table')}>
                                                            在编辑器中查看
                                                        </Button>
                                                    </div>
                                                </Note>
                                            )}
                                        </div>
                                    ),
                                },
                            ]}
                        />
                    </section>
                </div>
            </Drawer>

            <Modal
                title="确认删除正在使用的骨架？"
                open={!!deleting}
                onCancel={() => setDeleting(null)}
                okText="仍然删除（项目保留快照）"
                okButtonProps={{ danger: true }}
                onOk={() => deleting && void doDelete(deleting, true)}
            >
                <Note tone="amber">
                    <div className="text-[13px] text-[#3D4B66]">
                        骨架「<b>{deleting?.name}</b>」正被 <b className="tk-mono">{deleting?.usage_count}</b> 个项目使用。删除后：
                        <ul className="mt-1 list-disc pl-5 text-[12.5px] text-[#52607A]">
                            <li>这些项目会保留已应用的骨架快照，可以继续构建；</li>
                            <li>但不能再重新应用或编辑这个骨架。</li>
                        </ul>
                    </div>
                </Note>
            </Modal>
        </div>
    );
};

export default SkeletonManagementPage;
