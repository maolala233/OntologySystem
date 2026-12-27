import React, { useMemo, useState } from 'react';
import { Alert, Button, Space, Table, Tag, Tooltip, Typography, message } from 'antd';
import {
    CheckCircleFilled,
    CopyOutlined,
    DatabaseOutlined,
    DownOutlined,
    ExclamationCircleFilled,
    RightOutlined,
    TableOutlined,
} from '@ant-design/icons';
import type { QaAnswer, QaStep } from '../../api/dataOntology';
import type { TopologyContract } from '../../api/qa';

/**
 * 结构化数据本体问答的答案卡（对齐 auto-ontology 的输出形态）：
 * 自然语言结论 → 处理步骤（解析术语 / 连接路径 / 校验过滤值 / 执行）→ SQL → 结果表。
 */
const stepIcon = (status: QaStep['status']) => {
    if (status === 'ok') return <CheckCircleFilled style={{ color: '#3BA776' }} />;
    if (status === 'warn') return <ExclamationCircleFilled style={{ color: '#D89614' }} />;
    return <ExclamationCircleFilled style={{ color: '#D93025' }} />;
};

const MAX_PREVIEW_ROWS = 12;

/** 步骤耗时：毫秒级给 ms，秒级给 "13.5 s"（与等待卡 StructuredWait 同一套口径） */
const fmtMs = (ms: number) => {
    if (ms < 1000) return `${Math.round(ms)} ms`;
    const s = ms / 1000;
    return s < 10 ? `${s.toFixed(1)} s` : `${Math.round(s)} s`;
};

const StructuredAnswerCard: React.FC<{ data: QaAnswer; contract?: TopologyContract | null }> = ({ data, contract }) => {
    // 默认展开：出结果后「过程 + SQL」都要直接看得见（2026-12-11 用户反馈：
    // SQL 收在一行 `> SQL` 里、步骤又不带耗时，看着像"过程和 SQL 都没了"）
    const [sqlOpen, setSqlOpen] = useState(true);
    const [allRows, setAllRows] = useState(false);

    const copySql = async () => {
        try {
            await navigator.clipboard.writeText(data.sql);
            message.success('SQL 已复制');
        } catch {
            message.warning('浏览器不允许复制，请手动选中');
        }
    };

    const columns = useMemo(
        () =>
            data.columns.map((name, index) => ({
                title: name,
                dataIndex: String(index),
                key: String(index),
                ellipsis: true,
                render: (value: any) =>
                    value === null || value === undefined ? (
                        <span style={{ color: '#B6BECC' }}>NULL</span>
                    ) : (
                        String(value)
                    ),
            })),
        [data.columns],
    );

    const tableData = useMemo(
        () =>
            data.rows.map((row, index) => {
                const record: Record<string, any> = { key: index };
                row.forEach((value, colIndex) => {
                    record[String(colIndex)] = value;
                });
                return record;
            }),
        [data.rows],
    );

    const shownRows = allRows ? tableData : tableData.slice(0, MAX_PREVIEW_ROWS);

    return (
        <div className="flex flex-col gap-2.5">
            <div className="text-[14.5px] leading-[1.75] text-[#1F2937] whitespace-pre-wrap">
                {data.answer}
            </div>

            <div className="rounded-xl border border-[rgba(91,141,239,0.18)] bg-[rgba(91,141,239,0.045)] px-3 py-2">
                <div className="mb-1 flex items-center gap-1.5 text-[11.5px] text-[#8A94AB]">
                    <DatabaseOutlined />
                    <span>
                        数据本体问答 · {data.source.name}
                        {data.dialect ? ` · ${data.dialect}` : ''}
                    </span>
                    <span>·</span>
                    <span>{data.elapsed_ms} ms</span>
                    {data.terms.length > 0 && (
                        <>
                            <span>·</span>
                            <span>
                                命中术语{' '}
                                {data.terms
                                    .map((t) => t.term || t.table)
                                    .slice(0, 4)
                                    .join('、')}
                                {data.terms.length > 4 ? ` 等 ${data.terms.length} 个` : ''}
                            </span>
                        </>
                    )}
                </div>
                <Space direction="vertical" size={4} style={{ width: '100%' }}>
                    {data.steps.length > 0 && (
                        <div className="text-[11.5px] text-[#8A94AB]">处理过程 · {data.steps.length} 步</div>
                    )}
                    {data.steps.map((step) => (
                        <div key={step.name} className="flex items-start gap-1.5 text-[12.5px] leading-[1.7]">
                            <span className="mt-[3px] shrink-0">{stepIcon(step.status)}</span>
                            <span className="shrink-0 font-medium text-[#3D4B66]">{step.name}</span>
                            <span className="min-w-0 break-words text-[#5A677F]">{step.detail}</span>
                            {step.ms != null && step.ms > 50 && (
                                <span className="shrink-0 tabular-nums text-[11.5px] text-[#A3ADC2]">
                                    {fmtMs(step.ms)}
                                </span>
                            )}
                        </div>
                    ))}
                </Space>
            </div>

            {/* SQL 放在结果表之前（组件注释里的顺序就是「步骤 → SQL → 结果表」）：
                2026-12-11 用户反馈"过程和 SQL 都没了"——表一长就把 SQL 顶到卡片最底下、
                又被折起来，等于看不见。顺序摆回来、默认展开，结论下面直接能核对 SQL */}
            <div>
                <button
                    type="button"
                    onClick={() => setSqlOpen((v) => !v)}
                    className="flex items-center gap-1 rounded-md px-1 py-0.5 text-[11.5px] text-[#5A677F] transition-colors hover:text-[#2F62D8]"
                >
                    {sqlOpen ? <DownOutlined style={{ fontSize: 9 }} /> : <RightOutlined style={{ fontSize: 9 }} />}
                    SQL
                </button>
                {sqlOpen && (
                    <div className="mt-1.5 rounded-lg border border-[rgba(148,163,184,0.28)] bg-[#0F172A] p-2.5">
                        <div className="mb-1 flex justify-end">
                            <Tooltip title="复制 SQL">
                                <Button
                                    size="small"
                                    type="text"
                                    icon={<CopyOutlined />}
                                    className="!text-[#93A4C4]"
                                    onClick={() => void copySql()}
                                />
                            </Tooltip>
                        </div>
                        <Typography.Paragraph
                            style={{
                                margin: 0,
                                color: '#D7E3F7',
                                fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
                                fontSize: 12,
                                whiteSpace: 'pre-wrap',
                                wordBreak: 'break-word',
                            }}
                        >
                            {data.sql}
                        </Typography.Paragraph>
                    </div>
                )}
            </div>

            {data.row_count > 0 && data.columns.length > 0 && (
                <div className="rounded-xl border border-[rgba(91,141,239,0.16)] overflow-hidden">
                    <div className="flex items-center justify-between border-b border-[rgba(91,141,239,0.12)] bg-[rgba(91,141,239,0.05)] px-3 py-1.5">
                        <span className="flex items-center gap-1.5 text-[11.5px] text-[#5A677F]">
                            <TableOutlined /> 查询结果 {data.row_count} 行
                        </span>
                        {tableData.length > MAX_PREVIEW_ROWS && (
                            <Button
                                type="link"
                                size="small"
                                className="!h-auto !px-1 !text-[11.5px]"
                                onClick={() => setAllRows((v) => !v)}
                            >
                                {allRows ? '只看前几行' : `展开全部 ${tableData.length} 行`}
                            </Button>
                        )}
                    </div>
                    <Table
                        size="small"
                        columns={columns}
                        dataSource={shownRows}
                        pagination={false}
                        scroll={{ x: 'max-content' }}
                    />
                </div>
            )}

            {data.row_count === 0 && data.steps.length > 0 && (
                <Alert
                    type="info"
                    showIcon
                    message="这次查询没有命中数据"
                    description="可以换一种说法、放宽时间范围，或先在「数据本体」页确认术语与关系是否符合业务口径。"
                />
            )}

            <div className="flex flex-wrap items-center gap-1.5">
                <Tag color="geekblue">结构化数据</Tag>
                {data.dialect ? <Tag>{data.dialect}</Tag> : null}
                {data.language ? <Tag>{data.language === 'zh' ? '中文作答' : 'English'}</Tag> : null}
                {contract?.status && contract.status !== 'ok' ? <Tag color="orange">{contract.status}</Tag> : null}
                {contract?.snapshot_id ? <span className="text-[11px] text-[#8A94AB]">快照 {contract.snapshot_id}</span> : null}
            </div>
        </div>
    );
};

export default StructuredAnswerCard;
