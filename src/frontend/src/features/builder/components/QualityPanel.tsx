/**
 * R27：本体质量评估（qOntology 风格「质量验证」）。
 * 结构：总分表盘 + 四档评级；三块面板（本体结构/建模目标/约束数据）；
 *       四项指标（验证项总数/通过率/发现问题(严重·一般)/目标覆盖率）；
 *       问题按类别分级展示，详情抽屉给原始口径。
 * 数据：GET /projects/{id}/scorecard（computed by scorecard_service）。
 */
import React, { useEffect, useState } from 'react';
import { Button, Descriptions, Drawer, Empty, Progress, Space, Tag, Tooltip, Typography } from 'antd';
import { InfoCircleOutlined } from '@ant-design/icons';
import { Scorecard, scorecardApi } from '../../../api/governance';

interface Props {
    projectId: number;
    axiomTotal?: number;
    issuesTotal?: number;
    onOpenIssues?: () => void;
}

const BAND = (score: number) => (
    score >= 90 ? { color: '#0E8A6D', label: '优秀' }
        : score >= 75 ? { color: '#2F62D8', label: '良好' }
            : score >= 60 ? { color: '#B8790F', label: '一般' }
                : { color: '#B42318', label: '较差' }
);

const pct = (v?: number | null) => (v == null ? '—' : `${Math.round(Number(v) * 100)}%`);

const QualityPanel: React.FC<Props> = ({ projectId, axiomTotal, onOpenIssues }) => {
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
    const panelColor = (s: number) => BAND(s).color;

    const metrics = [
        { label: '验证项总数', value: `${v.items_total}`, unit: '项', color: '#3D4663' },
        { label: '验证通过率', value: `${Math.round(v.pass_rate * 100)}`, unit: '%', color: BAND(v.pass_rate * 100).color },
        {
            label: '发现问题', value: `${v.issues_severe + v.issues_moderate + v.issues_minor}`, unit: '类',
            color: (v.issues_severe + v.issues_moderate) > 0 ? '#B42318' : '#0E8A6D',
            sub: `严重 ${v.issues_severe} · 一般 ${v.issues_moderate}`,
        },
        { label: '目标覆盖率', value: `${Math.round(v.target_coverage_rate * 100)}`, unit: '%', color: BAND(v.target_coverage_rate * 100).color },
    ];

    return (
        <div className="mt-3 rounded-[12px] border border-[rgba(91,141,239,0.18)] px-3.5 py-3"
             style={{ background: 'linear-gradient(150deg, #FBFDFF 0%, #F3F8FF 60%, #EEF4FE 100%)' }}>
            {/* 标题行：总分 + 评级 + 详情入口 */}
            <div className="flex items-center justify-between flex-wrap gap-2 mb-2.5">
                <Space size={8} wrap>
                    <span className="text-[12.5px] font-medium" style={{ color: '#3D4663' }}>本体质量评估</span>
                    <Tooltip title="qOntology 风格质量验证：结构 12 项 + 约束 4 项；目标覆盖单独计；总分为结构/目标/约束加权（35%/35%/30%）">
                        <InfoCircleOutlined style={{ color: '#A3ADC2', fontSize: 12 }} />
                    </Tooltip>
                    <Tag color={v.overall_score >= 90 ? 'green' : v.overall_score >= 75 ? 'blue' : v.overall_score >= 60 ? 'gold' : 'red'}>
                        {v.rating}
                    </Tag>
                    {sc.archived_count ? (
                        <Typography.Text type="secondary" style={{ fontSize: 11.5 }}>
                            已归档过度抽取类 {sc.archived_count} 个（不计入覆盖率）
                        </Typography.Text>
                    ) : null}
                </Space>
                <Button size="small" type="link" className="!h-auto !p-0 !text-[12px]"
                        onClick={() => setOpen(true)}>
                    查看质量详情
                </Button>
            </div>

            {/* 总分 + 三块面板 */}
            <div className="grid grid-cols-1 md:grid-cols-4 gap-2.5">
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
                {panels.map((p) => (
                    <div key={p.key} className="rounded-[10px] border border-[rgba(91,141,239,0.16)] bg-white/70 px-3 py-2">
                        <div className="text-[11.5px] text-[#8A94AB]">{p.label}</div>
                        <div className="tk-mono mt-1 text-[22px] font-semibold leading-none"
                             style={{ color: panelColor(p.score) }}>
                            {p.score}
                            <span className="ml-0.5 text-[11px] font-normal text-[#A3ADC2]">分</span>
                        </div>
                        <div className="mt-1 text-[11px] text-[#8A94AB]">
                            验证项 {p.checked} 项，发现问题 <b style={{ color: p.problems ? '#B42318' : '#0E8A6D' }}>{p.problems}</b> 个
                        </div>
                    </div>
                ))}
            </div>

            {/* 四项指标 */}
            <div className="mt-2.5 grid grid-cols-2 md:grid-cols-4 gap-px overflow-hidden rounded-[10px]"
                 style={{ background: 'rgba(91,141,239,0.14)' }}>
                {metrics.map((m) => (
                    <div key={m.label} className="bg-white/80 px-3 py-2">
                        <div className="text-[11px] text-[#8A94AB]">{m.label}</div>
                        <div className="tk-mono mt-1 text-[18px] font-semibold leading-none" style={{ color: m.color }}>
                            {m.value}<span className="ml-0.5 text-[11px] font-normal text-[#A3ADC2]">{m.unit}</span>
                        </div>
                        {m.sub && <div className="mt-1 text-[11px] text-[#B42318]">{m.sub}</div>}
                    </div>
                ))}
            </div>

            {/* 问题分级 + 入口 */}
            <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-[#8A94AB]">
                <span>问题分级：</span>
                <Tag color={v.issues_severe ? 'red' : 'default'}>严重 {v.issues_severe} 类</Tag>
                <Tag color={v.issues_moderate ? 'orange' : 'default'}>一般 {v.issues_moderate} 类</Tag>
                <Tag color={v.issues_minor ? 'blue' : 'default'}>提示 {v.issues_minor} 类</Tag>
                {onOpenIssues ? (
                    <Button type="link" size="small" className="!p-0 !h-auto !text-[11.5px]"
                            onClick={onOpenIssues}>
                        去处理问题 →
                    </Button>
                ) : null}
            </div>

            <Drawer title="本体质量评估详情" width={680} open={open} onClose={() => setOpen(false)}>
                <Descriptions column={2} size="small" bordered
                              labelStyle={{ width: 150, fontSize: 12 }}
                              contentStyle={{ fontSize: 12 }}>
                    <Descriptions.Item label="综合评分">{v.overall_score}（{v.rating}）</Descriptions.Item>
                    <Descriptions.Item label="验证项通过">
                        {v.items_passed}/{v.items_total}（{pct(v.pass_rate)}）
                    </Descriptions.Item>
                    <Descriptions.Item label="结构检查得分">{panels.find((p) => p.key === 'structure')?.score} 分</Descriptions.Item>
                    <Descriptions.Item label="目标检查得分">{panels.find((p) => p.key === 'target')?.score} 分</Descriptions.Item>
                    <Descriptions.Item label="约束检查得分">{panels.find((p) => p.key === 'constraint')?.score} 分</Descriptions.Item>
                    <Descriptions.Item label="目标覆盖率">{pct(v.target_coverage_rate)}</Descriptions.Item>
                    <Descriptions.Item label="一致性违例">{sc.consistency_violations} 处</Descriptions.Item>
                    <Descriptions.Item label="类层次环 / 悬空引用">
                        {sc.cycles} / {sc.dangling_refs}
                    </Descriptions.Item>
                    <Descriptions.Item label="机检错误 / 提醒">
                        {sc.schema_checks?.error_count ?? 0} / {sc.schema_checks?.warning_count ?? 0}
                    </Descriptions.Item>
                    <Descriptions.Item label="证据闭合率">
                        {pct(sc.evidence_closure_rate)}（缺失 {sc.evidence_missing_count ?? 0}）
                    </Descriptions.Item>
                    <Descriptions.Item label="实例覆盖率（全类）">{pct(sc.instance_coverage)}</Descriptions.Item>
                    <Descriptions.Item label="数据落地覆盖率">
                        {pct(sc.data_coverage)}（可实例化类 {sc.table_subject_count ?? 0} 个）
                    </Descriptions.Item>
                    <Descriptions.Item label="孤立类">{sc.orphan_count} 个</Descriptions.Item>
                    <Descriptions.Item label="命名一致率">{pct(sc.naming_consistency)}</Descriptions.Item>
                    <Descriptions.Item label="列级数据规则">
                        {sc.data_rules_total || 0} 条（违例 {sc.data_rule_violations || 0} 行）
                    </Descriptions.Item>
                    <Descriptions.Item label="机器诊断 issues">{sc.issues_total ?? 0} 条</Descriptions.Item>
                    <Descriptions.Item label="已声明公理">{axiomTotal ?? 0} 条</Descriptions.Item>
                    <Descriptions.Item label="待审结果">{sc.pending_reviews} 条</Descriptions.Item>
                    <Descriptions.Item label="规模">
                        类 {sc.class_count}（归档 {sc.archived_count ?? 0}）· 实例 {sc.instance_count}
                    </Descriptions.Item>
                </Descriptions>

                {/* 结构检查失败规则 */}
                {(panels.find((p) => p.key === 'structure')?.failed_rules || []).length > 0 && (
                    <div className="mt-4">
                        <Typography.Text strong style={{ fontSize: 12 }}>结构检查未通过规则</Typography.Text>
                        <div className="mt-1 flex flex-wrap gap-1.5">
                            {(panels.find((p) => p.key === 'structure')?.failed_rules || []).map((r) => (
                                <Tag key={r}>{r}</Tag>
                            ))}
                        </div>
                    </div>
                )}

                {/* 约束检查明细 */}
                <div className="mt-4">
                    <Typography.Text strong style={{ fontSize: 12 }}>约束数据检查明细</Typography.Text>
                    <div className="mt-1 flex flex-wrap gap-1.5">
                        {(panels.find((p) => p.key === 'constraint')?.items || []).map((it) => (
                            <Tag key={it.name} color={it.passed ? 'green' : 'red'}>
                                {it.name}：{it.passed ? '通过' : '未通过'}
                            </Tag>
                        ))}
                    </div>
                </div>

                {(sc.issues_by_code && Object.keys(sc.issues_by_code).length > 0) && (
                    <div className="mt-4">
                        <Typography.Text strong style={{ fontSize: 12 }}>问题分布（按类别）</Typography.Text>
                        <div className="mt-2 flex flex-wrap gap-1.5">
                            {Object.entries(sc.issues_by_code).map(([code, n]) => (
                                <Tag key={code}>{code} · {n}</Tag>
                            ))}
                        </div>
                    </div>
                )}
                {sc.evidence_dangling?.length > 0 && (
                    <div className="mt-4">
                        <Typography.Text strong style={{ fontSize: 12 }}>证据悬空</Typography.Text>
                        <Typography.Paragraph type="secondary" ellipsis={{ rows: 3 }}
                                              style={{ fontSize: 12, marginBottom: 0 }}>
                            {sc.evidence_dangling.slice(0, 10).join('；')}
                        </Typography.Paragraph>
                    </div>
                )}
                {sc.orphan_classes?.length > 0 && (
                    <div className="mt-4">
                        <Typography.Text strong style={{ fontSize: 12 }}>孤立类（前 10）</Typography.Text>
                        <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 0 }}>
                            {sc.orphan_classes.slice(0, 10).join('、')}
                        </Typography.Paragraph>
                    </div>
                )}
                {(!sc.issues_by_code || Object.keys(sc.issues_by_code).length === 0) && sc.orphan_classes?.length === 0 && (
                    <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无问题明细" />
                )}
            </Drawer>
        </div>
    );
};

export default QualityPanel;
