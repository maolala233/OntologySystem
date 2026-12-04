/**
 * 构建器 · 文档解析 Tab（05 §6.4）：上传（弹窗只选文件；解析方法自动路由）
 * → 上传完自动跑一键管线（解析→抽取→AI 自动处理，见 PipelinePanel）
 * → 分块列表（游标分页）→ 删除/下载。数据源：M3-1/M3-2 documents API。
 * 专家路径保留：列表逐文档「解析」抽屉可指定解析后端与 chunk 参数。
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Button, Card, Collapse, Drawer, Modal, Popconfirm, Radio, Select, Space, Table, Tag, Tooltip, Upload, Input } from 'antd';
import { UPLOAD_ACCEPT, UPLOAD_EXTS, UPLOAD_TYPE_LABEL, MAX_UPLOAD_BYTES, MAX_UPLOAD_LABEL } from './uploadFormats';
import { message, infoModal, notifyError } from '../../../shared/feedback';
import {
    CloudUploadOutlined, DeleteOutlined, DownloadOutlined, FileTextOutlined,
    InboxOutlined, ReloadOutlined, ScissorOutlined, ThunderboltOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';

import { DocumentChunkRow, DocumentRow, documentsApi } from '../../../api/documents';
import { pipelineApi } from '../../../api/pipeline';

const { TextArea } = Input;

const STATUS_TAG: Record<string, { color: string; text: string }> = {
    uploaded: { color: 'default', text: '待解析' },
    parsing: { color: 'processing', text: '解析中' },
    parsed: { color: 'success', text: '已解析' },
    failed: { color: 'error', text: '失败' },
};

const BACKEND_OPTIONS = [
    { value: 'auto', label: 'auto（自动路由，扫描件走 OCR）' },
    { value: 'docling', label: 'docling（文本 PDF/Office）' },
    { value: 'docling_ocr', label: 'docling_ocr（扫描件 OCR）' },
    { value: 'vl_model', label: 'vl_model（视觉模型）' },
    { value: 'native', label: 'native（纯文本快速）' },
];

interface Props {
    projectId: number;
    /** 解析完成回调（供 BuilderPage 顶部提示刷新等） */
    onChanged?: () => void;
}

const DocumentsTab: React.FC<Props> = ({ projectId, onChanged }) => {
    const [docs, setDocs] = useState<DocumentRow[]>([]);
    const [loading, setLoading] = useState(false);
    const uploadingRef = useRef(false);
    const [parseDrawer, setParseDrawer] = useState<DocumentRow | null>(null);
    const [backend, setBackend] = useState('auto');
    const [chunkSize, setChunkSize] = useState('2000');
    // 上传弹窗：只选文件（解析方法自动路由 + 上传完自动进一键管线；
    // 高级折叠项供专家手动覆盖解析方法/时机）
    const [uploadOpen, setUploadOpen] = useState(false);
    const [pendingFiles, setPendingFiles] = useState<File[]>([]);
    const [uploadBackend, setUploadBackend] = useState('auto');
    const [uploadMode, setUploadMode] = useState<'parse' | 'defer'>('parse');
    const [chunksDoc, setChunksDoc] = useState<DocumentRow | null>(null);
    const [chunks, setChunks] = useState<DocumentChunkRow[]>([]);
    const [nextCursor, setNextCursor] = useState<number | null>(null);
    const [chunksLoading, setChunksLoading] = useState(false);

    const load = useCallback(async () => {
        setLoading(true);
        try {
            const r = await documentsApi.list(projectId);
            setDocs(r.documents || []);
        } catch (e: any) {
            notifyError(e, '加载文档列表失败');
        } finally {
            setLoading(false);
        }
    }, [projectId]);

    useEffect(() => { load(); }, [load]);

    // 解析中/上传中的文档每 3s 刷新，直到无活动任务
    useEffect(() => {
        if (!docs.some((d) => d.parse_status === 'parsing')) return;
        const t = setInterval(load, 3000);
        return () => clearInterval(t);
    }, [docs, load]);

    const handleUpload = async () => {
        if (pendingFiles.length === 0) return;
        uploadingRef.current = true;
        try {
            const autoParse = uploadMode === 'parse';
            const r = await documentsApi.upload(projectId, pendingFiles, autoParse, uploadBackend);
            setUploadOpen(false);
            setPendingFiles([]);
            load();
            onChanged?.();
            const _rep = r.replaced?.length
                ? `；同名文件已更新 ${r.replaced.length} 个，旧版本已停用并重新解析`
                : '';
            if (autoParse) {
                // 上传完自动进一键管线（解析已在跑，管线幂等接管后续阶段）；
                // 管线启动失败（模块未开通等）不影响解析本身，静默即可
                try {
                    await pipelineApi.runWhenIdle(projectId, undefined,
                        () => message.info('上次构建正在停止，停止后会自动开始新构建…'));
                    message.success(
                        `已上传 ${r.saved?.length ?? 0} 个文档${_rep}；一键构建已启动，完成后确认高优先级结果即可`);
                    // 管线锁已在 dispatch 时写入，再刷新状态；换任务后页面不应停留在旧 completed
                    onChanged?.();
                } catch {
                    message.success(`已上传 ${r.saved?.length ?? 0} 个文档${_rep}，解析任务已派发`);
                }
            } else {
                message.success(`已上传 ${r.saved?.length ?? 0} 个文档${_rep}（待解析，可在列表点「解析」开始）`);
            }
        } catch (e: any) {
            const code = e.response?.data?.error?.code;
            if (code === 'DUPLICATE_UPLOAD') {
                infoModal({
                    title: '秒传命中',
                    content: '相同内容的文档已存在于本项目，已直接复用，无需重复上传。',
                });
                setUploadOpen(false);
                setPendingFiles([]);
                load();
            } else {
                notifyError(e, '上传失败');
            }
        } finally {
            uploadingRef.current = false;
        }
    };

    /** 已解析但尚未构建/需重新构建 → 一键管线（骨架已有则自动跳过重抽） */
    const startPipeline = async () => {
        try {
            const r = await pipelineApi.runWhenIdle(projectId, undefined,
                () => message.info('上次构建正在停止，停止后会自动开始新构建…'));
            message.success((r as any).queued_after_stop
                ? '上次构建已停止，新的构建已开始'
                : '一键构建已启动，进度见上方「快速开始」面板');
            onChanged?.();
        } catch (e: any) {
            notifyError(e, '启动失败');
        }
    };

    const handleParse = async () => {
        if (!parseDrawer) return;
        try {
            const opts: any = { backend };
            if (chunkSize && Number(chunkSize) > 0) opts.chunk_size = Number(chunkSize);
            await documentsApi.parse(projectId, parseDrawer.id, opts);
            message.success('解析任务已派发');
            setParseDrawer(null);
            load();
        } catch (e: any) {
            notifyError(e, '派发解析失败');
        }
    };

    const openChunks = async (doc: DocumentRow) => {
        setChunksDoc(doc);
        setChunks([]);
        setNextCursor(null);
        setChunksLoading(true);
        try {
            const r = await documentsApi.chunks(projectId, doc.id);
            setChunks(r.chunks);
            setNextCursor(r.next_cursor);
        } finally {
            setChunksLoading(false);
        }
    };

    const loadMoreChunks = async () => {
        if (!chunksDoc || nextCursor == null) return;
        setChunksLoading(true);
        try {
            const r = await documentsApi.chunks(projectId, chunksDoc.id, nextCursor);
            setChunks((prev) => [...prev, ...r.chunks]);
            setNextCursor(r.next_cursor);
        } finally {
            setChunksLoading(false);
        }
    };

    const handleDelete = async (doc: DocumentRow) => {
        try {
            await documentsApi.remove(projectId, doc.id);
            message.success('文档已删除');
            load();
            onChanged?.();
        } catch (e: any) {
            notifyError(e, '文档删除失败');
        }
    };

    const columns: ColumnsType<DocumentRow> = [
        {
            title: '文档', dataIndex: 'filename', key: 'filename', ellipsis: true,
            render: (_, d) => (
                <Space>
                    <FileTextOutlined />
                    <span>{d.filename}</span>
                </Space>
            ),
        },
        {
            title: '状态', dataIndex: 'parse_status', key: 'parse_status', width: 100,
            render: (s: string, d) => (
                <Tooltip title={s === 'failed' ? (d.parse_error || '').slice(0, 300) : undefined}>
                    <Tag color={STATUS_TAG[s]?.color}>{STATUS_TAG[s]?.text || s}</Tag>
                </Tooltip>
            ),
        },
        { title: '页数', dataIndex: 'page_count', key: 'page_count', width: 70, render: (v) => v ?? '-' },
        { title: '语言', dataIndex: 'language', key: 'language', width: 80, render: (v) => v || '-' },
        { title: '分块', dataIndex: 'chunk_count', key: 'chunk_count', width: 80, render: (v) => v ?? 0 },
        { title: '解析器', dataIndex: 'parse_backend', key: 'parse_backend', width: 110, render: (v) => v || '-' },
        {
            title: '操作', key: 'actions', width: 240,
            render: (_, d) => (
                <Space>
                    <Button size="small" icon={<ScissorOutlined />}
                            disabled={d.parse_status === 'parsing'}
                            onClick={() => setParseDrawer(d)}>解析</Button>
                    <Button size="small" disabled={(d.chunk_count ?? 0) === 0}
                            onClick={() => openChunks(d)}>分块</Button>
                    <Tooltip title="下载原件">
                        <Button size="small" icon={<DownloadOutlined />}
                                disabled={!d.storage_key}
                                onClick={() => documentsApi.download(projectId, d.id, d.filename).catch((e) => notifyError(e, '原件下载失败'))} />
                    </Tooltip>
                    <Popconfirm
                        title="确认删除该文档？"
                        description={(
                            <div className="max-w-[240px]">
                                <div className="font-medium mb-0.5">影响范围说明</div>
                                <div>该文档的解析结果、全部分块及其证据引用将一并删除；</div>
                                <div>已抽取的图谱数据不受影响，但相关溯源记录将无法再定位到原文。</div>
                            </div>
                        )}
                        okText="删除" okButtonProps={{ danger: true }} cancelText="取消"
                        onConfirm={() => handleDelete(d)}
                    >
                        <Button size="small" danger icon={<DeleteOutlined />} />
                    </Popconfirm>
                </Space>
            ),
        },
    ];

    return (
        <Card
            title="文档解析"
            extra={
                <Space>
                    <Button type="primary" icon={<ThunderboltOutlined />} onClick={startPipeline}>
                        一键构建
                    </Button>
                    <Button icon={<CloudUploadOutlined />}
                            onClick={() => { setPendingFiles([]); setUploadBackend('auto'); setUploadMode('parse'); setUploadOpen(true); }}>
                        上传文档
                    </Button>
                    <Button icon={<ReloadOutlined />} onClick={load}>刷新</Button>
                </Space>
            }
        >
            <Table
                rowKey="id"
                size="small"
                loading={loading}
                columns={columns}
                dataSource={docs}
                pagination={{ pageSize: 10, showSizeChanger: false }}
                locale={{ emptyText: `暂无文档；点击右上角「上传文档」开始（${UPLOAD_TYPE_LABEL}，≤${MAX_UPLOAD_LABEL}）` }}
            />

            {/* 上传弹窗：只选文件；解析方法自动路由、上传完自动进一键管线。
                高级选项折叠保留解析方法/时机，供专家覆盖（默认无需展开）。 */}
            <Modal
                title="上传文档"
                open={uploadOpen}
                onCancel={() => { if (!uploadingRef.current) setUploadOpen(false); }}
                okText="上传并开始构建"
                okButtonProps={{ disabled: pendingFiles.length === 0 || uploadingRef.current }}
                onOk={handleUpload}
                width={520}
                maskClosable={false}
            >
                <div className="space-y-4">
                    <Upload.Dragger
                        multiple
                        showUploadList={{ showRemoveIcon: true }}
                        onChange={({ fileList }) => {
                            if (uploadingRef.current) return;
                            setPendingFiles(fileList.map((f) => f.originFileObj).filter(Boolean) as File[]);
                        }}
                        accept={UPLOAD_ACCEPT}
                        beforeUpload={(f) => {
                            const ext = String(f.name).split('.').pop()?.toLowerCase() || '';
                            if (!UPLOAD_EXTS.includes(ext)) {
                                message.warning(`不支持 .${ext} 格式：仅支持 ${UPLOAD_TYPE_LABEL}`);
                                return Upload.LIST_IGNORE;   // 不进列表
                            }
                            if (f.size > MAX_UPLOAD_BYTES) {
                                message.warning(`「${f.name}」超过 ${MAX_UPLOAD_LABEL} 上限`);
                                return Upload.LIST_IGNORE;
                            }
                            return false;  // 阻止自动上传（统一手动提交）
                        }}
                    >
                        <p className="ant-upload-drag-icon"><InboxOutlined /></p>
                        <p className="ant-upload-text">点击或拖拽文件到此处</p>
                        <p className="ant-upload-hint">支持 {UPLOAD_TYPE_LABEL}，单文件 ≤{MAX_UPLOAD_LABEL}，可多选</p>
                    </Upload.Dragger>
                    <div className="text-xs text-gray-500">
                        上传后自动：解析（按文档内容自动选择解析方法，扫描件走 OCR）→ AI 抽取骨架与实例
                        → 低风险结果由 AI 结果审查。完成后只需在「审核」区确认高优先级项。
                    </div>
                    <Collapse
                        ghost
                        items={[{
                            key: 'advanced',
                            label: <span className="text-xs text-gray-400">高级选项（一般不用改）</span>,
                            children: (
                                <div className="space-y-3">
                                    <div>
                                        <div className="mb-1 text-gray-600">解析方法</div>
                                        <Select
                                            style={{ width: '100%' }}
                                            value={uploadBackend}
                                            onChange={setUploadBackend}
                                            options={BACKEND_OPTIONS}
                                        />
                                    </div>
                                    <div>
                                        <div className="mb-1 text-gray-600">解析时机</div>
                                        <Radio.Group value={uploadMode} onChange={(e) => setUploadMode(e.target.value)}>
                                            <Radio value="parse">完成后立即开始构建</Radio>
                                            <Radio value="defer">完成后保持「待解析」，稍后手动开始</Radio>
                                        </Radio.Group>
                                    </div>
                                </div>
                            ),
                        }]}
                    />
                </div>
            </Modal>

            <Drawer
                title={`解析参数 · ${parseDrawer?.filename || ''}`}
                open={!!parseDrawer}
                onClose={() => setParseDrawer(null)}
                width={380}
                extra={<Button type="primary" onClick={handleParse}>派发解析</Button>}
            >
                <div className="space-y-4">
                    <div>
                        <div className="mb-1 text-gray-600">解析后端</div>
                        <Select
                            style={{ width: '100%' }}
                            value={backend}
                            onChange={setBackend}
                            options={BACKEND_OPTIONS}
                        />
                    </div>
                    <div>
                        <div className="mb-1 text-gray-600">chunk_size（字符，默认 2000）</div>
                        <TextArea rows={1} value={chunkSize} onChange={(e) => setChunkSize(e.target.value)} />
                    </div>
                </div>
            </Drawer>

            <Drawer
                title={`分块列表 · ${chunksDoc?.filename || ''}`}
                open={!!chunksDoc}
                onClose={() => setChunksDoc(null)}
                width={560}
            >
                <div className="space-y-3">
                    {chunks.map((c) => (
                        <div key={c.chunk_index} className="border rounded p-2 bg-gray-50">
                            <div className="text-xs text-gray-500 mb-1">
                                #{c.chunk_index} · 字符 [{c.char_start ?? '?'}–{c.char_end ?? '?'}]
                                {c.token_count != null && ` · ~${c.token_count} tokens`}
                            </div>
                            <div style={{ whiteSpace: 'pre-wrap' }}>{c.text.length > 600
                                ? `${c.text.slice(0, 600)}…`
                                : c.text}</div>
                        </div>
                    ))}
                    {chunks.length === 0 && !chunksLoading && <div className="text-gray-500">无分块</div>}
                    {nextCursor != null && (
                        <Button block loading={chunksLoading} onClick={loadMoreChunks}>加载更多</Button>
                    )}
                </div>
            </Drawer>
        </Card>
    );
};

export default DocumentsTab;
