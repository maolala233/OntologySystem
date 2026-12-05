/**
 * R27：本体质量评估（2026-12-04 视觉重制）。
 * 项目详情页的独立板块（与「本体构建结果」平级）：段头彩条 + 档位 + 详情入口，
 * 段体左侧综合评分 + 右侧四项检查（结构 / 目标 / 约束 / 覆盖率），
 * 发丝线分格、发光圆点 + 同色图标 + 状态色数字，不再做「卡里套 5 张白卡」。
 * 详情抽屉：评分概览 + 检查项说明 + 基础规模，统一冷调纸面。
 */
import React, { useEffect, useState } from 'react';
import { Button, Card, Drawer, Progress, Tooltip } from 'antd';
import {
    AimOutlined, ApartmentOutlined, BarChartOutlined, ClusterOutlined,
    PieChartOutlined, SafetyCertificateOutlined,
} from '@ant-design/icons';

import { Scorecard, scorecardApi } from '../../../api/governance';
import {
    Dot, Note, SectionHead, TkTag, type ConsoleTone,
} from '../../../shared/consoleUi';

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

const RATING_TONE = (score: number): ConsoleTone => (
    score >= 90 ? 'cyan' : score >= 75 ? 'brand' : score >= 60 ? 'amber' : 'danger'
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
    const ratingTone = RATING_TONE(v.overall_score);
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
    const coverageRate = v.target_coverage_rate ?? 0;
    const coveragePassed = coverageRate >= 1;
    // 构建期 AI 对建议级警告的处理记录（2026-12-05）：只展示已落地的动作，
    // 高风险（动到有实例较多的类/表格主体等）在抽屉里显著标出，便于复核。
    const aiRepairs = (sc.warning_repairs || []).filter((r) => r.applied);
    const highRiskRepairs = aiRepairs.filter((r) => r.risk === 'high');
    const AI_ACTION_LABEL: Record<string, string> = {
        set_parent: '补父类',
        merge_alias: '并入通用类',
        remove_parent: '断开多余层级',
        keep: '保留现状',
    };
    const RISK_LABEL: Record<string, string> = { high: '高', medium: '中', low: '低' };

    const cards = [
        {
            key: 'structure', label: '本体结构检查', icon: <ApartmentOutlined />,
            passed: structurePassed, value: structurePassed ? '通过' : '需关注',
            hint: '循环 / 父类 / 孤立类检查',
            tip: '检查分类是否清楚：类之间有没有循环、父类是否存在、有没有孤立或重复的类。',
        },
        {
            key: 'target', label: '建模目标检查', icon: <AimOutlined />,
            passed: targetPassed, value: targetPassed ? '通过' : '需关注',
            hint: '能否回答业务问题',
            tip: '检查建好的本体能不能回答建库时确定的业务问题。',
        },
        {
            key: 'constraint', label: '约束数据检查', icon: <SafetyCertificateOutlined />,
            passed: constraintPassed, value: constraintPassed ? '通过' : '需关注',
            hint: '公理 / 规则 / 证据一致',
            tip: '检查公理、数据规则和文档证据是否一致，没有相互矛盾。',
        },
        {
            key: 'coverage', label: '目标覆盖率', icon: <PieChartOutlined />,
            passed: coveragePassed, value: pct(coverageRate),
            hint: '能回答的业务问题占比',
            tip: `能回答的业务问题占比；实例覆盖率（可实例化类）= ${pct(dataCoverage)}`,
        },
    ];

    const explain = [
        {
            key: 'structure', label: '本体结构检查', icon: <ApartmentOutlined />,
            passed: structurePassed, score: structure?.score,
            desc: '检查分类是否清楚：类之间有没有循环、父类是否存在、有没有孤立或重复的类。',
        },
        {
            key: 'target', label: '建模目标检查', icon: <AimOutlined />,
            passed: targetPassed, score: target?.score,
            desc: '检查建好的本体能不能回答建库时确定的业务问题。',
        },
        {
            key: 'constraint', label: '约束数据检查', icon: <SafetyCertificateOutlined />,
            passed: constraintPassed, score: constraint?.score,
            desc: '检查公理、列级规则和文档证据是否一致，没有相互矛盾。',
        },
        {
            key: 'coverage', label: '目标覆盖率', icon: <PieChartOutlined />,
            passed: coveragePassed, score: undefined,
            desc: '能回答的业务问题占全部问题的比例；实例覆盖率衡量可实例化类的覆盖情况。',
        },
    ];

    return (
        <>
            <Card
                size="small"
                title={(
                    <span className="flex min-w-0 items-center gap-2">
                        质量评估
                        <TkTag tone={ratingTone}>{v.rating}</TkTag>
                        {highRiskRepairs.length > 0 && (
                            <Tooltip title="构建时 AI 对建议级结构问题做了高风险自动调整，详情里可逐条复核">
                                <span>
                                    <TkTag tone="amber">AI 高风险调整 {highRiskRepairs.length}</TkTag>
                                </span>
                            </Tooltip>
                        )}
                        <span className="hidden text-[11px] font-normal text-[#8A94AB] md:inline">
                            构建后自动机检 · 满分 100
                        </span>
                    </span>
                )}
                extra={(
                    <Button size="small" className="tk-soft-btn" onClick={() => setOpen(true)}>
                        查看质量详情
                    </Button>
                )}
            >
                <div className="grid grid-cols-1 gap-2.5 lg:grid-cols-[200px_1fr]">
                    {/* 综合评分：环 + 档位 + 阈值说明 */}
                    <div
                        className="flex items-center gap-3 rounded-xl border border-[rgba(91,141,239,0.16)] px-3 py-2.5"
                        style={{
                            background:
                                `radial-gradient(120px 90px at 10% 50%, ${band.color}14, transparent 70%),`
                                + 'radial-gradient(180px 120px at 100% 0%, rgba(91,141,239,0.10), transparent 72%),'
                                + 'linear-gradient(160deg, #FBFDFF 0%, #F2F7FF 100%)',
                            boxShadow: 'inset 0 1px 0 rgba(255,255,255,0.92), 0 1px 2px rgba(15,23,42,0.03)',
                        }}
                    >
                        <Progress
                            type="dashboard" percent={v.overall_score} size={66}
                            strokeColor={band.color} trailColor="rgba(91,141,239,0.10)"
                            format={() => (
                                <span className="tk-mono text-[17px] font-semibold" style={{ color: band.color }}>
                                    {v.overall_score}
                                </span>
                            )}
                        />
                        <div className="min-w-0">
                            <div className="text-[11px] text-[#8A94AB]">综合评分</div>
                            <div className="mt-0.5 text-[14px] font-semibold" style={{ color: band.color }}>
                                {band.label}
                            </div>
                            <div className="mt-0.5 text-[10.5px] leading-4 text-[#A3ADC2]">
                                ≥90 优秀 · ≥75 良好<br />≥60 一般 · &lt;60 较差
                            </div>
                        </div>
                    </div>

                    {/* 四项检查：一块浅面 + 发丝线分格，不再各包一张白卡 */}
                    <div
                        className="grid grid-cols-2 overflow-hidden rounded-xl border border-[rgba(91,141,239,0.16)] lg:grid-cols-4"
                        style={{
                            background:
                                'radial-gradient(420px 160px at 100% 0%, rgba(91,141,239,0.08), transparent 72%),'
                                + 'linear-gradient(160deg, #FBFDFF 0%, #F2F7FF 100%)',
                            boxShadow: 'inset 0 1px 0 rgba(255,255,255,0.92), 0 1px 2px rgba(15,23,42,0.03)',
                        }}
                    >
                        {cards.map((c, i) => {
                            const tone: ConsoleTone = c.passed ? 'cyan' : 'amber';
                            const ink = c.passed ? '#0E8A6D' : '#B8790F';
                            const tint = c.passed ? 'rgba(27,135,173,0.10)' : 'rgba(242,185,80,0.16)';
                            const cellBorder = [
                                'border-l border-t border-[rgba(91,141,239,0.10)]',
                                i % 2 === 0 ? 'border-l-0' : '',
                                i < 2 ? 'border-t-0' : '',
                                'lg:border-t-0',
                                i === 0 ? 'lg:border-l-0' : 'lg:border-l',
                            ].filter(Boolean).join(' ');
                            return (
                                <Tooltip key={c.key} title={c.tip} placement="top">
                                    <div className={`flex min-w-0 cursor-help flex-col px-3 py-2.5 transition-colors hover:bg-[rgba(91,141,239,0.035)] ${cellBorder}`}>
                                        <div className="flex items-center justify-between gap-2">
                                            <div className="flex min-w-0 items-center gap-1.5 text-[11.5px] text-[#8A94AB]">
                                                <Dot tone={tone} />
                                                <span className="truncate">{c.label}</span>
                                            </div>
                                            <span
                                                className="flex h-6 w-6 flex-none items-center justify-center rounded-md text-[12px]"
                                                style={{ background: tint, color: ink }}
                                            >
                                                {c.icon}
                                            </span>
                                        </div>
                                        <div className="mt-1.5 text-[18px] font-semibold leading-none" style={{ color: ink }}>
                                            {c.value}
                                        </div>
                                        {c.key === 'coverage' && (
                                            <div className="mt-1.5 h-1 w-full overflow-hidden rounded-full bg-[rgba(91,141,239,0.10)]">
                                                <div
                                                    className="h-full rounded-full"
                                                    style={{
                                                        width: `${Math.min(100, Math.round(coverageRate * 100))}%`,
                                                        background: ink,
                                                    }}
                                                />
                                            </div>
                                        )}
                                        <div className="mt-1 truncate text-[10.5px] text-[#A3ADC2]">{c.hint}</div>
                                    </div>
                                </Tooltip>
                            );
                        })}
                    </div>
                </div>
            </Card>

            <Drawer
                title={(
                    <span className="flex min-w-0 items-center gap-2">
                        <span
                            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-[13px]"
                            style={{ background: 'rgba(91,141,239,0.10)', color: '#2A57C6' }}
                        >
                            <BarChartOutlined />
                        </span>
                        <span className="truncate">本体质量评估详情</span>
                        <TkTag tone={ratingTone}>{v.rating}</TkTag>
                    </span>
                )}
                width={700}
                open={open}
                onClose={() => setOpen(false)}
                styles={{ header: { padding: '10px 24px' }, body: { padding: '14px 24px 16px' } }}
            >
                <div className="space-y-3">
                    <Note tone="quiet">
                        评分由构建后的自动机检生成，用于快速判断本体是否可用；各项判定口径见下方说明。
                    </Note>

                    <section
                        className="qd-card qd-card--score p-4"
                        style={{ '--qd-score': `${band.color}14` } as React.CSSProperties}
                    >
                        <div className="flex flex-wrap items-center gap-4">
                            <Progress
                                type="dashboard" percent={v.overall_score} size={94}
                                strokeColor={band.color} trailColor="rgba(91,141,239,0.10)"
                                format={() => (
                                    <span className="tk-mono text-[22px] font-semibold" style={{ color: band.color }}>
                                        {v.overall_score}
                                    </span>
                                )}
                            />
                            <div className="min-w-0 flex-1">
                                <div className="flex flex-wrap items-center gap-2">
                                    <span className="text-[14px] font-semibold text-[#1F2A44]">综合评分</span>
                                    <TkTag tone={ratingTone}>{band.label}</TkTag>
                                </div>
                                <div className="mt-1 text-[12px] text-[#66738F]">
                                    ≥90 优秀 · ≥75 良好 · ≥60 一般 · ≥0 较差
                                </div>
                                <div className="mt-3 flex flex-wrap items-center gap-1.5">
                                    <TkTag tone="violet" mono>类 {sc.class_count}</TkTag>
                                    <TkTag tone="brand" mono>实例 {sc.instance_count}</TkTag>
                                    <TkTag tone="amber" mono>公理 {axiomTotal ?? 0}</TkTag>
                                    <TkTag tone={coveragePassed ? 'cyan' : 'quiet'} mono>
                                        目标覆盖 {pct(coverageRate)}
                                    </TkTag>
                                </div>
                            </div>
                        </div>
                    </section>

                    <section>
                        <SectionHead title="检查项说明" hint="四项检查的判定口径" className="mb-2" />
                        <div className="qd-card divide-y divide-[rgba(91,141,239,0.10)]">
                            {explain.map((e) => {
                                const ink = e.passed ? '#0E8A6D' : '#B8790F';
                                const tint = e.passed ? 'rgba(27,135,173,0.10)' : 'rgba(242,185,80,0.16)';
                                return (
                                    <div key={e.key} className="qd-row flex items-start gap-3 px-4 py-3">
                                        <span
                                            className="mt-0.5 flex h-7 w-7 flex-none items-center justify-center rounded-lg text-[13px]"
                                            style={{ background: tint, color: ink }}
                                        >
                                            {e.icon}
                                        </span>
                                        <div className="min-w-0 flex-1">
                                            <div className="flex flex-wrap items-center gap-2">
                                                <span className="text-[13px] font-medium text-[#1F2A44]">{e.label}</span>
                                                <TkTag tone={e.passed ? 'brand' : 'amber'}>
                                                    {e.key === 'coverage' ? pct(coverageRate) : (e.passed ? '通过' : '需关注')}
                                                </TkTag>
                                                {typeof e.score === 'number' && (
                                                    <span className="tk-mono text-[11px] text-[#8A94AB]">{e.score} 分</span>
                                                )}
                                            </div>
                                            <div className="mt-0.5 text-[12px] leading-5 text-[#66738F]">{e.desc}</div>
                                        </div>
                                    </div>
                                );
                            })}
                        </div>
                    </section>

                    {aiRepairs.length > 0 && (
                        <section>
                            <SectionHead title="AI 结构调整" hint="构建时自动处理，高风险项建议复核" className="mb-2" />
                            <div className="qd-card divide-y divide-[rgba(91,141,239,0.10)]">
                                {aiRepairs.map((r, i) => {
                                    const high = r.risk === 'high';
                                    const ink = high ? '#B42318' : r.risk === 'medium' ? '#B8790F' : '#0E8A6D';
                                    const tint = high ? 'rgba(180,35,24,0.08)' : r.risk === 'medium' ? 'rgba(242,185,80,0.16)' : 'rgba(27,135,173,0.10)';
                                    const target = r.parent || r.into || '';
                                    return (
                                        <div key={`${r.action}-${r.label}-${i}`} className="qd-row flex items-start gap-3 px-4 py-3">
                                            <span
                                                className="mt-0.5 flex h-7 min-w-7 flex-none items-center justify-center rounded-lg px-1.5 text-[11px] font-medium"
                                                style={{ background: tint, color: ink }}
                                            >
                                                {RISK_LABEL[r.risk || 'low'] || '—'}风险
                                            </span>
                                            <div className="min-w-0 flex-1">
                                                <div className="flex flex-wrap items-center gap-2">
                                                    <span className="text-[13px] font-medium text-[#1F2A44]">
                                                        {AI_ACTION_LABEL[r.action] || r.action}
                                                    </span>
                                                    <span className="tk-mono text-[12px] text-[#2A57C6]">
                                                        {r.label}{target ? ` → ${target}` : ''}
                                                    </span>
                                                    {typeof r.confidence === 'number' && (
                                                        <span className="tk-mono text-[11px] text-[#8A94AB]">
                                                            置信度 {Math.round(r.confidence * 100)}%
                                                        </span>
                                                    )}
                                                </div>
                                                {r.reason && (
                                                    <div className="mt-0.5 text-[12px] leading-5 text-[#66738F]">{r.reason}</div>
                                                )}
                                            </div>
                                        </div>
                                    );
                                })}
                            </div>
                        </section>
                    )}

                    <section>
                        <SectionHead title="实例覆盖率" hint="可实例化类的覆盖情况" className="mb-2" />
                        <div className="qd-card qd-card--coverage flex flex-wrap items-center gap-3 px-4 py-3.5">
                            <span className="flex h-8 w-8 flex-none items-center justify-center rounded-lg text-[14px] text-[#2A57C6]"
                                  style={{ background: 'rgba(91,141,239,0.10)' }}>
                                <ClusterOutlined />
                            </span>
                            <div className="min-w-0 flex-1">
                                <div className="text-[12px] text-[#66738F]">可实例化类中有实例支撑的比例</div>
                                <div className="mt-1 flex items-center gap-3">
                                    <span className="tk-mono text-[20px] font-semibold leading-none text-[#2A57C6]">
                                        {pct(dataCoverage)}
                                    </span>
                                    <span className="h-1.5 min-w-[80px] flex-1 overflow-hidden rounded-full bg-[rgba(91,141,239,0.10)]">
                                        <span
                                            className="block h-full rounded-full"
                                            style={{
                                                width: `${Math.min(100, Math.round((dataCoverage ?? 0) * 100))}%`,
                                                background: 'linear-gradient(90deg, #5B8DEF 0%, #1B87AD 100%)',
                                            }}
                                        />
                                    </span>
                                </div>
                            </div>
                        </div>
                    </section>
                </div>
            </Drawer>

            <style>{`
                /* 质量详情抽屉：同族冷蓝纸面，替代三张纯白卡（2026-12-04） */
                .qd-card {
                    position: relative;
                    overflow: hidden;
                    border: 1px solid rgba(91, 141, 239, 0.16);
                    border-radius: 14px;
                    background:
                        radial-gradient(420px 180px at 100% 0%, rgba(91, 141, 239, 0.10), transparent 72%),
                        linear-gradient(160deg, #FBFDFF 0%, #F2F7FF 100%);
                    box-shadow:
                        inset 0 1px 0 rgba(255, 255, 255, 0.92),
                        0 10px 26px -24px rgba(15, 23, 42, 0.30),
                        0 1px 2px rgba(15, 23, 42, 0.03);
                }
                .qd-card--score {
                    background:
                        radial-gradient(180px 130px at 8% 50%, var(--qd-score, rgba(91, 141, 239, 0.10)), transparent 72%),
                        radial-gradient(420px 180px at 100% 0%, rgba(91, 141, 239, 0.10), transparent 72%),
                        linear-gradient(160deg, #FBFDFF 0%, #F1F6FE 100%);
                }
                .qd-card--coverage {
                    background:
                        radial-gradient(280px 120px at 100% 50%, rgba(27, 135, 173, 0.09), transparent 72%),
                        linear-gradient(160deg, #FBFDFF 0%, #F1F7FE 100%);
                }
                .qd-row {
                    transition: background-color 0.15s ease;
                }
                .qd-row:hover {
                    background: rgba(91, 141, 239, 0.035);
                }
            `}</style>
        </>
    );
};

export default QualityPanel;
