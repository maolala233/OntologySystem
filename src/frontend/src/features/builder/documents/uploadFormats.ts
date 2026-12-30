// 创建项目、文档上传和详情板块共用。
export const UPLOAD_EXTS = [
    'doc', 'docx', 'xls', 'xlsx', 'csv', 'ppt', 'pptx', 'pdf',
];
export const UPLOAD_ACCEPT = UPLOAD_EXTS.map((e) => `.${e}`).join(',');

/** 面向用户的格式名（弹窗 / 详情板块统一这一句，不再各处手写扩展名串） */
export const UPLOAD_TYPE_LABEL = 'Word / Excel / CSV / PPT / PDF';

/** 单文件大小上限（MB）——前端校验；后端另有独立上限 */
export const MAX_UPLOAD_MB = 25;
/** 提示文案中的上限描述 */
export const MAX_UPLOAD_LABEL = `${MAX_UPLOAD_MB}MB`;
/** 单文件字节上限 */
export const MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024;
