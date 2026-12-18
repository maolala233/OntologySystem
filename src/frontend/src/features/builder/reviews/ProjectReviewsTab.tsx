/**
 * 构建器 · 审核 Tab（新手简化 2026-11 两区视图）：本项目审核队列。
 * - 「需你裁决」：critical/high 待办（与发布门禁同口径），批量通过/驳回；
 * - 「AI 已自动处理」：AI 自动合并/留痕关闭/公理申报，只读留痕，entity_merge 可撤销
 *   （拆分恢复）、公理可撤销（remove_axiom）；
 * - 「全部」：完整队列 + 状态/优先级/类型筛选（专家路径）。
 * 详情能力与审核工作台对齐（FriendlyPayload、conflict_type 选类、编辑后通过）。
 */
import React, { useCallback, useEffect, useState } from 'react';
import { Button, Drawer, Empty, Input, Modal, Popconfirm, Segmented, Select, Space, Table, Tag, Typography } from 'antd';
import { message, confirmModal, notifyError } from '../../../shared/feedback';
import {
    CheckOutlined, CloseOutlined, EditOutlined, ReloadOutlined, UndoOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import EllipsisTip from '../../../shared/EllipsisTip';

import { ReviewItem, reviewsApi } from '../../../api/governance';
import { reasoningApi } from '../../../api/reasoning';
import { pipelineApi } from '../../../api/pipeline';
import { useAuthStore } from '../../../shared/auth/authStore';
import { FriendlyPayload, humanSummary, PRIORITY_TAG, TYPE_LABEL } from '../../reviews/reviewShared';

const { Text, Paragraph } = Typography;

const STATUS_TAG: Record<string, { color: string; text: string }> = {
    pending: { color: 'gold', text: '待确认' },
    claimed: { color: 'processing', text: '已认领' },
    approved: { color: 'success', text: '已通过' },
    rejected: { color: 'error', text: '已驳回' },
    edited: { color: 'cyan', text: '已修订' },
};

type ViewMode = 'need_human' | 'low' | 'auto' | 'all';

const VIEW_MODES: { value: ViewMode; label: string }[] = [
    { value: 'need_human', label: '需你裁决（高优先级）' },
    { value: 'low', label: '低优先级待确认' },
    { value: 'auto', label: 'AI 已自动处理' },
    { value: 'all', label: '全部' },
];

interface Props {
    projectId: number;
}

const PAGE_SIZE = 50;

const ProjectReviewsTab: React.FC<Props> = ({ projectId }) => {
    const { hasModule } = useAuthStore();
    const canDecide = hasModule('review');
    const [items, setItems] = useState<ReviewItem[]>([]);
    const [total, setTotal] = useState(0);
    const [page, setPage] = useState(1);
    const [loading, setLoading] = useState(false);
    const [viewMode, setViewMode] = useState<ViewMode>('need_human');
    const [statusFilter, setStatusFilter] = useState<string[]>([]);
    const [priorityFilter, setPriorityFilter] = useState<string[]>([]);
    const [typeFilter, setTypeFilter] = useState<string[]>([]);
    const [selectedIds, setSelectedIds] = useState<React.Key[]>([]);
    const [undoing, setUndoing] = useState<number | null>(null);
    // 详情抽屉：与审核工作台同款能力（选类/备注/编辑后通过）
    const [detail, setDetail] = useState<ReviewItem | null>(null);
    const [chosenClass, setChosenClass] = useState<string | null>(null);
    const [note, setNote] = useState('');
    const [editOpen, setEditOpen] = useState(false);
    const [editText, setEditText] = useState('');
    const [showRaw, setShowRaw] = useState(false);

    /** 视图模式 → 后端过滤参数（auto 视图再按 result_ref.auto_rule 前端过滤） */
    const filtersFor = useCallback((mode: ViewMode) => {
        if (mode === 'need_human') return { status: 'pending,claimed', priority: 'critical,high' };
        if (mode === 'low') return { status: 'pending', priority: 'medium,low' };
        if (mode === 'auto') return { auto_only: true };
        return {
            status: statusFilter.length ? statusFilter.join(',') : undefined,
            priority: priorityFilter.length ? priorityFilter.join(',') : undefined,
        };
    }, [statusFilter, priorityFilter]);

    const load = useCallback(async (p = page) => {
        setLoading(true);
        try {
            const f = filtersFor(viewMode);
            const r = await reviewsApi.listByProject(projectId, {
                ...f,
                type: typeFilter.length ? typeFilter.join(',') : undefined,
                limit: PAGE_SIZE,
                offset: (p - 1) * PAGE_SIZE,
            });
            const rows = r.items || [];
            setItems(rows);
            setTotal(r.total ?? rows.length);
            setSelectedIds((prev) => prev.filter((id) => rows.some((i) => i.id === id)));
        } catch (e: any) {
            notifyError(e, '加载审核队列失败');
        } finally {
            setLoading(false);
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [projectId, viewMode, typeFilter, page, filtersFor]);

    useEffect(() => { setPage(1); }, [viewMode, typeFilter]);
    useEffect(() => { load(page); }, [load, page]); // eslint-disable-line react-hooks/exhaustive-deps

    const openDetail = async (item: ReviewItem) => {
        setDetail(item);
        setNote('');
        setChosenClass(null);
        setShowRaw(false);
        setEditText(JSON.stringify(item.payload, null, 2));
        // 打开详情自动认领（pending → claimed；与审核工作台行为一致）
        if (item.status === 'pending' && canDecide) {
            try {
                await reviewsApi.claim(item.id);
                setDetail((d) => (d && d.id === item.id ? { ...d, status: 'claimed' } : d));
                load();
            } catch { /* 认领失败不阻断查看 */ }
        }
    };

    const decide = async (action: 'approve' | 'reject' | 'edit', editedPayload?: Record<string, any>) => {
        if (!detail) return;
        // 类型冲突必须先选定正确类别，通过时随 payload 提交（后端据此回写画布）
        if (action === 'approve' && detail.item_type === 'conflict_type' && !editedPayload?.chosen_class) {
            message.warning('请先在上方选择正确的类别');
            return;
        }
        try {
            const result = await reviewsApi.decide(detail.id, {
                action,
                edited_payload: editedPayload,
                note: note || undefined,
            });
            const check = result.effect?.cq_recheck;
            if (check) {
                if (check.answerable) message.success('已加入图谱，原 CQ 复验通过');
                else message.warning('已加入图谱，原 CQ 仍有缺口：' + check.missing);
            } else message.success(action === 'approve' ? '已通过' : action === 'reject' ? '已驳回' : '已修订通过');
            setDetail(null);
            load();
        } catch (e: any) {
            notifyError(e, '裁决失败');
        }
    };

    const approveCurrent = () => {
        if (!detail) return;
        if (detail.item_type === 'conflict_type') {
            decide('approve', { chosen_class: chosenClass });
        } else if (detail.item_type === 'new_class'
                   && chosenClass && chosenClass !== '__new__') {
            decide('approve', { merge_into_class: chosenClass });
        } else if (detail.item_type === 'new_predicate'
                   && chosenClass && chosenClass !== '__new__') {
            decide('approve', { merge_into_predicate: chosenClass });
        } else {
            decide('approve');
        }
    };

    const batch = (action: 'approve' | 'reject') => {
        if (selectedIds.length === 0) return;
        confirmModal({
            title: `批量${action === 'approve' ? '通过' : '驳回'} ${selectedIds.length} 项`,
            content: '将按类型分组提交；entity_merge 批量仅通过且 similarity≥0.75。',
            onOk: async () => {
                try {
                    const groups: Record<string, number[]> = {};
                    items.filter((i) => selectedIds.includes(i.id)).forEach((i) => {
                        (groups[i.item_type] ||= []).push(i.id);
                    });
                    let ok = 0;
                    const failed: string[] = [];
                    for (const [type, ids] of Object.entries(groups)) {
                        for (let off = 0; off < ids.length; off += 50) {
                            try {
                                const r = await reviewsApi.batchDecide(projectId, ids.slice(off, off + 50), action);
                                ok += r.batch;
                            } catch (e: any) {
                                failed.push(`${TYPE_LABEL[type] || type}：${e.response?.data?.error?.message || e.message}`);
                            }
                        }
                    }
                    if (ok > 0) message.success(`批量完成 ${ok} 项`);
                    if (failed.length > 0) message.warning(`部分分组失败：${failed.join('；')}`);
                    setSelectedIds([]);
                    load();
                } catch (e: any) {
                    notifyError(e, '批量裁决失败');
                }
            },
        });
    };

    /** 撤销 AI 自动操作：合并 → 拆分恢复；公理 → remove_axiom。
     *  合并信息兼容两种来源：消解留痕（result_ref.canonical_id/merged_ids）
     *  与自动裁决批准项（payload.canonical_id/duplicate_ids）。 */
    const undoAuto = async (item: ReviewItem) => {
        setUndoing(item.id);
        try {
            if (item.item_type === 'entity_merge') {
                const ref = item.result_ref || {};
                const payload = item.payload || {};
                const canonical = Number(ref.canonical_id || payload.canonical_id);
                const dups = ((ref.merged_ids || payload.duplicate_ids || []) as number[]).map(Number);
                if (!canonical || dups.length === 0) {
                    message.warning('该留痕项缺少撤销所需信息（历史人工合并请在画布处理）');
                    return;
                }
                await pipelineApi.undoMerge(projectId, canonical, dups);
                message.success('已拆分恢复：被并入的实体已独立还原（画布在下次构建/重抽时同步重建）');
            } else if (item.item_type === 'axiom_suggestion'
                       && (item.result_ref || {}).axiom_key) {
                await reasoningApi.removeAxiom(projectId, (item.result_ref || {}).axiom_key);
                message.success('已撤销该公理声明（可在推理页重新申报）');
            } else {
                message.info('该类自动操作为留痕关闭，不改变图谱数据，无需撤销');
                return;
            }
            load();
        } catch (e: any) {
            notifyError(e, '撤销失败');
        } finally {
            setUndoing(null);
        }
    };

    const isAutoItem = (r: ReviewItem) => !!(r.result_ref || {}).auto_rule;
    const isMergeTrace = (r: ReviewItem) => r.item_type === 'entity_merge'
        && !!(r.result_ref || {}).merged_ids;
    const canUndo = (r: ReviewItem) => viewMode === 'auto' && r.status !== 'rejected' && (
        (r.item_type === 'entity_merge'
            && Number((r.result_ref || {}).canonical_id || (r.payload || {}).canonical_id)
            && (((r.result_ref || {}).merged_ids || (r.payload || {}).duplicate_ids || []).length > 0))
        || (r.item_type === 'axiom_suggestion' && (r.result_ref || {}).axiom_key));

    const columns: ColumnsType<ReviewItem> = [
        {
            title: '优先级', dataIndex: 'priority', key: 'priority', width: 90,
            render: (p: string) => <Tag color={PRIORITY_TAG[p]?.color}>{PRIORITY_TAG[p]?.label || p}</Tag>,
        },
        {
            title: '类型', dataIndex: 'item_type', key: 'item_type', width: 110,
            render: (t: string, r) => r.payload?.cq_repair ? 'CQ 补抽' : TYPE_LABEL[t] || t,
        },
        {
            title: '摘要', key: 'summary', ellipsis: true,
            render: (_, r) => {
                const s = humanSummary(r);
                const friendly = r.item_type !== 'entity_merge' || (r.payload || {}).cluster;
                // 摘要列宽有限，只有真的截断时才弹全文（2026-12-07）：短摘要悬停弹出来的
                // 就是眼前这句话，纯干扰
                return (
                    <EllipsisTip text={s} className={friendly ? '' : 'text-[#8B94AB]'} />
                );
            },
        },
        ...(viewMode === 'auto' ? [{
            title: '处理方式', key: 'auto_rule', width: 130,
            render: (_: any, r: ReviewItem) => {
                const rule = (r.result_ref || {}).auto_rule || '';
                if (r.status === 'rejected') return <Tag>{r.item_type === 'entity_merge' ? '保持独立' : '未采纳'}</Tag>;
                if (String(rule).startsWith('axiom')) {
                    return (r.result_ref || {}).rolled_back
                        ? <Tag color="red">已自动撤回（引发矛盾）</Tag>
                        : <Tag color="geekblue">公理已自动申报</Tag>;
                }
                if (r.item_type === 'entity_merge') {
                    return isMergeTrace(r)
                        ? <Tag color="geekblue">已自动合并（实体消解）</Tag>
                        : <Tag color="geekblue">已自动合并</Tag>;
                }
                return <Tag>留痕关闭</Tag>;
            },
        }] : []),
        {
            title: '状态', dataIndex: 'status', key: 'status', width: 90,
            render: (s: string) => <Tag color={STATUS_TAG[s]?.color}>{STATUS_TAG[s]?.text || s}</Tag>,
        },
        {
            title: '时间', dataIndex: 'created_at', key: 'created_at', width: 100,
            render: (v: string | null) => (v ? v.slice(5, 16).replace('T', ' ') : '-'),
        },
        ...(viewMode === 'auto' ? [{
            title: '操作', key: 'undo', width: 90,
            render: (_: any, r: ReviewItem) => canUndo(r) ? (
                <Popconfirm title="撤销这条 AI 自动操作？" okText="撤销" cancelText="取消"
                            onConfirm={(e) => { e?.stopPropagation(); undoAuto(r); }}
                            onCancel={(e) => e?.stopPropagation()}>
                    <Button size="small" icon={<UndoOutlined />} loading={undoing === r.id}
                            onClick={(e) => e.stopPropagation()}>撤销</Button>
                </Popconfirm>
            ) : <span className="text-xs text-gray-400">—</span>,
        }] : []),
    ];

    return (
        <div>
            <div className="flex items-center justify-between mb-3 flex-wrap gap-2">
                <Text type="secondary" className="text-xs">
                    CQ 补抽候选须人工核对原文。请先通过实体，再审核关联关系。
                </Text>
                <Space wrap>
                    {viewMode === 'all' && (
                        <>
                            <Select
                                mode="multiple" style={{ minWidth: 120 }} allowClear maxTagCount="responsive"
                                placeholder="全部状态" value={statusFilter} onChange={(v) => setStatusFilter(v)}
                                options={Object.entries(STATUS_TAG).map(([v, m]) => ({ value: v, label: m.text }))}
                            />
                            <Select
                                mode="multiple" style={{ minWidth: 120 }} allowClear maxTagCount="responsive"
                                placeholder="全部优先级" value={priorityFilter} onChange={(v) => setPriorityFilter(v)}
                                options={Object.entries(PRIORITY_TAG).map(([v, m]) => ({ value: v, label: m.label }))}
                            />
                        </>
                    )}
                    <Select
                        mode="multiple" style={{ minWidth: 150 }} allowClear maxTagCount="responsive"
                        placeholder="全部类型" value={typeFilter} onChange={(v) => setTypeFilter(v)}
                        options={Object.entries(TYPE_LABEL).map(([v, l]) => ({ value: v, label: l }))}
                    />
                    <Button icon={<ReloadOutlined />} onClick={() => load()}>刷新</Button>
                    {viewMode !== 'auto' && (
                        <>
                            <Button type="primary" disabled={selectedIds.length === 0 || !canDecide}
                                    onClick={() => batch('approve')}>批量通过</Button>
                            <Button danger disabled={selectedIds.length === 0 || !canDecide}
                                    onClick={() => batch('reject')}>批量驳回</Button>
                        </>
                    )}
                </Space>
            </div>

            <Segmented
                className="mb-3"
                value={viewMode}
                onChange={(v) => setViewMode(v as ViewMode)}
                options={VIEW_MODES}
            />

            <Table
                rowKey="id"
                size="small"
                loading={loading}
                columns={columns}
                dataSource={items}
                rowSelection={viewMode === 'auto' ? undefined : {
                    selectedRowKeys: selectedIds,
                    onChange: setSelectedIds,
                    getCheckboxProps: (r) => ({
                        disabled: !canDecide || !(r.status === 'pending' || r.status === 'claimed'),
                    }),
                    selections: [Table.SELECTION_ALL, Table.SELECTION_INVERT, Table.SELECTION_NONE],
                }}
                onRow={(r) => ({
                    onClick: () => openDetail(r),
                    style: { cursor: 'pointer' },
                })}
                pagination={{
                    current: page, pageSize: PAGE_SIZE, total,
                    onChange: (p) => setPage(p),
                    showSizeChanger: false,
                    showTotal: (t) => `共 ${t} 条`,
                }}
                locale={{
                    emptyText: viewMode === 'need_human'
                        ? <Empty description="没有需要你确认的高优先级项 🎉" />
                        : <Empty description="暂无内容" />,
                }}
            />

            <Drawer
                title={detail ? `${TYPE_LABEL[detail.item_type] || detail.item_type} · #${detail.id}` : ''}
                open={!!detail}
                onClose={() => setDetail(null)}
                width={560}
                footer={
                    detail && canDecide && (detail.status === 'pending' || detail.status === 'claimed') ? (
                        <Space className="w-full justify-end">
                            <Button disabled={!!detail.payload?.cq_repair} onClick={() => {
                                setEditText(JSON.stringify(detail.payload, null, 2));
                                setEditOpen(true);
                            }} icon={<EditOutlined />}>编辑后通过</Button>
                            <Button danger onClick={() => decide('reject')}
                                    icon={<CloseOutlined />}>驳回</Button>
                            <Button type="primary" onClick={approveCurrent}
                                    icon={<CheckOutlined />}>通过</Button>
                        </Space>
                    ) : (
                        <Text type="secondary">
                            {detail?.status && ['approved', 'rejected', 'edited'].includes(detail.status)
                                ? `该审核项已终态（${STATUS_TAG[detail.status]?.text || detail.status}）`
                                : '只读（未开通 review 模块或无权裁决）'}
                        </Text>
                    )
                }
            >
                {detail && (
                    <div className="space-y-3">
                        <Space wrap>
                            <Tag color={PRIORITY_TAG[detail.priority]?.color}>{detail.priority}</Tag>
                            <Tag>{TYPE_LABEL[detail.item_type] || detail.item_type}</Tag>
                            <Tag color={STATUS_TAG[detail.status]?.color}>{STATUS_TAG[detail.status]?.text || detail.status}</Tag>
                            {isAutoItem(detail) && <Tag color="geekblue">AI 结果审查</Tag>}
                            {detail.decided_at && <Text type="secondary" className="text-xs">裁决于 {detail.decided_at.slice(0, 19)}</Text>}
                        </Space>
                        {detail.payload?.cq_repair && (
                            <div className="rounded border border-blue-100 bg-blue-50 p-3 text-sm">
                                <strong>{detail.payload.predicate
                                    ? [detail.payload.subject_label, detail.payload.predicate, detail.payload.object_label].join(' → ')
                                    : [detail.payload.class_label, detail.payload.label].join(' · ')}</strong>
                                <p>文档 {detail.payload.source_document_id} · 切片 {detail.payload.chunk_index}</p>
                                <blockquote className="max-h-36 overflow-auto whitespace-pre-wrap">{detail.payload.evidence}</blockquote>
                                {detail.result_ref?.cq_recheck && <p>原 CQ 复验{detail.result_ref.cq_recheck.answerable
                                    ? '通过' : '仍有缺口：' + detail.result_ref.cq_recheck.missing}</p>}
                            </div>
                        )}
                        {detail.reason && <div className="text-gray-700 text-sm">{detail.reason}</div>}
                        {detail.suggested_action && (
                            <div className="p-2 bg-blue-50 border border-blue-100 rounded">
                                <Text type="secondary" className="text-xs">系统建议</Text>
                                <div className="text-sm">
                                    {detail.suggested_action.action === 'split'
                                        ? '如合并有误，可按此记录拆分恢复'
                                        : detail.suggested_action.action === 'merge'
                                            ? '建议合并为同一实体（参与项见下方说明）'
                                            : detail.suggested_action.action === 'manual_review'
                                                ? '系统无法自动判断，需要人工裁定'
                                                : JSON.stringify(detail.suggested_action)}
                                </div>
                            </div>
                        )}
                        {/* 人话说明区：与审核工作台同一共享件（conflict_type 内嵌选类） */}
                        <FriendlyPayload item={detail} chosenClass={chosenClass} onChooseClass={setChosenClass} />
                        {viewMode !== 'auto' && (
                            <div>
                                <Text type="secondary" className="text-xs">备注（写入裁决备注）</Text>
                                <Input.TextArea
                                    rows={2}
                                    value={note}
                                    onChange={(e) => setNote(e.target.value)}
                                    placeholder="可选：裁决理由"
                                />
                            </div>
                        )}
                        <div>
                            <div className="flex items-center justify-between mb-1">
                                <Text type="secondary" className="text-xs">原始数据（JSON，供排查用）</Text>
                                <Button size="small" type="text" onClick={() => setShowRaw((v) => !v)}>
                                    {showRaw ? '收起' : '展开'}
                                </Button>
                            </div>
                            {showRaw && (
                                <Paragraph code copyable={{ text: editText, tooltips: false }} className="!mb-0"
                                           style={{ maxHeight: 360, overflow: 'auto', fontSize: 12 }}>
                                    {editText}
                                </Paragraph>
                            )}
                        </div>
                    </div>
                )}
            </Drawer>

            <Modal
                title="编辑后通过"
                open={editOpen}
                okText="提交修订"
                cancelText="取消"
                onOk={async () => {
                    try {
                        const parsed = JSON.parse(editText);
                        await decide('edit', parsed);
                        setEditOpen(false);
                    } catch (e: any) {
                        if (e instanceof SyntaxError) {
                            message.error('提交内容不是合法 JSON');
                        } else {
                            notifyError(e, '提交失败');
                        }
                    }
                }}
                onCancel={() => setEditOpen(false)}
                width={640}
            >
                <Input.TextArea
                    rows={14}
                    value={editText}
                    onChange={(e) => setEditText(e.target.value)}
                    style={{ fontFamily: 'monospace', fontSize: 12 }}
                />
            </Modal>
        </div>
    );
};

export default ProjectReviewsTab;
