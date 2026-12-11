/**
 * 后端 `*_at` 时间戳是 UTC-naive（Python `datetime.utcnow()`，序列化成
 * `2026-12-11T03:48:17` 这种没有时区后缀的串）。直接 `new Date(str)` 会被当成本地时间，
 * 于是"完成时间"比本地钟慢 8 小时——这里统一补一个 Z 再交给浏览器换算。
 */
export const serverTime = (value: string): number => {
    const hasZone = /(?:Z|[+-]\d{2}:?\d{2})$/.test(value);
    return new Date(hasZone ? value : `${value}Z`).getTime();
};

/** `2026/12/11 11:48:17`（本地时区）；空值给「—」 */
export const fmtServerTime = (value?: string | null): string =>
    value ? new Date(serverTime(value)).toLocaleString('zh-CN') : '—';

/** 两个时间戳之间的「2 分 57 秒」，end 为空时算到此刻 */
export const fmtDuration = (start?: string | null, end?: string | null): string => {
    if (!start) return '—';
    const from = serverTime(start);
    const to = end ? serverTime(end) : Date.now();
    const seconds = Math.max(0, Math.round((to - from) / 1000));
    if (seconds < 60) return `${seconds} 秒`;
    const minutes = Math.floor(seconds / 60);
    const rest = seconds % 60;
    return rest ? `${minutes} 分 ${rest} 秒` : `${minutes} 分`;
};
