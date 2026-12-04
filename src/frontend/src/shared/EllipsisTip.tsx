import React, { useRef, useState } from 'react';
import { Tooltip } from 'antd';

/**
 * 单行截断文本 + 自定义悬浮提示：antd 列自带 ellipsis 的 title 是浏览器原生提示
 * （不可控样式、短文本也弹）。只有真正溢出时才弹全文，短文本保持安静。
 * 项目名称/简介、骨架名称/说明统一用它。
 */
const EllipsisTip: React.FC<{
    text?: string | null;
    fallback?: string;
    className?: string;
    placement?: 'topLeft' | 'top' | 'topRight';
    onClick?: React.MouseEventHandler<HTMLSpanElement>;
}> = ({ text, fallback = '—', className, placement = 'top', onClick }) => {
    const ref = useRef<HTMLSpanElement>(null);
    const [hovered, setHovered] = useState(false);
    const [overflow, setOverflow] = useState(false);
    if (!text) return <span className={className}>{fallback}</span>;
    return (
        <Tooltip title={text} placement={placement}
                 open={hovered && overflow}>
            <span
                ref={ref}
                className={`block truncate ${className || ''}`}
                onClick={onClick}
                onMouseEnter={() => {
                    const el = ref.current;
                    setOverflow(!!el && el.scrollWidth > el.clientWidth + 1);
                    setHovered(true);
                }}
                onMouseLeave={() => setHovered(false)}
            >
                {text}
            </span>
        </Tooltip>
    );
};

export default EllipsisTip;
