/**
 * R27：抽取期问题抽屉（pipeline_issues）。
 * 只读诊断流水：按严重级别过滤，展示代码人话、目标、证据（文档/切片/原文摘录）。
 */
import React, { useEffect, useMemo, useState } from 'react';
import { Drawer, Empty, Segmented, Space, Table, Tag, Typography } from 'antd';
import { issuesApi, PipelineIssueRow, issueCodeLabel } from '../../../api/alignment';

interface Props {
    projectId: number;
    open: boolean;
    onClose: () => void;
}

const SEV_META: Record<string, { label: string; color: string }> = {
    error: { label: '错误', color: 'red' },
    warning: { label: '警告', color: 'orange' },
    info: { label: '提示', color: 'blue' },
};

const IssuesDrawer: React.FC<Props> = ({ projectId, open, onClose }) => {
    const [rows, setRows] = useState<PipelineIssueRow[]>([]);
    const [total, setTotal] = useState(0);
    const [loading, setLoading] = useState(false);
    const [severity, setSeverity] = useState<string>('all');

    useEffect(() => {
        if (!open) return;
        let alive = true;
        setLoading(true);
        issuesApi.list(projectId, { limit: 300, severity: severity === 'all' ? undefined : severity })
            .then((res) => {
                if (!alive) return;
                setRows(res.items || []);
                setTotal(res.total || 0);
            })
            .finally(() => alive && setLoading(false));
        return () => { alive = false; };
    }, [open, projectId, severity]);

    const counts = useMemo(() => {
        const c = { error: 0, warning: 0, info: 0 } as Record<string, number>;
        rows.forEach((r) => { c[r.severity] = (c[r.severity] || 0) + 1; });
        return c;
    }, [rows]);

    return (
        <Drawer title="抽取期问题（机器诊断）" width={720} open={open} onClose={onClose} destroyOnClose>
            <Space className="mb-3" wrap>
                <Segmented
                    value={severity}
                    onChange={(v) => setSeverity(String(v))}
                    options={[
                        { label: `全部 ${rows.length && severity === 'all' ? rows.length : ''}`.trim(), value: 'all' },
                        { label: `错误 ${counts.error || ''}`.trim(), value: 'error' },
                        { label: `警告 ${counts.warning || ''}`.trim(), value: 'warning' },
                        { label: `提示 ${counts.info || ''}`.trim(), value: 'info' },
                    ]}
                />
                <Typography.Text type="secondary">共 {total} 条</Typography.Text>
            </Space>
            <Table<PipelineIssueRow>
                size="small"
                rowKey="id"
                loading={loading}
                dataSource={rows}
                pagination={{ pageSize: 20, showSizeChanger: false }}
                locale={{ emptyText: <Empty description="暂无问题（守卫未发现异常）" /> }}
                columns={[
                    {
                        title: '级别', dataIndex: 'severity', width: 76,
                        render: (v: string) => <Tag color={SEV_META[v]?.color}>{SEV_META[v]?.label || v}</Tag>,
                    },
                    {
                        title: '问题', dataIndex: 'code', width: 130,
                        render: (v: string, r) => (
                            <div>
                                <div>{issueCodeLabel(v)}</div>
                                <Typography.Text type="secondary" style={{ fontSize: 11 }}>{r.stage || '-'}</Typography.Text>
                            </div>
                        ),
                    },
                    {
                        title: '对象', dataIndex: 'target', width: 160,
                        render: (t: Record<string, any> | null) => t
                            ? <Typography.Text ellipsis style={{ maxWidth: 150 }}>{t.label || t.signature || t.kind || '-'}</Typography.Text>
                            : '-',
                    },
                    {
                        title: '说明', dataIndex: 'detail',
                        render: (v: string, r) => (
                            <div>
                                <div>{v}</div>
                                {r.evidence?.quote && (
                                    <Typography.Paragraph type="secondary" ellipsis={{ rows: 2 }} style={{ marginBottom: 0, fontSize: 12 }}>
                                        证据：{r.evidence.quote}
                                    </Typography.Paragraph>
                                )}
                            </div>
                        ),
                    },
                ]}
            />
        </Drawer>
    );
};

export default IssuesDrawer;
