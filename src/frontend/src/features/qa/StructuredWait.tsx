import React from 'react';
import { Spin } from 'antd';
import { CheckCircleFilled, DatabaseOutlined, ExclamationCircleFilled } from '@ant-design/icons';
import type { QaStep } from '../../api/dataOntology';

/**
 * 结构化问答的"等待卡"：链路要串 2–3 次 LLM 调用（选表 / 生成 SQL / 成文），
 * 单次 5–30 秒，长的时候会等半分钟。把已经跑完的步骤和当前耗时摆出来，
 * 用户就知道它在干活而不是卡死。
 */
interface Props {
    steps: QaStep[];
    elapsedMs: number;
}

/** 链路的固定 6 步，用来显示"还剩哪些没跑" */
const STEP_HINTS = ['选择数据源', '解析术语与连接路径', '拼接连接路径', '生成 SQL', '核对过滤值', '执行查询', '组织答案'];

const fmt = (ms: number) => {
    if (ms < 1000) return `${Math.round(ms)} ms`;
    const s = ms / 1000;
    return s < 10 ? `${s.toFixed(1)} s` : `${Math.round(s)} s`;
};

const StructuredWait: React.FC<Props> = ({ steps, elapsedMs }) => {
    const done = new Set(steps.map((s) => s.name));
    // 下一步要跑什么：按固定清单找第一个没出现的；都对不上就沿用后端最后一步
    const nextName = STEP_HINTS.find((name) => !done.has(name)) || '继续生成结果';

    return (
        <div className="flex flex-col gap-2">
            <div className="flex items-center gap-2 text-[13px] text-[#3D4B66]">
                <Spin size="small" />
                <span>
                    正在<span className="font-medium"> {nextName} </span>…
                </span>
                <span className="tabular-nums text-[12px] text-[#8A94AB]">已用 {fmt(elapsedMs)}</span>
            </div>
            <div className="rounded-xl border border-[rgba(91,141,239,0.18)] bg-[rgba(91,141,239,0.045)] px-3 py-2">
                <div className="mb-1 flex items-center gap-1.5 text-[11.5px] text-[#8A94AB]">
                    <DatabaseOutlined />
                    <span>数据本体问答链路</span>
                </div>
                <div className="flex flex-col gap-1">
                    {steps.length === 0 && (
                        <div className="text-[12.5px] text-[#8A94AB]">正在解析问题…</div>
                    )}
                    {steps.map((step) => (
                        <div key={step.name} className="flex items-start gap-1.5 text-[12.5px] leading-[1.7]">
                            <span className="mt-[3px] shrink-0">
                                {step.status === 'ok' ? (
                                    <CheckCircleFilled style={{ color: '#3BA776' }} />
                                ) : (
                                    <ExclamationCircleFilled style={{ color: '#D89614' }} />
                                )}
                            </span>
                            <span className="shrink-0 font-medium text-[#3D4B66]">{step.name}</span>
                            <span className="min-w-0 break-words text-[#5A677F]">{step.detail}</span>
                            {step.ms != null && step.ms > 50 && (
                                <span className="shrink-0 tabular-nums text-[11.5px] text-[#A3ADC2]">
                                    {fmt(step.ms)}
                                </span>
                            )}
                        </div>
                    ))}
                </div>
            </div>
        </div>
    );
};

export default StructuredWait;
