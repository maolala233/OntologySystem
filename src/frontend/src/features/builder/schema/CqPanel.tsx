/**
 * F8 CQ 管理面板（09 §2）：CQ 列表（增删改/排序/启停、来源标记 人工/进化生成）
 * + 评测结果视图（每条 CQ 的可回答状态与证据、历史评测切换）。
 * 挂载点：骨架编辑 Tab 悬浮工具条「评测问题」→ 抽屉（CQ 同时约束抽取与发布门控）。
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Alert, Button, Empty, Form, Input, Modal, Popconfirm, Select, Space, Spin, Switch, Table, Tag, Tooltip, Typography } from 'antd';
import { message, notifyError } from '../../../shared/feedback';
import {
    ArrowDownOutlined, ArrowUpOutlined, CheckCircleOutlined, CloseCircleOutlined,
    PlusOutlined, QuestionCircleOutlined, ReloadOutlined, ThunderboltOutlined,
} from '@ant-design/icons';

import { CqCoverageReport, CqEvaluationRow, CqRow, cqApi } from '../../../api/cqs';
import EllipsisTip from '../../../shared/EllipsisTip';

const SOURCE_META: Record<string, { color: string; text: string }> = {
    auto: { color: 'cyan', text: '自动生成' },
    manual: { color: 'blue', text: '人工' },
    evolution: { color: 'purple', text: '进化生成' },
};

const TRIGGER_META: Record<string, string> = {
    manual: '手动触发',
    auto_post_extract: '抽取后自动',
    publish_gate: '发布门控',
};

/** 指南 P1-1/§6 缺口分流：失败位置 → 人话标签（动作与是否需重抽由后端给出） */
const GAP_LABEL: Record<string, string> = {
    invalid_spec: '验收条件格式',
    anchor_missing: '起点未入库',
    edge_missing: '缺关系边',
    target_missing: '目标未入库',
    targets_mismatch: '目标集合不符',
    count_mismatch: '数量不符',
    meeting_mismatch: '共同对象不符',
    no_shared_fact: '未检索到共享事实',
};

interface Props {
    projectId: number;
    /** 抽屉打开时为 true，用于懒加载 */
    open: boolean;
}

const CqPanel: React.FC<Props> = ({ projectId, open }) => {
    const [items, setItems] = useState<CqRow[]>([]);
    const [loading, setLoading] = useState(false);
    const [editModalOpen, setEditModalOpen] = useState(false);
    const [editing, setEditing] = useState<CqRow | null>(null);
    const [batchText, setBatchText] = useState('');
    const [form] = Form.useForm();

    // 评测
    const [evaluations, setEvaluations] = useState<CqEvaluationRow[]>([]);
    const [activeEvalId, setActiveEvalId] = useState<number | null>(null);
    const [evaluating, setEvaluating] = useState(false);
    // R27：目标覆盖（CQ → 类/关系 元素级支撑）
    const [coverage, setCoverage] = useState<CqCoverageReport | null>(null);
    // P1-1：定向补抽（默认 dry-run；reextract 由后端开关控制）
    const [repairResult, setRepairResult] = useState<Record<number, any>>({});
    const [repairing, setRepairing] = useState<number | null>(null);

    const runRepair = async (cqId: number, mode: 'dry_run' | 'reextract' | 'apply') => {
        if (activeEvalId == null || activeEvalId !== evaluations[0]?.id) {
            message.warning('请在最新评测报告中执行补抽');
            return;
        }
        setRepairing(cqId);
        try {
            const res = await cqApi.repair(projectId, cqId, activeEvalId, mode);
            setRepairResult((m) => ({ ...m, [cqId]: res }));
            if (res.refused) message.warning(res.refused);
            else if (res.error) message.error(res.error);
            else if (res.stopped) message.info('本轮无新增候选');
            else if (mode === 'dry_run') message.success(`预检：${res.chunks.length} 个切片，约 ${res.estimated_calls} 次调用`);
            else if (mode === 'apply') message.success(`已写入补抽候选 ${res.staged_created ?? 0} 条`);
            else message.success(`已重抽 ${res.recovered_count ?? 0} 条（staged，未写库）`);
        } catch (e: any) {
            notifyError(e, '补抽执行失败');
        } finally {
            setRepairing(null);
        }
    };

    const canEdit = true; // 编辑权限由后端 require_project_role 把关（403 时报错提示）

    const load = useCallback(async () => {
        setLoading(true);
        try {
            const [list, evals, cov] = await Promise.all([
                cqApi.list(projectId),
                cqApi.evaluations(projectId, 10),
                cqApi.coverage(projectId).catch(() => null),
            ]);
            setItems(list.items || []);
            setEvaluations(evals.items || []);
            setCoverage(cov);
            setActiveEvalId((prev) => prev ?? (evals.items || [])[0]?.id ?? null);
        } catch (e: any) {
            notifyError(e, '加载 CQ 列表失败');
        } finally {
            setLoading(false);
        }
    }, [projectId]);

    useEffect(() => { if (open) load(); }, [open, load]);

    const activeEval = useMemo(
        () => evaluations.find((e) => e.id === activeEvalId) || null,
        [evaluations, activeEvalId]);

    useEffect(() => setRepairResult({}), [activeEvalId, projectId]);

    // ── CRUD ──

    const openCreate = () => {
        setEditing(null);
        setBatchText('');
        form.resetFields();
        setEditModalOpen(true);
    };

    const openEdit = (row: CqRow) => {
        setEditing(row);
        setBatchText('');
        form.setFieldsValue({ question: row.question, answer_criteria: row.answer_criteria || undefined });
        setEditModalOpen(true);
    };

    const submitEdit = async () => {
        const values = await form.validateFields();
        try {
            if (editing) {
                await cqApi.update(projectId, editing.id, values);
                message.success('CQ 已保存');
            } else {
                // 支持批量：多行文本每行一条
                const lines = String(batchText || '').split('\n').map((s) => s.trim()).filter(Boolean);
                const itemsToCreate = lines.length > 0
                    ? lines.map((q) => ({ question: q, answer_criteria: values.answer_criteria }))
                    : [{ question: values.question, answer_criteria: values.answer_criteria }];
                const r = await cqApi.create(projectId, itemsToCreate);
                message.success(`已创建 ${r.created} 条 CQ`);
            }
            setEditModalOpen(false);
            load();
        } catch (e: any) {
            notifyError(e, '保存失败');
        }
    };

    const handleDelete = async (row: CqRow) => {
        try {
            await cqApi.remove(projectId, row.id);
            message.success('CQ 已删除');
            load();
        } catch (e: any) {
            notifyError(e, '删除失败');
        }
    };

    const handleToggle = async (row: CqRow, enabled: boolean) => {
        try {
            await cqApi.update(projectId, row.id, { enabled });
            setItems((prev) => prev.map((r) => (r.id === row.id ? { ...r, enabled } : r)));
            if (!enabled) message.info('已停用：该 CQ 不再注入抽取 guidance，也不参与评测与门控');
        } catch (e: any) {
            notifyError(e, '操作失败');
        }
    };

    const move = async (row: CqRow, dir: -1 | 1) => {
        const idx = items.findIndex((r) => r.id === row.id);
        const swapWith = idx + dir;
        if (swapWith < 0 || swapWith >= items.length) return;
        const next = [...items];
        [next[idx], next[swapWith]] = [next[swapWith], next[idx]];
        setItems(next);
        try {
            await cqApi.reorder(projectId, next.map((r) => r.id));
        } catch (e: any) {
            notifyError(e, '排序失败');
            load();
        }
    };

    // ── 评测 ──

    const runEvaluate = async () => {
        setEvaluating(true);
        try {
            const ev = await cqApi.evaluate(projectId);
            const pending = ev.results.filter(r => r.judged === false).length;
            if (pending) message.warning(`已确认 ${ev.answerable_count} 项可回答，另有 ${pending} 项待复核`);
            else {
                const gaps = ev.results.filter(r => r.assessment === 'source_missing').length;
                message.success(`评测完成，严格通过 ${ev.answerable_count}/${ev.total_cq}${gaps ? `，其中未通过的题目有 ${gaps} 题原文缺值` : ''}`);
            }
            const evals = await cqApi.evaluations(projectId, 10);
            setEvaluations(evals.items || []);
            setActiveEvalId(ev.id);
            load();
        } catch (e: any) {
            notifyError(e, '评测失败');
        } finally {
            setEvaluating(false);
        }
    };

    const columns = [
        {
            title: '排序',
            key: 'sort',
            width: 72,
            render: (_: any, row: CqRow, idx: number) => (
                <Space size={0}>
                    <Button type="text" size="small" icon={<ArrowUpOutlined />}
                            disabled={idx === 0} onClick={() => move(row, -1)} />
                    <Button type="text" size="small" icon={<ArrowDownOutlined />}
                            disabled={idx === items.length - 1} onClick={() => move(row, 1)} />
                </Space>
            ),
        },
        {
            title: '问题',
            dataIndex: 'question',
            ellipsis: true,
            // 没填判定标准时不再挂悬停（2026-12-07）：弹出来的就是这一行问题本身；
            // 问题超长被截断时仍可看全文
            render: (q: string, row: CqRow) => (
                row.answer_criteria
                    ? (
                        <Tooltip title={`判定标准：${row.answer_criteria}`}>
                            <span>{row.standard && <Tag>{row.standard}</Tag>}{q}</span>
                        </Tooltip>
                    )
                    : <EllipsisTip text={q} />
            ),
        },
        {
            title: '来源',
            dataIndex: 'source',
            width: 96,
            render: (s: string) => (
                <Tag color={SOURCE_META[s]?.color || 'default'}>{SOURCE_META[s]?.text || s}</Tag>
            ),
        },
        {
            title: '启用',
            dataIndex: 'enabled',
            width: 64,
            render: (v: boolean, row: CqRow) => (
                <Switch size="small" checked={v} onChange={(nv) => handleToggle(row, nv)} />
            ),
        },
        {
            title: '操作',
            key: 'actions',
            width: 110,
            render: (_: any, row: CqRow) => (
                <Space size={4}>
                    <Button type="text" size="small" onClick={() => openEdit(row)}>编辑</Button>
                    <Popconfirm
                        title="删除这条 CQ？"
                        description="影响范围：该问题不再注入抽取 guidance，也不再参与评测与发布门控；历史评测记录保留。"
                        okText="删除" okButtonProps={{ danger: true }} cancelText="取消"
                        onConfirm={() => handleDelete(row)}
                    >
                        <Button type="text" size="small" danger>删除</Button>
                    </Popconfirm>
                </Space>
            ),
        },
    ];

    const evalColumns = [
        {
            title: '问题',
            dataIndex: 'question',
            ellipsis: true,
        },
        {
            title: '判定标准',
            dataIndex: 'standard',
            width: 100,
            render: (v?: string) => v ? <Tag color={v === '语义推导' ? 'purple' : 'blue'}>{v}</Tag> : '—',
        },
        {
            title: '评测结果',
            dataIndex: 'answerable',
            width: 108,
            render: (v: boolean, row: any) => row.judged === false
                ? <Tooltip title={row.missing || '模型尚未完成复核'}><Tag color="gold">待复核</Tag></Tooltip>
                : row.assessment === 'partial' ? <Tag color="orange">范围不全</Tag>
                : row.assessment === 'source_missing' ? <Tag color="gold">原文缺值</Tag>
                : (
                <Tooltip title={v ? `检索到 ${row.source_count} 条引用` : row.missing || '已检索证据未满足问题要求'}>
                    <Tag icon={v ? <CheckCircleOutlined /> : <CloseCircleOutlined />}
                         color={v ? 'success' : row.inventory?.empty ? 'gold' : 'error'}>{v ? '可回答' : row.inventory?.empty ? '原文缺值' : '未通过'}</Tag>
                </Tooltip>
            ),
        },
        {
            title: '证据',
            dataIndex: 'source_count',
            width: 76,
            render: (n: number) => (n ? <Tag color="blue">{n} 条</Tag> : <Tag>无</Tag>),
        },
    ];

    return (
        <div className="space-y-4">
            {/* 概念引导（Jordan 链）：CQ 是什么、有什么用 */}
            <Alert
                type="info"
                showIcon
                icon={<QuestionCircleOutlined />}
                message="评测问题（Competency Questions）是「用户会拿这套知识图谱问什么」"
                description={(
                    <div className="text-sm space-y-1">
                        <p>想看例子可直接写“请举例”。询问“有哪些”时，系统会核对全部成员与所问字段。</p>
                        <p>展开评测结果可查看原文缺值、未覆盖的范围，或语义推导使用的前提和规则。</p>
                    </div>
                )}
            />

            {/* 评测结果视图 */}
            <div className="border rounded p-3">
                <div className="flex items-center justify-between flex-wrap gap-2 mb-2">
                    <span className="font-medium">评测报告</span>
                    <Space wrap>
                        {evaluations.length > 0 && (
                            <Select
                                size="small"
                                style={{ width: 220 }}
                                value={activeEvalId ?? undefined}
                                onChange={(v) => setActiveEvalId(v)}
                                options={evaluations.map((e) => ({
                                    value: e.id,
                                    label: `#${e.id} ${TRIGGER_META[e.trigger] || e.trigger} · ${e.created_at ? String(e.created_at).slice(5, 16).replace('T', ' ') : ''}`,
                                }))}
                            />
                        )}
                        <Tooltip title={canEdit ? '评估检索证据能否支持回答。覆盖率不代表答案准确率' : ''}>
                            <Button size="small" type="primary" icon={<ThunderboltOutlined />}
                                    loading={evaluating}
                                    disabled={items.filter((r) => r.enabled).length === 0}
                                    onClick={runEvaluate}>
                                运行评测
                            </Button>
                        </Tooltip>
                        <Button size="small" icon={<ReloadOutlined />} onClick={load}>刷新</Button>
                    </Space>
                </div>
                {activeEval ? (
                    <div className="space-y-2">
                        <Space wrap>
                            <Tag color="geekblue">{TRIGGER_META[activeEval.trigger] || activeEval.trigger}</Tag>
                            <span className="text-sm">
                                严格通过 <b>{activeEval.answerable_count}</b> / {activeEval.total_cq}
                            </span>
                            <span className="text-sm">检索命中 <b>{(activeEval.results ?? []).filter(r => r.retrieved ?? (r.source_count > 0)).length}</b> / {activeEval.total_cq}</span>
                            {activeEval.results?.some(r => r.assessment === 'source_missing') &&
                                <Tooltip title="已核对原文，所问字段存在空值。保留原始记录，不计入严格通过。">
                                    <Tag color="gold">原文缺值 {activeEval.results.filter(r => r.assessment === 'source_missing').length} 题</Tag>
                                </Tooltip>}
                            {activeEval.results?.some(r => r.judged === false) &&
                                <Tag color="gold">{activeEval.results.filter(r => r.judged === false).length} 项待复核，暂按 0 计入覆盖率</Tag>}
                            <span className="text-sm" title="反映问题所需证据的覆盖程度，不能替代答案正确率">证据覆盖率 <b>{(activeEval.coverage_rate * 100).toFixed(0)}%</b></span>
                            <span className="text-xs text-gray-500">
                                {activeEval.created_at ? String(activeEval.created_at).slice(0, 19).replace('T', ' ') : ''}
                            </span>
                        </Space>
                        <Table
                            size="small"
                            rowKey={(r: any) => r.cq_id}
                            columns={evalColumns}
                            dataSource={activeEval.results || []}
                            pagination={false}
                            expandable={{
                                expandedRowRender: (r: any) => (
                                    <div className="space-y-1 text-xs text-gray-600">
                                        {r.criteria && !r.spec_kind && <div><b>判定依据</b>　{r.criteria}</div>}
                                        {r.reference_note && <div className="text-slate-500">{r.reference_note}</div>}
                                        {r.source_gap && <div>原文说明「{r.source_gap}」</div>}
                                        {r.scope_quote && <div>{r.standard === '样例回答' ? '样例出处' : '范围依据'}「{r.scope_quote}」</div>}
                                        {r.derivation && <div className="rounded-lg bg-purple-50 p-3 leading-6">
                                            <div><b>事实前提</b>　{r.derivation.premise}</div>
                                            <div><b>适用规则</b>　{r.derivation.rule}</div>
                                            <div><b>判断依据</b>　{r.derivation.reasoning}</div>
                                        </div>}
                                        {r.inventory ? <div className="rounded-lg bg-indigo-50 px-3 py-2">
                                            原文清单核对 · 匹配 {r.inventory.matched}/{r.inventory.total} 项 · 原文缺值 {r.inventory.empty} 项 · 漏项 {r.inventory.missing} · 多余或不符 {r.inventory.extra}
                                        </div> : <div>检索到 <b>{r.source_count ?? 0}</b> 条结果{r.attribute_sample && '，已补充实例属性样本'}，证据覆盖率 <b>{((r.coverage ?? 0) * 100).toFixed(0)}%</b>
                                            {r.judged
                                                ? (r.answerable ? '（模型判断现有证据可回答）' : '（证据不足或答案不完整）')
                                                : (r.retrieved ? '（已检索到相关内容，尚未完成复核）' : r.answerable ? '（达到引用阈值，尚未复核）' : '（引用不足）')}</div>}
                                        {r.answer && (
                                            <div>答案：<span className="text-gray-800">{r.answer}</span></div>
                                        )}
                                        {r.missing && (
                                            <div>{r.judged === false ? '复核状态' : '还缺'}：<span className="text-amber-700">{r.missing}</span></div>
                                        )}
                                        {r.gap && (
                                            <div className="flex flex-wrap items-center gap-2">
                                                <Tag color="orange">
                                                    缺口：{GAP_LABEL[r.gap] || r.gap}
                                                </Tag>
                                                {r.action && <span>{r.action}</span>}
                                                {r.needs_rebuild === true && (
                                                    <Tag color="volcano">需要定向补抽</Tag>
                                                )}
                                                {r.needs_rebuild === false && (
                                                    <Tag>无需重新抽取</Tag>
                                                )}
                                            </div>
                                        )}
                                        {r.repair_plan && (
                                            <div className="rounded-md border border-amber-200 bg-amber-50/60 p-2">
                                                <div className="font-medium text-amber-800">
                                                    定向补抽计划：{r.repair_plan.action || r.gap}
                                                </div>
                                                {!!r.repair_plan.entities?.length && (
                                                    <div className="mt-1 flex flex-wrap gap-1">
                                                        {r.repair_plan.entities.slice(0, 8).map((e: any) => (
                                                            <Tag key={`${e.id}-${e.kind}`} className="!m-0">
                                                                {e.kind} · {e.name}
                                                                {e.chunk != null ? `（切片 ${e.chunk}）` : ''}
                                                            </Tag>
                                                        ))}
                                                    </div>
                                                )}
                                                {r.repair_plan.note && (
                                                    <div className="mt-1 text-xs text-gray-500">
                                                        {r.repair_plan.note}
                                                    </div>
                                                )}
                                                <div className="mt-2 flex flex-wrap items-center gap-2">
                                                    <Button size="small"
                                                        loading={repairing === r.cq_id}
                                                        onClick={() => runRepair(r.cq_id, 'dry_run')}>
                                                        预检补抽（dry-run）
                                                    </Button>
                                                    <Popconfirm
                                                        title="真正触发重抽？"
                                                        description="需后端开启 CQ_REPAIR_ALLOW_REEXTRACT=1；只重抽，不自动写库。"
                                                        onConfirm={() => runRepair(r.cq_id, 'reextract')}>
                                                        <Button size="small" danger
                                                            loading={repairing === r.cq_id}>
                                                            执行重抽
                                                        </Button>
                                                    </Popconfirm>
                                                    <Popconfirm
                                                        title="写入补抽候选队列？"
                                                        description="需同时开启 CQ_REPAIR_ALLOW_REEXTRACT=1 与 CQ_REPAIR_PERSIST=1；送人工审核，批准后才写入图谱。"
                                                        onConfirm={() => runRepair(r.cq_id, 'apply')}>
                                                        <Button size="small" type="primary" ghost
                                                            loading={repairing === r.cq_id}>
                                                            写入补抽候选
                                                        </Button>
                                                    </Popconfirm>
                                                </div>
                                                {repairResult[r.cq_id] && (
                                                    <div className="mt-1 text-xs text-gray-600">
                                                        受影响切片 {repairResult[r.cq_id].chunks?.length ?? 0} 个
                                                        {repairResult[r.cq_id].refused && (
                                                            <span className="text-amber-700"> · {repairResult[r.cq_id].refused}</span>
                                                        )}
                                                        {repairResult[r.cq_id].error && (
                                                            <span className="text-red-600"> · {repairResult[r.cq_id].error}</span>
                                                        )}
                                                        {repairResult[r.cq_id].mode === 'reextract'
                                                            && !repairResult[r.cq_id].refused
                                                            && !repairResult[r.cq_id].error && (
                                                            <span>
                                                                {' '}· 重抽 {repairResult[r.cq_id].recovered_count ?? 0} 条（未写库）
                                                            </span>
                                                        )}
                                                        {repairResult[r.cq_id].mode === 'apply'
                                                            && !repairResult[r.cq_id].refused
                                                            && !repairResult[r.cq_id].error && (
                                                            <span>
                                                                {' '}· 写入候选 {repairResult[r.cq_id].staged_created ?? 0} 条
                                                                （重复 {repairResult[r.cq_id].staged_existing ?? 0} 条）
                                                                {repairResult[r.cq_id].stopped ? ' · 无新增已停止' : ''}
                                                            </span>
                                                        )}
                                                    </div>
                                                )}
                                            </div>
                                        )}
                                        {r.spec_kind === 'shared' && (
                                            <div>验收方式：共享关系（双分支交点 + 身份等价记录）</div>
                                        )}
                                        {r.criteria && r.spec_kind && (
                                            <div>答案要点：{r.criteria}</div>
                                        )}
                                    </div>
                                ),
                            }}
                        />
                    </div>
                ) : (
                    <Empty
                        image={Empty.PRESENTED_IMAGE_SIMPLE}
                        description={items.length === 0
                            ? '还没有评测问题：先在下方添加 CQ，再运行评测'
                            : '还没有评测报告：点击「运行评测」生成'}
                    />
                )}
            </div>

            {/* R27：目标覆盖（CQ → 类/关系 元素级支撑） */}
            <div className="border rounded p-3">
                <div className="flex items-center justify-between flex-wrap gap-2 mb-2">
                    <span className="font-medium">目标覆盖</span>
                    <Tooltip title="统计能匹配到本体类、关系或已知实例所属类的能力问题。">
                        <QuestionCircleOutlined className="text-gray-400" />
                    </Tooltip>
                </div>
                {coverage ? (
                    coverage.total_cq === 0 ? (
                        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE}
                               description="暂无启用 CQ；添加后重新构建即可生成目标覆盖" />
                    ) : (
                        <div className="space-y-2">
                            <Space wrap>
                                <Tag color="geekblue">
                                    已关联本体元素 {coverage.covered_cq}/{coverage.total_cq}
                                </Tag>
                                <span className="text-sm">
                                    类挂接 <b>{coverage.class_linked}</b>/{coverage.class_total}
                                </span>
                                <span className="text-sm">
                                    关系挂接 <b>{coverage.relation_linked}</b>/{coverage.relation_total}
                                </span>
                                <span className="text-sm text-gray-500">
                                    问题映射率 <b>{(coverage.coverage_rate * 100).toFixed(0)}%</b>
                                </span>
                            </Space>
                            <p className="text-xs text-slate-500">问题能关联到类、关系或明确实例所属的类，即计入映射。答案是否正确完整，请查看 CQ 评测结果。</p>
                            {coverage.uncovered_cq.length > 0 && (
                                <Alert type="warning" showIcon
                                       message={`${coverage.uncovered_cq.length} 个问题尚未匹配到本体元素`}
                                       description={coverage.uncovered_cq.slice(0, 5).map((x) => x.question).join('；')} />
                            )}
                            <Table
                                size="small"
                                rowKey="cq_id"
                                pagination={false}
                                dataSource={coverage.per_cq}
                                columns={[
                                    { title: '能力问题', dataIndex: 'question', ellipsis: true },
                                    {
                                        title: '支撑类', dataIndex: 'classes', width: 84,
                                        render: (v: string[]) => (v || []).length,
                                    },
                                    {
                                        title: '支撑关系', dataIndex: 'relations', width: 92,
                                        render: (v: string[]) => (v || []).length,
                                    },
                                ]}
                            />
                            {coverage.unlinked_classes.length > 0 && (
                                <div className="text-xs text-gray-500">
                                    未挂目标的类（前 10）：{coverage.unlinked_classes.slice(0, 10).join('、')}
                                    {coverage.unlinked_classes.length > 10 ? ' …' : ''}
                                </div>
                            )}
                        </div>
                    )
                ) : (
                    <Empty image={Empty.PRESENTED_IMAGE_SIMPLE}
                           description="暂无目标覆盖数据（构建一次后生成）" />
                )}
            </div>

            {/* CQ 列表 */}
            <div>
                <div className="flex items-center justify-between mb-2">
                    <span className="font-medium">评测问题列表（{items.length}）</span>
                    <Button size="small" type="primary" ghost icon={<PlusOutlined />} onClick={openCreate}>
                        添加 CQ
                    </Button>
                </div>
                <Table
                    size="small"
                    rowKey="id"
                    loading={loading}
                    columns={columns as any}
                    dataSource={items}
                    pagination={false}
                    locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无 CQ；建议从最高频的业务问题写起" /> }}
                />
            </div>

            {/* 新建/编辑弹窗 */}
            <Modal
                title={editing ? '编辑评测问题' : '添加评测问题'}
                open={editModalOpen}
                onCancel={() => setEditModalOpen(false)}
                onOk={submitEdit}
                okText={editing ? '保存' : '创建'}
                cancelText="取消"
                destroyOnHidden
            >
                {!editing && (
                    <div className="mb-3">
                        <Typography.Text type="secondary" className="text-sm">
                            一条好问题 = 疑问词 + 本体里的词。例如「某公司对外投资了哪些机构？」
                            比笼统的「讲讲投资情况」更容易得到可验证的答案。
                        </Typography.Text>
                    </div>
                )}
                {!editing && (
                    <Form.Item label="批量添加（每行一条，可留空）">
                        <Input.TextArea
                            rows={4}
                            value={batchText}
                            onChange={(e) => setBatchText(e.target.value)}
                            placeholder={'某公司对外投资了哪些机构？\n哪些公司受到监管机构的处罚？'}
                        />
                    </Form.Item>
                )}
                <Form form={form} layout="vertical">
                    {!editing && batchText.trim() === '' && (
                        <Form.Item
                            name="question"
                            label="问题"
                            rules={[{ required: true, message: '请输入问题' }, { max: 2000 }]}
                        >
                            <Input.TextArea rows={2} placeholder="例如：某公司对外投资了哪些机构？" />
                        </Form.Item>
                    )}
                    {editing && (
                        <Form.Item
                            name="question"
                            label="问题"
                            rules={[{ required: true, message: '请输入问题' }, { max: 2000 }]}
                        >
                            <Input.TextArea rows={2} />
                        </Form.Item>
                    )}
                    <Form.Item
                        name="answer_criteria"
                        label={
                            <span>
                                判定标准（可选）
                                <Tooltip title="填写后该 CQ 用于绝对评分门控（答案须覆盖这些关键词/要点）；留空则发布时走匿名 A/B 对比评估。">
                                    <QuestionCircleOutlined className="text-gray-400 ml-1" />
                                </Tooltip>
                            </span>
                        }
                    >
                        <Input.TextArea autoSize={{ minRows: 2, maxRows: 8 }} placeholder="可填写文字或 JSON。共享关系支持 contains（包含）、exact（完整集合）和 min_count（最少数量）" />
                    </Form.Item>
                </Form>
            </Modal>
        </div>
    );
};

export default CqPanel;
