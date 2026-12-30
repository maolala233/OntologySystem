import BuildReportButton from "./BuildReportButton";
/**
 * 新版项目详情页（新手简化 2026-11 交互改版）：`/projects/:id` 默认落地页。
 * 后台构建态（进度默认收起一行）→ 完成态（结果卡：查看结果/发布/去问答）→ 资产概览。
 * 专家模式（多 Tab 工作台）需 builder_pro 模块授权，未授权不显示入口。
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { message, confirmModal, notifyError } from '../shared/feedback';
import { Button, Input, Modal, Select, Tag, Tooltip } from 'antd';

const fmtDate = (v?: string | null) =>
    v ? new Date(v).toLocaleString('zh-CN', { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '—';
import { NodeIndexOutlined, RocketOutlined } from '@ant-design/icons';

import { BuildSummary, pipelineApi } from '../api/pipeline';
import type { PipelineStatus } from '../api/pipeline';
import { versionsApi } from '../api/governance';
import { projectSkeletonApi, skeletonsApi, type SkeletonTemplate } from '../api/skeletons';
import { useAuthStore } from '../shared/auth/authStore';
import { PROJECT_STATUS, statusChip } from '../shared/projectStatus';
import PipelinePanel from '../features/builder/components/PipelinePanel';
import ProjectDocsCard from '../features/builder/components/ProjectDocsCard';
import BuildResultsPanel from '../features/builder/components/BuildResultsPanel';
import QualityPanel from '../features/builder/components/QualityPanel';
import { useBuilderStore } from '../features/builder/store';
import type { ProjectData } from '../types/ontology';
import Navbar from '../components/Layout/Navbar';
import PageScroll from '../components/Layout/PageScroll';
import StructuredOntologyPanel from '../features/data-ontology/StructuredOntologyPanel';
import dataOntologyApi from '../api/dataOntology';
import type { StructuredStatus } from '../api/dataOntology';

const ProjectOverviewPage: React.FC = () => {
    const { projectId } = useParams<{ projectId: string }>();
    const navigate = useNavigate();
    const pid = Number(projectId);
    const {
        projectId: storeProjectId, projectName, projectStatus, domainName,
        projectDescription, projectCreatedAt, projectUpdatedAt, loadProject,
    } = useBuilderStore();
    // 元数据属于"当前 pid"才算就绪；切换项目后 fetch 回来之前，头部先显示占位而不是上一个项目的名字
    const projectReady = storeProjectId === pid;
    const { hasModule } = useAuthStore();
    const isExpert = hasModule('builder_pro');
    // 质量评估是独立授权模块（模块码 quality，默认关闭）：管理员在「模块授权」开通后才显示
    const qualityEnabled = hasModule('quality');

    const [summary, setSummary] = useState<BuildSummary | null>(null);
    const [pipelineSignal, setPipelineSignal] = useState(0);
    const [publishedVersionNo, setPublishedVersionNo] = useState<number | null>(null);
    // 实时管线状态（5s 轮询权威值，比摘要里的 last_pipeline 新）+ 文档数
    const [pipeStatus, setPipeStatus] = useState<string | null>(null);
    // R29：当前骨架 / 选择骨架（非专家模式）
    const [skelPickerOpen, setSkelPickerOpen] = useState(false);
    const [skelOptions, setSkelOptions] = useState<SkeletonTemplate[]>([]);
    const [skelPickId, setSkelPickId] = useState<number | null>(null);
    const [skelBusy, setSkelBusy] = useState(false);
    const [saveSkelOpen, setSaveSkelOpen] = useState(false);
    const [saveSkelName, setSaveSkelName] = useState('');
    // 结构化数据本体：该项目接过结构化数据源时，详情页直接展示本体内容
    const [structuredStatus, setStructuredStatus] = useState<StructuredStatus | null>(null);

    const load = useCallback(async () => {
        if (!Number.isFinite(pid) || pid <= 0) return;
        let s: BuildSummary | null = null;
        try {
            s = await pipelineApi.buildSummary(pid, { lean: true });
            setSummary(s);
        } catch { /* 模块未开通等：静默 */ }
        // 已发布版本号只服务结果卡上那枚「已发布 vN」标签（2026-11-19 接口收敛）：
        // ① summary 已经带 published_version_no，直接用，不再拉 /versions；
        // ② 未发布项目根本不需要版本列表，也不再白拉；
        // ③ 只有「已发布但 summary 没带版本号」（API 进程还是旧代码）才回退一次。
        //    判定仍是 publication 快照按 version_no 取最大——is_current 是"最新快照"，
        //    schema/full 入库也会置 current，拿它当发布状态会显示假「已发布 vN」（2026-11-06）
        const vno = s?.published_version_no;
        if (typeof vno === 'number' && vno > 0) {
            setPublishedVersionNo(vno);
        } else if (s?.is_published) {
            try {
                const v = await versionsApi.list(pid);
                const pubs = (v.items || []).filter((x) => x.kind === 'publication');
                setPublishedVersionNo(pubs.sort((a, b) => b.version_no - a.version_no)[0]?.version_no ?? null);
            } catch { /* 版本信息失败不阻断 */ }
        } else if (s) {
            setPublishedVersionNo(null);
        }
    }, [pid]);

    // 路由参数直接切到别的项目（组件不重挂载）时，清掉本页保存的上一个项目的快照/结果，
    // 否则结果卡、状态徽标会先显示旧项目的数字，等新请求回来才被覆盖
    useEffect(() => {
        setSummary(null);
        setPublishedVersionNo(null);
        setPipeStatus(null);
        setPipeStage(null);
        lastPipeStatusRef.current = null;
    }, [pid]);

    // 新建项目跳转过来时带一份创建接口的返回值（2026-11-19）：10 秒内直接采用，
    // 省掉刚进页面又拉一次 /projects/:id。超时一律回源——浏览器刷新会重放历史 state，
    // 不能把创建时的旧状态当成当前状态
    const location = useLocation();
    useEffect(() => {
        const st = location.state as { project?: ProjectData; at?: number } | null;
        const preloaded = st?.project?.id === pid && typeof st.at === 'number'
            && Date.now() - st.at < 10000 ? st.project : undefined;
        loadProject(pid, preloaded);
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [pid, loadProject]);
    useEffect(() => { load(); }, [load, pipelineSignal]);

    // 这个项目有没有结构化数据本体（独立模块；未开通时接口 404，静默当作没有）
    useEffect(() => {
        let cancelled = false;
        dataOntologyApi
            .getStatus(pid)
            .then((value) => { if (!cancelled) setStructuredStatus(value); })
            .catch(() => { if (!cancelled) setStructuredStatus(null); });
        return () => { cancelled = true; };
    }, [pid, pipelineSignal]);

    // 「只有数据本体、没有文档本体」的项目：文档构建那几块（管线/文档/结果/骨架）对它全是空的，
    // 显示出来只会让人以为坏了，直接收起并给一句说明
    const structuredOnly = !!structuredStatus?.has_sources
        && !(summary?.schema?.classes_total ?? 0);

    // 文档变化时刷新面板，不触发构建。
    const bumpPipelineSignal = useCallback(() => setPipelineSignal((v) => v + 1), []);

    // 生命周期状态只分 draft/building/ready/published，没有「中止/失败」——
    // 构建被中止或失败后只要已产出骨架，后端仍标 ready（已构建），语义上会误导。
    // 这里以最近一次管线终态覆盖显示：已发布优先，其次中止/失败。
    // 构建中 / 待构建直接由实时管线状态给出（2026-11-19）：这两个状态本来就已经
    // 通过 SSE 上抛了，再为了一枚徽标去重拉 /projects/:id 是白跑一趟。
    // 优先级与后端 get_project 一致：构建中 > 待构建 > 已发布 > …
    const statusKey = (pipeStatus === 'running' || pipeStatus === 'queued')
        ? 'building'
        : pipeStatus === 'scheduled'
            ? 'scheduled'
            : projectStatus === 'published'
                ? 'published'
                : pipeStatus === 'cancelling'
                    ? 'stopping'
                    : pipeStatus === 'cancelled'
                        ? 'cancelled'
                        : pipeStatus === 'failed'
                            ? 'failed'
                            : (PROJECT_STATUS[projectStatus] ? projectStatus : 'draft');
    const statusMeta = statusKey === 'stopping'
        ? { color: 'warning', text: '停止中', desc: '已发出停止请求，等后台任务退出后转为已中止' }
        : statusKey === 'failed'
            ? { color: 'error', text: '构建失败', desc: '最近一次构建失败' }
            : statusKey === 'cancelled'
                ? { color: 'warning', text: '已中止', desc: '最近一次构建被中止，已完成阶段的成果保留' }
                : PROJECT_STATUS[statusKey] || PROJECT_STATUS.draft;
    // 构建中判定以轮询到的实时状态为准（摘要里的 last_pipeline 可能滞后一拍）
    // 「停止中」也按构建中处理：后端保留运行锁，页面继续显示进度区、结果区让位
    const building = ['running', 'queued', 'scheduled', 'cancelling'].includes(pipeStatus || '')
        || (!pipeStatus && (summary?.pipeline?.status === 'running'
            || summary?.pipeline?.status === 'queued'
            || summary?.pipeline?.status === 'scheduled'
            || summary?.pipeline?.status === 'cancelling'));
    // 文档集合是否锁住：后端只在真正跑构建时拒绝改文档（c9b9388，409 PIPELINE_RUNNING），
    // 「待构建（scheduled）」不占运行锁，仍可增删（2026-11-16）；
    // 「停止中（cancelling）」backend 仍持锁（老任务可能还在写产物），继续锁住（2026-11-19）
    const docsLocked = ['running', 'queued', 'cancelling'].includes(pipeStatus || '')
        || (!pipeStatus && ['running', 'queued', 'cancelling'].includes(summary?.pipeline?.status || ''));
    // R30：停止中允许继续上传新文档（后端已放行）；删除仍按 docsLocked 置灰
    const pipelineStopping = pipeStatus === 'cancelling'
        || (!pipeStatus && summary?.pipeline?.status === 'cancelling');
    // 骨架操作和文档集合同一把锁（2026-12-07）：构建中换骨架，后端会 409；
    // 即便放过去，正在跑的 TBox/实例阶段也会把刚应用的骨架写回覆盖，
    // 而且「按新骨架重新抽取」不会真的排上队——统一置灰，结束后再操作
    const skelLocked = docsLocked;

    // 管线状态跃迁自动刷新（2026-11-07 SSE 版）：PipelinePanel 订阅后端事件流
    // （运行锁为事实源），状态经 onPipeStatus 上抛——页面不再自建 5s 轮询
    // （常驻轮询每帧两趟审核统计 SQL，是 status 请求日志不断的主力）。
    // 跃迁语义与旧轮询版一致：idle→running（结果区让位进度）、
    // *→completed/failed/cancelled（结果自动出现）。
    const lastPipeStatusRef = useRef<string | null>(null);
    // 当前运行阶段（下传文档卡：构建中显示「骨架抽取中 / 实例抽取中…」）
    const [pipeStage, setPipeStage] = useState<{ key: string; label: string; status: string; message?: string } | null>(null);
    const handlePipeStatus = useCallback((s: PipelineStatus | null) => {
        if (!s || !Number.isFinite(pid) || pid <= 0) return;
        const stages = s.stages || [];
        // 子任务已 100% 但主阶段尚未置 done（收尾间隙，如骨架索引同步）：视为已完成，
        // 直接看下一个待执行阶段，避免文档卡卡在上一阶段
        // 只在子进度属于当前阶段时才采信（避免沿用上一阶段残留的 100%）
        const subDone = typeof s.sub?.percent === 'number' && s.sub.percent >= 100
            && (!!s.sub.stage && s.sub.stage === s.stage);
        // 只有管线仍在运行/排队时才认阶段：中止/失败/完成后，进度快照里可能还残留
        // running 阶段，不能据此把文档状态显示成「X中」（2026-11-11 中止场景实测）
        const pipelineActive = s.status === 'running' || s.status === 'queued';
        const runningStage = (pipelineActive && !subDone)
            ? stages.find((st) => st.status === 'running')
            : undefined;
        const pendingStage = s.status === 'running' ? stages.find((st) => st.status === 'pending') : undefined;
        const activeStage = runningStage || pendingStage;
        if (activeStage) {
            setPipeStage({ key: activeStage.key, label: activeStage.label, status: activeStage.status, message: s.message });
        } else if (s.status === 'running') {
            // 兜底：管线在跑但拿不到具体阶段（如末阶段被跳过）→ 统一显示「构建中」，
            // 不能让文档状态退回「已解析」
            setPipeStage({ key: 'running', label: '构建', status: 'running', message: s.message });
        } else {
            setPipeStage(null);
        }
        const prev = lastPipeStatusRef.current;
        lastPipeStatusRef.current = s.status;
        setPipeStatus(s.status); // 实时状态供 building/引导区判定
        if (prev === null || s.status === prev) return; // 首查只建立基线；同状态不重拉
        if (s.status === 'completed') {
            load();
            loadProject(pid); // 项目状态（草稿/构建中/已构建/已发布徽标）随管线终态同步
            message.success('构建完成，结果已更新');
        } else if (s.status === 'failed' || s.status === 'cancelled') {
            load();
            loadProject(pid);
            if (s.status === 'failed') {
                // 阶段失败的后端文案已自带「骨架抽取失败：…」前缀（2026-11-18），
                // 再叠一层「构建失败：」就是「构建失败：骨架抽取失败：…」；只给
                // 没有阶段信息的原因补前缀
                const msg = s.message || '未知原因';
                message.error(/失败[:：]/.test(msg) ? msg : `构建失败：${msg}`);
            }
        }
        // idle/running/queued/scheduled 之间跃迁一律不重拉（2026-11-19）：
        // 结果区是否显示由 building 决定，徽标由上面的 pipeStatus 推导，
        // 项目元数据（名称/领域/时间）在这段时间不会变；终态才需要同步一次
    }, [pid, load, loadProject]);

    // ── R29：骨架资产（选择/更换/重新应用/改用 AI）──
    const openSkeletonPicker = useCallback(async () => {
        setSkelPickerOpen(true);
        setSkelPickId(summary?.skeleton?.id ?? null);
        setSkelBusy(true);
        try {
            const r = await skeletonsApi.list();
            const items = r.items || [];
            setSkelOptions(items);
            // 当前骨架资产可能已删除：不要用不在下拉里的 id 预选（否则显示成裸数字）
            const cur = summary?.skeleton?.id;
            setSkelPickId(cur && items.some((x) => x.id === cur) ? cur : null);
        } catch {
            setSkelOptions([]);
            setSkelPickId(null);
        } finally {
            setSkelBusy(false);
        }
    }, [summary?.skeleton?.id]);

    const applySkeletonPick = useCallback(async () => {
        if (!skelPickId) {
            message.warning('请选择一个骨架');
            return;
        }
        setSkelBusy(true);
        try {
            const r = await projectSkeletonApi.apply(pid, skelPickId, {
                rebuild_instances: true,
            });
            const hasDocs = (summary?.parse_quality?.total ?? 0) > 0;
            message.success(`已应用骨架「${r.skeleton_name}」：${r.classes} 类 / ${r.relations} 关系`
                + (hasDocs ? '；旧实例已清空，请点「重新构建」按新骨架抽取实例' : '；上传文档后再构建'));
            setSkelPickerOpen(false);
            await load();
            await loadProject(pid);
        } catch (e: any) {
            notifyError(e, '应用骨架失败');
        } finally {
            setSkelBusy(false);
        }
    }, [pid, skelPickId, summary?.parse_quality?.total, load, loadProject]);

    const saveProjectAsSkeleton = useCallback(async () => {
        const name = saveSkelName.trim();
        if (!name) {
            message.warning('请输入骨架名称');
            return;
        }
        setSkelBusy(true);
        try {
            const tpl = await projectSkeletonApi.saveAs(pid, name);
            message.success(`已存为骨架资产「${tpl.name}」：${tpl.class_count} 类 / ${tpl.relation_count} 关系`);
            setSaveSkelOpen(false);
            setSaveSkelName('');
            await load();
        } catch (e: any) {
            notifyError(e, '存为骨架失败');
        } finally {
            setSkelBusy(false);
        }
    }, [pid, saveSkelName, load]);

    const reapplyCurrentSkeleton = useCallback(async () => {
        const cur = summary?.skeleton;
        if (!cur) return;
        setSkelBusy(true);
        try {
            await projectSkeletonApi.apply(pid, cur.id, { rebuild_instances: true });
            const hasDocs = (summary?.parse_quality?.total ?? 0) > 0;
            message.success(hasDocs
                ? `已重新应用骨架「${cur.name}」；旧实例已清空，请点「重新构建」抽取实例`
                : `已重新应用骨架「${cur.name}」；上传文档后再构建`);
            await load();
            await loadProject(pid);
        } catch (e: any) {
            notifyError(e, '重新应用骨架失败');
        } finally {
            setSkelBusy(false);
        }
    }, [pid, summary?.skeleton, summary?.parse_quality?.total, load, loadProject]);

    const clearSkeleton = useCallback(() => {
        confirmModal({
            title: '改用 AI 抽取？',
            content: '将清除当前骨架和已有实例，构建时由 AI 从文档重新提炼骨架与实例。'
                + '此操作会生成版本快照，可回滚，但会覆盖当前手工骨架。',
            okText: '清空骨架',
            cancelText: '取消',
            onOk: async () => {
                try {
                    await projectSkeletonApi.clear(pid, true);
                    message.success('已改回 AI 抽取；请点「重新构建」开始全量重建');
                    setPipelineSignal((v) => v + 1);
                    await load();
                    await loadProject(pid);
                } catch (e: any) {
                    notifyError(e, '改用 AI 抽取失败');
                }
            },
        });
    }, [pid, load, loadProject]);

    // 构建中禁用的骨架按钮：disabled 的 antd 按钮收不到鼠标事件，必须在外面套一层
    // span 才接得到 hover（和文档卡「继续上传 / 删除」同一个做法）。不再在行内挂
    // 一句灰字说明——左边一条字、右边一排按钮，会让人分不清说的是哪一个按钮；
    // 提示语也按按钮各自的动作写，不用一句「更换骨架」套所有按钮（2026-12-07）
    const lockTip = (btn: React.ReactNode, tip: string) => (skelLocked
        ? <Tooltip title={tip}><span>{btn}</span></Tooltip>
        : btn);

    return (
        <div className="h-full flex flex-col app-canvas">
            <style>{`
                /* 三段共用一个白面（2026-11-13）：子组件各自渲染的 antd Card 在这里被压平，
                   变成"同一张卡里的三个区块"，区块之间一条发丝线——不再像三块独立板子。
                   只作用于本页，专家模式 Tab 里的 Card 外观不受影响 */
                .overview-stack > .ant-card {
                    margin-bottom: 0 !important;
                    border: 0;
                    border-radius: 0;
                    background: transparent;
                    box-shadow: none;
                }
                .overview-stack > .ant-card + .ant-card {
                    border-top: 1px solid rgba(91, 141, 239, 0.10);
                }
                /* 卡面材质（2026-11-17）：不再是一张纯白纸——冷白底 + 左上蓝光 + 右下紫光，
                   与工作台说明板同源（只保留"渐变 + 大号柔光"，不加深色颗粒肌理）。
                   里面每一段保持半透明白，形成"冷蓝纸 → 白卡片"的层次；
                   原来纯白卡在浅蓝画布上像一张贴纸，和 Hero 的冷调也对不上 */
                .overview-stack.surface-card {
                    background:
                        radial-gradient(760px 460px at -6% -10%, rgba(91, 141, 239, 0.18), transparent 68%),
                        radial-gradient(680px 520px at 106% 112%, rgba(139, 92, 246, 0.12), transparent 70%),
                        linear-gradient(160deg, #F6FAFF 0%, #EDF4FE 55%, #F3F8FF 100%);
                    border-color: #DFE8F6;
                    box-shadow:
                        inset 0 1px 0 rgba(255, 255, 255, 0.92),
                        inset 0 -1px 0 rgba(210, 222, 240, 0.55),
                        0 14px 34px -22px rgba(15, 23, 42, 0.28),
                        0 2px 5px rgba(15, 23, 42, 0.04);
                }
                /* 段头留白（2026-11-16）：
                   ① 段头 6px 上留白 + min-height 44 → 段标题距上方分隔线约 14px。
                      原来只有 8px，标题贴着分隔线显得挤；
                   ② 段体上留白 10px（原 16），把"段标题→内容"从 26px 收到 17px ——
                      文档段下面紧跟表头色带，原来那一大块空白尤其显空。
                   注意：6px 只加在顶部（padding: 6px 20px 0），底部不加，
                   否则段标题到内容又会变松。 */
                .overview-stack > .ant-card > .ant-card-head {
                    min-height: 44px;
                    padding: 6px 20px 0;
                    border-bottom: 0;
                    background: transparent;
                }
                .overview-stack > .ant-card > .ant-card-head .ant-card-head-title {
                    display: flex;
                    align-items: center;
                    min-width: 0;
                    font-size: 14px;
                    font-weight: 600;
                    color: #1F2A44;
                }
                /* 段标题前的品牌彩条（2026-11-17）：与资产详情 / 图谱页同一枚装饰件，
                   让三段标题在整张白面里有明确的起点；用伪元素挂上去，不改子组件结构 */
                .overview-stack > .ant-card > .ant-card-head .ant-card-head-title::before {
                    content: '';
                    flex: none;
                    width: 3px;
                    height: 13px;
                    margin-right: 8px;
                    border-radius: 2px;
                    background: linear-gradient(180deg, #5B8DEF, #8B5CF6);
                }
                .overview-stack > .ant-card > .ant-card-head .ant-card-head-title > span {
                    min-width: 0;
                }
                /* 当前骨架行右侧操作：12px 文本 + 发丝竖线分隔（2026-12-04）。
                   不用字符「|」，竖线用伪元素挂在除第一个之外的按钮左侧，
                   行高固定，换行时也不会把字符挤歪 */
                .ov-skel-actions {
                    display: flex;
                    flex-wrap: wrap;
                    align-items: center;
                }
                .ov-skel-actions .ant-btn-link {
                    height: auto;
                    padding: 0 9px;
                    font-size: 12px;
                    line-height: 16px;
                }
                /* 构建中禁用的按钮外面多包了一层 span（hover 提示要接事件），
                   首末边距和竖线分隔两套写法都要照顾：直接子按钮 / span 里的按钮 */
                .ov-skel-actions > :first-child .ant-btn-link,
                .ov-skel-actions > .ant-btn-link:first-child { padding-left: 0; }
                .ov-skel-actions > :last-child .ant-btn-link,
                .ov-skel-actions > .ant-btn-link:last-child { padding-right: 0; }
                .ov-skel-actions > :not(:first-child) .ant-btn-link,
                .ov-skel-actions > .ant-btn-link:not(:first-child) { position: relative; }
                .ov-skel-actions > :not(:first-child) .ant-btn-link::before,
                .ov-skel-actions > .ant-btn-link:not(:first-child)::before {
                    content: '';
                    position: absolute;
                    left: 0;
                    top: 50%;
                    width: 1px;
                    height: 10px;
                    background: rgba(91, 141, 239, 0.20);
                    transform: translateY(-50%);
                }
                .ov-skel-actions .ant-btn-link:not(:disabled) { color: #2F62D8 !important; }
                .ov-skel-actions .ant-btn-link:not(:disabled):hover { color: #1F4FB8 !important; }
                .ov-skel-actions .ov-skel-danger.ant-btn-link:not(:disabled) { color: #66738F !important; }
                .ov-skel-actions .ov-skel-danger.ant-btn-link:not(:disabled):hover { color: #B42318 !important; }
                .overview-stack > .ant-card > .ant-card-body {
                    padding: 10px 20px 16px;
                }
                /* 段头按钮统一规格（2026-11-17）：重新构建 / 继续上传 / 查询图谱 / 发布，
                   统一 30px 高、12.5px 字——和身份段的两个按钮同高，主次只靠 primary / default 区分 */
                .overview-stack > .ant-card > .ant-card-head .ant-btn {
                    height: 30px;
                    padding-inline: 13px;
                    font-size: 12.5px;
                }
                /* 身份段右上角按钮（专家模式 / 去问答）：与段头按钮同规格 */
                .ov-head-btn.ant-btn {
                    height: 30px;
                    padding-inline: 14px;
                    font-size: 12.5px;
                }
                /* 专家模式入口（2026-11-23）：原来"半透明白 + 22% 发丝边"压在冷蓝纸面上
                   对比度太弱，看起来像禁用态；改成冷白实底 + 品牌蓝字/图标 + 更深描边，
                   仍然是描边按钮的层级，不跟「去问答」的淡蓝底抢主次 */
                .overview-stack .ov-head-btn.ant-btn-default:not(:disabled) {
                    color: #2A57C6;
                    background: #FBFDFF;
                    border-color: rgba(91, 141, 239, 0.32);
                    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.05), inset 0 1px 0 rgba(255, 255, 255, 0.95);
                }
                .overview-stack .ov-head-btn.ant-btn-default:not(:disabled) .anticon { color: #2A57C6; }
                .overview-stack .ov-head-btn.ant-btn-default:not(:disabled):hover {
                    color: #1F2A44 !important;
                    background: #FFFFFF;
                    border-color: rgba(91, 141, 239, 0.48);
                }
                /* 按钮材质（2026-11-17）：默认 antd 的纯色蓝 / 灰边白底压在冷蓝纸面上像外挂控件。
                   ① 主按钮（重新构建 / 发布到资产中心）：蓝到深蓝的轻渐变 + 内高光 + 近距投影，
                      比纯色 #5B8DEF 更"实"，也压得住卡面；
                   ② 幽灵主按钮（去问答 / 查看图谱）：白底蓝边太飘，改成淡蓝实底的软按钮；
                   ③ 次要按钮（专家模式 / 继续上传 / 取消发布）：半透明白 + 品牌发丝边，
                      文字保持深墨蓝——一屏里只有两个蓝按钮，层级才清楚 */
                .overview-stack .ant-btn-primary:not(.ant-btn-background-ghost):not(:disabled) {
                    background: linear-gradient(180deg, #5B8DEF 0%, #3F6FD8 100%);
                    border-color: transparent;
                    box-shadow: 0 8px 18px -12px rgba(47, 98, 216, 0.65), inset 0 1px 0 rgba(255, 255, 255, 0.22);
                }
                .overview-stack .ant-btn-primary:not(.ant-btn-background-ghost):not(:disabled):hover {
                    background: linear-gradient(180deg, #5486EC 0%, #3865CE 100%);
                }
                .overview-stack .ant-btn-primary:not(.ant-btn-background-ghost):not(:disabled):active {
                    background: linear-gradient(180deg, #4E7FE4 0%, #335DC0 100%);
                }
                .overview-stack .ant-btn-primary.ant-btn-background-ghost:not(:disabled) {
                    color: #2A57C6;
                    background: rgba(91, 141, 239, 0.10);
                    border-color: rgba(91, 141, 239, 0.26);
                    box-shadow: none;
                }
                .overview-stack .ant-btn-primary.ant-btn-background-ghost:not(:disabled):hover {
                    color: #2A57C6 !important;
                    background: rgba(91, 141, 239, 0.16);
                    border-color: rgba(91, 141, 239, 0.42);
                }
                .overview-stack .ant-btn-default:not(:disabled) {
                    color: #33415C;
                    background: rgba(255, 255, 255, 0.68);
                    border-color: rgba(91, 141, 239, 0.22);
                    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04), inset 0 1px 0 rgba(255, 255, 255, 0.9);
                }
                .overview-stack .ant-btn-default:not(:disabled):hover {
                    color: #1F2A44 !important;
                    background: #FFFFFF;
                    border-color: rgba(91, 141, 239, 0.40);
                }
                /* 身份段底纹去掉（2026-11-17）：卡面本身已经是冷蓝纸，页头再叠一层品牌淡底
                   只是把左上那圈柔光又压平一次；现在让纸面的光自然透到标题后面 */
                /* 表格融进卡面（2026-11-17）：表头色带换成品牌淡蓝、行背景透明——
                   原来行是实白，压在一张冷蓝纸上会横切出一条白色带子 */
                /* 表头与行 hover 要拉开层级（2026-11-19 用户反馈：原来表头 6%、
                   hover 5.5%，叠在这张冷蓝纸上几乎同色，鼠标划过等于没有反馈）。
                   口径和「我的项目」一致：表头是更深的色带，hover 是更浅的一层 */
                .overview-stack .ant-table-thead > tr > th {
                    background: rgba(91, 141, 239, 0.10) !important;
                }
                .overview-stack .ant-table-tbody > tr > td {
                    background: transparent;
                }
                .overview-stack .ant-table-tbody > tr.ant-table-row:hover > td,
                .overview-stack .ant-table-tbody > tr > td.ant-table-cell-row-hover {
                    background: rgba(91, 141, 239, 0.05) !important;
                }
                /* 表格内的链接按钮（下载 / 删除）：字号跟表格收到 12.5px；
                   删除用冷调红——antd 默认 #ff4d4f 在这套冷色里过艳 */
                .overview-stack .ant-table .ant-btn-link {
                    height: 24px;
                    padding-inline: 0;
                    font-size: 12.5px;
                }
                .overview-stack .ant-table .ant-btn-link.ant-btn-dangerous { color: #B42318; }
                .overview-stack .ant-table .ant-btn-link.ant-btn-dangerous:hover { color: #8E1B12; }
                /* 卡内字号三档（2026-11-16）：段标题 14/600（上面已设）· 正文 13 · 辅助 11.5。
                   antd 表格默认 14px 正文、表头也跟着 14，比卡内其他正文大一档；
                   标签统一收到 11.5，避免同一屏里出现 11 / 12 / 13 / 14 四种字号 */
                .overview-stack .ant-table { font-size: 13px; }
                /* 单元格要单独写：antd 把字号挂在 .ant-table-cell 上，
                   只改 .ant-table 不会传到 td（实测仍是 14px） */
                .overview-stack .ant-table-cell { font-size: 13px; }
                .overview-stack .ant-table-thead > tr > th { font-size: 12.5px; }
                .overview-stack .ant-tag { font-size: 11.5px; }
                /* 项目名与描述的截断改用 Tailwind 的 truncate 直接写在元素上
                   （2026-11-16 随页头并入卡内），这里不再需要 .overview-head 的兜底 */
            `}</style>
            {/* 顶栏走全站 Navbar（面包屑承载层级与返回） */}
            <Navbar breadcrumbs={[
                { title: '首页', path: '/' },
                { title: '我的项目', path: '/my-projects' },
                { title: projectReady && projectName ? projectName : '项目详情' },
            ]} />
            {/* 页面留白与工作台 / 我的项目统一（2026-11-16）：p-4 sm:py-6（左右 16 + 滚动槽 8 = 视觉 24），不再用 lg:px-8 +
                2xl:max-w-[1600px] 居中——那套让详情页在宽屏上比同级页面更"缩"，边界也对不齐 */}
            <PageScroll>
                {/* 主体：构建 / 文档 / 结果原本是三张独立白卡，堆在一起像三块板子；
                    现在收进同一张白面，用发丝线分段。子组件自身的 Card 由 .overview-stack
                    压平（只影响本页，专家模式 Tab 里的用法不变） */}
                {/* 卡面走全站统一的 .surface-card 材质（2026-11-16）：冷白渐变 + 顶部内高光 +
                   底部内阴影 + 圆角 14，与系统配置五页 / 知识域管理 / MCP 一致。
                   原来手写的纯白 + rounded-xl + 自绘阴影在浅蓝画布上像一张贴纸 */}
                {/* 底部不再自带 mb-4（2026-11-27）：PageScroll 已有 24px 上下留白，
                    这 16px 叠在卡身后让页面最底部比别的页面空一倍，与段间距也对不上 */}
                <div className="overview-stack surface-card">
                    {/* 卡内第 0 段：项目身份（2026-11-16）。原来是挂在页面上的 PageHeader，
                        浮在画布上另起一段，和下面白卡割裂；名称/状态/领域/时间/主操作本质都是
                        "这个项目的属性"，与构建、文档、结果同属一张白面，因此并进卡里当第一段。
                        图标块去掉：层级已由面包屑「我的项目 / 项目名」表达，卡内再来一个图标是重复。
                        内边距 16 / 14 / 20（上/下/左右）：顶部试过 24，整块反而显空，已回退 */}
                    <div className="border-b border-[rgba(91,141,239,0.10)] px-5 pb-3.5 pt-4">
                        <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-2">
                            <div className="min-w-0 flex-1">
                                <div className="flex min-w-0 items-center gap-2">
                                    {/* 项目名不再挂悬停提示（2026-11-19 用户反馈）：它就在页面标题处，
                                        提示内容与可见文字完全重复；超长由 truncate 收成省略号 */}
                                    <h1 className="m-0 max-w-[280px] min-w-0 truncate text-[18px] font-semibold leading-7 text-[#0F172A]">
                                        {projectReady
                                            ? projectName
                                            // 骨架条占位（2026-11-19）：原来是一行"加载中…"，
                                            // 和下面的转圈/空白叠在一起像多个 loading
                                            : <span className="tk-skel inline-block h-[18px] w-[150px] align-middle" />}
                                    </h1>
                                    {projectReady && structuredOnly && (
                                        /* 纯结构化项目没有文档构建生命周期，状态位改说本体：
                                           否则会显示"待构建"，让人以为这个项目还没做过事 */
                                        <Tag
                                            className="!m-0 shrink-0"
                                            color={structuredStatus?.ready ? 'green' : 'default'}
                                            style={{ marginInlineEnd: 0 }}
                                        >
                                            {structuredStatus?.ready ? '数据本体已就绪' : '数据本体待构建'}
                                        </Tag>
                                    )}
                                    {projectReady && !structuredOnly && (
                                        <Tag
                                            className="!m-0 shrink-0"
                                            style={{ ...statusChip(statusKey), marginInlineEnd: 0 }}
                                        >
                                            {statusMeta.text}
                                        </Tag>
                                    )}
                                    {/* 知识域标签不再挂悬停提示（2026-11-26 用户反馈）：
                                        标签本身就是分类名，超长由 max-w + 省略号收住 */}
                                    {projectReady && domainName && (
                                        <Tag
                                            className="!m-0 shrink-0 max-w-[150px] overflow-hidden text-ellipsis whitespace-nowrap"
                                            style={{ background: 'rgba(91,141,239,0.10)', color: '#2A57C6', borderColor: 'rgba(91,141,239,0.24)', marginInlineEnd: 0 }}
                                        >
                                            {domainName}
                                        </Tag>
                                    )}
                                </div>
                                {/* 描述同样去掉悬停提示（2026-11-26 用户反馈）：与项目名同一处理，
                                    超长由 truncate 收成省略号 */}
                                {projectReady && projectDescription && (
                                    <p className="m-0 mt-1 truncate text-[12.5px] leading-5 text-[#66738F]">
                                        {projectDescription}
                                    </p>
                                )}
                            </div>
                            <div className="flex shrink-0 items-center gap-2.5">
                                <span className="hidden whitespace-nowrap text-[11.5px] text-[#A3ADC2] md:inline">
                                    {projectReady
                                        ? `创建 ${fmtDate(projectCreatedAt)} · 更新 ${fmtDate(projectUpdatedAt)}`
                                        : ' '}
                                </span>
                                <span className="hidden h-4 w-px shrink-0 bg-[#E7EEF9] md:inline-block" />
                                {isExpert && (
                                    /* 标签只说"专家模式"，用户不知道会去哪；tooltip 补一句入口说明（2026-11-23） */
                                    <Tooltip title="进入多 Tab 构建工作台（文档 / 本体 / 图谱 / 时间线 / 审核）">
                                        <Button className="ov-head-btn" icon={<NodeIndexOutlined />}
                                                onClick={() => navigate(`/projects/${pid}/documents`)}>
                                            专家模式
                                        </Button>
                                    </Tooltip>
                                )}
                                <BuildReportButton key={pid} pid={pid} />
                                <Button className="ov-head-btn" type="primary" ghost icon={<RocketOutlined />}
                                        onClick={() => navigate(`/qa?projectId=${pid}`)}>
                                    去问答
                                </Button>
                            </div>
                        </div>
                    </div>
                    {/* 数据本体板块（2026-12-11）：该项目接入过结构化数据源时，
                        构建进度 / 图谱 / 术语 / 关系 / 指标直接在本页展示，
                        不必再跳到「数据本体」独立页；文档本体的面板对该类项目是空的，
                        见下方 structuredOnly 的隐藏逻辑。
                        直接作为 .overview-stack 的子节点，外观与其它段一致（会被压平成同一张白面） */}
                    {structuredStatus?.has_sources && (
                        <StructuredOntologyPanel projectId={pid} onStatus={setStructuredStatus} />
                    )}
                    {!structuredOnly && (
                        <PipelinePanel projectId={pid} signal={pipelineSignal}
                                       onPipeStatus={handlePipeStatus}
                                       published={summary?.is_published}
                                       built={(summary?.schema.classes_total ?? 0) > 0}
                                       onNavigate={(tab) => navigate(tab === 'reviews'
                                           ? (isExpert ? `/projects/${pid}/reviews` : `/projects/${pid}/result`)
                                           : `/projects/${pid}/${tab}`)} />
                    )}

                    {/* R29：当前骨架（非专家模式）——项目引用的是骨架资产的应用快照 */}
                    {!structuredOnly && projectReady && summary && (
                        <div className="flex flex-wrap items-center gap-x-2 gap-y-1.5 border-b border-[rgba(91,141,239,0.10)] px-5 pb-2.5 pt-0 text-[12.5px]">
                            <span className="shrink-0 text-[#8A94AB]">当前骨架</span>
                            {summary.skeleton ? (
                                <>
                                    <Tag color="blue" style={{ marginInlineEnd: 0 }}>{summary.skeleton.name}</Tag>
                                    <span className="text-[#66738F]">
                                        {summary.skeleton.class_count} 类 · {summary.skeleton.relation_count} 关系 ·{' '}
                                        {summary.skeleton.property_count} 属性
                                    </span>
                                    {!summary.skeleton.exists && (
                                        <Tag color="orange" style={{ marginInlineEnd: 0 }}>
                                            资产已删除（快照仍生效）
                                        </Tag>
                                    )}
                                    {summary.skeleton.stale && (
                                        <Tag color="gold" style={{ marginInlineEnd: 0 }}>骨架有更新</Tag>
                                    )}
                                    <div className="ov-skel-actions ml-auto">
                                        {summary.skeleton.stale && lockTip(
                                            <Button type="link" size="small" loading={skelBusy}
                                                    disabled={skelLocked}
                                                    onClick={() => void reapplyCurrentSkeleton()}>
                                                重新应用
                                            </Button>,
                                            '构建进行中，结束后可重新应用',
                                        )}
                                        {summary.skeleton.exists && (
                                            <Button type="link" size="small"
                                                    onClick={() => navigate(`/skeletons?edit=${summary.skeleton!.id}`)}>
                                                编辑骨架
                                            </Button>
                                        )}
                                        {lockTip(
                                            <Button type="link" size="small" disabled={skelLocked}
                                                    onClick={() => void openSkeletonPicker()}>
                                                重新选择骨架
                                            </Button>,
                                            '构建进行中，结束后可更换骨架',
                                        )}
                                        {lockTip(
                                            <Button type="link" size="small" className="ov-skel-danger"
                                                    disabled={skelLocked} onClick={clearSkeleton}>
                                                改用 AI 抽取
                                            </Button>,
                                            '构建进行中，结束后可改回 AI 抽取',
                                        )}
                                    </div>
                                </>
                            ) : summary.schema_locked ? (
                                <>
                                    <span className="text-[#66738F]">已锁定骨架（自定义/导入，未登记为资产）</span>
                                    <div className="ov-skel-actions ml-auto">
                                        {lockTip(
                                            <Button type="link" size="small"
                                                    disabled={skelLocked || (summary?.schema.classes_total ?? 0) === 0}
                                                    onClick={() => {
                                                        setSaveSkelName(`${projectName || '项目'}骨架`);
                                                        setSaveSkelOpen(true);
                                                    }}>
                                                存为骨架资产
                                            </Button>,
                                            '构建进行中，结束后可存为骨架资产',
                                        )}
                                        {lockTip(
                                            <Button type="link" size="small" disabled={skelLocked}
                                                    onClick={() => void openSkeletonPicker()}>
                                                重新选择骨架
                                            </Button>,
                                            '构建进行中，结束后可更换骨架',
                                        )}
                                        {lockTip(
                                            <Button type="link" size="small" className="ov-skel-danger"
                                                    disabled={skelLocked} onClick={clearSkeleton}>
                                                改用 AI 抽取
                                            </Button>,
                                            '构建进行中，结束后可改回 AI 抽取',
                                        )}
                                    </div>
                                </>
                            ) : (
                                <>
                                    <span className="text-[#66738F]">AI 自动抽取（从文档提炼）</span>
                                    <div className="ov-skel-actions ml-auto">
                                        {lockTip(
                                            <Button type="link" size="small"
                                                    disabled={skelLocked || (summary?.schema.classes_total ?? 0) === 0}
                                                    onClick={() => {
                                                        setSaveSkelName(`${projectName || '项目'}骨架`);
                                                        setSaveSkelOpen(true);
                                                    }}>
                                                存为骨架资产
                                            </Button>,
                                            '构建进行中，结束后可存为骨架资产',
                                        )}
                                        {lockTip(
                                            <Button type="link" size="small"
                                                    disabled={skelLocked}
                                                    onClick={() => void openSkeletonPicker()}>
                                                选择骨架
                                            </Button>,
                                            '构建进行中，结束后可选择骨架',
                                        )}
                                        <Button type="link" size="small" onClick={() => navigate('/skeletons')}>
                                            骨架管理
                                        </Button>
                                    </div>
                                </>
                            )}
                        </div>
                    )}

                    {!structuredOnly && (
                        <>
                            {/* 不再挂 onChanged：「解析告一段落」不改变构建产物，摘要由终态跃迁统一刷新；
                                挂了只会在构建结束那一秒和终态刷新撞车，白拉一次 summary（2026-11-19）。
                                onUploaded 不再跳转：2026-12-09 起任何流程都不自动跳专家模式，
                                解析与构建进度就在本页进度面板看（此前上传完跳骨架编辑=专家页）。 */}
                            {!building && summary?.parse_quality?.documents.filter(d => d.incomplete_records).map(d =>
                                <div role="status" key={d.document_id} className="mb-2 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
                                    <strong>{d.filename} · {d.incomplete_records} 条记录不完整</strong>
                                    <div className="mt-1 text-xs leading-5">
                                        {d.incomplete_locations?.map((loc, i) =>
                                            <div key={i} className="break-all font-medium">{loc}</div>)}
                                        {summary?.automation?.fusion?.recovered?.filter(x => x.document_id === d.document_id).map(x =>
                                            <div key={x.offset} className="text-teal-800">部分恢复 · 位置 {x.offset}，识别 {x.nodes} 个完整对象和 {x.edges} 条端点明确的关系（合并前）</div>)}
                                        <div>记录内容未完整闭合，相关对象和关系可能缺失。请从原始数据重新导出完整记录，替换文件后再构建。</div>
                                        {!!d.incomplete_offsets?.length && <details><summary className="cursor-pointer">查看解析位置</summary>
                                            文本字符偏移（最多 5 处） {d.incomplete_offsets.join('、')}</details>}
                                    </div>
                                </div>)}
                            {!building && !!summary?.reviews?.pending_total &&
                                <div className="mb-2 flex flex-wrap gap-x-4 gap-y-1 rounded-lg bg-slate-50 px-4 py-2 text-xs text-slate-600">
                                    {summary.reviews.current && <strong>本轮待复核 {summary.reviews.current.pending_total} 项</strong>}
                                    <span>项目累计待复核 {summary.reviews.pending_total} 项</span>
                                    <span>其中高优先级 {summary.reviews.need_human} 项</span>
                                </div>}
                            <ProjectDocsCard projectId={pid} pipelineStage={pipeStage}
                                             locked={docsLocked}
                                             hasSchema={(summary?.schema.classes_total ?? 0) > 0}
                                             schemaLocked={!!summary?.schema_locked}
                                             allowUploadWhileStopping={pipelineStopping}
                                             onChanged={bumpPipelineSignal} />

                            {!building && summary && summary.schema.classes_total > 0 && (
                                <>
                                    <BuildResultsPanel projectId={pid} summary={summary}
                                                       publishedVersionNo={publishedVersionNo}
                                                       // 项目元数据还没回来时传 undefined：退回探测逻辑，避免误弹选择器
                                                       hasDomain={projectReady ? !!domainName : undefined}
                                                       onPublishedChange={() => { load(); loadProject(pid); }} />
                                    {/* 质量评估是独立板块：与构建结果平级；需 quality 模块授权才渲染 */}
                                    {qualityEnabled && (
                                        <QualityPanel projectId={pid} axiomTotal={summary.axioms?.total} />
                                    )}
                                </>
                            )}
                        </>
                    )}
                    {structuredOnly && (
                        <div className="px-5 py-3 text-[12px] text-[#8A94AB]">
                            该项目是结构化数据本体项目：构建进度、图谱与本体内容见上方「数据本体」，
                            问答请点右上角「去问答」（问答链路会自动选中数据本体）。
                            需要文档本体时，可在「新建项目」里选择「从文档构建」。
                        </div>
                    )}
                </div>
            </PageScroll>

            {/* R29：选择/重新选择骨架 */}
            <Modal
                title={summary?.skeleton ? '重新选择骨架' : '选择骨架'}
                open={skelPickerOpen}
                onCancel={() => setSkelPickerOpen(false)}
                onOk={() => void applySkeletonPick()}
                okText="应用骨架并重新抽取"
                confirmLoading={skelBusy}
                okButtonProps={{ disabled: !skelPickId }}
                width={520}
            >
                <div className="mb-3 text-[12.5px] text-[#52607A]">
                    应用后会替换当前骨架（TBox）。构建将跳过骨架提炼，并<b>清空旧实例、按新骨架重新抽取</b>，
                    确保实例与骨架一致。
                </div>
                <div className="flex items-end gap-2">
                    <div className="min-w-0 flex-1">
                        <Select
                            className="w-full"
                            showSearch
                            optionFilterProp="label"
                            loading={skelBusy}
                            placeholder={skelOptions.length ? '选择一个骨架' : '还没有骨架，可先去「骨架管理」创建'}
                            value={skelPickId ?? undefined}
                            onChange={(v) => setSkelPickId(v)}
                            options={skelOptions.map((s) => ({
                                value: s.id,
                                label: `${s.name}（${s.class_count} 类 / ${s.relation_count} 关系）`,
                            }))}
                        />
                    </div>
                    <Button onClick={() => { setSkelPickerOpen(false); navigate('/skeletons'); }}>
                        骨架管理
                    </Button>
                </div>
                <div className="mt-3 rounded-[8px] bg-[rgba(91,141,239,0.06)] px-3 py-2 text-[11.5px] text-[#52607A]">
                    选择骨架后点「应用骨架并重新抽取」：旧实例会先清空，再按新骨架生成；无需再手动勾选。
                </div>
            </Modal>

            {/* 项目骨架存为可复用资产 */}
            <Modal
                title="存为骨架资产"
                open={saveSkelOpen}
                onCancel={() => setSaveSkelOpen(false)}
                onOk={() => void saveProjectAsSkeleton()}
                okText="保存"
                confirmLoading={skelBusy}
                width={440}
            >
                <div className="mb-2 text-[12.5px] text-[#52607A]">
                    把当前项目的骨架（{summary?.schema.classes_total ?? 0} 类 /{' '}
                    {summary?.schema.object_properties_total ?? 0} 关系）存为可复用资产；
                    其他项目新建或在「选择骨架」里就能直接选用。
                </div>
                <Input value={saveSkelName} onChange={(e) => setSaveSkelName(e.target.value)}
                       placeholder="骨架名称，如 科创e贷骨架" maxLength={60}
                       onPressEnter={() => void saveProjectAsSkeleton()} />
            </Modal>

        </div>
    );
};

export default ProjectOverviewPage;
