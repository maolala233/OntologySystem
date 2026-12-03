/**
 * R27：本体质量评估（精简版 2026-12-03）。
 * 只展示：综合得分 + 本体结构检查 / 建模目标检查 / 约束数据检查 / 目标覆盖率。
 * 每张卡悬浮说明“做了哪些验证”；详情抽屉给验证内容与基础规模，不再展示问题分级。
 */
import React, { useEffect, useState } from 'react';
import { Button, Descriptions, Drawer, Progress, Tag, Tooltip } from 'antd';

import { Scorecard, scorecardApi } from '../../../api/governance';

interface Props {
    projectId: number;
    axiomTotal?: number;
}

const BAND = (score: number) => (
    score >= 90 ? { color: '#0E8A6D', label: '优秀' }
        : score >= 75 ? { color: '#2F62D8', label: '良好' }
            : score >= 60 ? { color: '#B8790F', label: '一般' }
                : { color: '#B42318', label: '较差' }
);

const pct = (v?: number | null) => (v == null ? '—' : `${Math.round(Number(v) * 100)}%`);

const QualityPanel: React.FC<Props> = ({ projectId, axiomTotal }) => {
    const [sc, setSc] = useState<Scorecard | null>(null);
    const [open, setOpen] = useState(false);

    useEffect(() => {
        let alive = true;
        scorecardApi.get(projectId)
            .then((d) => alive && setSc(d))
            .catch(() => alive && setSc(null));
        return () => { alive = false; };
    }, [projectId]);

    if (!sc) return null;
    const v = sc.validation;
    if (!v) return null;
    const band = BAND(v.overall_score);
    const panels = v.panels || [];
    const panel = (key: string) => panels.find((p) => p.key === key);
    const structure = panel('structure');
    const target = panel('target');
    const constraint = panel('constraint');
    const dataCoverage = sc.data_coverage ?? sc.instance_coverage;
    const structurePassed = (sc.schema_checks?.error_count ?? 0) === 0
        && (sc.cycles ?? 0) === 0 && (sc.dangling_refs ?? 0) === 0;
    const targetPassed = (target?.problems ?? 0) === 0;
    const constraintPassed = (constraint?.problems ?? 0) === 0;

    const statusCard = (key: string, label: string, passed: boolean, tip: string) => ({
        key, label, passed, tip,
        value: passed ? '通过' : '需关注',
    });

    const cards = [
        statusCard('structure', '本体结构检查', structurePassed,
            '检查分类是否清楚：类之间有没有循环、父类是否存在、有没有孤立或重复的类。'),
        statusCard('target', '建模目标检查', targetPassed,
            '检查建好的本体能不能回答建库时确定的业务问题。'),
        statusCard('constraint', '约束数据检查', constraintPassed,
            '检查公理、数据规则和文档证据是否一致，没有相互矛盾。'),
        {
            key: 'coverage',
            label: '目标覆盖率',
            value: `${Math.round(v.target_coverage_rate * 100)}%`,
            passed: v.target_coverage_rate >= 1,
            tip: `能回答的业务问题占比；实例覆盖率（可实例化类）= ${pct(dataCoverage)}`,
        },
    ];

    return (
        <div className="mt-3 rounded-[12px] border border-[rgba(91,141,239,0.18)] px-3.5 py-3"
             style={{ background: 'linear-gradient(150deg, #FBFDFF 0%, #F3F8FF 60%, #EEF4FE 100%)' }}>
            <div className="mb-2.5 flex items-center justify-between flex-wrap gap-2">
                <div className="flex items-center gap-2">
                    <span className="text-[12.5px] font-medium" style={{ color: '#3D4663' }}>本体质量评估</span>
                    <Tag color={v.overall_score >= 90 ? 'green' : v.overall_score >= 75 ? 'blue' : v.overall_score >= 60 ? 'gold' : 'red'}>
                        {v.rating}
                    </Tag>
                </div>
                <Button size="small" type="link" className="!h-auto !p-0 !text-[12px]"
                        onClick={() => setOpen(true)}>
                    查看质量详情
                </Button>
            </div>

            <div className="grid grid-cols-1 md:grid-cols-5 gap-2.5">
                <div className="flex items-center gap-3 rounded-[10px] border border-[rgba(91,141,239,0.16)] bg-white/70 px-3 py-2">
                    <Progress type="dashboard" percent={v.overall_score} size={78}
                              strokeColor={band.color} trailColor="rgba(91,141,239,0.10)"
                              format={(p) => <span className="tk-mono text-[19px] font-semibold" style={{ color: band.color }}>{p}</span>} />
                    <div>
                        <div className="text-[11px] text-[#8A94AB]">综合评分</div>
                        <div className="mt-0.5 text-[13px] font-medium" style={{ color: band.color }}>{band.label}</div>
                        <div className="mt-0.5 text-[11px] text-[#8A94AB]">≥90 优秀 · ≥75 良好 · ≥60 一般</div>
                    </div>
                </div>
                {cards.map((c) => (
                    <Tooltip key={c.key} title={c.tip} placement="top">
                        <div className="cursor-help rounded-[10px] border border-[rgba(91,141,239,0.16)] bg-white/70 px-3 py-2">
                            <div className="text-[11.5px] text-[#8A94AB]">{c.label}</div>
                            <div className="mt-1 text-[20px] font-semibold leading-none"
                                 style={{ color: c.passed ? '#0E8A6D' : '#B8790F' }}>
                                {c.value}
                            </div>
                        </div>
                    </Tooltip>
                ))}
            </div>

            <Drawer title="本体质量评估详情" width={680} open={open} onClose={() => setOpen(false)}>
                <Descriptions column={2} size="small" bordered
                              labelStyle={{ width: 150, fontSize: 12 }}
                              contentStyle={{ fontSize: 12 }}>
                    <Descriptions.Item label="综合评分">{v.overall_score}（{v.rating}）</Descriptions.Item>
                    <Descriptions.Item label="目标覆盖率">{pct(v.target_coverage_rate)}</Descriptions.Item>
                    <Descriptions.Item label="本体结构检查">{structure?.score ?? '—'} 分</Descriptions.Item>
                    <Descriptions.Item label="建模目标检查">{target?.score ?? '—'} 分</Descriptions.Item>
                    <Descriptions.Item label="约束数据检查">{constraint?.score ?? '—'} 分</Descriptions.Item>
                    <Descriptions.Item label="实例覆盖率（可实例化类）">{pct(dataCoverage)}</Descriptions.Item>
                    <Descriptions.Item label="规模">
                        类 {sc.class_count} · 实例 {sc.instance_count}
                    </Descriptions.Item>
                    <Descriptions.Item label="已声明公理">{axiomTotal ?? 0} 条</Descriptions.Item>
                </Descriptions>

                <div className="mt-4 space-y-2 text-[12px] text-[#52607A]">
                    <div><span className="font-medium text-[#2A3550]">本体结构检查：</span>检查分类是否清楚，类之间有没有循环、父类是否存在、有没有孤立类。</div>
                    <div><span className="font-medium text-[#2A3550]">建模目标检查：</span>检查本体能不能回答建库时确定的业务问题。</div>
                    <div><span className="font-medium text-[#2A3550]">约束数据检查：</span>检查公理、列级规则和文档证据是否一致。</div>
                    <div><span className="font-medium text-[#2A3550]">目标覆盖率：</span>能回答的业务问题占全部问题的比例。</div>
                </div>
            </Drawer>
        </div>
    );
};

export default QualityPanel;
