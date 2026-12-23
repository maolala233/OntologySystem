/**
 * 构建器薄壳（05 §7）：路由参数 + Tab 容器 + 项目数据预取。
 * 四 Tab：文档解析 / 骨架编辑 / 实例探索 / 时间轴（URL 可分享，05 §2）。
 * 画布交互全部在 SchemaTab。
 */
import React, { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { Button, Spin, Tabs, Tag, Tooltip } from 'antd';
import {
    ArrowLeftOutlined, AuditOutlined, CloudUploadOutlined, DatabaseOutlined,
    FieldTimeOutlined, NodeIndexOutlined,
} from '@ant-design/icons';

import { useBuilderStore } from './store';
import { PROJECT_STATUS } from '../../shared/projectStatus';
import { confirmLeaveUnsaved } from '../../utils/unsavedGuard';
import { CopilotToggle } from '../../components/Copilot/CopilotWidget';
import type { PipelineStatus } from '../../api/pipeline';

const DocumentsTab = lazy(() => import('./documents/DocumentsTab'));
const SchemaTab = lazy(() => import('./schema/SchemaTab'));
const GraphTab = lazy(() => import('./graph/GraphTab'));
const TimelineTab = lazy(() => import('./timeline/TimelineTab'));
const ProjectReviewsTab = lazy(() => import('./reviews/ProjectReviewsTab'));
const PipelinePanel = lazy(() => import('./components/PipelinePanel'));

// 状态映射唯一权威在 shared/projectStatus；构建器中发布态补充只读提示
const STATUS_TAG: Record<string, { color: string; text: string }> = {
    ...PROJECT_STATUS,
    published: { ...PROJECT_STATUS.published, text: '已发布·只读' },
};

const BuilderPage: React.FC = () => {
    const { projectId } = useParams<{ projectId: string }>();
    const navigate = useNavigate();
    const pid = Number(projectId);
    const { projectId: storeProjectId, projectName, projectStatus, domainName, loading, loadError, loadProject } = useBuilderStore();
    // 元数据属于当前项目才算就绪（切项目瞬间 store 还挂着上一个项目的数据）
    const projectReady = storeProjectId === pid;
    // 管线面板重查信号：上传完成等事件 +1（面板常驻 Tab 区上方，切页不丢进度）
    const [pipelineSignal, setPipelineSignal] = useState(0);
    // 图谱页刷新信号：重新构建完成后 GraphTab 常驻（destroyOnHidden=false）不会自动重载，
    // 这里在管线终态跃迁时 +1，避免重建后仍展示旧图谱/构建中读到的空图谱。
    const [graphRefresh, setGraphRefresh] = useState(0);
    const lastPipeStatusRef = useRef<string | null>(null);
    const handlePipeStatus = useCallback((s: PipelineStatus | null) => {
        const st = s?.status ?? null;
        const prev = lastPipeStatusRef.current;
        lastPipeStatusRef.current = st;
        if (prev && st && st !== prev && ['completed', 'failed', 'cancelled'].includes(st)) {
            setGraphRefresh((v) => v + 1);
            loadProject(pid);
        }
    }, [pid, loadProject]);

    useEffect(() => {
        if (Number.isFinite(pid) && pid > 0) {
            loadProject(pid);
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [pid]);

    const activeTab = ['documents', 'schema', 'graph', 'timeline', 'reviews']
        .find((t) => location.pathname.endsWith(`/${t}`)) || 'documents';

    if (!Number.isFinite(pid) || pid <= 0) {
        return (
            <div className="h-screen flex items-center justify-center text-gray-500">
                缺少项目 ID，请从「我的项目」进入构建器。
            </div>
        );
    }
    if (loadError) {
        return (
            <div className="h-screen flex flex-col items-center justify-center gap-3 text-gray-500">
                <span>项目加载失败（不存在或无权限）</span>
                <Button onClick={() => navigate('/my-projects')}>返回我的项目</Button>
            </div>
        );
    }

    // Tab 副标题（O3-F10 Jordan 引导链）：首次使用者不看文档也知道每个 Tab 干什么
    const tabLabel = (icon: React.ReactNode, text: string, hint: string) => (
        <span className="inline-flex flex-col items-start leading-tight">
            <span>{icon}{text}</span>
            <span className="text-[10px] text-gray-400 font-normal">{hint}</span>
        </span>
    );

    const tabItems = [
        {
            key: 'documents',
            label: tabLabel(<CloudUploadOutlined className="mr-1" />, '文档解析', '上传资料，AI 解析'),
            children: <DocumentsTab projectId={pid} onChanged={() => { setPipelineSignal((v) => v + 1); loadProject(pid); }} />,
        },
        {
            key: 'schema',
            label: tabLabel(<NodeIndexOutlined className="mr-1" />, '骨架编辑', '定义类、属性和关系'),
            children: <SchemaTab projectId={String(pid)} active={activeTab === 'schema'} />,
        },
        {
            key: 'graph',
            label: tabLabel(<DatabaseOutlined className="mr-1" />, '实例探索', '抽取并查看图谱数据'),
            children: <GraphTab projectId={pid} active={activeTab === 'graph'} refreshSignal={graphRefresh} onChanged={() => loadProject(pid)} />,
        },
        {
            key: 'timeline',
            label: tabLabel(<FieldTimeOutlined className="mr-1" />, '时间轴', '版本对比与发布门控'),
            children: <TimelineTab projectId={pid} onChanged={() => loadProject(pid)} />,
        },
        {
            key: 'reviews',
            label: tabLabel(<AuditOutlined className="mr-1" />, '审核', '本项目的审核队列'),
            children: <ProjectReviewsTab projectId={pid} />,
        },
    ];

    const statusMeta = STATUS_TAG[projectStatus] || STATUS_TAG.draft;

    return (
        <div className="h-screen flex flex-col app-canvas overflow-hidden">
            {/* 头部：返回 + 项目信息 + 状态徽标（05 §6.4 Tab 栏 + 项目状态徽标） */}
            <div className="flex items-center gap-3 px-4 py-2 page-header flex-shrink-0">
                <Button
                    icon={<ArrowLeftOutlined />}
                    size="small"
                    onClick={() => confirmLeaveUnsaved(() => navigate('/my-projects'))}
                >
                    返回
                </Button>
                <Spin spinning={loading} size="small">
                    <div className="flex items-center gap-2">
                        <span className="font-semibold text-gray-800 max-w-[280px] truncate">
                            {projectReady ? projectName : null}
                        </span>
                        {projectReady && (
                            <Tooltip title={projectStatus === 'published'
                                ? '发布态只读：写操作需先取消发布（PUBLISHED_READONLY）'
                                : `状态：${projectStatus}`}>
                                <Tag color={statusMeta.color}>{statusMeta.text}</Tag>
                            </Tooltip>
                        )}
                        {projectReady && domainName && <Tag color="blue">{domainName}</Tag>}
                    </div>
                </Spin>
            </div>

            {/* 快速开始 + 一键管线进度（常驻，切 Tab 不丢；运行中自动轮询） */}
            <Suspense fallback={null}>
                <div className="px-4 pt-2 flex-shrink-0">
                    <PipelinePanel projectId={pid} signal={pipelineSignal}
                                   onPipeStatus={handlePipeStatus}
                                   onNavigate={(tab) => navigate(`/projects/${pid}/${tab}`)} />
                </div>
            </Suspense>

            <Suspense fallback={<div className="p-10 text-center text-gray-500"><Spin /> 模块加载中…</div>}>
                <Tabs
                    activeKey={activeTab}
                    onChange={(key) => confirmLeaveUnsaved(() => navigate(`/projects/${pid}/${key}`))}
                    items={tabItems}
                    tabBarExtraContent={{ right: (
                        <span className="inline-flex items-center pr-1">
                            <CopilotToggle />
                        </span>
                    ) }}
                    className="flex-1 px-4 pb-2 overflow-auto builder-tabs"
                    destroyOnHidden={false}
                />
            </Suspense>
        </div>
    );
};

export default BuilderPage;
