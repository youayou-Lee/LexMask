// Copyright 2026 LexMask Contributors

import { get, post, put, del } from './api-client';
import type { BoundingBox } from '@/features/playground/types';
import type {
  BatchExportReport,
  BatchExportReportFile,
  BatchExportReportFileDeliveryStatus,
  BatchExportReportSummary,
  BatchExportReportSummaryDeliveryStatus,
  BatchExportReportVisualEvidence,
  BatchExportReportVisualReview,
  JobExportReportJob,
  JobExportReportRedactedZip,
} from '../types';

export type JobTypeApi =
  | 'text_batch'
  | 'image_batch'
  | 'smart_batch'
  | 'structured_batch'
  | 'agent_batch'
  | 'single';
export type JobStatusFilterApi =
  | 'active'
  | 'awaiting_review'
  | 'completed'
  | 'risk'
  | 'draft';

export type JobProgress = {
  total_items: number;
  pending: number;
  processing: number;
  queued: number;
  parsing: number;
  ner: number;
  vision: number;
  awaiting_review: number;
  review_approved: number;
  redacting: number;
  completed: number;
  failed: number;
  cancelled?: number;
};

export type JobItemRow = {
  id: string;
  job_id: string;
  file_id: string;
  sort_order: number;
  status: string;
  filename?: string;
  file_type?: string;
  has_output?: boolean;
  entity_count?: number;
  has_review_draft?: boolean;
  review_draft_updated_at?: string | null;
  progress_stage?: string | null;
  progress_current?: number;
  progress_total?: number;
  progress_message?: string | null;
  progress_updated_at?: string | null;
  error_message?: string | null;
  reviewed_at?: string | null;
  reviewer?: string | null;
  /**
   * Issue#257：页级视图入口（轻量 `?performance=false` 详情也带，无需拉全量 performance）。
   * `paged` 仅 pdf / pdf_scanned / image 为 true；`recognition_failed_pages` 是 #199 逐页失败账本。
   */
  paged?: boolean;
  page_count?: number;
  recognition_success_pages?: number;
  recognition_failed_pages?: number[];
  /**
   * Issue#194：原始 performance_json（getJob 默认 performance=true 时透出）。
   * 处理详情卡消费；轻量模式（performance:false）下为 null。
   */
  performance?: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
};

export type JobItemReviewDraft = {
  exists?: boolean;
  entities: Array<Record<string, unknown>>;
  bounding_boxes: Array<Record<string, unknown>>;
  updated_at?: string | null;
  degraded?: boolean;
  retry_after_ms?: number | null;
};

export type JobSummary = {
  id: string;
  job_type: JobTypeApi;
  title: string;
  status: string;
  skip_item_review: boolean;
  config: Record<string, unknown>;
  error_message?: string | null;
  created_at: string;
  updated_at: string;
  progress: JobProgress;

  nav_hints?: {
    item_count: number;
    first_awaiting_review_item_id?: string | null;
    wizard_furthest_step?: number | null;
    batch_step1_configured?: boolean | null;
    redacted_count?: number | null;
    awaiting_review_count?: number | null;
  };
};

export type JobDetail = JobSummary & { items: JobItemRow[] };

export type JobListStats = {
  total_jobs: number;
  draft_jobs: number;
  active_jobs: number;
  awaiting_review_jobs: number;
  completed_jobs: number;
  risk_jobs: number;
  total_items: number;
  active_items: number;
  awaiting_review_items: number;
  completed_items: number;
  risk_items: number;
};

export type DeleteJobResult = {
  id: string;
  deleted: boolean;
  deleted_item_count: number;
  detached_file_count: number;
};

const REVIEW_DRAFT_READ_TIMEOUT_MS = 5_000;
const FALLBACK_DATE = new Date(0).toISOString();

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function asRecord(value: unknown): Record<string, unknown> {
  return isRecord(value) ? value : {};
}

function asString(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

function asNullableString(value: unknown): string | null {
  return typeof value === 'string' || value === null ? value : null;
}

function asOptionalString(value: unknown): string | undefined {
  return typeof value === 'string' ? value : undefined;
}

function asNumber(value: unknown, fallback = 0): number {
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) return parsed;
  }
  return fallback;
}

function asBoolean(value: unknown, fallback = false): boolean {
  return typeof value === 'boolean' ? value : fallback;
}

function firstNumber(values: unknown[], fallback = 0): number {
  for (const value of values) {
    const parsed = asNumber(value, Number.NaN);
    if (Number.isFinite(parsed)) return parsed;
  }
  return fallback;
}

function firstString(values: unknown[], fallback = ''): string {
  for (const value of values) {
    if (typeof value === 'string' && value.trim() !== '') return value;
  }
  return fallback;
}

function nullableNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function nullableBoolean(value: unknown): boolean | null {
  return typeof value === 'boolean' ? value : null;
}

function asStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value
    .map((item) => (typeof item === 'string' ? item : null))
    .filter((item): item is string => item !== null);
}

function asNumberRecord(value: unknown): Record<string, number> {
  const record = asRecord(value);
  return Object.fromEntries(
    Object.entries(record)
      .map(([key, raw]) => [key, asNumber(raw, Number.NaN)] as const)
      .filter((entry): entry is readonly [string, number] => Number.isFinite(entry[1])),
  );
}

function asNullableNumber(value: unknown): number | null {
  const parsed = asNumber(value, Number.NaN);
  return Number.isFinite(parsed) ? parsed : null;
}

function normalizeJobType(raw: unknown): JobTypeApi {
  if (
    raw === 'text_batch' ||
    raw === 'image_batch' ||
    raw === 'smart_batch' ||
    raw === 'structured_batch' ||
    raw === 'agent_batch' ||
    raw === 'single'
  )
    return raw;
  if (raw === 'text') return 'text_batch';
  if (raw === 'image') return 'image_batch';
  if (raw === 'smart') return 'smart_batch';
  if (raw === 'structured') return 'structured_batch';
  if (raw === 'agent') return 'agent_batch';
  return 'text_batch';
}

function normalizeJobProgress(job: Record<string, unknown>): JobProgress {
  const progress = asRecord(job.progress);

  return {
    total_items: firstNumber([progress.total_items, job.item_count, job.total_items]),
    pending: firstNumber([progress.pending, job.pending_count]),
    processing: firstNumber([progress.processing, job.processing_count]),
    queued: firstNumber([progress.queued, job.queued_count]),
    parsing: firstNumber([progress.parsing, job.parsing_count]),
    ner: firstNumber([progress.ner, job.ner_count]),
    vision: firstNumber([progress.vision, job.vision_count]),
    awaiting_review: firstNumber([progress.awaiting_review, job.awaiting_review_count]),
    review_approved: firstNumber([progress.review_approved, job.review_approved_count]),
    redacting: firstNumber([progress.redacting, job.redacting_count]),
    completed: firstNumber([progress.completed, job.completed_count]),
    failed: firstNumber([progress.failed, job.failed_count]),
    cancelled: firstNumber([progress.cancelled, job.cancelled_count], 0),
  };
}

function normalizeNavHints(
  job: Record<string, unknown>,
  progress: JobProgress,
): JobSummary['nav_hints'] {
  const navHints = asRecord(job.nav_hints);

  return {
    item_count: firstNumber([navHints.item_count, job.item_count, progress.total_items]),
    first_awaiting_review_item_id: asNullableString(navHints.first_awaiting_review_item_id),
    wizard_furthest_step: nullableNumber(navHints.wizard_furthest_step),
    batch_step1_configured: nullableBoolean(navHints.batch_step1_configured),
    redacted_count: nullableNumber(navHints.redacted_count),
    awaiting_review_count:
      nullableNumber(navHints.awaiting_review_count) ?? progress.awaiting_review,
  };
}

function normalizeJobItemRow(rawItem: unknown): JobItemRow {
  const item = asRecord(rawItem);
  const createdAt = asString(item.created_at, FALLBACK_DATE);

  return {
    id: asString(item.id),
    job_id: asString(item.job_id),
    file_id: asString(item.file_id),
    sort_order: asNumber(item.sort_order),
    status: asString(item.status, 'pending'),
    filename: asOptionalString(item.filename),
    file_type: asOptionalString(item.file_type),
    has_output: asBoolean(item.has_output),
    entity_count: asNumber(item.entity_count),
    has_review_draft: asBoolean(item.has_review_draft),
    review_draft_updated_at: asNullableString(item.review_draft_updated_at),
    progress_stage: asNullableString(item.progress_stage),
    progress_current: asNumber(item.progress_current),
    progress_total: asNumber(item.progress_total),
    progress_message: asNullableString(item.progress_message),
    progress_updated_at: asNullableString(item.progress_updated_at),
    error_message: asNullableString(item.error_message),
    reviewed_at: asNullableString(item.reviewed_at),
    reviewer: asNullableString(item.reviewer),
    paged: item.paged === true,
    page_count: asNumber(item.page_count),
    recognition_success_pages:
      typeof item.recognition_success_pages === 'number' ? item.recognition_success_pages : undefined,
    recognition_failed_pages: Array.isArray(item.recognition_failed_pages)
      ? item.recognition_failed_pages.filter((value): value is number => typeof value === 'number')
      : [],
    performance: isRecord(item.performance) ? item.performance : null,
    created_at: createdAt,
    updated_at: asString(item.updated_at, createdAt),
  };
}

export function normalizeJobSummary(rawJob: unknown): JobSummary {
  const job = asRecord(rawJob);
  const progress = normalizeJobProgress(job);
  const createdAt = asString(job.created_at, FALLBACK_DATE);

  return {
    id: firstString([job.id, job.job_id]),
    job_type: normalizeJobType(job.job_type ?? job.type),
    title: firstString([job.title, job.name], 'Untitled job'),
    status: asString(job.status, 'draft'),
    skip_item_review: asBoolean(job.skip_item_review),
    config: asRecord(job.config),
    error_message: asNullableString(job.error_message),
    created_at: createdAt,
    updated_at: asString(job.updated_at, createdAt),
    progress,
    nav_hints: normalizeNavHints(job, progress),
  };
}

export function normalizeJobDetail(rawJob: unknown): JobDetail {
  const job = asRecord(rawJob);
  const items = Array.isArray(job.items) ? job.items.map(normalizeJobItemRow) : [];

  return {
    ...normalizeJobSummary(job),
    items,
  };
}

function normalizeExportReportJob(rawJob: unknown): JobExportReportJob | null {
  const job = asRecord(rawJob);
  const id = asString(job.id);
  if (!id) return null;

  return {
    id,
    job_type: asString(job.job_type),
    status: asString(job.status),
    skip_item_review: asBoolean(job.skip_item_review),
    config: asRecord(job.config),
  };
}

function normalizeExportReportVisualReview(rawReview: unknown): BatchExportReportVisualReview {
  const review = asRecord(rawReview);
  const byIssue = asNumberRecord(review.by_issue);
  const issueCount = asNumber(review.issue_count);
  const issuePages = asStringArray(review.issue_pages);
  const issueLabels = asStringArray(review.issue_labels);

  return {
    blocking: asBoolean(review.blocking),
    review_hint: asBoolean(review.review_hint, issueCount > 0),
    issue_count: issueCount,
    issue_pages: issuePages,
    issue_pages_count: asNumber(review.issue_pages_count, issuePages.length),
    issue_labels: issueLabels,
    by_issue: byIssue,
  };
}

function normalizeExportReportVisualEvidence(
  rawEvidence: unknown,
): BatchExportReportVisualEvidence | undefined {
  if (!isRecord(rawEvidence)) return undefined;
  return {
    total_boxes: asNumber(rawEvidence.total_boxes),
    selected_boxes: asNumber(rawEvidence.selected_boxes),
    visual_feature_model: asNumber(rawEvidence.visual_feature_model),
    local_fallback: asNumber(rawEvidence.local_fallback),
    ocr_has: asNumber(rawEvidence.ocr_has),
    table_structure: asNumber(rawEvidence.table_structure),
    fallback_detector: asNumber(rawEvidence.fallback_detector),
    source_counts: asNumberRecord(rawEvidence.source_counts),
    evidence_source_counts: asNumberRecord(rawEvidence.evidence_source_counts),
    source_detail_counts: asNumberRecord(rawEvidence.source_detail_counts),
    warnings_by_key: asNumberRecord(rawEvidence.warnings_by_key),
  };
}

function normalizeExportReportSummaryDeliveryStatus(
  rawSummary: Record<string, unknown>,
  selectedFiles: number,
  actionRequiredFiles: number,
): BatchExportReportSummaryDeliveryStatus {
  const rawStatus = asString(rawSummary.delivery_status);
  if (
    rawStatus === 'ready_for_delivery' ||
    rawStatus === 'action_required' ||
    rawStatus === 'no_selection'
  ) {
    return rawStatus;
  }
  if (selectedFiles === 0) return 'no_selection';
  if (asBoolean(rawSummary.ready_for_delivery, actionRequiredFiles === 0)) {
    return 'ready_for_delivery';
  }
  return 'action_required';
}

function normalizeExportReportFileDeliveryStatus(
  rawFile: Record<string, unknown>,
  selectedForExport: boolean,
): BatchExportReportFileDeliveryStatus {
  const rawStatus = asString(rawFile.delivery_status);
  if (
    rawStatus === 'ready_for_delivery' ||
    rawStatus === 'action_required' ||
    rawStatus === 'not_selected'
  ) {
    return rawStatus;
  }
  if (!selectedForExport) return 'not_selected';
  return asBoolean(rawFile.ready_for_delivery) ? 'ready_for_delivery' : 'action_required';
}

function normalizeExportReportSummary(rawSummary: unknown): BatchExportReportSummary {
  const summary = asRecord(rawSummary);
  const selectedFiles = asNumber(summary.selected_files);
  const actionRequiredFiles = asNumber(summary.action_required_files);
  const blockingFiles = asNumber(summary.blocking_files, actionRequiredFiles);
  const visualReviewIssueCount = asNumber(summary.visual_review_issue_count);
  const deliveryStatus = normalizeExportReportSummaryDeliveryStatus(
    summary,
    selectedFiles,
    actionRequiredFiles,
  );
  const actionRequired = deliveryStatus === 'action_required';

  return {
    total_files: asNumber(summary.total_files),
    selected_files: selectedFiles,
    redacted_selected_files: asNumber(summary.redacted_selected_files),
    unredacted_selected_files: asNumber(summary.unredacted_selected_files),
    review_confirmed_selected_files: asNumber(summary.review_confirmed_selected_files),
    failed_selected_files: asNumber(summary.failed_selected_files),
    detected_entities: asNumber(summary.detected_entities),
    redaction_coverage: asNumber(summary.redaction_coverage),
    delivery_status: deliveryStatus,
    action_required_files: actionRequiredFiles,
    action_required: actionRequired,
    blocking_files: blockingFiles,
    blocking: actionRequired,
    ready_for_delivery: deliveryStatus === 'ready_for_delivery',
    by_status: asNumberRecord(summary.by_status),
    zip_redacted_included_files: asNumber(summary.zip_redacted_included_files),
    zip_redacted_skipped_files: asNumber(summary.zip_redacted_skipped_files),
    visual_review_hint: asBoolean(summary.visual_review_hint, visualReviewIssueCount > 0),
    visual_review_issue_files: asNumber(summary.visual_review_issue_files),
    visual_review_issue_count: visualReviewIssueCount,
    visual_review_issue_pages_count: asNumber(summary.visual_review_issue_pages_count),
    visual_review_issue_labels: asStringArray(summary.visual_review_issue_labels),
    visual_review_by_issue: asNumberRecord(summary.visual_review_by_issue),
    visual_evidence: normalizeExportReportVisualEvidence(summary.visual_evidence),
  };
}

function normalizeExportReportFile(rawFile: unknown): BatchExportReportFile {
  const file = asRecord(rawFile);
  const visualReview = normalizeExportReportVisualReview(file.visual_review);
  const selectedForExport = asBoolean(file.selected_for_export);
  const deliveryStatus = normalizeExportReportFileDeliveryStatus(file, selectedForExport);
  const readyForDelivery = deliveryStatus === 'ready_for_delivery';
  const actionRequired = deliveryStatus !== 'ready_for_delivery';

  return {
    item_id: asString(file.item_id),
    file_id: asString(file.file_id),
    filename: asString(file.filename),
    file_type: asString(file.file_type),
    file_size: asNumber(file.file_size),
    status: asString(file.status, 'unknown'),
    has_output: asBoolean(file.has_output),
    review_confirmed: asBoolean(file.review_confirmed),
    entity_count: asNumber(file.entity_count),
    page_count: asNullableNumber(file.page_count),
    selected_for_export: selectedForExport,
    delivery_status: deliveryStatus,
    error: asNullableString(file.error),
    ready_for_delivery: readyForDelivery,
    action_required: actionRequired,
    blocking: actionRequired,
    blocking_reasons: asStringArray(file.blocking_reasons),
    redacted_export_skip_reason: asNullableString(file.redacted_export_skip_reason),
    visual_review_hint: asBoolean(file.visual_review_hint, visualReview.review_hint),
    visual_evidence: normalizeExportReportVisualEvidence(file.visual_evidence),
    visual_review: visualReview,
  };
}

function normalizeExportReportRedactedZip(rawZip: unknown): JobExportReportRedactedZip {
  const zip = asRecord(rawZip);
  const skipped = Array.isArray(zip.skipped)
    ? zip.skipped.map((item) => {
        const skippedItem = asRecord(item);
        return {
          file_id: asString(skippedItem.file_id),
          reason: asString(skippedItem.reason),
        };
      })
    : [];

  return {
    included_count: asNumber(zip.included_count),
    skipped_count: asNumber(zip.skipped_count, skipped.length),
    skipped,
  };
}

export function normalizeJobExportReport(rawReport: unknown): BatchExportReport {
  const report = asRecord(rawReport);
  const files = Array.isArray(report.files) ? report.files.map(normalizeExportReportFile) : [];

  return {
    generated_at: asString(report.generated_at, FALLBACK_DATE),
    job: normalizeExportReportJob(report.job),
    summary: normalizeExportReportSummary(report.summary),
    redacted_zip: normalizeExportReportRedactedZip(report.redacted_zip),
    files,
  };
}

export function createJob(body: {
  job_type: JobTypeApi;
  title?: string;
  config?: Record<string, unknown>;
  skip_item_review?: boolean;
}): Promise<JobSummary> {
  return post('/jobs', body).then(normalizeJobSummary);
}

export function updateJobDraft(
  jobId: string,
  body: { title?: string; config?: Record<string, unknown>; skip_item_review?: boolean },
): Promise<JobSummary> {
  return put(`/jobs/${encodeURIComponent(jobId)}`, body).then(normalizeJobSummary);
}

export async function listJobs(params: {
  job_type?: JobTypeApi;
  status?: JobStatusFilterApi;
  page?: number;
  page_size?: number;
}): Promise<{
  jobs: JobSummary[];
  total: number;
  page: number;
  page_size: number;
  stats: JobListStats;
}> {
  const response = asRecord(await get('/jobs', { params }));
  const jobs = Array.isArray(response.jobs) ? response.jobs.map(normalizeJobSummary) : [];
  const stats = asRecord(response.stats);

  return {
    jobs,
    total: asNumber(response.total, jobs.length),
    page: asNumber(response.page, params.page ?? 1),
    page_size: asNumber(response.page_size, params.page_size ?? jobs.length),
    stats: {
      total_jobs: asNumber(stats.total_jobs, asNumber(response.total, jobs.length)),
      draft_jobs: asNumber(stats.draft_jobs),
      active_jobs: asNumber(stats.active_jobs),
      awaiting_review_jobs: asNumber(stats.awaiting_review_jobs),
      completed_jobs: asNumber(stats.completed_jobs),
      risk_jobs: asNumber(stats.risk_jobs),
      total_items: asNumber(stats.total_items),
      active_items: asNumber(stats.active_items),
      awaiting_review_items: asNumber(stats.awaiting_review_items),
      completed_items: asNumber(stats.completed_items),
      risk_items: asNumber(stats.risk_items),
    },
  };
}

export function getJob(
  jobId: string,
  options?: { performance?: boolean },
): Promise<JobDetail> {
  // performance:false = 轻量模式。万级任务的全量详情（含每文件性能数据）
  // 可达 38MB；向导恢复与轮询只需要 items 的状态字段。
  const suffix = options?.performance === false ? '?performance=false' : '';
  return get(`/jobs/${encodeURIComponent(jobId)}${suffix}`).then(normalizeJobDetail);
}

export function getJobExportReport(
  jobId: string,
  fileIds: string[],
  summaryOnly = false,
): Promise<BatchExportReport> {
  const query = new URLSearchParams();
  fileIds.forEach((fileId) => query.append('file_ids', fileId));
  if (summaryOnly) query.append('summary_only', 'true');
  const suffix = query.toString();
  return get(`/jobs/${encodeURIComponent(jobId)}/export-report${suffix ? `?${suffix}` : ''}`).then(
    normalizeJobExportReport,
  );
}

export async function getJobsBatch(ids: string[]): Promise<{ jobs: JobDetail[] }> {
  const response = asRecord(await post('/jobs/batch-details', { ids }));
  const jobs = Array.isArray(response.jobs) ? response.jobs.map(normalizeJobDetail) : [];

  return { jobs };
}

export function submitJob(jobId: string): Promise<JobSummary> {
  return post(`/jobs/${encodeURIComponent(jobId)}/submit`).then(normalizeJobSummary);
}

export function cancelJob(jobId: string): Promise<JobSummary> {
  return post(`/jobs/${encodeURIComponent(jobId)}/cancel`).then(normalizeJobSummary);
}

export function requeueFailed(jobId: string): Promise<JobSummary> {
  return post(`/jobs/${encodeURIComponent(jobId)}/requeue-failed`).then(normalizeJobSummary);
}

export function deleteJob(jobId: string): Promise<DeleteJobResult> {
  return del<DeleteJobResult>(`/jobs/${encodeURIComponent(jobId)}`);
}

export function deleteJobItem(
  jobId: string,
  itemId: string,
): Promise<{ deleted: boolean; item_id: string; file_id: string | null }> {
  return del(`/jobs/${encodeURIComponent(jobId)}/items/${encodeURIComponent(itemId)}`);
}

export function getItemReviewDraft(jobId: string, itemId: string): Promise<JobItemReviewDraft> {
  return get<JobItemReviewDraft>(
    `/jobs/${encodeURIComponent(jobId)}/items/${encodeURIComponent(itemId)}/review-draft`,
    { timeout: REVIEW_DRAFT_READ_TIMEOUT_MS },
  );
}

/** 供料批量（Issue#196）：映射表决策（只送改动项，与单文件 buildDecisions 同构）。 */
export type AgentMdDecision = { id: string; action: 'keep' | 'exclude' | 'custom'; replacement?: string };

export type AgentMdMappingItem = {
  id: string;
  original_text: string;
  entity_type: string;
  replacement: string;
  excluded: boolean;
};

/** 供料批量：读 item 的映射表（后端已就地套用已保存的草稿决策）。 */
export function getAgentMdMapping(jobId: string, itemId: string): Promise<{ items: AgentMdMappingItem[] }> {
  return get<{ items: AgentMdMappingItem[] }>(
    `/jobs/${encodeURIComponent(jobId)}/items/${encodeURIComponent(itemId)}/agent-md-mapping`,
  );
}

/** GET /jobs/{id}/items/{id}/agent-md/run-events 的单条过程事件（后端白名单 8 字段位）。 */
export type AgentRunEvent = {
  ts?: string;
  task_id?: string;
  event: string;
  stage?: string;
  pages?: number;
  entries?: number;
  replacements?: number;
  suspects?: number;
  round?: number;
  ms?: number;
  code?: string;
};

/** run-events 响应的固定摘要（「账本 N 条 · 自检 N 轮 · 复核包已生成」数据源）。 */
export type AgentRunSummary = {
  pages: number | null;
  entries: number | null;
  replacements: number | null;
  rounds: number | null;
  review_pack: boolean;
  failed_code: string | null;
};

export type AgentRunEventsResponse = {
  task_id: string;
  engine: string | null;
  dropped: number;
  events: AgentRunEvent[];
  summary: AgentRunSummary;
};

function asInt(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) ? v : null;
}

/** 防御性归一：只放行白名单形状的事件行（多余键就地剥掉，不进时间线状态）。 */
function normalizeRunEventsResponse(raw: unknown): AgentRunEventsResponse {
  const r = (raw ?? {}) as Record<string, unknown>;
  const eventsRaw = Array.isArray(r.events) ? r.events : [];
  const events: AgentRunEvent[] = [];
  for (const e of eventsRaw) {
    if (typeof e !== 'object' || e === null) continue;
    const rec = e as Record<string, unknown>;
    if (typeof rec.event !== 'string') continue;
    events.push({
      ts: typeof rec.ts === 'string' ? rec.ts : undefined,
      task_id: typeof rec.task_id === 'string' ? rec.task_id : undefined,
      event: rec.event,
      stage: typeof rec.stage === 'string' ? rec.stage : undefined,
      pages: asInt(rec.pages) ?? undefined,
      entries: asInt(rec.entries) ?? undefined,
      replacements: asInt(rec.replacements) ?? undefined,
      suspects: asInt(rec.suspects) ?? undefined,
      round: asInt(rec.round) ?? undefined,
      ms: asInt(rec.ms) ?? undefined,
      code: typeof rec.code === 'string' ? rec.code : undefined,
    });
  }
  const s = (typeof r.summary === 'object' && r.summary !== null ? r.summary : {}) as Record<string, unknown>;
  return {
    task_id: typeof r.task_id === 'string' ? r.task_id : '',
    engine: typeof r.engine === 'string' && r.engine ? r.engine : null,
    dropped: asInt(r.dropped) ?? 0,
    events,
    summary: {
      pages: asInt(s.pages),
      entries: asInt(s.entries),
      replacements: asInt(s.replacements),
      rounds: asInt(s.rounds),
      review_pack: s.review_pack === true,
      failed_code: typeof s.failed_code === 'string' && s.failed_code ? s.failed_code : null,
    },
  };
}

/**
 * 供料 item 的 AI 判读过程事件流（Issue#375 §6.2 任务详情时间线数据源）。
 * 只读白名单事件（读侧已再校验）；未开跑 = 200 空流（轮询常态）。
 */
export function getAgentMdRunEvents(jobId: string, itemId: string): Promise<AgentRunEventsResponse> {
  return get<unknown>(
    `/jobs/${encodeURIComponent(jobId)}/items/${encodeURIComponent(itemId)}/agent-md/run-events`,
  ).then(normalizeRunEventsResponse);
}

/**
 * 单文件供料线的 AI 判读过程事件流（Issue#375 run5 残留③：结果页时间线数据源）。
 * `GET /agent-md/{id}/run-events` 与批量线同一响应契约（同一归一/白名单），按
 * agent-md 任务 id 直读（单文件任务不在 jobs 表，任务详情路由不可达）。
 */
export function getAgentMdTaskRunEvents(taskId: string): Promise<AgentRunEventsResponse> {
  return get<unknown>(
    `/agent-md/${encodeURIComponent(taskId)}/run-events`,
  ).then(normalizeRunEventsResponse);
}

/** GET /jobs/{id}/items/{id}/restore 返回体（Issue#375 §3 产品内一键还原）。 */
export interface JobItemRestoreResultDto {
  restored_md: string;
  restored_count: number;
  engine: string;
  /**
   * 一对多显式回报（Issue#375 run4 验收 C1）：同一替换值对应多个原文（同实体多
   * 形态）无法唯一反推——safe 策略按原样保留并逐项列候选；前端据此出「N 处一对多
   * 未还原」提示（与 agent-md 还原入口同口径）。
   */
  ambiguous?: { key: string; candidates?: string[]; occurrences?: number }[];
  unknown?: string[];
}

/**
 * 供料 item 一键还原（Issue#375 §3 还原双入口之产品内入口）：服务端直取该 item
 * file 记录的映射表 + 成品 md 完成还原，免上传。skill 引擎映射表 v2 严格校验
 * （坏映射表 422 人话）；未出稿 409 / 产物缺失 404，与 agent-md 端点同契约。
 */
export function restoreJobItem(jobId: string, itemId: string): Promise<JobItemRestoreResultDto> {
  return get<JobItemRestoreResultDto>(
    `/jobs/${encodeURIComponent(jobId)}/items/${encodeURIComponent(itemId)}/restore`,
  );
}

export function putItemReviewDraft(
  jobId: string,
  itemId: string,
  body: {
    entities: Array<Record<string, unknown>>;
    bounding_boxes: Array<Record<string, unknown>>;
    agent_md_decisions?: AgentMdDecision[];
  },
): Promise<JobItemReviewDraft> {
  return put<JobItemReviewDraft>(
    `/jobs/${encodeURIComponent(jobId)}/items/${encodeURIComponent(itemId)}/review-draft`,
    body,
  );
}

export function commitItemReview(
  jobId: string,
  itemId: string,
  body: {
    entities: Array<Record<string, unknown>>;
    bounding_boxes: Array<Record<string, unknown>>;
    agent_md_decisions?: AgentMdDecision[];
  },
): Promise<JobItemRow> {
  return post<JobItemRow>(
    `/jobs/${encodeURIComponent(jobId)}/items/${encodeURIComponent(itemId)}/review/commit`,
    body,
  );
}

export type CommitAllReviewsResult = {
  job_id: string;
  total_awaiting: number;
  confirmed: number;
  failed: Array<{ item_id: string; error: string }>;
  /** 万级 job 后台执行：true = 已受理，进度靠轮询 已确认 计数 */
  started?: boolean;
};

/** Batch one-click confirm: approve every awaiting-review item in a job at once. */
export function commitAllReviews(jobId: string): Promise<CommitAllReviewsResult> {
  return post<CommitAllReviewsResult>(
    `/jobs/${encodeURIComponent(jobId)}/review/commit-all`,
    {},
  );
}

// ─── Issue#403 案级归一：案级映射表 / 别名建议（建议制）────────────────────

export type CaseMappingRow = {
  id: string | null;
  action: string;
  original_text: string;
  replacement: string | null;
  entity_type: string;
  files: Array<{ item_id: string; filename: string; pages: number[] }>;
};

export type CaseMappingSuggestion = {
  id: string;
  canonical_quote: string;
  aliases: string[];
  evidence: string;
  confidence: 'high' | 'medium';
  status: 'pending' | 'accepted' | 'rejected';
};

export type CaseMapping = {
  job_id: string;
  /** not_run | done | failed | empty */
  status: string;
  rule_summary: Record<string, unknown>;
  conflicts: Array<Record<string, unknown>>;
  same_value_groups: Array<Record<string, unknown>>;
  /** I2：失败 item 显式挂账（不静默缺席案级表） */
  failed_items: Array<{ item_id: string; filename: string; status: string; error: string }>;
  suggestions_status: string;
  suggestions_error: string | null;
  pending_suggestions: number;
  /** I8：建议全量（刷新页面后可读，驳回持久可观察） */
  suggestions: CaseMappingSuggestion[];
  suggestions_history: CaseMappingSuggestion[];
  rows: CaseMappingRow[];
};

export type CaseSuggestion = {
  id: string;
  canonical_quote: string;
  aliases: string[];
  evidence: string;
  confidence: 'high' | 'medium';
  status: 'pending' | 'accepted' | 'rejected';
};

export function getCaseMapping(jobId: string): Promise<CaseMapping> {
  return get<CaseMapping>(`/jobs/${encodeURIComponent(jobId)}/case-mapping`);
}

export function generateCaseSuggestions(
  jobId: string,
): Promise<{ job_id: string; started: boolean }> {
  // C4 后台契约：立即返回 started，建议结果经 case-mapping 轮询读取
  return post(`/jobs/${encodeURIComponent(jobId)}/case-suggestions/generate`, {});
}

export function decideCaseSuggestion(
  jobId: string,
  suggestionId: string,
  decide: 'accept' | 'reject',
): Promise<{ job_id: string; suggestion_id: string; status: string }> {
  return post(
    `/jobs/${encodeURIComponent(jobId)}/case-suggestions/${encodeURIComponent(suggestionId)}/decide`,
    { decide },
  );
}

// ─── Issue#257 一期：页级韧性（页状态 / 部分导出 / 导出记录）───────────────
//
// 「页格三态」的数据源：后端 page-status 端点把 performance.recognition.pages
// 投影成每页一条 {page,state,reason}，失败清单（failed_pages）是 reason 的权威来源。
// 缺页记录 = 还没跑到（pending），不区分「识别中」与「未开始」——那是文件名行的事。

// Issue#280：第四态 manual_verified —— 自动识别失败、人工拉框补齐并由人确认。
// 离开本态的唯一通道是用户显式撤销（revokeManualVerify）；整卷重跑自动成功也
// 不系统翻绿（人工条目与人工框保留并存，琥珀徽标由用户在审阅画布裁决）。
// Issue#278 统一导出链消费同一四态：选择谓词 success ∪ manual_verified（exportable）。
export type PageCellState = 'success' | 'failed' | 'manual_verified' | 'pending';
export type ItemRecognitionState = 'not_started' | 'running' | 'done' | 'failed' | 'cancelled';

/** 该页走的识别路由（Issue#279）：docline=文本层链接管，page_pipeline=逐页识别。 */
export type PageRouteVerdict = 'docline' | 'page_pipeline';

/**
 * 页视觉列四态（Issue#276）：done=LA 实跑（含零命中）；skipped=LA 不可用被剥离；
 * failed=LA 实跑但阶段异常；absent=未勾选视觉项（显式缺席）。
 * 「跑过且没找到」（zero_hit）≠「根本没跑」（skipped），两者不同字。
 */
export type PageVisualState = 'done' | 'skipped' | 'failed' | 'absent';

/** 页记录的视觉列投影（旧后端无此键 → null）。 */
export type ItemPageVisual = {
  state: PageVisualState;
  source: 'la' | 'none';
  failed_reason?: 'la_unavailable' | 'visual_stage_error' | null;
  /** LA 口径命中数（不含 MinerU seal / 专用检测器通道）。 */
  region_count?: number;
  zero_hit?: boolean;
};

/** 卷级视觉列汇总（Issue#276；旧后端无此键 → null）。 */
export type ItemVisualSummary = {
  done: number;
  skipped: number;
  failed: number;
  absent: number;
};

/**
 * 「这页发生了什么」（Issue#279 后端投影扩展）：路由 / 各阶段耗时 / 失败类型 /
 * 尝试次数。字段缺省时后端省键（旧数据兼容），前端一律按可空处理。
 */
export type ItemPageDetail = {
  route_verdict: PageRouteVerdict;
  fallback_reason_code?: string | null;
  coverage?: number | null;
  stage_ms?: Record<string, number> | null;
  error_type?: string | null;
  attempts?: number | null;
  duration_ms?: number | null;
  /** Issue#276：视觉列四态投影（旧后端无此键 → null）。 */
  visual?: ItemPageVisual | null;
};

/** 卷级路由摘要：docline 接管 / 逐页 + 首个 fallback 码；毫无路由证据时为 null。 */
export type ItemPageRouteSummary = {
  verdict: PageRouteVerdict;
  fallback_reason_code?: string | null;
};

/** Issue#280：manual 页的 verify 时刻快照（审计口径；画布删框不回写）。 */
export type ItemPageManualMeta = {
  box_count: number;
  verified_at: string;
  operator?: string | null;
  /** 整卷重跑自动成功后人工框与自动框并存（琥珀徽标的共存提示输入）。 */
  auto_completed: boolean;
  original_reason?: string | null;
};

export type ItemPageCell = {
  page: number;
  state: PageCellState;
  reason?: string | null;
  duration_ms?: number | null;
  cache_hit?: boolean;
  /** Issue#279：页详情（旧后端无此键 → null）。 */
  detail?: ItemPageDetail | null;
  /** Issue#280：manual 页元信息（其余状态缺省）。 */
  manual?: ItemPageManualMeta | null;
};

export type ItemPageStatus = {
  item_id: string;
  job_id: string;
  file_id: string;
  /** false = 该文件类型不支持页级视图/页级导出（docx/txt/md…）。 */
  paged: boolean;
  page_count: number;
  recognition_state: ItemRecognitionState;
  /** 原始条目状态（awaiting_review / completed / …）：页级重试只允许前者。 */
  item_status: string;
  snapshot_at: string;
  pages: ItemPageCell[];
  failed_pages: number[];
  /** Issue#280：卷级人工补框页清单（升序，#278 manifest 契约同形；旧后端无键 → []）。 */
  manual_verified_pages?: Array<{
    page: number;
    box_count: number;
    verified_at: string;
    operator: string;
  }>;
  /** Issue#279：卷头路由摘要（旧后端无此键 → null）。 */
  route_summary?: ItemPageRouteSummary | null;
  /** Issue#276：卷级视觉列汇总（旧后端无此键 → null）。 */
  visual_summary?: ItemVisualSummary | null;
};

export type BatchExportVolume = {
  name: string;
  size_bytes?: number;
  file_count?: number;
};

/** Issue#278 统一导出任务记录（legacy 值 "partial_redaction" 原样透传，读侧双形状兼容）。 */
export type ItemExportFileEntry = {
  name: string;
  bytes: number;
  sha256: string;
};

export type ExcludedFailedPage = { page: number; reason_code: string };

export type ItemExportTask = {
  export_id: string;
  /** "full" | "partial"；legacy 记录是 "partial_redaction"（前端按 legacy 口径渲染）。 */
  kind: string;
  title: string;
  status: string;
  error?: string | null;
  progress?: { stage?: string; current?: number; total?: number };
  volumes: BatchExportVolume[];
  total_bytes?: number;
  file_count?: number;
  created_at: string;
  finished_at?: string | null;
  job_id?: string;
  item_id?: string;
  /** 包内页清单（r2 F1：full 结构级切页后语义为真）。 */
  pages?: number[];
  /** 包内页数（#278 改口径；legacy 记录里是原卷总页数，渲染侧按 kind 分流）。 */
  page_count?: number;
  /** 对象式（新记录）；legacy int[] 由 normalizer 就地升格（r2 F7）。 */
  excluded_failed_pages?: ExcludedFailedPage[];
  snapshot_at?: string;
  manual_verified_pages_count?: number;
  files?: ItemExportFileEntry[];
  include_summary?: boolean;
};

const PAGE_CELL_STATES: ReadonlySet<string> = new Set(['success', 'failed', 'manual_verified', 'pending']);

/** Issue#276：视觉列四态白名单——未知 state 视同无该键（fail-null，绝不猜）。 */
const PAGE_VISUAL_STATES: ReadonlySet<string> = new Set(['done', 'skipped', 'failed', 'absent']);

const PAGE_ROUTE_VERDICTS: ReadonlySet<string> = new Set(['docline', 'page_pipeline']);

function asRouteVerdict(value: unknown): PageRouteVerdict {
  return PAGE_ROUTE_VERDICTS.has(asString(value)) ? (asString(value) as PageRouteVerdict) : 'page_pipeline';
}

/** Issue#276：visual 键投影（state 不在白名单内 / 形状异常一律 null）。 */
function normalizePageVisual(raw: unknown): ItemPageVisual | null {
  if (raw == null || !isRecord(raw)) return null;
  const visual = raw as Record<string, unknown>;
  const state = asString(visual.state);
  if (!PAGE_VISUAL_STATES.has(state)) return null;
  const out: ItemPageVisual = {
    state: state as PageVisualState,
    source: visual.source === 'la' ? 'la' : 'none',
  };
  if (visual.failed_reason != null) {
    out.failed_reason = asNullableString(visual.failed_reason) as ItemPageVisual['failed_reason'];
  }
  if (visual.region_count != null) {
    out.region_count = asNumber(visual.region_count, 0);
  }
  if (visual.state === 'done') {
    out.zero_hit = asNumber(visual.region_count, 0) === 0;
  }
  return out;
}

/** Issue#276：卷级视觉列汇总（缺键/形状异常 → null）。 */
function normalizeVisualSummary(raw: unknown): ItemVisualSummary | null {
  if (raw == null || !isRecord(raw)) return null;
  const summary = raw as Record<string, unknown>;
  return {
    done: asNumber(summary.done, 0),
    skipped: asNumber(summary.skipped, 0),
    failed: asNumber(summary.failed, 0),
    absent: asNumber(summary.absent, 0),
  };
}

/** Issue#279：页详情投影（后端缺键/形状异常一律回落 null，不给页格塞半截对象）。 */
function normalizePageDetail(raw: unknown): ItemPageDetail | null {
  if (raw == null || !isRecord(raw)) return null;
  const detail = raw as Record<string, unknown>;
  const stageMs = asNumberRecord(detail.stage_ms);
  // Issue#276：本函数是 detail 进组件前的唯一闸口——只加类型不透传会让
  // detail.visual 永远 undefined（r2 F7）。无视觉证据（旧数据/白名单外 state）
  // 时省键，与后端「无字段省键」惯例对齐。
  const visual = normalizePageVisual(detail.visual);
  return {
    route_verdict: asRouteVerdict(detail.route_verdict),
    fallback_reason_code: asNullableString(detail.fallback_reason_code),
    coverage: nullableNumber(detail.coverage),
    stage_ms: Object.keys(stageMs).length > 0 ? stageMs : null,
    error_type: asNullableString(detail.error_type),
    attempts: detail.attempts == null ? null : asNumber(detail.attempts, 1),
    duration_ms: nullableNumber(detail.duration_ms),
    ...(visual ? { visual } : {}),
  };
}

/** Issue#279：卷级路由摘要（旧后端无键 → null）。 */
function normalizeRouteSummary(raw: unknown): ItemPageRouteSummary | null {
  if (raw == null || !isRecord(raw)) return null;
  const summary = raw as Record<string, unknown>;
  return {
    verdict: asRouteVerdict(summary.verdict),
    fallback_reason_code: asNullableString(summary.fallback_reason_code),
  };
}

/** Issue#280：manual 页元信息投影（后端缺键/形状异常一律回落 null）。 */
function normalizeManualMeta(raw: unknown): ItemPageManualMeta | null {
  if (raw == null || !isRecord(raw)) return null;
  const meta = raw as Record<string, unknown>;
  const verifiedAt = asNullableString(meta.verified_at);
  const operator = asNullableString(meta.operator);
  return {
    box_count: asNumber(meta.box_count, 0),
    verified_at: verifiedAt ?? '',
    operator,
    auto_completed: meta.auto_completed === true,
    original_reason: asNullableString(meta.original_reason),
  };
}

function normalizePageCell(raw: unknown, fallbackPage: number): ItemPageCell {
  const cell = asRecord(raw);
  const state = asString(cell.state, 'pending');
  return {
    page: asNumber(cell.page, fallbackPage),
    state: (PAGE_CELL_STATES.has(state) ? state : 'pending') as PageCellState,
    reason: cell.reason == null ? null : asString(cell.reason),
    duration_ms: cell.duration_ms == null ? null : asNumber(cell.duration_ms),
    cache_hit: cell.cache_hit === true,
    detail: normalizePageDetail(cell.detail),
    manual: normalizeManualMeta(cell.manual),
  };
}

export function normalizeItemPageStatus(raw: unknown): ItemPageStatus {
  const payload = asRecord(raw);
  const pages = Array.isArray(payload.pages)
    ? payload.pages.map((cell, index) => normalizePageCell(cell, index + 1))
    : [];
  return {
    item_id: asString(payload.item_id),
    job_id: asString(payload.job_id),
    file_id: asString(payload.file_id),
    paged: payload.paged === true,
    page_count: asNumber(payload.page_count, pages.length),
    recognition_state: asString(
      payload.recognition_state,
      'not_started',
    ) as ItemRecognitionState,
    item_status: asString(payload.item_status),
    snapshot_at: asString(payload.snapshot_at),
    pages,
    failed_pages: Array.isArray(payload.failed_pages)
      ? payload.failed_pages.map((value) => asNumber(value)).filter((value) => value > 0)
      : [],
    // Issue#280：卷级人工补框页清单（旧后端无键 → []）。
    manual_verified_pages: Array.isArray(payload.manual_verified_pages)
      ? payload.manual_verified_pages.map((entry) => {
          const record = asRecord(entry);
          return {
            page: asNumber(record.page, 0),
            box_count: asNumber(record.box_count, 0),
            verified_at: asString(record.verified_at),
            operator: asString(record.operator),
          };
        })
      : [],
    route_summary: normalizeRouteSummary(payload.route_summary),
    visual_summary: normalizeVisualSummary(payload.visual_summary),
  };
}

export function normalizeItemExportTask(raw: unknown): ItemExportTask {
  const task = asRecord(raw);
  const progress = asRecord(task.progress);
  const volumes = Array.isArray(task.volumes)
    ? task.volumes.map((volume) => {
        const record = asRecord(volume);
        return {
          name: asString(record.name),
          size_bytes: asNumber(record.size_bytes),
          file_count: asNumber(record.file_count),
        };
      })
    : [];
  const pages = Array.isArray(task.pages)
    ? task.pages.map((value) => asNumber(value)).filter((value) => value > 0)
    : [];
  // r2 F7 双形状兼容：legacy 记录是 number[] → 就地升格为对象式（reason_code 空）；
  // 新记录已是对象式，原样透传。
  const excluded: ExcludedFailedPage[] = Array.isArray(task.excluded_failed_pages)
    ? task.excluded_failed_pages
        .map((value) => {
          if (isRecord(value)) {
            return { page: asNumber(value.page), reason_code: asString(value.reason_code) };
          }
          const page = asNumber(value);
          return page > 0 ? { page, reason_code: '' } : null;
        })
        .filter((value): value is ExcludedFailedPage => value !== null && value.page > 0)
    : [];
  const files: ItemExportFileEntry[] = Array.isArray(task.files)
    ? task.files.map((entry) => {
        const record = asRecord(entry);
        return {
          name: asString(record.name),
          bytes: asNumber(record.bytes),
          sha256: asString(record.sha256),
        };
      })
    : [];
  return {
    export_id: asString(task.export_id),
    kind: asString(task.kind, 'partial_redaction'),
    title: asString(task.title),
    status: asString(task.status, 'queued'),
    error: task.error == null ? null : asString(task.error),
    progress: {
      stage: asString(progress.stage),
      current: asNumber(progress.current),
      total: asNumber(progress.total),
    },
    volumes,
    total_bytes: asNumber(task.total_bytes),
    file_count: asNumber(task.file_count),
    created_at: asString(task.created_at),
    finished_at: task.finished_at == null ? null : asString(task.finished_at),
    job_id: asString(task.job_id),
    item_id: asString(task.item_id),
    pages,
    page_count: asNumber(task.page_count),
    excluded_failed_pages: excluded,
    snapshot_at: asString(task.snapshot_at),
    manual_verified_pages_count: asNumber(task.manual_verified_pages_count, 0),
    files,
    include_summary: task.include_summary === true,
  };
}

/** 页格三态投影。识别进行中也可以调（每页状态是快照）。 */
export function getItemPageStatus(jobId: string, itemId: string): Promise<ItemPageStatus> {
  return get(
    `/jobs/${encodeURIComponent(jobId)}/items/${encodeURIComponent(itemId)}/page-status`,
  ).then(normalizeItemPageStatus);
}

export interface ItemRef {
  job_id: string;
  item_id: string;
  status: string;
}

/**
 * 按文件反查所属 job/item（Issue#257 需求重对齐）。
 *
 * 单文件任务的 provider 账本条目在终态短留后会被清理、草稿也可能缺 `taskJobId`：
 * 没有这条兜底，刷新后「逐页结果与选页导出」就解析不出 job/item，整块消失。
 */
export function getItemRefByFile(fileId: string): Promise<ItemRef> {
  return get<unknown>(`/jobs/items/by-file/${encodeURIComponent(fileId)}`).then((raw) => {
    const payload = asRecord(raw);
    return {
      job_id: asString(payload.job_id),
      item_id: asString(payload.item_id),
      status: asString(payload.status),
    };
  });
}

/** Issue#278 统一导出：full（缺省=全部可导出页，不传 pages）| partial（pages 必填）。 */
export interface ItemExportRequest {
  kind: 'full' | 'partial';
  pages?: number[];
  includeSummary?: boolean;
  /** Issue#322：partial 导出携带提交时画布框快照（含手动拉框），所见即所得。 */
  boundingBoxes?: BoundingBox[];
}

export function startItemExport(
  jobId: string,
  itemId: string,
  request: ItemExportRequest,
): Promise<ItemExportTask> {
  return post(
    `/jobs/${encodeURIComponent(jobId)}/items/${encodeURIComponent(itemId)}/export`,
    {
      kind: request.kind,
      ...(request.kind === 'partial' ? { pages: request.pages ?? [] } : {}),
      ...(request.kind === 'partial' && request.boundingBoxes?.length
        ? { bounding_boxes: request.boundingBoxes }
        : {}),
      include_summary: request.includeSummary === true,
    },
  ).then(normalizeItemExportTask);
}

export function getItemExport(exportId: string): Promise<ItemExportTask> {
  return get(`/files/batch/export/${encodeURIComponent(exportId)}`).then(normalizeItemExportTask);
}

export async function listItemExports(
  jobId: string,
  itemId: string,
): Promise<{ exports: ItemExportTask[]; unavailable: string[] }> {
  const payload = asRecord(
    await get(`/jobs/${encodeURIComponent(jobId)}/items/${encodeURIComponent(itemId)}/exports`),
  );
  const exports = Array.isArray(payload.exports)
    ? payload.exports.map(normalizeItemExportTask)
    : [];
  return { exports, unavailable: asStringArray(payload.unavailable) };
}

/** Issue#257 能力 2：单页重试的受理结果（后端 202）。 */
export interface PageRetryResult {
  queued_pages: number[];
}

/** 只重跑这些失败页（后端会先落 ``page_retry_pages`` 标记再投递任务）。 */
export function retryItemPages(
  jobId: string,
  itemId: string,
  pages: number[],
): Promise<PageRetryResult> {
  return post(`/jobs/${encodeURIComponent(jobId)}/items/${encodeURIComponent(itemId)}/retry-pages`, {
    pages,
  }).then((payload) => {
    const record = asRecord(payload);
    return {
      queued_pages: Array.isArray(record.queued_pages)
        ? record.queued_pages.map((value) => asNumber(value)).filter((value) => value > 0)
        : [],
    };
  });
}

// ─── Issue#280：失败页人工拉框兜底（manual_verified） ─────────────────────────

/** 人工补框请求的单框（归一化 0..1，与后端 BoundingBox 同坐标系；文本可选）。 */
export interface ManualBoxPayload {
  x: number;
  y: number;
  width: number;
  height: number;
  type: string;
  text?: string | null;
}

/** POST manual-verify 的 202 受理结果。 */
export interface ManualVerifyResult {
  page: number;
  state: string;
  box_count: number;
  verified_at: string;
  operator: string;
  item_status: string;
}

/** DELETE manual-verify 的 202 受理结果。 */
export interface ManualRevokeResult {
  page: number;
  state: string;
  revoked_at: string;
  operator: string;
}

function normalizeManualVerifyResult(payload: unknown): ManualVerifyResult {
  const record = asRecord(payload);
  return {
    page: asNumber(record.page, 0),
    state: asString(record.state, 'manual_verified'),
    box_count: asNumber(record.box_count, 0),
    verified_at: asString(record.verified_at),
    operator: asString(record.operator),
    item_status: asString(record.item_status),
  };
}

function normalizeManualRevokeResult(payload: unknown): ManualRevokeResult {
  const record = asRecord(payload);
  return {
    page: asNumber(record.page, 0),
    state: asString(record.state, 'failed'),
    revoked_at: asString(record.revoked_at),
    operator: asString(record.operator),
  };
}

/** 失败页人工补框（框必填、文本可选；服务端强制 source=manual）。 */
export function manualVerifyPage(
  jobId: string,
  itemId: string,
  page: number,
  boxes: ManualBoxPayload[],
): Promise<ManualVerifyResult> {
  return post(
    `/jobs/${encodeURIComponent(jobId)}/items/${encodeURIComponent(itemId)}/pages/${page}/manual-verify`,
    { boxes },
  ).then(normalizeManualVerifyResult);
}

/** 撤销人工补框：页回 failed、重新阻断交付（#199 红线由账本维护承载）。 */
export function revokeManualVerify(
  jobId: string,
  itemId: string,
  page: number,
): Promise<ManualRevokeResult> {
  return del(
    `/jobs/${encodeURIComponent(jobId)}/items/${encodeURIComponent(itemId)}/pages/${page}/manual-verify`,
  ).then(normalizeManualRevokeResult);
}
