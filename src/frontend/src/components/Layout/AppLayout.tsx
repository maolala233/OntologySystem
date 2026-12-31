import React, { useState, useEffect } from 'react';
import { Layout, Menu } from 'antd';
import { useNavigate, useLocation, Outlet } from 'react-router-dom';
import {
    HomeOutlined,
    UserOutlined,
    BookOutlined,

    DatabaseOutlined,
    SettingOutlined,
    CloudServerOutlined,
    InfoCircleOutlined,
    ApiOutlined,
    ClusterOutlined,
    FileImageOutlined,
    FileTextOutlined,
    ToolOutlined,
    QuestionCircleOutlined,
    TeamOutlined,
    EyeOutlined,
    RobotOutlined,
    SafetyOutlined,
} from '@ant-design/icons';
import { useAuthStore, readCachedUser } from '../../shared/auth/authStore';
import { confirmLeaveUnsaved } from '../../utils/unsavedGuard';
import CopilotWidget from '../Copilot/CopilotWidget';
import BrandMark from '../BrandMark';
import SiderArt from './SiderArt';
import { SiderCollapseContext } from './siderCollapse';

const { Sider, Content } = Layout;

const AppLayout: React.FC = () => {
    const navigate = useNavigate();
    const location = useLocation();

    // 子菜单收纳（R8）：进入子页自动展开其所在分组；用户可手动收起/展开（onOpenChange 受控）
    const parentOfPath: Record<string, string> = {
        '/qa': 'tools', '/tools/ops-qa': 'tools', '/tools/reports': 'tools', '/tools/ppt': 'tools', '/tools/mcp': 'tools',
        '/domain-management': 'system-config',
        '/admin/users': 'system-config', '/admin/modules': 'system-config',
        '/admin/model-configs': 'system-config', '/admin/env-configs': 'system-config',
    };
    const [openMenus, setOpenMenus] = useState<string[]>(() => {
        const parent = parentOfPath[location.pathname];
        return parent ? [parent] : [];
    });
    useEffect(() => {
        const parent = parentOfPath[location.pathname];
        // 手风琴：进入子页只展开其所在分组，其他分组一并收起
        if (parent) setOpenMenus([parent]);
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [location.pathname]);
    const [collapsed, setCollapsed] = useState(false);

    // 手风琴（2026-11-24）：侧栏二级菜单同一时间只允许一个展开。
    // antd 的 onOpenChange 回调的是「当前全部已展开 keys」，这里只认本次新展开的那一个：
    // 展开新分组时旧分组自动收起；手动收起当前分组则全部关闭。
    const handleOpenChange = (keys: string[]) => {
        const newlyOpened = keys.filter(k => !openMenus.includes(k));
        if (newlyOpened.length > 0) {
            setOpenMenus([newlyOpened[newlyOpened.length - 1]]);
            return;
        }
        setOpenMenus(keys);
    };
    const [isMobile, setIsMobile] = useState(false);

    // 响应式布局：检测屏幕宽度
    useEffect(() => {
        const checkMobile = () => {
            const mobile = window.innerWidth < 768;
            setIsMobile(mobile);
            if (mobile) {
                setCollapsed(true);
            }
        };

        checkMobile();
        window.addEventListener('resize', checkMobile);
        return () => window.removeEventListener('resize', checkMobile);
    }, []);

    // M1：用户与模块授权状态（authStore 为源，localStorage 兜底供旧组件读取）
    const { user: storeUser, modules, loaded, hydrate, clear: clearAuth } = useAuthStore();
    const cachedUser = readCachedUser(); // 脏数据返回 null，避免渲染期 JSON.parse 抛错
    const user = (storeUser || cachedUser || {}) as {
        id?: number;
        username: string;
        role?: 'admin' | 'user';
        display_name?: string | null;
        email?: string | null;
    };

    useEffect(() => {
        if (!loaded && localStorage.getItem('access_token')) {
            hydrate();
        }
    }, [loaded, hydrate]);

    // 菜单可见性：admin 全量；普通用户按授权矩阵；矩阵未加载完成前放行基础项（避免闪烁）
    const hasModule = (code: string) =>
        user.role === 'admin' ? true : modules.length > 0 ? modules.includes(code) : true;

    // M1：菜单按授权矩阵过滤（模块码见 docs/design/README §4.1）
    const menuItems = [
        {
            key: '/',
            icon: <HomeOutlined />,
            label: '工作台',
            module: 'dashboard',
        },
        {
            key: '/my-projects',
            icon: <UserOutlined />,
            label: '我的项目',
            module: 'projects',
        },
        {
            key: '/asset-center',
            icon: <DatabaseOutlined />,
            label: '资产中心',
            module: 'asset_center',
        },
    ].filter((item) => hasModule(item.module));

    // R8 工具分组（可折叠子菜单）：本体问答（qa）/ 报告生成（report，独立模块码）/ MCP 服务（mcp）
    const toolChildren = [
        ...(hasModule('qa') ? [
            { key: '/qa', icon: <BookOutlined />, label: '本体问答' },
            { key: '/tools/ops-qa', icon: <BookOutlined />, label: '科运问答' },
        ] : []),
        ...(hasModule('report') ? [
            { key: '/tools/reports', icon: <FileTextOutlined />, label: '报告生成' },
        ] : []),
        ...(hasModule('ppt') ? [
            { key: '/tools/ppt', icon: <FileImageOutlined />, label: 'PPT生成' },
        ] : []),
        ...(hasModule('mcp') ? [
            { key: '/tools/mcp', icon: <ApiOutlined />, label: 'MCP 服务' },
        ] : []),
    ];
    const toolsMenu = toolChildren.length > 0 ? [{
        key: 'tools',
        icon: <ToolOutlined />,
        label: '工具',
        children: toolChildren,
    }] : [];

    // 管理员专属菜单（03 §3–4）：收纳进「系统配置」子菜单（抽屉式，进入子页自动展开所在组）
    const adminMenuItems = [];

    if (user.role === 'admin') {
        adminMenuItems.push({
            key: 'system-config',
            icon: <SettingOutlined />,
            label: '系统配置',
            children: [
                { key: '/domain-management', icon: <ClusterOutlined />, label: '知识域管理' },
                { key: '/admin/users', icon: <TeamOutlined />, label: '用户管理' },
                { key: '/admin/modules', icon: <SafetyOutlined />, label: '模块授权' },
                { key: '/admin/model-configs', icon: <RobotOutlined />, label: '模型配置' },
                { key: '/admin/env-configs', icon: <CloudServerOutlined />, label: '环境配置' },
            ],
        });
    }
    
    // 合并菜单项
    const allMenuItems = [...menuItems, ...toolsMenu, ...adminMenuItems];

    // 菜单选中态：板块下的子页面仍归属到板块本身——
    // 项目概览/构建/文档/图谱等 /projects/:id/* 页面继续高亮「我的项目」，
    // 否则进入项目后左侧菜单失去高亮（2026-11-11 实测）；
    // 资产中心的图谱详情 /asset-center/:id 同理继续高亮「资产中心」（2026-11-25）
    const selectedMenuKey = (() => {
        const path = location.pathname;
        if (path === '/my-projects' || path === '/skeletons'
            || path.startsWith('/projects/') || path.startsWith('/ontology-builder/')) {
            return '/my-projects';
        }
        if (path === '/asset-center' || path.startsWith('/asset-center/')) return '/asset-center';
        return path;
    })();

    return (
        <SiderCollapseContext.Provider value={{ collapsed, toggle: () => setCollapsed(c => !c) }}>
        <Layout className="h-screen overflow-hidden app-shell-bg">
            {/* 浅色侧边栏（2026-11-13）：与顶栏同为白色，连成一个完整外壳；
                深色只留给工作台 Hero，避免框架层出现大面积深色块。
                2026-11-11：关掉 Sider 底部自带的折叠箭头（trigger=null），
                改由顶栏左侧的 SiderToggle 控制折叠 */}
            <Sider
                collapsible
                collapsed={collapsed}
                onCollapse={setCollapsed}
                trigger={null}
                theme="light"
                width={240}
                className="app-sider sticky top-0 h-screen flex flex-col"
                style={{
                    position: 'sticky',
                    top: 0,
                    height: '100vh',
                    // 全透明外壳：侧栏直接透出全屏背景图，不再叠白纱/模糊
                    background: 'transparent',
                    // 用 box-shadow 画 1px 分隔线：不占宽度，折叠动画时不会抖动
                    boxShadow: '1px 0 0 rgba(228, 235, 247, 0.9), 8px 0 30px -24px rgba(15, 23, 42, 0.25)',
                    zIndex: 10,
                }}
            >
                {/* Logo 区域：标题随侧栏宽度一起「展开/收起」（max-width 过渡），
                    不能按 collapsed 直接显隐——展开动画途中侧栏还窄，文字会先折成两行再变一行 */}
                <div className="h-14 flex items-center justify-center border-b border-[#DEE6F4] overflow-hidden">
                    <div className="flex items-center min-w-0">
                        <div className="w-8 h-8 shrink-0 rounded-lg flex items-center justify-center"
                             style={{ background: 'linear-gradient(135deg, #5B8DEF, #8B5CF6)' }}>
                            <BrandMark size={19} strokeWidth={4} />
                        </div>
                        <span
                            className={`text-[#0F172A] font-semibold text-lg whitespace-nowrap overflow-hidden transition-all duration-200 ease-out ${
                                collapsed ? 'max-w-0 opacity-0 ml-0' : 'max-w-[6rem] opacity-100 ml-2'
                            }`}
                        >
                            本体平台
                        </span>
                    </div>
                </div>

                {/* 导航菜单 */}
                <div className="sidebar-scroll relative z-10 pt-2 pb-2" style={{ flex: 1, overflowY: 'auto', overflowX: 'hidden' }}>
                    <Menu
                        theme="light"
                        mode="inline"
                        selectedKeys={[selectedMenuKey]}
                        openKeys={openMenus}
                        onOpenChange={keys => handleOpenChange(keys as string[])}
                        items={allMenuItems}
                        onClick={({ key }) => {
                            // 资产中心是「一条路由 + 页内两级视图」（2026-11-25）：
                            // 已经在资产中心页面（知识域总览 / 某域列表 / 图谱详情）时，
                            // 再点侧栏要回到一级总览。同路径导航只会换 state，
                            // 由 AssetCenterPage 监听 resetOverview 复位视图；
                            // 图谱详情（/asset-center/:id）也走这里，避免被来源知识域带回二级
                            if (key === '/asset-center' && location.pathname.startsWith('/asset-center')) {
                                confirmLeaveUnsaved(() => navigate('/asset-center', {
                                    replace: true,
                                    state: { resetOverview: Date.now() },
                                }));
                                return;
                            }
                            if (key === location.pathname) return;
                            confirmLeaveUnsaved(() => navigate(key));
                        }}
                        className="border-r-0"
                    />
                </div>

                {/* 侧栏底部科技插画（2026-11-19）：绝对定位，不占布局高度，菜单区占满整列；
                    菜单内容变长时直接压在插画上层（菜单 z-10 / 插画 z-0）。
                    pointer-events-none 保证不吃点击；只放图形、不配文案，折叠态是同一幅插画的缩小版（64px） */}
                <div
                    className={`pointer-events-none absolute inset-x-0 bottom-0 z-0 flex justify-center ${
                        collapsed ? 'px-2 pb-4' : 'px-4 pb-5'
                    }`}
                    aria-hidden
                >
                    <SiderArt compact={collapsed} />
                </div>

            </Sider>


            {/* 主内容区 */}
            <Layout>
                <Content className="app-canvas h-screen overflow-hidden">
                    <Outlet />
                </Content>
            </Layout>

            {/* O5-F12：Copilot 小窗始终挂载保持单例（会话状态不随路由丢）；
                可见范围（仅构建器五 Tab）由组件内部按路由门控 */}
            <CopilotWidget />
        </Layout>
        </SiderCollapseContext.Provider>
    );
};

export default AppLayout;