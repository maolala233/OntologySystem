/**
 * 本体构建结果卡（2026-11-05 精简定稿；2026-11-17 按浅色冷调白卡统一视觉）：
 * 单张浅色卡片与系统品牌风格一致——标题 + 右上角操作，正文四格统计
 * （发丝线分列、标签前荧光圆点、等宽彩色数字）；质量自检只在有硬伤时提示。
 * 右上角 查看图谱 / 发布到资产中心（一键直发，发布后翻转 已发布 vN + 取消发布 + 重新发布）。
 * 分类明细表与导出已按需求移除。
 */
import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { message, notifyError } from '../../../shared/feedback';
import { Button, Card, Popconfirm, Space, Tag } from 'antd';
import {
  AppstoreOutlined, CloudUploadOutlined, NodeIndexOutlined,
  PartitionOutlined, SafetyCertificateOutlined, ClusterOutlined,
} from '@ant-design/icons';

import { BuildSummary } from '../../../api/pipeline';
import { publishApi } from '../../../api/governance';
import { publishWithDomain } from './publishFlow';
import IssuesDrawer from './IssuesDrawer';
import QualityPanel from './QualityPanel';
import AxiomDrawer from './AxiomDrawer';
import DecoConstellation from '../../../components/DecoConstellation';
import { ReadOutlined } from '@ant-design/icons';

interface Props {
  projectId: number;
  summary: BuildSummary;
  checks?: BuildSummary['checks'];
  /** 已发布时的版本号（展示"已发布 vN"标签） */
  publishedVersionNo?: number | null;
  /** 项目是否已有知识域：false 时直接弹选择器，不再发一次注定 400 的探测请求 */
  hasDomain?: boolean;
  onPublishedChange?: () => void;
}

const BuildResultsPanel: React.FC<Props> = ({ projectId, summary, checks, publishedVersionNo, hasDomain, onPublishedChange }) => {
  const navigate = useNavigate();
  const [publishing, setPublishing] = useState(false);
  const [issuesOpen, setIssuesOpen] = useState(false);
  const [axiomOpen, setAxiomOpen] = useState(false);
  // 发布状态以后端 is_published 为准；版本号仅取自 publication 快照供展示
  // （单看版本号会把"刚入库的 schema/full 快照"误判成已发布——2026-11-06 实测修复）
  const published = !!summary.is_published && publishedVersionNo != null;
  // 发布按钮的确认气泡只出现在「点了就发」的场景（2026-11-26 统一）：
  // 已发布（重新发布）必然带域，直接落快照；未发布但已知没有知识域时，点击会先弹
  // 选域弹窗——那本身就是一次选择，再垫一层气泡只是多按一次
  const publishImmediate = published || hasDomain === true;

  const doPublish = async () => {
    setPublishing(true);
    try {
      // 无知识域时弹选择器带域发布（2026-11-07：选域从构建期移到发布期）
      const r = await publishWithDomain(projectId, { hasDomain });
      if (r) {
        message.success(`已发布 v${r.version_no}，资产中心可查看`);
        onPublishedChange?.();
      }
    } catch (e: any) {
      const err = e.response?.data?.error || e.response?.data;
      notifyError(err, '发布失败，请稍后重试');
    } finally {
      setPublishing(false);
    }
  };

  const doUnpublish = async () => {
    try {
      await publishApi.unpublish(projectId);
      message.success('已取消发布（资产中心不再展示）');
      onPublishedChange?.();
    } catch (e: any) {
      notifyError(e, '取消发布失败');
    }
  };

  // 统计格（2026-11-17）：四项指标不再各来一套渐变卡，改成一条发丝线分列的指标带——
  // 与资产详情 / 图谱页左栏的「类 / 实例 / 关系 / 属性」同一套：标签前荧光圆点、
  // 等宽彩色数字，四项共用一个浅面，不再在卡里再切四块小卡。
  // 右角给一枚同色淡底图标块（与「我的项目」统计卡同一件装饰），把右侧那片空白填掉
  const statCards = [
    { title: '类', value: summary.schema.classes_total, c: '#6D3FD8', t: 'rgba(139,92,246,0.16)', icon: <AppstoreOutlined /> },
    { title: '关系', value: summary.relation_stats?.total_edges ?? summary.relations_total, c: '#1B87AD', t: 'rgba(27,135,173,0.14)', icon: <PartitionOutlined /> },
    { title: '实例', value: summary.instances.total, c: '#2F62D8', t: 'rgba(91,141,239,0.16)', icon: <ClusterOutlined /> },
    { title: '公理', value: summary.axioms.total, c: '#B8790F', t: 'rgba(242,185,80,0.24)', icon: <SafetyCertificateOutlined /> },
  ];
  const checkOk = !checks || checks.error_count === 0;
  // R27：映射模板命中 / 机器诊断（有数据才展示这一行）
  const issuesTotal = Number(summary.issues_summary?.total || 0);
  const issuesBySeverity = summary.issues_summary?.by_severity || {};
  const showQualityStrip = !!(summary.mapping_template_hits || issuesTotal);

  return (
    <Card size="small"
          // 段标题字号交给外层统一控制（2026-11-16）：这里原来写死 text-base(16px)，
          // 比另外两段（构建 / 文档）的 14px 大一号；去掉后跟随卡头样式，
          // 在其他页面（没有本页的 .overview-stack 覆盖）仍是 antd 默认的 16px，不受影响
          title={<span>本体构建结果</span>}
          extra={(
            <Space wrap>
              {published && (
                <Tag style={{
                  background: 'rgba(139,92,246,0.14)', color: '#6D3FD8',
                  borderColor: 'rgba(139,92,246,0.30)', marginInlineEnd: 0,
                }}>
                  {publishedVersionNo != null ? `已发布 v${publishedVersionNo}` : '已发布'}
                </Tag>
              )}
              <Button size="small" type="primary" ghost icon={<ReadOutlined />}
                      onClick={() => setAxiomOpen(true)}>
                公理查看
              </Button>
              <Button size="small" type="primary" ghost icon={<NodeIndexOutlined />}
                      onClick={() => navigate(`/projects/${projectId}/result?tab=graph`)}>
                查看图谱
              </Button>
              {published && (
                // 取消发布是破坏性操作，但它不是这一屏的主操作：用中性描边，
                // hover 才露出冷调红，避免和右侧「重新发布」抢注意力。
                // 点击不再直接下线：按钮旁就近弹一枚 Popconfirm 做二次确认（2026-11-26 用户反馈），
                // 这只是一次范围明确的开关，不值得占用中心模态
                <Popconfirm
                  title="取消发布？"
                  description="该本体将从资产中心下架，公共区用户不再能看到；数据、版本与审核记录不受影响，可随时重新发布。"
                  okText="确认下线" cancelText="取消" okButtonProps={{ danger: true }}
                  onConfirm={doUnpublish}
                >
                  <Button size="small" className="br-unpublish">取消发布</Button>
                </Popconfirm>
              )}
              {/* 点了就发的场景给就近确认：会生成新版本快照、资产中心展示随之更新，
                  点错一次代价不小。会先弹选域弹窗的场景（无知识域）不再垫气泡。
                  发布中（loading）时气泡挂起，避免连点排队 */}
              {publishImmediate ? (
                <Popconfirm
                  title={published ? '重新发布到资产中心？' : '发布到资产中心？'}
                  description={published
                    ? '将用当前工作区生成新的版本快照，资产中心展示随之更新；旧版本仍保留可回溯。'
                    : '将生成版本快照并发布到资产中心；发布后可在同一位置取消发布。'}
                  okText={published ? '重新发布' : '发布'} cancelText="取消"
                  disabled={publishing}
                  onConfirm={doPublish}
                >
                  <Button size="small" type="primary" icon={<CloudUploadOutlined />}
                          loading={publishing}>
                    {published ? '重新发布' : '发布到资产中心'}
                  </Button>
                </Popconfirm>
              ) : (
                <Button size="small" type="primary" icon={<CloudUploadOutlined />}
                        loading={publishing} onClick={doPublish}>
                  {published ? '重新发布' : '发布到资产中心'}
                </Button>
              )}
            </Space>
          )}>
      {/* 结构指标带（2026-11-17）：从四块白格子换成一条「冷蓝纸 + 柔光 + 节点线稿」的指标带，
          竖向发丝线分列；四格透明，让底纹透出来，不再是一排白底 */}
      <div
        className="relative overflow-hidden rounded-[12px] border border-[rgba(91,141,239,0.18)]"
        style={{
          background:
            'radial-gradient(520px 220px at 100% 0%, rgba(91,141,239,0.16), transparent 72%),'
            + 'radial-gradient(420px 240px at 0% 100%, rgba(139,92,246,0.09), transparent 74%),'
            + 'linear-gradient(150deg, #FBFDFF 0%, #F1F7FF 58%, #EDF3FE 100%)',
        }}
      >
        <DecoConstellation id="br-stats"
                           className="pointer-events-none absolute -bottom-5 -right-6 h-[170px] w-[440px] opacity-70"
                           style={{ transform: 'scaleY(-1)' }} />
        <div className="br-stat-grid relative">
          {statCards.map((st) => (
            <div key={st.title} className="flex items-center justify-between gap-2 px-3.5 py-3">
              <div className="min-w-0">
                <div className="flex items-center gap-1.5 text-[11.5px] text-[#8A94AB]">
                  <span className="h-[6px] w-[6px] flex-none rounded-full"
                        style={{ background: st.c, boxShadow: `0 0 0 3px ${st.t}` }} />
                  {st.title}
                </div>
                <div className="tk-mono mt-1.5 text-[23px] font-semibold leading-none" style={{ color: st.c }}>
                  {Number(st.value ?? 0).toLocaleString('zh-CN')}
                </div>
              </div>
              {/* 右角图标块：同色淡底 + 深一档图标色（与「我的项目」统计卡同一件装饰） */}
              <span className="flex h-8 w-8 flex-none items-center justify-center rounded-[9px] text-[15px]"
                    style={{ background: st.t, color: st.c }}>
                {st.icon}
              </span>
            </div>
          ))}
        </div>
      </div>
      {/* R27：目标覆盖 / 列规则 / 模板命中 / 机器诊断（一行细指标，不抢主统计带） */}
      {showQualityStrip && (
        <div className="mt-2.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[#8A94AB]">
          {summary.mapping_template_hits ? <span>映射模板命中 <b style={{ color: '#6D3FD8' }}>{summary.mapping_template_hits}</b>（零 LLM 复用）</span> : null}
          {issuesTotal ? (
            <Button type="link" size="small" className="!p-0 !h-auto !text-[12px]"
                    onClick={() => setIssuesOpen(true)}>
              机器诊断 {issuesTotal} 条
              {issuesBySeverity.warning ? `（警告 ${issuesBySeverity.warning}）` : ''}
            </Button>
          ) : null}
        </div>
      )}
      {/* R28：骨架演化摘要（新增自动、冲突/待移除进审核） */}
      {(() => {
        const evo = summary.evolution;
        const added = evo?.added || {};
        const nCls = (added.classes || []).length;
        const nRel = (added.relations || []).length;
        const nConf = (evo?.conflicts || []).length;
        const nRem = (evo?.removal_candidates || []).length;
        if (!nCls && !nRel && !nConf && !nRem && !summary.schema_locked) return null;
        return (
          <div className="mt-2.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[#8A94AB]">
            {summary.schema_locked && <Tag color="gold" style={{ marginInlineEnd: 0 }}>骨架已锁定</Tag>}
            {(nCls || nRel) ? (
              <span>
                骨架演化：新增 <b style={{ color: '#0E8A6D' }}>+{nCls}</b> 类 /
                <b style={{ color: '#0E8A6D' }}> +{nRel}</b> 关系
              </span>
            ) : null}
            {nConf ? (
              /* R30：全 AI 代处理，构建结束不再积压"待确认"；这里只报告判断结果，
                 明细在环形进度旁的「AI 处理记录」浮窗 */
              <span>冲突 {nConf} 项（AI 已判断）</span>
            ) : null}
            {nRem ? (
              <span>移除 {nRem} 项（依据文档已删）</span>
            ) : null}
          </div>
        );
      })()}
      {/* R27：本体质量评估（构建后展示，指标口径与记分卡一致） */}
      <QualityPanel projectId={projectId} axiomTotal={summary.axioms?.total}
                    issuesTotal={issuesTotal}
                    onOpenIssues={() => setIssuesOpen(true)} />
      {/* 质量自检行只保留"有问题"态（2026-11-26）：「机检通过」这类常态提示不再展示 */}
      {checks && !checkOk && (
        <div className="mt-2.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px]">
          <span className="flex items-center gap-1.5" style={{ color: '#B42318' }}>
            <span className="h-[7px] w-[7px] flex-none rounded-full"
                  style={{ background: '#F2685C', boxShadow: '0 0 6px rgba(242,104,92,0.75)' }} />
            {`机检 ${checks.error_count} 处问题（发布会被拦截）`}
          </span>
        </div>
      )}
      <IssuesDrawer projectId={projectId} open={issuesOpen}
                    onClose={() => setIssuesOpen(false)} />
      <AxiomDrawer projectId={projectId} open={axiomOpen}
                   onClose={() => setAxiomOpen(false)} />
      <style>{`
        /* 取消发布：中性描边 + 灰字（压过页面的次要按钮配色），hover 才转冷调红（2026-11-17） */
        .br-unpublish.ant-btn:not(:disabled) { color: #8A94AB !important; }
        .br-unpublish.ant-btn:not(:disabled):hover {
            color: #B42318 !important;
            border-color: rgba(180, 35, 24, 0.35) !important;
            background: rgba(180, 35, 24, 0.04) !important;
        }
        /* 指标带分列（2026-11-17）：四格透明，靠竖/横发丝线分列（不做四块小卡）。
           窄屏两列、宽屏四列：竖线用 ::before（每行首格不画），横线用 ::after（第二行起） */
        .br-stat-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
        .br-stat-grid > div { position: relative; }
        .br-stat-grid > div::before {
            content: ''; position: absolute; left: 0; top: 12px; bottom: 12px;
            width: 1px; background: rgba(91, 141, 239, 0.14);
        }
        .br-stat-grid > div:nth-child(2n + 1)::before { display: none; }
        .br-stat-grid > div:nth-child(n + 3)::after {
            content: ''; position: absolute; left: 14px; right: 14px; top: 0; height: 1px;
            background: rgba(91, 141, 239, 0.14);
        }
        @media (min-width: 768px) {
            .br-stat-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }
            .br-stat-grid > div::before { display: block; }
            .br-stat-grid > div:first-child::before { display: none; }
            .br-stat-grid > div::after { display: none !important; }
        }
      `}</style>
    </Card>
  );
};

export default BuildResultsPanel;
