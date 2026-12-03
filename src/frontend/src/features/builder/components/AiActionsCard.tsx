/**
 * R30 AI 处理记录卡（浮窗/抽屉共用）。
 *
 * 展示构建期 AI 自动做了什么：影响较大的处理排前面（琥珀色，不是待办），
 * 常规处理按条目列出；不出现相似度、聚类层、审核项 ID 等技术信息。
 */
import React from 'react';
import { Empty, Spin, Tag } from 'antd';
import {
    BranchesOutlined, CheckCircleOutlined, DatabaseOutlined, SafetyCertificateOutlined,
    WarningOutlined,
} from '@ant-design/icons';
import type { AiActionsPayload } from '../../../api/pipeline';

const KIND_ICON: Record<string, React.ReactNode> = {
    merge: <BranchesOutlined />,
    schema: <DatabaseOutlined />,
    rule: <SafetyCertificateOutlined />,
    conflict: <CheckCircleOutlined />,
};

function ActionRow({ item }: { item: AiActionsPayload['items'][number] }) {
    const high = item.lane === 'high';
    return (
        <div className={`rounded-[8px] px-2.5 py-2 ${high ? 'bg-[rgba(242,185,80,0.08)]' : 'hover:bg-[rgba(255,255,255,0.55)]'}`}>
            <div className="flex items-start gap-1.5">
                <span className={`mt-[1px] ${high ? 'text-[#B8790F]' : 'text-[#5B8DEF]'}`}>
                    {KIND_ICON[item.kind] || <CheckCircleOutlined />}
                </span>
                <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                        <span className="text-[12.5px] font-medium text-[#2A3550]">{item.title}</span>
                        {high && (
                            <Tag color="warning" style={{ marginInlineEnd: 0, fontSize: 10.5, lineHeight: '16px' }}>
                                影响较大{(item.count ?? 0) > 1 ? ` · ${item.count} 项` : ''}
                            </Tag>
                        )}
                    </div>
                    {item.detail && (
                        <div className="mt-0.5 text-[11.5px] leading-[1.65] text-[#66738F]">{item.detail}</div>
                    )}
                    {item.impact && (
                        <div className="mt-0.5 text-[11px] text-[#A3ADC2]">{item.impact}</div>
                    )}
                </div>
            </div>
        </div>
    );
}

export default function AiActionsCard({ data, loading }: {
    data: AiActionsPayload | null;
    loading?: boolean;
}) {
    if (loading && !data) {
        return <div className="flex justify-center py-8"><Spin size="small" /></div>;
    }
    const summary = data?.summary;
    const items = data?.items || [];
    if (!summary || summary.total === 0) {
        return (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE}
                   description={<span className="text-[12px] text-[#8A94AB]">
                       本次构建没有需要合并或调整的内容，AI 未做额外处理
                   </span>} />
        );
    }
    const high = items.filter((i) => i.lane === 'high');
    const normal = items.filter((i) => i.lane !== 'high');
    return (
        <div>
            <div className="mb-2 flex flex-wrap items-baseline gap-x-2 gap-y-1">
                <span className="text-[13px] font-semibold text-[#2A3550]">
                    AI 已处理 {summary.total} 项
                </span>
                {summary.high_impact > 0 && (
                    <span className="flex items-center gap-1 text-[11.5px]" style={{ color: '#B8790F' }}>
                        <WarningOutlined /> 其中 {summary.high_impact} 项影响较大
                    </span>
                )}
            </div>
            <div className="max-h-[420px] overflow-y-auto pr-1">
                {high.length > 0 && (
                    <div className="mb-2">
                        <div className="mb-1 text-[11px] font-medium text-[#B8790F]">影响较大的处理</div>
                        <div className="divide-y divide-[rgba(242,185,80,0.16)]">
                            {high.map((it) => <ActionRow key={it.id} item={it} />)}
                        </div>
                    </div>
                )}
                {normal.length > 0 && (
                    <div>
                        <div className="mb-1 text-[11px] font-medium text-[#8A94AB]">常规处理</div>
                        <div className="divide-y divide-[rgba(91,141,239,0.10)]">
                            {normal.map((it) => <ActionRow key={it.id} item={it} />)}
                        </div>
                    </div>
                )}
                {summary.closed_alerts > 0 && (
                    <div className="mt-2 rounded-[8px] bg-[rgba(91,141,239,0.06)] px-2.5 py-1.5 text-[11.5px] text-[#66738F]">
                        另外关闭了 {summary.closed_alerts} 条格式/证据提醒，不影响结果
                    </div>
                )}
            </div>
        </div>
    );
}
