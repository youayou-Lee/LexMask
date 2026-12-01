// Copyright 2026 LexMask Contributors

import { authFetch, getCsrfToken } from '@/services/api-client';
import { t } from '@/i18n';
import { messageFromEnvelope } from '@/utils/localizeError';
import type { Decision, MappingItemDto } from './lib/agent-md-flow';

/** Issue#75 /agent-md 后端 HTTP 契约的前端 API client（fetch 走 authFetch 自动带 cookie+CSRF）。 */

/** 解析阶段的丢弃计数（Issue#212）：源为 MinerU v2 主表示，source 指明实际出稿来源。 */
export interface AgentMdDroppedBlocks {
  empty_table?: number;
  unhandled?: Record<string, number>;
  source?: string;
}

/** GET /agent-md/{id}/status 的返回体。 */
export interface AgentMdStatus {
  task_id: string;
  state: string;
  stage: string;
  pages_done: number;
  pages_total: number;
  message: string;
  warnings_count: number;
  /** 解析告警原文（后端截断前 20 条，Issue#212）。 */
  warnings?: string[];
  warnings_total?: number;
  dropped_blocks?: AgentMdDroppedBlocks;
  /** 选中表示的正文（text/table）字符数。 */
  chars?: number;
  /** Issue#375：本线真实引擎（skill|local）——引擎分支文案（还源/标识）据此渲染。 */
  engine?: string;
}

/** GET /agent-md/tasks 的任务索引行（Issue#282）。 */
export interface AgentMdTaskSummary {
  task_id: string;
  filename: string;
  state: string;
  stage: string;
  message: string;
  pages_done: number;
  pages_total: number;
  output_file_id?: string | null;
  created_at: string;
  updated_at: string;
}

export interface AgentMdTaskCounts {
  active: number;
  awaiting_review: number;
}

export interface AgentMdTaskListResponse {
  items: AgentMdTaskSummary[];
  counts: AgentMdTaskCounts;
}

/** confirm 的可选参数：0 实体出稿需显式知情确认（Issue#212 安全闸）。 */
export interface ConfirmOptions {
  /** 映射表为空（一个敏感实体都没识别到）时，后端要求显式确认才出稿。 */
  acknowledgeZeroEntities?: boolean;
}

/** 上传进度回调载荷（loadedBytes/totalBytes 为 XHR 原始字节计数）。 */
export interface UploadProgress {
  loadedBytes: number;
  totalBytes: number;
  percent: number;
}

/** POST /agent-md/{id}/confirm 的返回体。 */
export interface ConfirmResult {
  output_file_id: string;
  downloads: { md: string; mapping: string; retained: string };
}

/** GET /agent-md/{id}/restore 的返回体（Issue#375 产品内一键还原）。 */
export interface RestoreResultDto {
  file_id: string;
  /** 引擎数据位：skill=全可逆；local=仅化名可逆（承诺文案按引擎分支，前端子任务落）。 */
  engine: string;
  spec_version: string;
  restored_md: string;
  restored_count: number;
  ambiguous: { key: string; candidates: string[]; reason?: string; occurrences?: number }[];
  unknown: string[];
  hits: Record<string, number>;
  parse_warnings: string[];
  /**
   * 星号 mask 替换值被字面还原的处数（冷评审披露面）：星号值是通用形态，若脱敏前
   * 文档中本就印有同形态打码串会被一并还原——>0 时须提示人工核对，不可默认逐字节=原文。
   */
  mask_restored_count?: number;
}

/**
 * 读取后端错误信封（AppError：{error_code, message, detail, request_id}）里的
 * 用户可读文案，取不到时回退 i18n key（key 由页面任务注册；缺 key 时 t() 原样返回 key）。
 * 与 playground 同款实现；#232 起统一走 messageFromEnvelope——已知码出本地化文案，
 * 未知码保持取第一个非空字符串字段的既有行为。
 */
async function responseErrorMessage(res: Response, fallbackKey: string): Promise<string> {
  try {
    const data = (await res.json()) as {
      error_code?: unknown;
      detail?: unknown;
      message?: unknown;
      error?: unknown;
    };
    return messageFromEnvelope(data, fallbackKey);
  } catch {
    // Keep the localized fallback when the response body is not JSON.
  }
  return t(fallbackKey);
}

async function readError(res: Response, fallbackKey: string): Promise<never> {
  throw new Error(await responseErrorMessage(res, fallbackKey));
}

/**
 * 解析非 2xx 响应体里的错误信封（AppError：{error_code, message, detail}）。
 * XHR 与 fetch 两条上传路径共用，保证 PDF_ENCRYPTED_NEEDS_PASSWORD / PDF_WRONG_PASSWORD 分支一致。
 */
export function parseUploadErrorEnvelope(
  bodyText: string,
): { code: string | null; message: string | null } {
  try {
    const data = JSON.parse(bodyText) as { error_code?: unknown; message?: unknown; detail?: unknown };
    const code = typeof data.error_code === 'string' && data.error_code ? data.error_code : null;
    const detail = data.message ?? data.detail;
    const message = typeof detail === 'string' && detail.trim() ? detail.trim() : null;
    return { code, message };
  } catch {
    return { code: null, message: null };
  }
}

/** 上传失败错误：携带后端 error_code（PDF_ENCRYPTED_NEEDS_PASSWORD 等）供调用方分支。 */
export class UploadError extends Error {
  code: string | null;
  constructor(message: string, code: string | null) {
    super(message);
    this.name = 'UploadError';
    this.code = code;
  }
}

/**
 * XHR 版上传：fetch 拿不到上传方向进度，196MB 大文件会全程黑盒，
 * 改用 XMLHttpRequest.upload.onprogress 上报真实字节进度（同源 cookie 自动携带）。
 */
export function uploadWithProgress(
  file: File,
  password: string | undefined,
  onProgress: (progress: UploadProgress) => void,
): Promise<{ task_id: string }> {
  return new Promise((resolve, reject) => {
    const fd = new FormData();
    fd.append('file', file);
    if (password) fd.append('password', password);

    const xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/v1/agent-md/upload');
    xhr.withCredentials = true;
    const csrfToken = getCsrfToken();
    if (csrfToken) xhr.setRequestHeader('X-CSRF-Token', csrfToken);

    xhr.upload.onprogress = (event) => {
      const totalBytes = event.total || file.size;
      const loadedBytes = event.loaded;
      const percent = totalBytes > 0 ? Math.min(100, Math.round((loadedBytes / totalBytes) * 100)) : 0;
      onProgress({ loadedBytes, totalBytes, percent });
    };

    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          resolve(JSON.parse(xhr.responseText) as { task_id: string });
        } catch {
          reject(new Error(t('agentMd.uploadFailed')));
        }
        return;
      }
      const { code, message } = parseUploadErrorEnvelope(xhr.responseText);
      reject(new UploadError(message || t('agentMd.uploadFailed'), code));
    };
    xhr.onerror = () => reject(new Error(t('agentMd.uploadFailed')));
    xhr.ontimeout = () => reject(new Error(t('agentMd.uploadFailed')));
    xhr.send(fd);
  });
}

export const agentMdApi = {
  async upload(file: File, password?: string): Promise<{ task_id: string }> {
    const fd = new FormData();
    fd.append('file', file);
    if (password) fd.append('password', password);
    const res = await authFetch('/api/v1/agent-md/upload', { method: 'POST', body: fd });
    if (!res.ok) await readError(res, 'agentMd.uploadFailed');
    return res.json();
  },

  /**
   * 复用 file_store 已上传文件建任务（playground 分流入口，免重复上传）。
   * 后端按 file_id 查 file_store 的 file_path，须为 UPLOAD_DIR 内存在的 PDF。
   */
  async startFromFileId(fileId: string, filename?: string): Promise<{ task_id: string }> {
    const fd = new FormData();
    fd.append('file_id', fileId);
    if (filename) fd.append('filename', filename);
    const res = await authFetch('/api/v1/agent-md/upload', { method: 'POST', body: fd });
    if (!res.ok) await readError(res, 'agentMd.uploadFailed');
    return res.json();
  },

  /** 当前用户的供料任务索引（进行中 / 待审阅，Issue#282）。 */
  async list(limit = 50): Promise<AgentMdTaskListResponse> {
    const res = await authFetch(`/api/v1/agent-md/tasks?limit=${limit}`);
    if (!res.ok) await readError(res, 'agentMd.listFailed');
    return res.json();
  },

  async status(taskId: string): Promise<AgentMdStatus> {
    const res = await authFetch(`/api/v1/agent-md/${taskId}/status`);
    if (!res.ok) await readError(res, 'agentMd.statusFailed');
    return res.json();
  },

  async mapping(taskId: string): Promise<{ items: MappingItemDto[] }> {
    const res = await authFetch(`/api/v1/agent-md/${taskId}/mapping`);
    if (!res.ok) await readError(res, 'agentMd.mappingFailed');
    return res.json();
  },

  async confirm(
    taskId: string,
    decisions: Decision[],
    options?: ConfirmOptions,
  ): Promise<ConfirmResult> {
    const body = {
      decisions,
      ...(options?.acknowledgeZeroEntities ? { acknowledge_zero_entities: true } : {}),
    };
    const res = await authFetch(`/api/v1/agent-md/${taskId}/confirm`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!res.ok) await readError(res, 'agentMd.confirmFailed');
    return res.json();
  },

  /** 产物下载地址（配合 downloadFile/authenticatedBlobUrl 携带凭据使用）。 */
  artifactUrl(taskId: string, kind: 'md' | 'mapping' | 'retained'): string {
    return `/api/v1/agent-md/${taskId}/artifacts/${kind}`;
  },

  /**
   * 产品内一键还原（Issue#375 §3 双入口之一）：服务端直取 file_store 的映射表与
   * 成品 md 完成还原，免上传；上传式还原页（skill 离线产物/外部映射）保留。
   */
  async restore(taskId: string): Promise<RestoreResultDto> {
    const res = await authFetch(`/api/v1/agent-md/${taskId}/restore`);
    if (!res.ok) await readError(res, 'agentMd.restoreFailed');
    return res.json();
  },
};
