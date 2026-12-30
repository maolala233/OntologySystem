import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
    Alert,
    Button,
    Card,
    Descriptions,
    Empty,
    Form,
    Input,
    InputNumber,
    Modal,
    Radio,
    Result,
    Select,
    Space,
    Statistic,
    Tag,
    Typography,
    Upload,
    message,
} from 'antd';
import {
    ApiOutlined,
    CheckCircleFilled,
    CloseCircleFilled,
    DatabaseOutlined,
    FileZipOutlined,
    InboxOutlined,
    LoadingOutlined,
} from '@ant-design/icons';
import { useNavigate } from 'react-router-dom';
import { projectsApi } from '../../api/projects';
import dataOntologyApi, {
    type CompileRun,
    type StructuredStatus,
    type Term,
} from '../../api/dataOntology';
import StageProgress, { STAGE_LABELS, stageStateTag } from './StageProgress';
import { fmtServerTime, serverTime } from './time';

type Phase = 'config' | 'running' | 'done' | 'error';

interface Props {
    open: boolean;
    onClose: () => void;
    /** 上层「新建项目」弹窗里已经填过的项目名/描述 */
    seed?: { name?: string; description?: string };
    /** 构建结束后刷新外层项目列表 */
    onFinished?: () => void;
}

const MAX_UPLOAD_BYTES = 1024 * 1024 * 1024;

const fileHint = (file: File) => {
    const ext = file.name.split('.').pop()?.toLowerCase() || '';
    if (['sqlite', 'db', 'sqlite3'].includes(ext)) return 'SQLite 库，直接复用其表结构与数据';
    if (['csv', 'xlsx', 'xls'].includes(ext)) return '表格文件，自动建表后建模';
    return '不支持的文件类型';
};

const StructuredBuildModal: React.FC<Props> = ({ open, onClose, seed, onFinished }) => {
    const navigate = useNavigate();
    const [form] = Form.useForm();
    const [phase, setPhase] = useState<Phase>('config');
    const [sourceKind, setSourceKind] = useState<'file' | 'db'>('file');
    const [dbDialect, setDbDialect] = useState<'mysql' | 'postgres'>('postgres');
    const [file, setFile] = useState<File | null>(null);
    const [submitting, setSubmitting] = useState(false);
    const [projectId, setProjectId] = useState<number | null>(null);
    const [sourceId, setSourceId] = useState<number | null>(null);
    const [runId, setRunId] = useState<number | null>(null);
    const [run, setRun] = useState<CompileRun | null>(null);
    const [status, setStatus] = useState<StructuredStatus | null>(null);
    const [terms, setTerms] = useState<Term[]>([]);
    const [errorText, setErrorText] = useState<string>('');

    const startedAtRef = useRef<number>(0);

    const pollRef = useRef<number | null>(null);

    const reset = useCallback(() => {
        setPhase('config');
        setFile(null);
        setSourceKind('file');
        setDbDialect('postgres');
        setProjectId(null);
        setSourceId(null);
        setRunId(null);
        setRun(null);
        setStatus(null);
        setTerms([]);
        setErrorText('');
        setSubmitting(false);
        form.resetFields();
    }, [form]);

    const stopTimers = useCallback(() => {
        if (pollRef.current !== null) {
            window.clearInterval(pollRef.current);
            pollRef.current = null;
        }
    }, []);

    useEffect(() => () => stopTimers(), [stopTimers]);

    // 打开时用上层已填的项目名/描述做初始值（用户仍可改）
    useEffect(() => {
        if (!open || phase !== 'config') return;
        form.setFieldsValue({
            project_name:
                seed?.name || `结构化数据本体 ${new Date().toLocaleDateString('zh-CN')}`,
            description: seed?.description || '',
        });
    }, [form, open, phase, seed]);

    const handleClose = useCallback(() => {
        stopTimers();
        if (phase === 'done') onFinished?.();
        reset();
        onClose();
        // 构建中途关闭视图不取消后台任务：重新进入项目页仍可看到最新一次构建
    }, [onFinished, onClose, phase, reset, stopTimers]);

    const startBuild = useCallback(async () => {
        let values: any;
        try {
            values = await form.validateFields();
        } catch {
            return;
        }
        if (sourceKind === 'file' && !file) {
            message.warning('请选择要接入的表格文件或 SQLite 库');
            return;
        }
        setSubmitting(true);
        try {
            const project = await projectsApi.createProject({
                name: values.project_name,
                description: values.description || '由外部结构化数据源构建的数据本体',
            });
            setProjectId(project.id);
            let source: { id: number; tables?: number };
            if (sourceKind === 'file' && file) {
                source = await dataOntologyApi.uploadSource(project.id, file);
            } else {
                source = await dataOntologyApi.createDbSource(project.id, {
                    name: values.source_name || values.database,
                    dialect: dbDialect,
                    host: values.host,
                    port: Number(values.port),
                    user: values.user,
                    password: values.password || '',
                    database: values.database,
                    ...(dbDialect === 'postgres' && values.schema
                        ? { schema: values.schema }
                        : {}),
                });
            }
            setSourceId(source.id);
            const started = await dataOntologyApi.compileSourceAsync(source.id, true);
            setRunId(started.run_id);
            setPhase('running');
            startedAtRef.current = Date.now();
        } catch (error: any) {
            const detail =
                error?.response?.data?.detail ||
                error?.response?.data?.error?.message ||
                error?.message ||
                '构建发起失败';
            message.error(String(detail));
            setSubmitting(false);
        }
    }, [dbDialect, file, form, sourceKind]);

    // 轮询编译进度
    useEffect(() => {
        if (phase !== 'running' || runId == null) return;
        let cancelled = false;
        const tick = async () => {
            try {
                const current = await dataOntologyApi.getRun(runId);
                if (cancelled) return;
                setRun(current);
                if (current.status === 'completed') {
                    stopTimers();
                    setPhase('done');
                    setSubmitting(false);
                    if (projectId != null) {
                        try {
                            const [st, termList] = await Promise.all([
                                dataOntologyApi.getStatus(projectId),
                                dataOntologyApi.listTerms(projectId, current.source_id),
                            ]);
                            if (!cancelled) {
                                setStatus(st);
                                setTerms(termList);
                            }
                        } catch {
                            /* 汇总信息失败不影响"构建完成"结论 */
                        }
                    }
                } else if (current.status === 'failed') {
                    stopTimers();
                    setErrorText(current.error || '构建失败');
                    setPhase('error');
                }
            } catch (error: any) {
                if (cancelled) return;
                setErrorText(
                    error?.response?.data?.detail || error?.message || '获取构建进度失败',
                );
            }
        };
        void tick();
        pollRef.current = window.setInterval(() => void tick(), 2500);
        return () => {
            cancelled = true;
            if (pollRef.current !== null) {
                window.clearInterval(pollRef.current);
                pollRef.current = null;
            }
        };
    }, [phase, projectId, runId, stopTimers]);

    const summary = (run?.stats || {}) as Record<string, any>;

    const goGraph = () => {
        if (projectId == null) return;
        onFinished?.();
        // 独立页 /data-ontology 已下线（2026-12-11）：图谱走项目的结果页，术语/属性在项目详情里看
        navigate(`/projects/${projectId}/result?tab=graph`);
        reset();
        onClose();
    };
    const goTerms = () => {
        if (projectId == null) return;
        onFinished?.();
        navigate(`/projects/${projectId}`);
        reset();
        onClose();
    };
    const goQa = () => {
        if (projectId == null) return;
        onFinished?.();
        navigate(`/qa?projectId=${projectId}`);
        reset();
        onClose();
    };

    const footer =
        phase === 'config' ? (
            <Space className="w-full justify-end">
                <Button onClick={handleClose}>取消</Button>
                <Button type="primary" loading={submitting} icon={<ApiOutlined />} onClick={() => void startBuild()}>
                    开始构建
                </Button>
            </Space>
        ) : phase === 'running' ? (
            <Space className="w-full justify-end">
                <Button onClick={handleClose}>后台运行，稍后查看</Button>
            </Space>
        ) : phase === 'done' ? (
            <Space className="w-full justify-end" wrap>
                <Button onClick={handleClose}>完成</Button>
                <Button onClick={goQa}>去问答</Button>
                <Button onClick={goTerms}>查看本体</Button>
                <Button type="primary" onClick={goGraph}>查看图谱</Button>
            </Space>
        ) : (
            <Space className="w-full justify-end">
                <Button onClick={handleClose}>关闭</Button>
            </Space>
        );

    return (
        <Modal
            title={phase === 'config' ? '接入外部结构化数据源' : '结构化数据本体构建'}
            open={open}
            onCancel={handleClose}
            footer={footer}
            width={phase === 'config' ? 620 : 960}
            maskClosable={false}
            destroyOnHidden
            className="mp-modal"
        >
            {phase === 'config' && (
                <Form
                    form={form}
                    layout="vertical"
                    initialValues={{
                        project_name:
                            seed?.name || `结构化数据本体 ${new Date().toLocaleDateString('zh-CN')}`,
                        description: seed?.description || '',
                        port: 5432,
                    }}
                >
                    <Form.Item
                        name="project_name"
                        label="项目名称"
                        rules={[{ required: true, message: '请输入项目名称' }]}
                    >
                        <Input placeholder="例如：WWI 经营分析本体" />
                    </Form.Item>
                    <Form.Item name="description" label="项目描述">
                        <Input.TextArea rows={2} placeholder="这个本体用来回答哪类业务问题（可选）" />
                    </Form.Item>

                    <Form.Item label="数据源类型">
                        <Radio.Group
                            value={sourceKind}
                            onChange={(e) => setSourceKind(e.target.value)}
                            optionType="button"
                            buttonStyle="solid"
                        >
                            <Radio.Button value="file">
                                <InboxOutlined /> 表格文件 / SQLite
                            </Radio.Button>
                            <Radio.Button value="db">
                                <DatabaseOutlined /> 数据库（MySQL / PostgreSQL）
                            </Radio.Button>
                        </Radio.Group>
                    </Form.Item>

                    {sourceKind === 'file' ? (
                        <Form.Item label="选择文件" required extra="支持 CSV / XLSX / SQLite（.sqlite/.db），单文件 ≤ 1GB；CSV 会按列类型自动建表">
                            <Upload.Dragger
                                maxCount={1}
                                accept=".csv,.xlsx,.xls,.sqlite,.db,.sqlite3"
                                fileList={file ? [{ uid: '1', name: file.name, size: file.size } as any] : []}
                                beforeUpload={(f) => {
                                    const ext = f.name.split('.').pop()?.toLowerCase() || '';
                                    if (!['csv', 'xlsx', 'xls', 'sqlite', 'db', 'sqlite3'].includes(ext)) {
                                        message.warning(`不支持 .${ext} 文件`);
                                        return Upload.LIST_IGNORE;
                                    }
                                    if (f.size > MAX_UPLOAD_BYTES) {
                                        message.warning('文件超过 1GB 上限');
                                        return Upload.LIST_IGNORE;
                                    }
                                    setFile(f);
                                    return false;
                                }}
                                onRemove={() => {
                                    setFile(null);
                                    return true;
                                }}
                            >
                                <p className="ant-upload-drag-icon"><InboxOutlined /></p>
                                <p className="ant-upload-text">点击或拖拽文件到此处</p>
                                <p className="ant-upload-hint">
                                    {file ? fileHint(file) : 'SQLite 库会直接复用表结构与数据；CSV/Excel 会先建表再建模'}
                                </p>
                            </Upload.Dragger>
                        </Form.Item>
                    ) : (
                        <>
                            <Form.Item label="数据库类型">
                                <Radio.Group
                                    value={dbDialect}
                                    onChange={(e) => {
                                        setDbDialect(e.target.value);
                                        form.setFieldsValue({
                                            port: e.target.value === 'mysql' ? 3306 : 5432,
                                        });
                                    }}
                                    optionType="button"
                                >
                                    <Radio.Button value="postgres">PostgreSQL</Radio.Button>
                                    <Radio.Button value="mysql">MySQL</Radio.Button>
                                </Radio.Group>
                            </Form.Item>
                            <Space.Compact className="w-full">
                                <Form.Item
                                    name="host"
                                    label="主机"
                                    rules={[{ required: true, message: '请输入主机' }]}
                                    style={{ flex: 3 }}
                                >
                                    <Input placeholder="127.0.0.1" />
                                </Form.Item>
                                <Form.Item
                                    name="port"
                                    label="端口"
                                    rules={[{ required: true, message: '请输入端口' }]}
                                    style={{ flex: 1, marginLeft: 8 }}
                                >
                                    <InputNumber min={1} max={65535} style={{ width: '100%' }} />
                                </Form.Item>
                            </Space.Compact>
                            <Space.Compact className="w-full">
                                <Form.Item
                                    name="user"
                                    label="用户"
                                    rules={[{ required: true, message: '请输入用户名' }]}
                                    style={{ flex: 1 }}
                                >
                                    <Input placeholder={dbDialect === 'postgres' ? 'postgres' : 'root'} />
                                </Form.Item>
                                <Form.Item name="password" label="密码" style={{ flex: 1, marginLeft: 8 }}>
                                    <Input.Password placeholder="只读账号密码" />
                                </Form.Item>
                            </Space.Compact>
                            <Space.Compact className="w-full">
                                <Form.Item
                                    name="database"
                                    label="数据库"
                                    rules={[{ required: true, message: '请输入数据库名' }]}
                                    style={{ flex: 1 }}
                                >
                                    <Input placeholder="wideworldimporters" />
                                </Form.Item>
                                {dbDialect === 'postgres' && (
                                    <Form.Item name="schema" label="Schema（可选）" style={{ flex: 1, marginLeft: 8 }}>
                                        <Input placeholder="public / sales" />
                                    </Form.Item>
                                )}
                            </Space.Compact>
                            <Form.Item name="source_name" label="数据源显示名（可选）">
                                <Input placeholder="默认用数据库名" />
                            </Form.Item>
                            <Alert
                                type="info"
                                showIcon
                                message="只读连接"
                                description="平台只做 SELECT 查询与元数据读取；PostgreSQL 连接会强制 default_transaction_read_only。"
                            />
                        </>
                    )}
                    <Alert
                        style={{ marginTop: 12 }}
                        type="warning"
                        showIcon
                        message="构建会调用大模型"
                        description="表越多耗时越长（每张表一次术语抽取，通常 1–15 分钟）。构建过程可随时关闭窗口，后台继续执行。"
                    />
                </Form>
            )}

            {(phase === 'running' || phase === 'done') && (
                <div>
                    <StageProgress
                        stages={run?.stages}
                        finished={phase === 'done'}
                        error={run?.status === 'failed' ? run?.error : null}
                        /* 组件自己按开始时刻计时（运行中每秒走动），不必再在外面另写一行「已用时」。
                           重开窗口时本地 ref 可能是 0，退回到后端运行的 started_at */
                        startedAtMs={run?.started_at
                            ? serverTime(run.started_at)
                            : (startedAtRef.current || undefined)}
                        finishedAtMs={phase === 'done'
                            ? (run?.finished_at ? serverTime(run.finished_at) : Date.now())
                            : undefined}
                    />
                    {phase === 'done' && (
                        <Card
                            size="small"
                            style={{ marginTop: 12 }}
                            title="构建结果"
                            styles={{ body: { paddingTop: 4 } }}
                        >
                            <Space size={24} wrap>
                                <Statistic title="表" value={summary.tables ?? status?.sources?.[0]?.tables ?? 0} />
                                <Statistic title="业务术语" value={summary.terms ?? terms.length} />
                                <Statistic title="属性" value={summary.attributes ?? 0} />
                                <Statistic
                                    title="表间关系"
                                    value={summary.relationships ?? status?.sources?.[0]?.relationships ?? 0}
                                />
                                <Statistic
                                    title="业务指标"
                                    value={summary.metrics ?? status?.sources?.[0]?.metrics ?? 0}
                                />
                                <Statistic title="语义索引" value={summary.vectors ?? 0} />
                            </Space>
                            {terms.length > 0 && (
                                <div style={{ marginTop: 10 }}>
                                    <Typography.Text type="secondary">识别出的业务术语：</Typography.Text>
                                    <div style={{ marginTop: 6 }}>
                                        <Space wrap size={4}>
                                            {terms.slice(0, 16).map((t) => (
                                                <Tag key={t.id} color="geekblue">
                                                    {t.name}
                                                </Tag>
                                            ))}
                                            {terms.length > 16 && <Tag>…共 {terms.length} 个</Tag>}
                                        </Space>
                                    </div>
                                </div>
                            )}
                            {run && (
                                <Descriptions size="small" column={2} style={{ marginTop: 10 }}>
                                    <Descriptions.Item label="数据源">
                                        {status?.sources?.[0]?.name || '—'}
                                    </Descriptions.Item>
                                    <Descriptions.Item label="方言">
                                        {status?.sources?.[0]?.dialect || '—'}
                                    </Descriptions.Item>
                                    <Descriptions.Item label="构建任务">#{run.id}</Descriptions.Item>
                                    <Descriptions.Item label="完成时间">
                                        {fmtServerTime(run.finished_at)}
                                    </Descriptions.Item>
                                </Descriptions>
                            )}
                        </Card>
                    )}
                </div>
            )}

            {phase === 'error' && (
                <Result
                    status="error"
                    title="构建失败"
                    subTitle={errorText || '请检查数据源连接与模型配置后重试'}
                    extra={
                        <Space>
                            <Button onClick={handleClose}>关闭</Button>
                            {sourceId != null && (
                                <Button
                                    type="primary"
                                    onClick={async () => {
                                        if (runId == null) return;
                                        setErrorText('');
                                        setPhase('running');
                                        try {
                                            const started = await dataOntologyApi.compileSourceAsync(sourceId, true);
                                            setRunId(started.run_id);
                                            startedAtRef.current = Date.now();
                                        } catch (error: any) {
                                            setPhase('error');
                                            setErrorText(error?.message || '重新构建失败');
                                        }
                                    }}
                                >
                                    重新构建
                                </Button>
                            )}
                        </Space>
                    }
                >
                    {run?.stages?.length ? (
                        <Space direction="vertical" size={4} style={{ width: '100%', textAlign: 'left' }}>
                            {run.stages.map((s) => (
                                <div key={s.name}>
                                    {stageStateTag(s.state)} {STAGE_LABELS[s.name] || s.name}
                                </div>
                            ))}
                        </Space>
                    ) : (
                        <Empty description="没有阶段信息" />
                    )}
                </Result>
            )}
        </Modal>
    );
};

export default StructuredBuildModal;
