import { useState } from 'react';
import { Button, Modal } from 'antd';
import ReactMarkdown from 'react-markdown';
import { pipelineApi } from '../api/pipeline';
import { notifyError } from '../shared/feedback';

export default function BuildReportButton({ pid }: { pid: number }) {
    const [loading, setLoading] = useState(false);
    const [report, setReport] = useState<string>();
    async function open() {
        setLoading(true);
        try {
            const data = await pipelineApi.report(pid);
            setReport(data.markdown || '暂无报告，自动构建完成后可在此查看。');
        } catch (error) {
            notifyError(error, '读取构建报告失败');
        } finally {
            setLoading(false);
        }
    }
    return <>
        <Button className="ov-head-btn" loading={loading} onClick={open}>构建报告</Button>
        <Modal title="最近一次构建报告" width={780} open={report !== undefined}
            footer={null} onCancel={() => setReport(undefined)}>
            <div className="max-h-[68vh] overflow-auto break-words leading-7 [&_h2]:mt-4 [&_h2]:font-semibold [&_li]:ml-4">
                <ReactMarkdown disallowedElements={['img', 'a']} unwrapDisallowed>{report}</ReactMarkdown>
            </div>
        </Modal>
    </>;
}
